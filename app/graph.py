
from app.observability import trace
from typing import TypedDict, Any

from langgraph.graph import StateGraph, START, END

from app.aws import embed, answer
from app.vector import search
from app.config import settings
from app.guardrails import check_input, check_output


# ============================================================
# 1. GRAPH STATE
# ============================================================

class State(TypedDict, total=False):
    question: str
    principal: Any
    passages: list
    answer: str
    sources: list
    status: str
    history: list


# ============================================================
# 2. GUARD NODE
# ============================================================

@trace("guard")
def guard(s):
    return {
        'question': check_input(s['question'])
    }


# ============================================================
# 3. RETRIEVAL NODE
# ============================================================

@trace("retrieve")
def retrieve(s):

    p = s['principal']

    # Include the most recent user question for short follow-ups
    # such as "summarize that".

    prior_questions = [
        m['content']
        for m in s.get('history', [])
        if m['role'] == 'user'
    ]

    if prior_questions:
        query = (
            prior_questions[-1]
            + '\nFollow-up: '
            + s['question']
        )
    else:
        query = s['question']

    # Generate query embeddings and search the vector database.

    hits = search(
        p.tenant,
        embed(query),
        p.groups,
        p.subject
    )

    # Filter retrieved results using the minimum relevance score.

    hits = [
        h
        for h in hits
        if h['score'] >= settings().min_relevance
    ]

    # Extract source information for the frontend.

    sources = [
        {
            'index': i + 1,
            'document_id': h['metadata'].get('document_id', ''),
            'title': h['metadata'].get('title', ''),
            'page': h['metadata'].get('page', 1),
            'excerpt': h['metadata'].get('text', '')[:320]
        }
        for i, h in enumerate(hits)
    ]

    return {
        'passages': hits,
        'sources': sources
    }


# ============================================================
# 4. CONDITIONAL ROUTING
# ============================================================

def route(s):

    if s['passages']:
        return 'generate'

    return 'no_evidence'


# ============================================================
# 5. NO EVIDENCE NODE
# ============================================================

@trace("no_evidence")
def no_evidence(s):

    return {
        'answer': (
            'I could not find supporting evidence in documents '
            'you are authorized to access.'
        ),
        'status': 'no_evidence'
    }


# ============================================================
# 6. GENERATION NODE
# ============================================================

@trace("generate")
def generate(s):

    # Combine retrieved document passages into one evidence string.

    evidence = '\n\n'.join(
        f'[{i + 1}] '
        f'{h["metadata"].get("title", "Document")}, '
        f'page {h["metadata"].get("page", 1)}: '
        f'{h["metadata"].get("text", "")}'
        for i, h in enumerate(s['passages'])
    )

    # Generate the final answer using the LLM.

    return {
        'answer': answer(
            s['question'],
            evidence,
            s.get('history', [])
        ),
        'status': 'answered'
    }


# ============================================================
# 7. OUTPUT VALIDATION NODE
# ============================================================

@trace("validate")
def validate(s):

    return {
        'answer': check_output(s['answer'])
    }


# ============================================================
# 8. BUILD LANGGRAPH WORKFLOW
# ============================================================

def make_graph():

    # Initialize the graph using the defined State structure.

    g = StateGraph(State)

    # Register all workflow nodes.

    nodes = [
        ('guard', guard),
        ('retrieve', retrieve),
        ('no_evidence', no_evidence),
        ('generate', generate),
        ('validate', validate)
    ]

    for name, fn in nodes:
        g.add_node(name, fn)

    # Define the starting execution sequence.

    g.add_edge(START, 'guard')
    g.add_edge('guard', 'retrieve')

    # Route execution based on retrieval results.

    g.add_conditional_edges(
        'retrieve',
        route,
        {
            'generate': 'generate',
            'no_evidence': 'no_evidence'
        }
    )

    # Define the completion paths.

    g.add_edge('generate', 'validate')
    g.add_edge('validate', END)
    g.add_edge('no_evidence', END)

    # Compile and return the executable graph.

    return g.compile()


# ============================================================
# 9. INITIALIZE GRAPH
# ============================================================

graph = make_graph()


# ============================================================
# 10. CHAT ENTRY POINT
# ============================================================

@trace("chat")
def chat(p, question, history=None):

    # Execute the LangGraph workflow.

    r = graph.invoke(
        {
            'principal': p,
            'question': question,
            'history': history or []
        }
    )

    # Return the final response and source information.

    return {
        'answer': r['answer'],
        'sources': r.get('sources', []),
        'status': r.get('status', 'answered')
    }

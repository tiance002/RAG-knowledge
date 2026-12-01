import asyncio
import json

import pytest

from app.services import retrieval
from app.services.retrieval import deduplicate_results


def result(chunk_id, file_id, content, kb_id='kb'):
    return {'id': chunk_id, 'file_id': file_id, 'kb_id': kb_id, 'content': content}


def test_near_identical_cross_document_evidence_is_retained():
    text = 'Quarterly progress report project title budget status schedule'
    results = [result('a', 'doc-a', text), result('b', 'doc-b', text)]
    assert [r['id'] for r in deduplicate_results(results)] == ['a', 'b']


def test_same_source_content_and_same_chunk_id_are_still_deduplicated():
    text = 'Quarterly progress report project title budget status schedule'
    results = [result('a', 'doc-a', text), result('b', 'doc-a', text), result('a', 'doc-b', text)]
    assert [r['id'] for r in deduplicate_results(results)] == ['a']


def test_unknown_source_and_distinct_kb_are_not_deduplicated_by_content():
    text = 'Quarterly progress report project title budget status schedule'
    results = [result('a', 'doc-a', text), result('b', None, text), result('c', 'doc-a', text, 'other')]
    assert [r['id'] for r in deduplicate_results(results)] == ['a', 'b', 'c']


@pytest.mark.parametrize('left,right,expected', [
    ('same content', 'same content', 1.0),
    ('First.\r\nSecond.', 'First.\nSecond.', 1.0),
    ('', '', 0.0),
    ('', 'nonempty', 0.0),
    ('允许甲，不允许乙。', '不允许甲，允许乙。', 0.0),
    ('Detailed policy guidance: eligible.', 'Detailed policy guidance: not eligible.', 0.0),
    ('Detailed policy guidance: Alice', 'Detailed policy guidance: Carol', 0.0),
    ('Detailed policy guidance: code AB', 'Detailed policy guidance: code AAB', 0.0),
    ('amount 100', 'amount 001', 0.0),
    ('amount -100', 'amount 100', 0.0),
    ('amount 1.5', 'amount 1.6', 0.0),
    ('same content ', 'same content', 0.0),
])
def test_default_score_preserves_distinct_facts(left, right, expected):
    assert retrieval.same_source_duplicate_score(left, right) == expected
    expected_ids = ['a'] if expected else ['a', 'b']
    assert [row['id'] for row in deduplicate_results([
        result('a', 'doc', left), result('b', 'doc', right),
    ])] == expected_ids


def test_unknown_text_and_zero_similarity_are_retained():
    rows = [result('a', 'doc', None), result('b', 'doc', ''),
            result('c', 'doc', '允许甲，不允许乙。'), result('d', 'doc', '不允许甲，允许乙。')]
    assert deduplicate_results(rows, similarity_threshold=-1.0) == rows


def test_trace_keeps_representative_order_threshold_and_identity(monkeypatch):
    events = []
    monkeypatch.setattr(retrieval, 'enabled', lambda: True)
    monkeypatch.setattr(retrieval, 'event', lambda name, **data: events.append(data))
    first = result('a', 'doc', 'First.\r\nSecond.')
    changed = result('c', 'doc', 'Second.\nFirst.')
    rows = [first, result('b', 'doc', 'First.\nSecond.'), changed, dict(first)]
    actual = deduplicate_results(rows)
    assert actual == [first, changed] and actual[0] is first and actual[1] is changed
    exact, similar = events
    assert exact['input_ids'] == ['a', 'b', 'c', 'a']
    assert exact['output_ids'] == ['a', 'b', 'c']
    assert exact['removed'][0]['rank_before'] == 4
    assert similar['output_ids'] == ['a', 'c']
    assert similar['removed'] == [{
        'candidate_id': 'b', 'reason_code': 'same_source_similarity',
        'retained_representative_id': 'a', 'actual_similarity': 1.0,
        'threshold': .85, 'rank_before': 2,
    }]
    assert [row['id'] for row in deduplicate_results(rows, similarity_threshold=1.0)] == ['a', 'b', 'c']


def test_score_seam_still_controls_decisions_and_numeric_guard_is_independent(monkeypatch):
    calls = []
    def score(left, right):
        calls.append((left, right))
        return 1.0
    monkeypatch.setattr(retrieval, 'same_source_duplicate_score', score)
    rows = [result('a', 'doc', 'Allowed 100'), result('b', 'doc', 'Not allowed 100'),
            result('c', 'doc', 'Allowed 001'), result('d', 'other', 'Allowed 100'),
            result('e', 'doc', 'Allowed 100', kb_id='other'),
            result('f', None, 'Allowed 100')]
    assert [row['id'] for row in deduplicate_results(rows)] == ['a', 'c', 'd', 'e', 'f']
    assert calls == [('Not allowed 100', 'Allowed 100')]


@pytest.mark.parametrize('mode', ['vector', 'fulltext', 'hybrid'])
def test_normal_and_agent_entry_share_default_dedup_and_citation_identity(monkeypatch, mode):
    """Real entry points and shared search; only providers/logging use substitutes."""
    from langchain_core.messages import HumanMessage
    from sqlmodel import Session, create_engine
    from app.services.chat import ChatService
    from app.services import agent_workflow
    from app.tools import retrieval_tool

    monkeypatch.setenv('RAG_OBSERVABILITY_ENABLED', 'false')
    monkeypatch.setenv('LANGFUSE_ENABLED', 'false')
    monkeypatch.setenv('RAG_AGENT_EVIDENCE_PROJECTION', 'OFF')
    rows = [
        result('a', 'doc', '允许甲，不允许乙。'),
        result('b', 'doc', '不允许甲，允许乙。'),
        result('copy', 'doc', '允许甲，不允许乙。'),
        result('cross', 'other', '允许甲，不允许乙。'),
    ]
    for index, row in enumerate(rows):
        row.update(score=.9, file_name='evidence.pdf', page_number=index + 1,
                   content_type='text', original_index=index, chunk_type='text')
    service = retrieval.RetrievalService.__new__(retrieval.RetrievalService)
    async def route(*args, **kwargs):
        return rows, {'merged_count': len(rows)}
    async def hybrid(*args, **kwargs):
        return rows, {'merged_count': len(rows)}, False
    monkeypatch.setattr(service, '_vector_search', route)
    monkeypatch.setattr(service, '_bm25_search', route)
    monkeypatch.setattr(service, '_hybrid_search', hybrid)
    monkeypatch.setattr(service, '_log_retrieval', lambda *args, **kwargs: None)
    chat = ChatService.__new__(ChatService)
    chat.retrieval_service = service
    normal, metrics = asyncio.run(chat._retrieve_with_new_service(
        session=None, query='说明甲乙权限', kb_ids=['kb'], top_k=10,
        score_threshold=0, search_mode=mode, vector_weight=.7, bm25_weight=.3,
        rerank_enabled=False, rerank_score_threshold=0, rerank_model_id=None,
        rerank_top_k=10, context_window=0))
    assert [row['id'] for row in normal] == ['a', 'b', 'cross']
    assert normal[0] is rows[0] and metrics['retrieval_status'] == 'SUCCESS'

    isolated_engine = create_engine('sqlite://')
    monkeypatch.setattr(retrieval_tool, 'Session', lambda _: Session(isolated_engine))
    monkeypatch.setattr(retrieval_tool, 'get_retrieval_service', lambda: service)
    workflow = agent_workflow.AgentWorkflow.__new__(agent_workflow.AgentWorkflow)
    state = {'messages': [HumanMessage(content='说明甲乙权限')],
             'original_query': '说明甲乙权限', 'kb_ids': ['kb'],
             'search_params': {'search_mode': mode, 'top_k': 10, 'rerank_enabled': False,
                               'context_window': 0}}
    try:
        output = asyncio.run(workflow.direct_first_retrieval(state, {}))
    finally:
        isolated_engine.dispose()
    payload = json.loads(output['messages'][-1].content)
    assert payload['retrieval_status'] == 'SUCCESS'
    citations = payload['citations']
    assert [citation['chunk_id'] for citation in citations] == ['a', 'b', 'cross']
    assert [citation['fileId'] for citation in citations] == ['doc', 'doc', 'other']
    assert [citation['page_number'] for citation in citations] == [1, 2, 4]
    assert all(citation['kb_id'] == 'kb' for citation in citations)
    assert all(row['content'] in payload['context'] for row in normal)

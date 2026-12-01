"""Adapter contract checks: labelled fixtures and controlled-worker projections."""
import asyncio
import json
from pathlib import Path

import pytest

from rsik import scheduling_adapters as adapters


class FencedContext:
    def __init__(self):
        self.calls = []

    async def call_provider(self, key, request, transport):
        self.calls.append((key, request))
        return await transport(request)


def run(value):
    return asyncio.run(value)


def test_offline_qa_judge_control_use_explicit_fixture_evidence():
    workers = adapters.offline_fixture_factory()
    context = FencedContext()
    qa = run(workers['qa']({'job_id': 'q1', 'payload': {'qa': {'answer': '你好', 'sse': []}}}, context))
    assert qa['answer_sha256'] == adapters._digest('你好')
    assert qa['receipt']['actual_external_calls'] == 0
    assert qa['usage'] is None
    judge_job = {'job_id': 'j1', 'payload': {'binding': {'answer_sha256': qa['answer_sha256']},
                 'judge': {'fixture_verdict': 'COMPLETE_CORRECT'}}, 'inputs': {'qa_result': qa}}
    judgment = run(workers['judge'](judge_job, context))
    assert judgment['verdict'] == 'COMPLETE_CORRECT'
    assert judgment['evidence_mode'] == 'OFFLINE_SCHEDULER_FIXTURE'
    control = run(workers['control']({'inputs': {'cases': [qa]}}, context))
    assert control['decision'] == 'INCONCLUSIVE'
    assert control['case_count'] == 1
    assert [key for key, _ in context.calls] == ['qa:q1', 'judge:j1']
    repeated = run(workers['qa']({'job_id': 'q1', 'payload': {'qa': {'answer': '你好', 'sse': []}}}, context))
    assert repeated['provider_request_id'] == qa['provider_request_id']


def test_judge_rejects_answer_mismatch_before_dispatch():
    context = FencedContext()
    with pytest.raises(ValueError, match='binding mismatch'):
        run(adapters.offline_fixture_factory()['judge']({'job_id': 'j',
            'payload': {'binding': {'answer_sha256': 'wrong'}},
            'inputs': {'qa_result': {'answer': 'actual'}}}, context))
    assert context.calls == []


def test_judge_without_explicit_fixture_grade_stays_unknown():
    context = FencedContext()
    result = run(adapters.offline_fixture_factory()['judge']({'job_id': 'j',
        'payload': {'binding': {'answer_sha256': adapters._digest('actual')}},
        'inputs': {'qa_result': {'answer': 'actual'}}}, context))
    assert result['verdict'] == 'UNKNOWN'


def controlled_adapter(tmp_path):
    inputs = tmp_path / 'inputs.json'
    inputs.write_text(json.dumps({'cases': [{'qid': 'q1'}]}), encoding='utf-8')
    adapter = adapters.make_controlled_qa_adapter(product_root=tmp_path / 'formal',
        source_fingerprint={'root': str(tmp_path / 'formal')}, inputs_path=inputs,
        artifact={}, output_dir=tmp_path / 'isolated')
    return adapter, inputs


def test_controlled_projection_retains_actual_sse_receipt_and_exact_identity(tmp_path, monkeypatch):
    """A double checks projection only; this does not execute the real product."""
    adapter, _ = controlled_adapter(tmp_path)
    calls = []

    def execute(artifact, inputs, output, **options):
        calls.append(options)
        output.mkdir(parents=True)
        raw = output / 'record.json'
        raw.write_text(json.dumps({'case_id': 'q1', 'repeat_id': 1,
            'answer': 'observed', 'raw_sse': 'event: done\ndata: {}\n\n'}), encoding='utf-8')
        return {'exit_code': 0, 'status': 'RETURNED', 'evidence_mode': 'OFFLINE_PROVIDER_STUB',
                'actual_external_calls': 0, 'records': [{'qid': 'q1', 'repeat_id': 1,
                'answer': 'observed', 'status': 'RETURNED', 'raw_record': str(raw)}]}

    monkeypatch.setattr(adapters, '_controlled_executor', lambda: execute)
    result = run(adapter({'job_id': '../job', 'payload': {'qa': {'qid': 'q1'}}}, FencedContext()))
    assert result['sse'] == 'event: done\ndata: {}\n\n'
    assert result['answer_sha256'] == adapters._digest('observed')
    assert result['receipt']['records'][0]['qid'] == 'q1'
    assert calls[0]['repeat'] == 1
    assert len(list((tmp_path / 'isolated').glob('qa-*'))) == 1


def test_controlled_inputs_change_and_unknown_qid_fail_before_execution(tmp_path, monkeypatch):
    adapter, inputs = controlled_adapter(tmp_path)
    monkeypatch.setattr(adapters, '_controlled_executor', lambda: pytest.fail('must not load executor'))
    with pytest.raises(ValueError, match='qid is not unique'):
        run(adapter({'job_id': 'j', 'payload': {'qa': {'qid': 'missing'}}}, FencedContext()))
    inputs.write_text('{}', encoding='utf-8')
    with pytest.raises(ValueError, match='frozen inputs changed'):
        run(adapter({'job_id': 'j', 'payload': {'qa': {'qid': 'q1'}}}, FencedContext()))


def test_real_control_gate_rejects_invalid_panel_instead_of_inventing_result():
    adapter = adapters.make_pair_gate_control_adapter(phase='DEV20', objective={},
                                                      row_builder=lambda cases: [])
    with pytest.raises(ValueError, match='predeclared fields'):
        run(adapter({'inputs': {'cases': []}}, FencedContext()))


def test_existing_controlled_executor_loads_without_cwd_or_live_transport():
    executor = adapters._controlled_executor()
    assert executor.__name__ == 'execute_controlled_artifact'
    assert 'live' not in __import__('inspect').signature(executor).parameters

def test_control_adapter_uses_actual_f5_denominators_and_unknown_semantics():
    objective = {'metric': 'complete_correct', 'direction': 'maximize',
        'minimum_effect': 0.05, 'maximum_grade_regression_rate': 0,
        'critical_strata': [], 'protected_metrics': {}, 'accept_quality_tradeoff': False}
    cases = [{'qid': f'q{index}', 'strata': [], 'parent_grade': 'CORE_ONLY',
        'candidate_grade': 'COMPLETE_CORRECT', 'parent_metrics': {}, 'candidate_metrics': {}}
        for index in range(20)]
    cases[-1]['candidate_grade'] = None
    adapter = adapters.make_pair_gate_control_adapter(phase='DEV20', objective=objective,
                                                      row_builder=lambda actual_cases: actual_cases)
    result = run(adapter({'inputs': {'cases': cases}}, FencedContext()))
    assert result['decision'] == 'ADVANCE'
    assert result['valid_pairs'] == 19
    assert result['unknown_pairs'] == 1
    assert result['primary_effect']['paired_count'] == 19
    assert cases[-1]['candidate_grade'] is None

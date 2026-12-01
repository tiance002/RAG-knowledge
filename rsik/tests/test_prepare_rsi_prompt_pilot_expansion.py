from copy import deepcopy
import sqlite3

import pytest

from rsik.events import digest
from rsik.scheduling_jobs import Jobs
from scripts import prepare_rsi_prompt_pilot as pilot
from scripts import prepare_rsi_prompt_pilot_expansion as expansion
from scripts.prepare_rsi_local_latency_dev20 import file_hash
from rsik.tests.test_prepare_rsi_prompt_pilot import evidence, write


@pytest.fixture
def passed_pilot(evidence, monkeypatch, request):
    root, candidate_path, preflight_path = evidence
    old = pilot.read(root / pilot.PRIOR)
    # Preserve the exact old panel order, which differs from alphabetical order.
    old['panel_qids'][20:] = list(reversed(old['panel_qids'][20:]))
    for qid in [f'q{index:03}' for index in range(60 - getattr(request, 'param', 2), 60)]:
        old['baseline'][qid] = {'status': 'UNKNOWN'}
        next(row for row in old['decisions']['PROMPT']['rows'] if row['qid'] == qid)['parent_grade'] = None
    write(root / pilot.PRIOR, old)
    candidate = pilot.read(candidate_path)
    candidate['proposal_provenance']['assessment_sha256'] = file_hash(root / pilot.PRIOR)
    write(candidate_path, candidate)
    preflight = pilot.read(preflight_path)
    preflight['candidate_sha256'] = file_hash(candidate_path)
    preflight['reference_assessment_sha256'] = file_hash(root / pilot.PRIOR)
    write(preflight_path, preflight)
    monkeypatch.setattr(pilot, 'build_assessment', lambda *args: deepcopy(old))
    monkeypatch.setattr(expansion, 'build_assessment', lambda *args: deepcopy(old))
    monkeypatch.setattr(expansion, 'frozen_judge_inputs', pilot.frozen_judge_inputs)
    result = pilot.prepare(root, candidate_path, file_hash(candidate_path), preflight_path, file_hash(preflight_path))
    candidate_id = result['candidate_id']
    Jobs(root / 'events.sqlite')
    measurement = {'grade': 'COMPLETE_CORRECT', 'metrics': {'end_to_end_seconds': 1},
                   'evaluation_provenance': 'CODEX_LOCAL_JUDGE'}
    monkeypatch.setattr(pilot, 'settle_planned_stage', lambda cx, plan, jobs, ids, qids, pin:
                        {(candidate_id, qid): (deepcopy(measurement), {}) for qid in qids})
    pilot.report(root, candidate_id)
    return root, candidate_id, old


@pytest.mark.parametrize('passed_pilot', [7], indirect=True)
def test_preparation_requires_possible_54_pairs(passed_pilot):
    root, candidate_id, _ = passed_pilot
    with pytest.raises(ValueError, match='cannot reach 54'):
        expansion.prepare(root, candidate_id)
    assert not expansion.stage_directory(root, candidate_id).exists()


@pytest.mark.parametrize('field', ['schema', 'direct_parent_id'])
def test_prior_pilot_identity_required(passed_pilot, field):
    root, candidate_id, _ = passed_pilot
    path = root / pilot.FOLDER / candidate_id / 'assessment.json'
    assessment = pilot.read(path)
    assessment[field] = 'forged'
    write(path, assessment)
    with pytest.raises(ValueError, match='pass ADVANCE'):
        expansion.prepare(root, candidate_id)


def test_no_prepare_before_existing_passing_pilot(passed_pilot):
    root, candidate_id, _ = passed_pilot
    path = root / pilot.FOLDER / candidate_id / 'assessment.json'
    assessment = pilot.read(path)
    assessment['gate']['decision'] = 'REJECTED'
    write(path, assessment)
    with pytest.raises(ValueError, match='pass ADVANCE'):
        expansion.prepare(root, candidate_id)
    assert not expansion.stage_directory(root, candidate_id).exists()
    path.rename(path.with_suffix('.retained'))
    with pytest.raises(ValueError, match='pass ADVANCE'):
        expansion.prepare(root, candidate_id)
    assert not path.exists()


def test_exact_order_complement_withheld_and_no_enrollment(passed_pilot):
    root, candidate_id, old = passed_pilot
    before = Jobs(root / 'events.sqlite').list()
    result = expansion.prepare(root, candidate_id)
    assert expansion.prepare(root, candidate_id) == result
    stage = expansion.stage_directory(root, candidate_id)
    scope = pilot.read(stage / 'scope.json')
    plan = pilot.read(stage / 'plan.json')
    assert scope['panel_qids'] == old['panel_qids']
    assert scope['pilot_qids'] == old['panel_qids'][:20]
    assert scope['qids'] == [qid for qid in old['panel_qids'][20:] if qid not in ('q058', 'q059')]
    assert scope['withheld_qids'] == ['q059', 'q058']
    assert scope['pilot_scope_sha256'] == file_hash(stage.parent / 'scope.json')
    assert result['new_qa_cases'] == 38 and result['max_initial_judge'] == result['model_calls_added'] == 0
    assert [row['identity']['qid'] for row in plan['cases']] == scope['qids']
    assert all(set(row['qa']) == {'arm', 'ordinal', 'prompt_pilot_scope_sha256',
                                   'prompt_pilot_id', 'prompt_pilot_size'} for row in plan['cases'])
    assert {row['identity']['stage'] for row in plan['cases']} == {'prompt-pilot-dev60'}
    assert Jobs(root / 'events.sqlite').list() == before
    assert not list(stage.glob('*approval*'))


def test_full_replay_pins_and_receipts_are_required(passed_pilot, monkeypatch):
    root, candidate_id, _ = passed_pilot
    monkeypatch.setattr(expansion, 'build_assessment', lambda *args: {})
    with pytest.raises(ValueError, match='exact native replay'):
        expansion.prepare(root, candidate_id)
    assert not expansion.stage_directory(root, candidate_id).exists()


def test_baseline_changed_qa_rejected(passed_pilot):
    root, candidate_id, _ = passed_pilot
    (root / 'q020.json').write_text('{}')
    with pytest.raises(ValueError, match='Frozen input changed'):
        expansion.prepare(root, candidate_id)


def test_archived_ordinal_requires_integer(passed_pilot):
    root, candidate_id, _ = passed_pilot
    directory = root / 'stage1-prompt-parameter-next/expand-60'
    plan = pilot.read(directory / 'plan.json')
    plan['cases'][0]['qa']['ordinal'] = True
    write(directory / 'plan.json', plan)
    (directory / 'plan.sha256').write_text(digest(plan))
    with pytest.raises(ValueError, match='archived frozen Judge inputs or ordinal'):
        expansion.prepare(root, candidate_id)


def test_guard_uses_local_pins_without_report_or_artifact_resolution(passed_pilot, monkeypatch):
    root, candidate_id, _ = passed_pilot
    # Simulate a persisted Windows artifact path while keeping its local relative provenance.
    previous = root / pilot.FOLDER / candidate_id
    scope = pilot.read(previous / 'scope.json')
    scope['candidate']['artifact_path'] = 'D:\\native-run\\candidate.json'
    write(previous / 'scope.json', scope)
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': pilot.planned_rows(scope, file_hash(previous / 'scope.json'))}
    write(previous / 'plan.json', plan)
    (previous / 'plan.sha256').write_text(digest(plan))
    assessment = pilot.read(previous / 'assessment.json')
    assessment['scope_sha256'] = file_hash(previous / 'scope.json')
    assessment['plan_sha256'] = digest(plan)
    write(previous / 'assessment.json', assessment)
    expansion.prepare(root, candidate_id)
    stage = expansion.stage_directory(root, candidate_id)
    expanded = pilot.read(stage / 'plan.json')
    monkeypatch.setattr(pilot, 'report', lambda *args: pytest.fail('guard must not replay'))
    monkeypatch.setattr(expansion, 'build_assessment', lambda *args: pytest.fail('guard must not replay'))
    expansion.guard_plan(root, candidate_id, expanded)
    changed = deepcopy(expanded)
    changed['cases'][0]['qa']['arm'] = 'BASELINE'
    with pytest.raises(ValueError, match='candidate-only'):
        expansion.guard_plan(root, candidate_id, changed)
    changed = pilot.read(stage / 'scope.json')
    changed['pilot_scope_sha256'] = '0' * 64
    write(stage / 'scope.json', changed)
    with pytest.raises(ValueError, match='frozen'):
        expansion.guard_plan(root, candidate_id, expanded)


def test_exact_expansion_authority(passed_pilot):
    root, candidate_id, _ = passed_pilot
    expansion.prepare(root, candidate_id)
    plan = pilot.read(expansion.stage_directory(root, candidate_id) / 'plan.json')
    approval = {'schema': 'F5_LOCAL_PROMPT_PILOT_EXPANSION_APPROVAL_V1', 'approved': True,
                'candidate_id': candidate_id, 'size': 60, 'plan_sha256': digest(plan),
                'max_new_qa_cases': 38, 'max_initial_judge': 0, 'max_qa_concurrency': 2,
                'max_codex_judge_concurrency': 4, 'confirmed_timeout_retries': 2}
    path = root / 'external-approval.json'
    write(path, approval)
    expansion.validate_execution_authorization(root, candidate_id, plan, path, file_hash(path), 4)
    for field in approval:
        write(path, {**approval, field: 'forged'})
        with pytest.raises(ValueError, match='external approval'):
            expansion.validate_execution_authorization(root, candidate_id, plan, path, file_hash(path), 4)
    write(path, {**approval, 'extra': True})
    with pytest.raises(ValueError, match='external approval'):
        expansion.validate_execution_authorization(root, candidate_id, plan, path, file_hash(path), 4)
    write(path, approval)
    with pytest.raises(ValueError, match='Frozen input changed'):
        expansion.validate_execution_authorization(root, candidate_id, plan, path, '0' * 64, 4)


@pytest.mark.parametrize('unknown_cases,expected_pairs,decision', [(0, 58, 'ADVANCE'), (4, 54, 'ADVANCE'),
                                                                 (5, 53, 'INCONCLUSIVE')], ids=('58', '54', '53'))
def test_native_gate(passed_pilot, monkeypatch, unknown_cases, expected_pairs, decision):
    from rsik.scheduling_runtime import _judge_job, submit_plan
    from scripts import rsi_native_codex_judge as bridge

    root, candidate_id, _ = passed_pilot
    expansion.prepare(root, candidate_id)
    stage = expansion.stage_directory(root, candidate_id)
    plan = pilot.read(stage / 'plan.json')
    plan_pin, scope_pin = digest(plan), file_hash(stage / 'scope.json')
    jobs = Jobs(root / 'events.sqlite')
    usage = jobs.usage_summary()
    with pytest.raises(sqlite3.OperationalError, match='no such table: rsi_schedule_plans'):
        expansion.report(root, candidate_id)
    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', plan_pin)
    qa_ids = submit_plan(plan, root / 'events.sqlite')
    with pytest.raises(ValueError, match='Final QA is not settled'):
        expansion.report(root, candidate_id)
    for index, (qa_id, row) in enumerate(zip(qa_ids, plan['cases'])):
        claim = jobs.claim(qa_id, 'offline-native-fixture')
        if index < unknown_cases:
            jobs.fail(qa_id, claim['owner_token'], 'Unresolved offline fixture', force_unknown=True)
            continue
        qid = row['identity']['qid']
        answer = f'Exact candidate answer for {qid}'
        path = root / f'candidate-{qid}.json'
        raw = {'case_id': qid, 'arm_id': candidate_id, 'config_sha256': 'c' * 64,
               'configuration_fingerprint': 'f' * 64, 'status': 'RETURNED',
               'evidence_mode': 'LIVE_METERED', 'validation_errors': [],
               'source': {'source_manifest_sha256': pilot.SOURCE_SHA},
               'effective_retrieval_deadline_seconds': 50,
               'frozen_input_pins': {'prompt_pilot_scope_sha256': scope_pin},
               'events': [{'event': 'answer_chunk', 'data': {'content': answer}}], 'end_to_end_seconds': 1}
        write(path, raw)
        result = {'answer': answer, 'answer_sha256': digest(answer), 'receipt': raw,
                  'receipt_path': str(path), 'receipt_sha256': file_hash(path)}
        successor = _judge_job(jobs, {**claim, 'status': 'DONE', 'result': result})
        jobs.complete(qa_id, claim['owner_token'], result, successors=[successor])

    def prepare_input(run, directory, row, qa):
        return {'prepared': {'private_input': {'gold': 'Gold', 'answer': qa['answer']}},
                'messages': [{'role': 'system', 'content': 'Rubric'}]}

    packets = bridge.export_requests(root, stage, plan_pin, scope_pin, limit=20, prepare=prepare_input)
    packets += bridge.export_requests(root, stage, plan_pin, scope_pin, limit=20, prepare=prepare_input,
                                      exclude_job_ids=[packet['job_id'] for packet in packets])
    assert len(packets) == 38 - unknown_cases
    for packet in packets:
        path = root / f"response-{packet['qid']}.json"
        write(path, {'schema': bridge.SCHEMA, 'job_id': packet['job_id'],
                     'request_sha256': packet['request_sha256'],
                     'result': {'verdict': 'COMPLETE_CORRECT', 'reason': 'Offline fixture evaluation.'}})
        assert bridge.ingest_response(root, stage, plan_pin, scope_pin, path, prepare=prepare_input) == 'DONE'
    result = expansion.report(root, candidate_id)
    assert len(result['rows']) == len(result['measurements']) == 60
    assert [row['qid'] for row in result['rows']] == result['panel_qids']
    assert result['gate']['phase'] == 'DEV60' and result['gate']['minimum_valid_pairs'] == 54
    assert result['gate']['valid_pairs'] == expected_pairs
    assert result['gate']['decision'] == decision
    assert result['objective']['minimum_effect'] == 1 / 60
    assert result['development_parent_admitted'] is False
    for qid in result['withheld_qids']:
        pair = next(pair for pair in result['measurements'] if pair['qid'] == qid)
        row = next(row for row in result['rows'] if row['qid'] == qid)
        assert pair['parent'] == {'status': 'UNKNOWN'} and pair['candidate'] == {'status': 'NOT_RUN'}
        assert row['parent_grade'] is row['candidate_grade'] is None
        assert not jobs.list(identity={'qid': qid})
    assert expansion.report(root, candidate_id) == result
    assert jobs.usage_summary() == usage
    if unknown_cases == 0:
        raw = pilot.read(root / 'candidate-q057.json')
        raw['events'][0]['data']['content'] = 'Tampered'
        write(root / 'candidate-q057.json', raw)
        with pytest.raises(ValueError, match='Native QA receipt differs'):
            expansion.report(root, candidate_id)
        assert pilot.read(stage / 'assessment.json') == result

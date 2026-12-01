from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest

from rsik.events import canonical, digest
from scripts import prepare_rsi_prompt_pilot as pilot
from scripts.prepare_rsi_local_latency_dev20 import file_hash
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID


def write(path, value):
    path.write_bytes(canonical(value))


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    root = tmp_path
    followup = root / 'stage1-prompt-parameter-next'
    (followup / 'siblings').mkdir(parents=True)
    (followup / 'expand-60').mkdir()
    draft = followup / 'prior-result'
    draft.mkdir()
    old = {'change': {'prompt_addendum': 'Old'}, 'base_configuration_fingerprint': 'f' * 64}
    write(draft / 'old.json', old)
    old_pin = file_hash(draft / 'old.json')
    write(followup / 'expand-60/scope.json', {'candidates': {'PROMPT': {
        'artifact_path': str(draft / 'old.json'), 'sha256': old_pin}}})
    config = {'panel_sha256': 'd' * 64}
    write(root / 'local-config.json', config)
    (root / 'local-config.sha256').write_text(digest(config))
    qids = [f'q{index:03}' for index in range(60)]
    eligible, baseline, plan_cases = {}, {}, []
    for ordinal, qid in enumerate(qids, 1):
        eligible[qid] = SimpleNamespace(ordinal=ordinal, case=SimpleNamespace(gold='Gold'))
        path = root / f'{qid}.json'
        write(path, {'case_id': qid, 'arm_id': 'BASELINE', 'status': 'RETURNED',
            'evidence_mode': 'LIVE_METERED', 'validation_errors': [],
            'effective_retrieval_deadline_seconds': 50, 'source': {'source_manifest_sha256': pilot.SOURCE_SHA},
            'events': [{'event': 'answer_chunk', 'data': {'content': 'Answer'}}], 'end_to_end_seconds': 1})
        baseline[qid] = {'grade': 'CORE_ONLY', 'qa_path': str(path), 'qa_receipt_sha256': file_hash(path),
                         'judge_receipt_sha256': None, 'metrics': {'end_to_end_seconds': 1}}
        plan_cases.append({'identity': {'qid': qid}, 'qa': {'arm': 'PROMPT', 'ordinal': ordinal},
                           'judge': {'gold_sha256': sha256(b'Gold').hexdigest(),
                                     'rubric_sha256': sha256(b'Rubric').hexdigest(), 'judge_prompt_sha256': 'a' * 64}})
    for name, cases in (('siblings', plan_cases[:20]), ('expand-60', plan_cases[20:])):
        plan = {'cases': cases}
        write(followup / name / 'plan.json', plan)
        (followup / name / 'plan.sha256').write_text(digest(plan))
    assessment = {'panel_qids': qids, 'baseline': baseline,
                  'decisions': {'PROMPT': {'rows': [{'qid': qid, 'parent_grade': 'CORE_ONLY', 'candidate_grade': 'CORE_ONLY'} for qid in qids]}}}
    write(root / pilot.PRIOR, assessment)
    monkeypatch.setattr(pilot, 'build_assessment', lambda actual_root, size: deepcopy(assessment))
    monkeypatch.setattr(pilot, 'frozen_judge_inputs', lambda config: (eligible, 'Rubric', 'a' * 64))
    candidate = {'arm': 'PROMPT', 'parent_id': BASELINE_ID, 'base_configuration_fingerprint': 'f' * 64,
                 'change': {'prompt_addendum': 'New'}}
    candidate['candidate_id'] = 'F5-PROMPT-' + digest(candidate)[:12]
    candidate['proposal_provenance'] = {'status': 'UNMEASURED', 'assessment_sha256': file_hash(root / pilot.PRIOR),
                                        'previous_candidate_sha256': old_pin}
    candidate_path = draft / 'next-prompt-candidate.no-send.private.json'
    write(candidate_path, candidate)
    preflight = {'candidate_id': candidate['candidate_id'], 'candidate_sha256': file_hash(candidate_path),
        'parent_id': BASELINE_ID, 'dataset_role': 'DEV', 'pilot_is_independent_holdout': False,
        'baseline_qa_to_send': 0, 'new_candidate_qa_count': 20, 'provider_judge_calls': 0,
        'max_qa_concurrency': 2, 'retrieval_deadline_seconds': 50, 'router': 'DYNAMIC/RISK_E/0.45',
        'paired_targets': qids[:20], 'reference_assessment_sha256': file_hash(root / pilot.PRIOR),
        'baseline_reuse_qids': {qid: {key: baseline[qid][key] for key in
            ('grade', 'qa_receipt_sha256', 'judge_receipt_sha256')} for qid in qids[:20]}}
    preflight_path = draft / 'next-prompt-dev20-preflight.private.json'
    write(preflight_path, preflight)
    return root, candidate_path, preflight_path


def prepare(evidence):
    root, candidate, preflight = evidence
    return pilot.prepare(root, candidate, file_hash(candidate), preflight, file_hash(preflight))


def test_prepare_idempotent_candidate_only_no_scheduler_or_approval(evidence):
    root, _, _ = evidence
    result = prepare(evidence)
    assert prepare(evidence) == result
    stage = root / pilot.FOLDER / result['candidate_id']
    plan = pilot.read(stage / 'plan.json')
    assert len(plan['cases']) == 20
    assert {row['qa']['arm'] for row in plan['cases']} == {'PROMPT'}
    assert {row['identity']['candidate_id'] for row in plan['cases']} == {result['candidate_id']}
    assert result['max_initial_judge'] == 0
    assert not (root / 'events.sqlite').exists()
    assert not list(root.rglob('*approval*'))


@pytest.mark.parametrize('mutation', ['holdout', 'wrong-parent', 'wrong-id', 'mixed-seam', 'baseline-pin', 'duplicate'])
def test_rejects_unapproved_scope_before_creating_pilot(evidence, mutation):
    root, candidate_path, preflight_path = evidence
    candidate, preflight = pilot.read(candidate_path), pilot.read(preflight_path)
    if mutation == 'holdout':
        preflight['dataset_role'] = 'HOLDOUT'
    elif mutation == 'wrong-parent':
        candidate['parent_id'] = 'rejected-candidate'
    elif mutation == 'wrong-id':
        candidate['candidate_id'] = 'F5-PROMPT-000000000000'
    elif mutation == 'mixed-seam':
        candidate['change']['top_k'] = 20
    elif mutation == 'baseline-pin':
        preflight['baseline_reuse_qids']['q000']['grade'] = 'INCORRECT'
    else:
        preflight['paired_targets'][1] = preflight['paired_targets'][0]
    write(candidate_path, candidate)
    preflight['candidate_sha256'] = file_hash(candidate_path)
    write(preflight_path, preflight)
    with pytest.raises(ValueError):
        prepare(evidence)
    assert not (root / pilot.FOLDER).exists()


def test_prior_replay_and_baseline_receipt_integrity(evidence, monkeypatch):
    root, _, _ = evidence
    monkeypatch.setattr(pilot, 'build_assessment', lambda *args: {})
    with pytest.raises(ValueError, match='exact native replay'):
        prepare(evidence)


def test_changed_qa_cannot_be_reused(evidence):
    root, _, _ = evidence
    (root / 'q000.json').write_text('{}')
    with pytest.raises(ValueError, match='Frozen input changed'):
        prepare(evidence)


def test_guard_no_replay_and_rejects_forged_baseline_or_cases(evidence, monkeypatch):
    root, _, _ = evidence
    result = prepare(evidence)
    candidate_id = result['candidate_id']
    stage = root / pilot.FOLDER / candidate_id
    plan = pilot.read(stage / 'plan.json')
    monkeypatch.setattr(pilot, 'build_assessment', lambda *args: pytest.fail('guard must not replay'))
    scope = pilot.read(stage / 'scope.json')
    scope['candidate']['artifact_path'] = 'D:\\RSI-local\\candidate.json'
    write(stage / 'scope.json', scope)
    plan['cases'] = pilot.planned_rows(scope, file_hash(stage / 'scope.json'))
    pilot.guard_plan(root, candidate_id, plan)
    changed = deepcopy(plan)
    changed['cases'][0]['qa']['arm'] = 'BASELINE'
    with pytest.raises(ValueError, match='candidate-only'):
        pilot.guard_plan(root, candidate_id, changed)
    scope['baseline_cases']['q000']['measurement']['grade'] = 'INCORRECT'
    write(stage / 'scope.json', scope)
    with pytest.raises(ValueError, match='Forged'):
        pilot.guard_plan(root, candidate_id, plan)


def test_external_approval_exact_limits_and_pin(evidence):
    root, _, _ = evidence
    result = prepare(evidence)
    candidate_id = result['candidate_id']
    plan = pilot.read(root / pilot.FOLDER / candidate_id / 'plan.json')
    approval = {'schema': 'F5_LOCAL_PROMPT_PILOT_APPROVAL_V1', 'approved': True,
                'candidate_id': candidate_id, 'plan_sha256': digest(plan), 'max_new_qa_cases': 20,
                'max_initial_judge': 0, 'max_qa_concurrency': 2, 'max_codex_judge_concurrency': 4,
                'confirmed_timeout_retries': 2}
    path = root / 'external.json'
    write(path, approval)
    pilot.validate_execution_authorization(root, candidate_id, plan, path, file_hash(path), 4)
    for field in ('approved', 'plan_sha256', 'max_new_qa_cases', 'max_initial_judge', 'max_qa_concurrency',
                  'max_codex_judge_concurrency', 'confirmed_timeout_retries'):
        changed = dict(approval, **{field: 'forged'})
        write(path, changed)
        with pytest.raises(ValueError, match='external approval'):
            pilot.validate_execution_authorization(root, candidate_id, plan, path, file_hash(path), 4)
    with pytest.raises(ValueError, match='Frozen input changed'):
        pilot.validate_execution_authorization(root, candidate_id, plan, path, '0' * 64, 4)

@pytest.mark.parametrize('grade', [None, 'UNKNOWN'])
def test_prior_unknown_candidate_pair_cannot_seed_pilot(evidence, monkeypatch, grade):
    root, candidate_path, preflight_path = evidence
    assessment = pilot.read(root / pilot.PRIOR)
    assessment['decisions']['PROMPT']['rows'][0]['candidate_grade'] = grade
    write(root / pilot.PRIOR, assessment)
    monkeypatch.setattr(pilot, 'build_assessment', lambda *args: deepcopy(assessment))
    candidate = pilot.read(candidate_path)
    candidate['proposal_provenance']['assessment_sha256'] = file_hash(root / pilot.PRIOR)
    write(candidate_path, candidate)
    preflight = pilot.read(preflight_path)
    preflight['reference_assessment_sha256'] = file_hash(root / pilot.PRIOR)
    preflight['candidate_sha256'] = file_hash(candidate_path)
    write(preflight_path, preflight)
    with pytest.raises(ValueError, match='valid previously paired'):
        prepare(evidence)


def test_review_required_question_is_excluded(evidence, monkeypatch):
    original = pilot.frozen_judge_inputs
    def inputs(config):
        eligible, rubric, prompt = original(config)
        eligible['q000'].review_required = True
        return eligible, rubric, prompt
    monkeypatch.setattr(pilot, 'frozen_judge_inputs', inputs)
    with pytest.raises(ValueError, match='valid previously paired'):
        prepare(evidence)


@pytest.mark.parametrize('judge_mode', ['CODEX_LOCAL_JUDGE', 'PAID_NATIVE_JUDGE'])
def test_report_uses_settled_normal_gate_and_rechecks_baseline(evidence, monkeypatch, judge_mode):
    from rsik.scheduling_jobs import Jobs
    root, _, _ = evidence
    result = prepare(evidence)
    candidate_id = result['candidate_id']
    Jobs(root / 'events.sqlite')
    candidate_measurement = {'grade': 'COMPLETE_CORRECT', 'metrics': {'end_to_end_seconds': 1},
                             'evaluation_provenance': judge_mode}

    def settled(connection, plan, jobs, arms, qids, scope_pin):
        assert arms == {candidate_id}
        return {(candidate_id, qid): (candidate_measurement, {}) for qid in qids}

    monkeypatch.setattr(pilot, 'settle_planned_stage', settled)
    if judge_mode != 'CODEX_LOCAL_JUDGE':
        with pytest.raises(ValueError, match='requires a native-bound local Codex Judge receipt'):
            pilot.report(root, candidate_id)
        assert not (root / pilot.FOLDER / candidate_id / 'assessment.json').exists()
        return
    assessment = pilot.report(root, candidate_id)
    assert assessment['gate']['decision'] == 'ADVANCE'
    assert assessment['stage_settled'] is True
    scope = pilot.read(root / pilot.FOLDER / candidate_id / 'scope.json')
    assert [pair['qid'] for pair in assessment['measurements']] == scope['qids']
    for pair in assessment['measurements']:
        assert pair['parent'] == scope['baseline_cases'][pair['qid']]['measurement']
        assert pair['candidate'] == candidate_measurement
    assert assessment['development_parent_admitted'] is False
    assert assessment['pilot_is_independent_holdout'] is False
    assert pilot.report(root, candidate_id) == assessment
    (root / 'q000.json').write_text('{}')
    with pytest.raises(ValueError, match='Frozen input changed'):
        pilot.report(root, candidate_id)


def test_report_settles_native_enrollment_and_codex_bridge_receipts(evidence, monkeypatch):
    import sqlite3

    from rsik.scheduling_jobs import Jobs
    from rsik.scheduling_runtime import _judge_job, submit_plan
    from scripts import rsi_native_codex_judge as bridge

    root, _, _ = evidence
    candidate_id = prepare(evidence)['candidate_id']
    stage = root / pilot.FOLDER / candidate_id
    plan = pilot.read(stage / 'plan.json')
    scope = pilot.read(stage / 'scope.json')
    plan_pin, scope_pin = digest(plan), file_hash(stage / 'scope.json')
    jobs = Jobs(root / 'events.sqlite')
    before_usage = jobs.usage_summary()
    # No scheduler enrollment exists yet, so a report cannot be retained.
    with pytest.raises(sqlite3.OperationalError, match='no such table: rsi_schedule_plans'):
        pilot.report(root, candidate_id)
    assert not (stage / 'assessment.json').exists()

    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', plan_pin)
    qa_ids = submit_plan(plan, root / 'events.sqlite')
    with pytest.raises(ValueError, match='Final QA is not settled'):
        pilot.report(root, candidate_id)
    assert not (stage / 'assessment.json').exists()

    expected = {}
    for qa_id, row in zip(qa_ids, plan['cases']):
        qid = row['identity']['qid']
        answer = f'Exact candidate answer for {qid}'
        path = root / f'candidate-{qid}.json'
        raw = {'case_id': qid, 'arm_id': candidate_id, 'config_sha256': 'c' * 64,
               'configuration_fingerprint': 'f' * 64,
               'status': 'RETURNED', 'evidence_mode': 'LIVE_METERED', 'validation_errors': [],
               'source': {'source_manifest_sha256': pilot.SOURCE_SHA},
               'effective_retrieval_deadline_seconds': 50,
               'frozen_input_pins': {'prompt_pilot_scope_sha256': scope_pin},
               'events': [{'event': 'answer_chunk', 'data': {'content': answer}}],
               'end_to_end_seconds': 1}
        write(path, raw)
        result = {'answer': answer, 'answer_sha256': digest(answer), 'receipt': raw,
                  'receipt_path': str(path), 'receipt_sha256': file_hash(path)}
        claim = jobs.claim(qa_id, 'offline-native-fixture')
        successor = _judge_job(jobs, {**claim, 'status': 'DONE', 'result': result})
        judge_id = jobs.complete(qa_id, claim['owner_token'], result, successors=[successor])[0]
        expected[qid] = (qa_id, judge_id, result)

    def offline_prepare(run, directory, row, qa):
        assert run == root and directory == stage
        return {'prepared': {'private_input': {'gold': 'Gold', 'answer': qa['answer']}},
                'messages': [{'role': 'system', 'content': 'Rubric'}]}

    exports = bridge.export_requests(root, stage, plan_pin, scope_pin, limit=20, prepare=offline_prepare)
    assert len(exports) == 20
    for packet in exports:
        response_path = root / f"response-{packet['qid']}.json"
        write(response_path, {'schema': bridge.SCHEMA, 'job_id': packet['job_id'],
                             'request_sha256': packet['request_sha256'],
                             'result': {'verdict': 'COMPLETE_CORRECT', 'reason': 'Offline fixture evaluation.'}})
        assert bridge.ingest_response(root, stage, plan_pin, scope_pin, response_path,
                                      prepare=offline_prepare) == 'DONE'

    assessment = pilot.report(root, candidate_id)
    assert assessment['stage_settled'] is True
    assert assessment['gate']['decision'] == 'ADVANCE'
    assert assessment['gate']['phase'] == 'DEV20'
    assert assessment['gate']['valid_pairs'] == 20
    assert assessment['gate']['grade_wins'] == 20
    assert assessment['gate']['grade_losses'] == assessment['gate']['grade_ties'] == 0
    assert len(assessment['rows']) == len(assessment['measurements']) == 20
    for pair, row in zip(assessment['measurements'], assessment['rows']):
        qid = pair['qid']
        qa_id, judge_id, qa_result = expected[qid]
        judge_result = jobs.get(judge_id)['result']
        assert pair['parent'] == scope['baseline_cases'][qid]['measurement']
        assert pair['candidate'] == {
            'grade': 'COMPLETE_CORRECT', 'metrics': {'end_to_end_seconds': 1},
            'qa_receipt_sha256': qa_result['receipt_sha256'], 'qa_path': qa_result['receipt_path'],
            'judge_job_id': judge_id, 'judge_receipt_sha256': judge_result['receipt_sha256'],
            'evaluation_provenance': 'CODEX_LOCAL_JUDGE'}
        assert row == {'qid': qid, 'strata': [], 'parent_grade': 'CORE_ONLY',
                       'candidate_grade': 'COMPLETE_CORRECT',
                       'parent_metrics': {'end_to_end_seconds': 1},
                       'candidate_metrics': {'end_to_end_seconds': 1}}
        assert jobs.get(qa_id)['result']['answer_sha256'] == digest(qa_result['answer'])
        retained = bridge.read(judge_result['request_path'])['request']
        assert retained['answer_sha256'] == sha256(qa_result['answer'].encode()).hexdigest()
        assert retained['qa_job_id'] == qa_id
    assert pilot.report(root, candidate_id) == assessment
    assert jobs.usage_summary() == before_usage

    # A modified retained native answer must fail on replay even after scoring.
    original = root / 'candidate-q000.json'
    raw = pilot.read(original)
    raw['events'][0]['data']['content'] = 'Tampered answer'
    write(original, raw)
    with pytest.raises(ValueError, match='Native QA receipt differs'):
        pilot.report(root, candidate_id)
    assert pilot.read(stage / 'assessment.json') == assessment

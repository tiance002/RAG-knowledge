"""Disposable offline coverage of final native settlement and admission replay.

Small stages use the real scheduler ledger and job lifecycle. Large panels stub
only stage settlement; they do not establish real model or receipt validity.
"""

from copy import deepcopy
from hashlib import sha256
import json
from uuid import uuid4

import pytest

from rsik.events import EventLog, digest
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import submit_plan
from scripts import finalize_rsi_native_parent as finalizer
from scripts.prepare_rsi_prompt_parameter import BASELINE_ID, initial_objectives
from scripts.select_rsi_followup_parent import (EVENT_TYPE, archive_verified_assessment,
                                               replay, validate_assessment)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True), encoding='utf-8')
    return sha256(path.read_bytes()).hexdigest()


def stage_plan(qids, arms, scope_pin):
    # Native stages may be arbitrary UUIDs, not labels inferred from panel size.
    stage = str(uuid4())
    return {'mode': 'LOCAL_LIVE_F5', 'cases': [
        {'identity': {'experiment_id': 'disposable-final', 'round_id': 'round-final',
                      'stage': stage, 'candidate_id': arm, 'qid': qid, 'repeat_id': '1'},
         'qa': {'final_scope_sha256': scope_pin, 'arm': arm},
         'judge': {'gold_sha256': 'a' * 64, 'rubric_sha256': 'b' * 64,
                   'judge_prompt_sha256': 'c' * 64}}
        for qid in qids for arm in arms]}


@pytest.fixture
def settled_stage(tmp_path, monkeypatch):
    scope_pin = 'd' * 64
    plan = stage_plan(['q1'], ['BASELINE', 'candidate'], scope_pin)
    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', digest(plan))
    db_path = tmp_path / 'events.sqlite'
    qa_ids = submit_plan(plan, db_path)
    jobs = Jobs(db_path)
    judge_ids = []
    for qa_id, row in zip(qa_ids, plan['cases']):
        qa = jobs.claim(qa_id)
        jobs.complete(qa_id, qa['owner_token'],
                      {'receipt': {'frozen_input_pins': {'final_scope_sha256': scope_pin}}})
        judge_id = jobs.enqueue('judge', row['identity'],
                                {'qa_job_id': qa_id, 'judge': row['judge'],
                                 'live_plan_sha256': digest(plan)})
        judge = jobs.claim(judge_id)
        jobs.complete(judge_id, judge['owner_token'], {'verdict': 'COMPLETE_CORRECT'})
        judge_ids.append(judge_id)
    seen = []

    def measurement(qa, judge, **kwargs):
        seen.append((qa, judge, kwargs))
        return {'grade': judge['result']['verdict']}

    monkeypatch.setattr(finalizer, 'native_measurement', measurement)
    return db_path, plan, jobs, scope_pin, qa_ids, judge_ids, seen


def resolve_stage(fixture):
    db_path, plan, jobs, scope_pin, *_ = fixture
    with jobs.connection() as connection:
        return finalizer.settle_planned_stage(connection, plan, jobs,
                                              {'BASELINE', 'candidate'}, {'q1'}, scope_pin)


def test_settled_uuid_stage_uses_authoritative_plan_and_exact_jobs(settled_stage):
    db_path, plan, jobs, scope_pin, qa_ids, judge_ids, seen = settled_stage
    result = resolve_stage(settled_stage)
    assert set(result) == {('BASELINE', 'q1'), ('candidate', 'q1')}
    assert len(seen) == 2
    for index, (qa, judge, arguments) in enumerate(seen):
        row = plan['cases'][index]
        assert qa['job_id'] == qa_ids[index]
        assert judge['job_id'] == judge_ids[index]
        assert arguments == {'qid': 'q1', 'arm': row['identity']['candidate_id'],
                             'judge_payload': row['judge']}
        assert qa['identity']['stage'] == row['identity']['stage']
    assert all(value[0]['grade'] == 'COMPLETE_CORRECT' for value in result.values())
    assert EventLog(db_path).read()[-1]['event_type'] == 'QA_JOB_DONE'


@pytest.mark.parametrize('tamper, message', [
    ('plan_pin', 'authoritative scheduler ledger'),
    ('receipt_scope', 'different scope'),
    ('judge_parent', 'Final Judge'),
    ('judge_plan', 'Final Judge'),
    ('judge_running', 'Final Judge'),
    ('qa_plan', 'Final QA'),
])
def test_settlement_rejects_plan_scope_and_judge_evidence_mismatch(settled_stage, tamper, message):
    db_path, plan, jobs, scope_pin, qa_ids, judge_ids, seen = settled_stage
    # Alter disposable persisted evidence, leaving the frozen plan intact.
    with jobs.transaction() as connection:
        if tamper == 'plan_pin':
            connection.execute('UPDATE rsi_schedule_plans SET plan_sha=?', ('0' * 64,))
        elif tamper == 'receipt_scope':
            result = jobs.get(qa_ids[0])['result']
            result['receipt']['frozen_input_pins']['final_scope_sha256'] = '0' * 64
            connection.execute('UPDATE scheduling_jobs SET output_json=? WHERE job_id=?',
                               (json.dumps(result), qa_ids[0]))
        elif tamper == 'judge_running':
            connection.execute("UPDATE scheduling_jobs SET status='RUNNING' WHERE job_id=?",
                               (judge_ids[0],))
        else:
            job_id = qa_ids[0] if tamper == 'qa_plan' else judge_ids[0]
            payload = jobs.get(job_id)['payload']
            payload['qa_job_id' if tamper == 'judge_parent' else 'live_plan_sha256'] = 'unbound'
            connection.execute('UPDATE scheduling_jobs SET input_json=? WHERE job_id=?',
                               (json.dumps(payload), job_id))
    with pytest.raises(ValueError, match=message):
        resolve_stage(settled_stage)
    assert seen == []


@pytest.fixture
def frozen_panel(tmp_path, monkeypatch):
    qids = [f'q{index:03}' for index in range(150)]
    arms = {}

    def panel(name, improved=30, seconds=3, unknown=False):
        candidate = {'candidate_id': name, 'parent_id': BASELINE_ID, 'arm': 'PROMPT',
                     'change': {'prompt_addendum': name}, 'base_configuration_fingerprint': 'f' * 64}
        candidate_path = f'{name}/candidate.json'
        candidate_pin = write_json(tmp_path / candidate_path, candidate)
        stage_scope_path = f'{name}/stage-scope.json'
        stage_pin = write_json(tmp_path / stage_scope_path,
                               {'candidate_artifacts': {name: candidate_pin}})
        plan = stage_plan(qids, ['BASELINE', name], stage_pin)
        plan_path = f'{name}/plan.json'
        plan_pin = write_json(tmp_path / plan_path, plan)
        objective = {**initial_objectives()['PROMPT'], 'minimum_effect': 1 / 60}
        scope = {'schema': finalizer.SCOPE_SCHEMA, 'direction': 'PROMPT', 'panel_qids': qids,
                 'objective': objective, 'source_manifest_sha256': finalizer.SOURCE_SHA,
                 'router': finalizer.ROUTER, 'retrieval_deadline_seconds': 50,
                 'candidate_id': name, 'direct_parent_id': BASELINE_ID,
                 'candidate_path': candidate_path, 'candidate_sha256': candidate_pin,
                 'stage_plans': [{'path': plan_path, 'sha256': plan_pin,
                                  'scope_path': stage_scope_path, 'scope_sha256': stage_pin}]}
        scope_path = tmp_path / name / 'final-scope.json'
        scope_pin = write_json(scope_path, scope)
        measurements = {}
        for index, qid in enumerate(qids):
            parent = {'grade': 'CORE_ONLY', 'metrics': {'end_to_end_seconds': 3}}
            child = {'grade': ('COMPLETE_CORRECT' if index < improved else 'CORE_ONLY'),
                     'metrics': {'end_to_end_seconds': seconds}}
            if unknown and index == 0:
                child = {'status': 'UNKNOWN'}
            judge = deepcopy(plan['cases'][2 * index]['judge'])
            measurements['BASELINE', qid] = (parent, judge)
            measurements[name, qid] = (child, judge)
        arms[name] = (plan, stage_pin, measurements)
        return scope_path, scope_pin, candidate, scope

    def settlement(connection, plan, jobs, accepted_arms, panel_qids, scope_pin):
        name, = accepted_arms - {'BASELINE'}
        expected_plan, expected_scope, measurements = arms[name]
        assert plan == expected_plan
        assert len(plan['cases']) == 300
        assert panel_qids == set(qids)
        assert scope_pin == expected_scope
        return deepcopy(measurements)

    Jobs(tmp_path / 'events.sqlite')
    monkeypatch.setattr(finalizer, 'settle_planned_stage', settlement)
    return panel, arms


def test_assemble_archive_and_existing_feedback_replay_on_frozen_150(tmp_path, frozen_panel):
    panel, _ = frozen_panel
    assessments = []
    for name, improved, seconds in [('quality-parent', 30, 3), ('fast-parent', 6, 2)]:
        path, pin, candidate, _ = panel(name, improved, seconds)
        assessment, actual_candidate = finalizer.assemble(tmp_path, path, pin)
        assert actual_candidate == candidate
        assert assessment['final_scope_sha256'] == pin
        assert assessment['gate']['decision'] == 'ADMITTED'
        assert assessment['gate']['expected_pairs'] == 150
        assert assessment['gate']['valid_pairs'] == 150
        assert assessment['gate']['unknown_pairs'] == 0
        assert len(assessment['measurements']) == 150
        assert [row['qid'] for row in assessment['rows']] == assessment['panel_qids']
        key = archive_verified_assessment(tmp_path, assessment, candidate)
        assert archive_verified_assessment(tmp_path, assessment, candidate) == key
        assessments.append((assessment, candidate))
    events = EventLog(tmp_path / 'events.sqlite').read()
    assert len(events) == 2
    assert all(event['event_type'] == EVENT_TYPE for event in events)
    assessment, candidate = assessments[0]
    assert events[0]['evidence_hashes'] == [digest(candidate), digest(assessment)]
    _, cohort, _ = validate_assessment(assessment, candidate)
    for priority, expected in [('QUALITY', 'quality-parent'), ('LATENCY', 'fast-parent')]:
        selection, parent = replay(tmp_path, cohort, 'PROMPT', priority, events)
        assert selection['selected_candidate_id'] == expected
        assert selection['event_head'] == events[-1]['event_hash']
        assert parent['candidate_id'] == expected


@pytest.mark.parametrize('improved, unknown, decision, valid', [
    (0, False, 'REJECTED', 150),
    (30, True, 'INCONCLUSIVE', 149),
])
def test_unknown_or_rejected_final_panel_cannot_be_archived(tmp_path, frozen_panel,
                                                          improved, unknown, decision, valid):
    panel, _ = frozen_panel
    path, pin, candidate, _ = panel('non-admitted', improved, unknown=unknown)
    assessment, _ = finalizer.assemble(tmp_path, path, pin)
    assert assessment['gate']['decision'] == decision
    assert assessment['gate']['valid_pairs'] == valid
    assert assessment['gate']['unknown_pairs'] == int(unknown)
    if unknown:
        assert assessment['gate']['unknown_qids'] == ['q000']
        assert assessment['measurements'][0]['candidate'] == {'status': 'UNKNOWN'}
    with pytest.raises(ValueError, match='did not admit'):
        archive_verified_assessment(tmp_path, assessment, candidate)
    assert EventLog(tmp_path / 'events.sqlite').read() == []
    assert not (tmp_path / 'registry').exists()


def test_assembly_rejects_stage_scope_bound_to_another_candidate(tmp_path, frozen_panel):
    panel, _ = frozen_panel
    path, pin, _, scope = panel('scope-mismatch')
    source = scope['stage_plans'][0]
    source['scope_sha256'] = write_json(tmp_path / source['scope_path'],
                                      {'candidate_artifacts': {'scope-mismatch': '0' * 64}})
    pin = write_json(path, scope)
    with pytest.raises(ValueError, match='different artifact'):
        finalizer.assemble(tmp_path, path, pin)


def test_assembly_requires_exact_panel_coverage_and_identical_judge_inputs(tmp_path, frozen_panel):
    panel, arms = frozen_panel
    path, pin, _, _ = panel('coverage')
    measurements = arms['coverage'][2]
    missing = measurements.pop(('coverage', 'q000'))
    with pytest.raises(ValueError, match='exact frozen panel'):
        finalizer.assemble(tmp_path, path, pin)
    measurements['coverage', 'q000'] = missing
    # The fixture intentionally shares the immutable judge dict across arms;
    # replace this one binding so only the candidate arm differs.
    measurement, judge = measurements['coverage', 'q001']
    measurements['coverage', 'q001'] = (measurement, {**judge, 'gold_sha256': '0' * 64})
    with pytest.raises(ValueError, match='different frozen Judge'):
        finalizer.assemble(tmp_path, path, pin)

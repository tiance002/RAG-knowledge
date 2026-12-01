"""Synthetic native Jobs only: no live ledger, provider transport, or model calls."""
import json
from pathlib import Path
import shutil

import pytest

from rsik.events import canonical, digest
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import _judge_job, submit_plan
from scripts import rsi_native_codex_batches as batches
from scripts import rsi_native_codex_judge as bridge


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, 'artifact_path', lambda path: str(Path(path).resolve()))
    directory = tmp_path / 'stage'
    write(directory / 'scope.json', {'qids': ['q1', 'q2', 'q3', 'q4', 'q5']})
    scope_sha = bridge.file_hash(directory / 'scope.json')
    pins = {key: 'a' * 64 for key in ('gold_sha256', 'rubric_sha256', 'judge_prompt_sha256')}
    cases = []
    for qid in ['q1', 'q2', 'q3', 'q4', 'q5']:
        cases.append({'identity': dict(experiment_id='test-native', round_id='r1', candidate_id='SECRET_ARM',
                     stage='dev20', qid=qid, repeat_id='1'),
                     'qa': {'arm': 'SECRET_ARM', 'prompt_pilot_scope_sha256': scope_sha}, 'judge': pins})
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': cases}
    plan_sha = digest(plan)
    write(directory / 'plan.json', plan)
    (directory / 'plan.sha256').write_text(plan_sha)
    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', plan_sha)
    qa_ids = submit_plan(plan, tmp_path / 'events.sqlite')
    jobs = Jobs(tmp_path / 'events.sqlite')
    judge_ids = []
    for qa_id in qa_ids:
        claim = jobs.claim(qa_id, 'offline-fixture')
        qid = claim['identity']['qid']
        raw = {'case_id': qid, 'arm_id': 'SECRET_ARM', 'status': 'RETURNED', 'evidence_mode': 'LIVE_METERED',
               'validation_errors': [], 'effective_retrieval_deadline_seconds': 50,
               'events': [{'event': 'answer_chunk', 'data': {'content': 'Exact answer'}}]}
        path = tmp_path / (qid + '.json')
        write(path, raw)
        result = {'answer': 'Exact answer', 'answer_sha256': digest('Exact answer'), 'receipt': raw,
                  'receipt_path': str(path), 'receipt_sha256': bridge.file_hash(path)}
        successor = _judge_job(jobs, {**claim, 'status': 'DONE', 'result': result})
        judge_ids.extend(jobs.complete(qa_id, claim['owner_token'], result, successors=[successor]))

    def prepare(*_):
        return {'prepared': {'private_input': {'gold': 'Gold', 'answer': 'Exact answer'}},
                'messages': [{'role': 'system', 'content': 'Frozen rubric'},
                             {'role': 'user', 'content': 'Frozen question, Gold, and Exact answer'}]}

    return (tmp_path, directory, plan_sha, scope_sha), jobs, judge_ids, prepare


def grades(args, number, rows=None):
    packet = batches.read(batches.batch_path(args[1], number, '.private.json'))
    if rows is None:
        rows = [{'trial': row['trial'], 'verdict': 'CORE_ONLY', 'reason': 'Core correct; detail absent.'}
                for row in packet]
    path = batches.batch_path(args[1], number, '-grades.private.json')
    write(path, rows)
    return rows


def test_default_four_assignment_resume_and_blinding(native):
    args, jobs, judge_ids, prepare = native
    before = [jobs.get(job_id) for job_id in judge_ids]
    first = batches.pack(*args, number=1, prepare=prepare)
    assert first['count'] == 4
    packet_path = batches.batch_path(args[1], 1, '.private.json')
    original = packet_path.read_bytes()
    packet = json.loads(original)
    assert all(set(row) == {'trial', 'messages'} and len(row['trial']) == 32 for row in packet)
    assert all(row['messages'] == prepare()['messages'] for row in packet)
    assert all(job_id.encode() not in original for job_id in judge_ids)
    assert b'SECRET_ARM' not in original and b'q1' not in original
    assert batches.pack(*args, number=1, prepare=prepare)['status'] == 'ALREADY_PACKED'
    assert packet_path.read_bytes() == original
    assert batches.pack(*args, prepare=prepare)['count'] == 1
    assert batches.pack(*args, prepare=prepare)['status'] == 'NO_UNASSIGNED_READY_JUDGES'
    manifests = [batches.read(batches.batch_path(args[1], n, '-manifest.private.json')) for n in (1, 2)]
    assigned = [pin['job_id'] for manifest in manifests for pin in manifest['trials']]
    assert len(assigned) == len(set(assigned)) == 5
    assert [jobs.get(job_id) for job_id in judge_ids] == before


@pytest.mark.parametrize('fault', ['partial', 'duplicate', 'unknown', 'bad_grade', 'empty_reason', 'extra'])
def test_malformed_batch_never_writes_submissions_or_mutates_jobs(native, fault):
    args, jobs, judge_ids, prepare = native
    batches.pack(*args, prepare=prepare)
    rows = grades(args, 1)
    if fault == 'partial':
        rows.pop()
    elif fault == 'duplicate':
        rows[-1] = dict(rows[0])
    elif fault == 'unknown':
        rows[-1]['trial'] = '0' * 32
    elif fault == 'bad_grade':
        rows[-1]['verdict'] = 'PASS'
    elif fault == 'empty_reason':
        rows[-1]['reason'] = ' '
    else:
        rows[-1]['job_id'] = judge_ids[0]
    grades(args, 1, rows)
    before = [jobs.get(job_id) for job_id in judge_ids]
    with pytest.raises(ValueError):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before
    assert not batches.batch_path(args[1], 1, '-submissions').exists()
    assert not (args[1] / 'codex-judge/responses').exists()


@pytest.mark.parametrize('fault', ['request', 'packet', 'native_answer', 'manifest_scope'])
def test_frozen_binding_rejects_tamper_before_any_ingest(native, fault):
    args, jobs, judge_ids, prepare = native
    batches.pack(*args, prepare=prepare)
    grades(args, 1)
    manifest_path = batches.batch_path(args[1], 1, '-manifest.private.json')
    manifest = batches.read(manifest_path)
    pin = manifest['trials'][-1]
    if fault == 'request':
        path = args[1] / f"codex-judge/requests/{pin['job_id']}.json"
        value = batches.read(path)
        value['request']['input']['messages'][0]['content'] = 'Tampered rubric'
        write(path, value)
    elif fault == 'packet':
        path = batches.batch_path(args[1], 1, '.private.json')
        value = batches.read(path)
        value[-1]['messages'] = []
        write(path, value)
    elif fault == 'manifest_scope':
        manifest['scope_sha256'] = 'f' * 64
        write(manifest_path, manifest)
    else:
        job = jobs.get(pin['job_id'])
        qid = job['identity']['qid']
        value = batches.read(args[0] / (qid + '.json'))
        value['events'][0]['data']['content'] = 'Tampered answer'
        write(args[0] / (qid + '.json'), value)
    before = [jobs.get(job_id) for job_id in judge_ids]
    with pytest.raises(ValueError):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before
    assert not batches.batch_path(args[1], 1, '-submissions').exists()


def test_valid_rounds_pump_and_fenced_idempotence(native):
    args, jobs, judge_ids, prepare = native
    usage = jobs.usage_summary()
    batches.pack(*args, prepare=prepare)
    grades(args, 1)
    first = batches.pump(*args, prepare=prepare)
    assert first['ingested'][0]['count'] == 4
    assert first['next']['number'] == 2 and first['next']['count'] == 1
    assert all(row['state'] == 'ALREADY_DONE' for row in batches.ingest(*args, 1, prepare=prepare)['results'])
    grades(args, 2)
    assert batches.pump(*args, prepare=prepare)['next']['status'] == 'NO_UNASSIGNED_READY_JUDGES'
    assert batches.pump(*args, prepare=prepare)['next']['status'] == 'NO_UNASSIGNED_READY_JUDGES'
    assert all(jobs.get(job_id)['status'] == 'DONE' and jobs.get(job_id)['attempt_no'] == 1 for job_id in judge_ids)
    assert jobs.usage_summary() == usage


def test_resume_between_manifest_and_packet_and_between_individual_completions(native, monkeypatch):
    args, jobs, judge_ids, prepare = native
    original_retain = batches.retain
    packet_path = batches.batch_path(args[1], 1, '.private.json')

    def interrupted_packet(path, value):
        if path == packet_path:
            raise RuntimeError('simulated interruption')
        return original_retain(path, value)

    monkeypatch.setattr(batches, 'retain', interrupted_packet)
    with pytest.raises(RuntimeError, match='simulated'):
        batches.pack(*args, prepare=prepare)
    monkeypatch.setattr(batches, 'retain', original_retain)
    assert batches.pack(*args, number=1, prepare=prepare)['status'] == 'ALREADY_PACKED'
    assert packet_path.is_file()
    grades(args, 1)
    original_ingest = batches.ingest_response
    calls = []

    def interrupted_ingest(*values, **kwargs):
        calls.append(values)
        if len(calls) == 2:
            raise RuntimeError('simulated interruption')
        return original_ingest(*values, **kwargs)

    monkeypatch.setattr(batches, 'ingest_response', interrupted_ingest)
    with pytest.raises(RuntimeError, match='simulated'):
        batches.ingest(*args, 1, prepare=prepare)
    monkeypatch.setattr(batches, 'ingest_response', original_ingest)
    result = batches.ingest(*args, 1, prepare=prepare)
    assert sorted(row['state'] for row in result['results']) == ['ALREADY_DONE', 'DONE', 'DONE', 'DONE']
    assert sum(jobs.get(job_id)['attempt_no'] for job_id in judge_ids) == 4


def test_cross_stage_paths_and_copied_manifest_rejected(native):
    args, jobs, judge_ids, prepare = native
    batches.pack(*args, prepare=prepare)
    sibling = args[0] / 'other-stage'
    sibling.mkdir()
    with pytest.raises(ValueError, match='outside exact stage'):
        batches.stage_path(args[1], sibling / 'grades.json')
    manifest = batches.read(batches.batch_path(args[1], 1, '-manifest.private.json'))
    # A copied manifest cannot redirect to a request in another stage.
    manifest['trials'][0]['job_id'] = '../other-stage/job'
    write(batches.batch_path(args[1], 1, '-manifest.private.json'), manifest)
    with pytest.raises(ValueError, match='manifest binding'):
        batches.pack(*args, prepare=prepare)
    assert all(jobs.get(job_id)['status'] == 'READY' for job_id in judge_ids)


def test_changed_completed_verdict_cannot_replace_result(native):
    args, jobs, judge_ids, prepare = native
    batches.pack(*args, prepare=prepare)
    rows = grades(args, 1)
    batches.ingest(*args, 1, prepare=prepare)
    before = [jobs.get(job_id) for job_id in judge_ids]
    rows[-1]['verdict'] = 'COMPLETE_CORRECT'
    grades(args, 1, rows)
    with pytest.raises(ValueError, match='cannot be replaced'):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before


def test_manifest_copied_to_sibling_stage_with_same_plan_is_rejected(native):
    args, jobs, judge_ids, prepare = native
    batches.pack(*args, prepare=prepare)
    sibling = args[0] / 'sibling'
    shutil.copytree(args[1], sibling)
    with pytest.raises(ValueError, match='exact frozen stage'):
        batches.pack(args[0], sibling, args[2], args[3], prepare=prepare)
    assert all(jobs.get(job_id)['status'] == 'READY' for job_id in judge_ids)


def test_exact_expired_local_claim_resumes_once_and_preserves_other_owners(native, monkeypatch):
    args, jobs, judge_ids, prepare = native
    clock = [2_000_000_000.0]
    jobs.clock = lambda: clock[0]
    monkeypatch.setattr(bridge, 'Jobs', lambda _: jobs)
    batches.pack(*args, prepare=prepare)
    rows = grades(args, 1)
    manifest = batches.read(batches.batch_path(args[1], 1, '-manifest.private.json'))
    assigned = {pin['job_id'] for pin in manifest['trials']}
    target = manifest['trials'][0]['job_id']
    other = next(job_id for job_id in judge_ids if job_id not in assigned)
    interrupted = jobs.claim(target, bridge.MODE, lease_seconds=10)
    other_owner = jobs.claim(other, bridge.MODE, lease_seconds=10)
    assert interrupted['status'] == other_owner['status'] == 'RUNNING'
    before = [jobs.get(job_id) for job_id in judge_ids]
    with pytest.raises(ValueError, match='inactive lease'):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before
    assert not batches.batch_path(args[1], 1, '-submissions').exists()

    clock[0] += 11
    # An eligible expired owner must stay untouched if any other row is malformed.
    malformed = [dict(row) for row in rows]
    malformed[-1]['reason'] = ''
    grades(args, 1, malformed)
    with pytest.raises(ValueError):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before
    assert not batches.batch_path(args[1], 1, '-submissions').exists()

    grades(args, 1, rows)
    assert batches.ingest(*args, 1, prepare=prepare)['count'] == 4
    assert jobs.get(other) == other_owner  # No campaign/stage-wide expired-owner sweep.
    assert jobs.get(target)['attempt_no'] == 2 and jobs.get(target)['status'] == 'DONE'
    with jobs.connection() as cx:
        attempts = [dict(row) for row in cx.execute(
            'SELECT * FROM scheduling_attempts WHERE job_id=? ORDER BY attempt_no', (target,))]
        events_before = [dict(row) for row in cx.execute('SELECT * FROM events')]
    assert attempts[0]['failure_reason'] == 'OWNER_EXPIRED'
    assert attempts[0]['owner_token'] == interrupted['owner_token']
    assert attempts[1]['status'] == 'DONE' and attempts[1]['owner_token'] != interrupted['owner_token']
    assert all(row['state'] == 'ALREADY_DONE' for row in batches.ingest(*args, 1, prepare=prepare)['results'])
    with jobs.connection() as cx:
        assert [dict(row) for row in cx.execute('SELECT * FROM events')] == events_before
        done = [json.loads(row[0]) for row in cx.execute('SELECT event_json FROM events')]
    assert sum(event['event_type'] == 'QA_JOB_DONE' and event['payload']['job_id'] == target for event in done) == 1


@pytest.mark.parametrize('fault', ['provider_owner', 'provider_dispatch', 'retry_exhausted'])
def test_expired_claim_recovery_rejects_provider_history_or_exhaustion(native, monkeypatch, fault):
    args, jobs, judge_ids, prepare = native
    clock = [2_000_000_000.0]
    jobs.clock = lambda: clock[0]
    monkeypatch.setattr(bridge, 'Jobs', lambda _: jobs)
    batches.pack(*args, prepare=prepare)
    grades(args, 1)
    manifest = batches.read(batches.batch_path(args[1], 1, '-manifest.private.json'))
    target = manifest['trials'][0]['job_id']
    claim = jobs.claim(target, 'provider-worker' if fault == 'provider_owner' else bridge.MODE, lease_seconds=10)
    if fault == 'provider_dispatch':
        jobs.dispatch_intent(target, claim['owner_token'], 'synthetic-pending', {'synthetic': True})
    elif fault == 'retry_exhausted':
        with jobs.connection(write=True) as cx:
            cx.execute('UPDATE scheduling_jobs SET max_attempts=attempt_no WHERE job_id=?', (target,))
    clock[0] += 11
    before = [jobs.get(job_id) for job_id in judge_ids]
    with jobs.connection() as cx:
        events_before = [dict(row) for row in cx.execute('SELECT * FROM events')]
    with pytest.raises(ValueError, match='no provider history'):
        batches.ingest(*args, 1, prepare=prepare)
    assert [jobs.get(job_id) for job_id in judge_ids] == before
    assert not batches.batch_path(args[1], 1, '-submissions').exists()
    with jobs.connection() as cx:
        assert [dict(row) for row in cx.execute('SELECT * FROM events')] == events_before


def test_pump_all_assigned_pending_grades_preserves_packets_and_pending_jobs(native):
    args, jobs, judge_ids, prepare = native
    first = batches.pump(*args, maximum=4, prepare=prepare)
    second = batches.pump(*args, maximum=4, prepare=prepare)
    assert first['ingested'] == second['ingested'] == []
    assert first['next']['count'] == 4 and second['next']['count'] == 1
    root = batches.stage_path(args[1], 'codex-judge/blind-batches')
    before_packets = {path.name: path.read_bytes() for path in root.glob('blind-*.private.json')}
    before_jobs = [jobs.get(job_id) for job_id in judge_ids]
    for _ in range(2):
        result = batches.pump(*args, maximum=4, prepare=prepare)
        assert result == {'ingested': [], 'next': {'status': 'NO_UNASSIGNED_READY_JUDGES'}}
    assert {path.name: path.read_bytes() for path in root.glob('blind-*.private.json')} == before_packets
    assert [jobs.get(job_id) for job_id in judge_ids] == before_jobs
    assert all(job['status'] == 'READY' and job['attempt_no'] == 0 for job in before_jobs)

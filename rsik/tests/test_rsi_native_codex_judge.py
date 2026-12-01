"""Offline native/Codex boundary tests; no provider or native ledger is used."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from rsik.events import canonical, digest
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import _judge_job, submit_plan
from scripts import rsi_native_codex_judge as bridge


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical(value))


@pytest.fixture
def cohort(tmp_path, monkeypatch):
    # Temporary test roots need not live on a Windows-backed WSL mount.
    monkeypatch.setattr(bridge, 'artifact_path', lambda path: str(Path(path).resolve()))
    directory = tmp_path / 'stage'
    write(directory / 'scope.json', {'qids': ['q1']})
    scope_sha = bridge.file_hash(directory / 'scope.json')
    identity = dict(experiment_id='test-native', round_id='r1', candidate_id='BASELINE',
                    stage='dev20', qid='q1', repeat_id='1')
    pins = {key: 'a' * 64 for key in ('gold_sha256', 'rubric_sha256', 'judge_prompt_sha256')}
    plan = {'mode': 'LOCAL_LIVE_F5', 'cases': [{'identity': identity,
            'qa': {'arm': 'BASELINE', 'followup_baseline_scope_sha256': scope_sha}, 'judge': pins}]}
    plan_sha = digest(plan)
    write(directory / 'plan.json', plan)
    (directory / 'plan.sha256').write_text(plan_sha)
    monkeypatch.setenv('RSI_APPROVED_LOCAL_PLAN_SHA256', plan_sha)
    qa_id = submit_plan(plan, tmp_path / 'events.sqlite')[0]
    jobs = Jobs(tmp_path / 'events.sqlite')
    claim = jobs.claim(qa_id, 'offline-fixture')
    raw = {'case_id': 'q1', 'arm_id': 'BASELINE', 'config_sha256': 'c' * 64,
           'status': 'RETURNED', 'evidence_mode': 'LIVE_METERED', 'validation_errors': [],
           'effective_retrieval_deadline_seconds': 50,
           'events': [{'event': 'answer_chunk', 'data': {'content': 'Exact answer'}}]}
    path = tmp_path / 'qa.json'
    write(path, raw)
    result = {'answer': 'Exact answer', 'answer_sha256': digest('Exact answer'),
              'receipt': raw, 'receipt_path': str(path), 'receipt_sha256': bridge.file_hash(path)}
    successor = _judge_job(jobs, {**claim, 'status': 'DONE', 'result': result})
    judge_id = jobs.complete(qa_id, claim['owner_token'], result, successors=[successor])[0]
    def prepare(*_):
        return {'prepared': {'private_input': {'gold': 'gold', 'answer': 'Exact answer'}},
                'messages': [{'role': 'system', 'content': 'Frozen rubric'}]}
    return tmp_path, directory, plan_sha, scope_sha, jobs, judge_id, prepare


def response(cohort):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    exports = bridge.export_requests(run, directory, plan_sha, scope_sha, prepare=prepare)
    body = {'schema': bridge.SCHEMA, 'job_id': judge_id,
            'request_sha256': exports[0]['request_sha256'],
            'result': {'verdict': 'CORE_ONLY', 'reason': 'Core correct; requested detail missing.'}}
    path = run / 'response.json'
    write(path, body)
    return path, body


def test_export_excluded_ready_job_skips_request_and_prepare_without_consuming_limit(cohort, monkeypatch):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    expected = bridge.export_requests(run, directory, plan_sha, scope_sha, prepare=prepare)
    loaded_jobs, plan, scope = bridge.load_scope(run, directory, plan_sha, scope_sha)
    excluded_id = 'already-assigned'
    excluded_job = {**jobs.get(judge_id), 'job_id': excluded_id,
                    'identity': {**jobs.get(judge_id)['identity'], 'qid': 'excluded'}}
    monkeypatch.setattr(loaded_jobs, 'list', lambda **_: [excluded_job, jobs.get(judge_id)])
    monkeypatch.setattr(bridge, 'load_scope', lambda *_: (loaded_jobs, plan, scope))
    original_request_for = bridge.request_for
    requested = []
    prepared = []

    def tracked_prepare(*args):
        prepared.append(args[2]['identity']['qid'])
        if args[2]['identity']['qid'] == 'excluded':
            raise RuntimeError('Excluded job must never perform Windows prepare work')
        return prepare(*args)

    def tracked_request_for(jobs, job, *args, **kwargs):
        requested.append(job['job_id'])
        if job['job_id'] == excluded_id:
            raise RuntimeError('Excluded READY job must not reach request_for')
        return original_request_for(jobs, job, *args, **kwargs)

    monkeypatch.setattr(bridge, 'request_for', tracked_request_for)
    exports = bridge.export_requests(run, directory, plan_sha, scope_sha, limit=1,
                                    prepare=tracked_prepare, exclude_job_ids=(excluded_id,))

    assert exports == expected
    assert requested == [judge_id]
    assert prepared == ['q1']
    assert not (directory / 'codex-judge/requests' / (excluded_id + '.json')).exists()
    assert jobs.get(judge_id)['status'] == 'READY'
    assert jobs.get(judge_id)['attempt_no'] == 0


def test_export_read_only_and_ingest_fenced_idempotent(cohort):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    before_usage = jobs.usage_summary()
    before_plan = (directory / 'plan.json').read_bytes()
    path, body = response(cohort)
    assert jobs.get(judge_id)['status'] == 'READY'
    assert jobs.get(judge_id)['attempt_no'] == 0
    assert bridge.ingest_response(run, directory, plan_sha, scope_sha, path, prepare=prepare) == 'DONE'
    assert bridge.ingest_response(run, directory, plan_sha, scope_sha, path, prepare=prepare) == 'ALREADY_DONE'
    result = jobs.get(judge_id)['result']
    assert result['receipt']['schema'] == bridge.SCHEMA
    assert result['receipt']['response_sha256'] == digest(body)
    assert result['receipt_sha256'] == digest(result['receipt'])
    assert result['usage'] is None
    assert jobs.get(judge_id)['attempt_no'] == 1
    assert jobs.usage_summary() == before_usage
    assert (directory / 'plan.json').read_bytes() == before_plan


@pytest.mark.parametrize('fault', ['request_hash', 'scope', 'answer', 'export', 'terminal'])
def test_mismatch_rejected_without_claim_or_terminal_replacement(cohort, fault):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    path, body = response(cohort)
    if fault == 'request_hash':
        body['request_sha256'] = '0' * 64
        write(path, body)
    elif fault == 'scope':
        write(directory / 'scope.json', {'qids': ['another']})
    elif fault == 'answer':
        raw = bridge.read(run / 'qa.json')
        raw['events'][0]['data']['content'] = 'Changed'
        write(run / 'qa.json', raw)
    elif fault == 'export':
        write(directory / f'codex-judge/requests/{judge_id}.json', {})
    elif fault == 'terminal':
        claimed = jobs.claim(judge_id)
        jobs.complete(judge_id, claimed['owner_token'], {'receipt': {'schema': 'PROVIDER'}})
    before = jobs.get(judge_id)
    with pytest.raises(ValueError):
        bridge.ingest_response(run, directory, plan_sha, scope_sha, path, prepare=prepare)
    assert jobs.get(judge_id) == before


@pytest.mark.parametrize('state', ['FAILED', 'UNKNOWN'])
def test_held_terminal_jobs_never_exported_or_ingested(cohort, state):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    path, _ = response(cohort)
    claim = jobs.claim(judge_id)
    jobs.fail(judge_id, claim['owner_token'], 'held', force_unknown=state == 'UNKNOWN')
    before = jobs.get(judge_id)
    assert before['status'] == state
    assert bridge.export_requests(run, directory, plan_sha, scope_sha, prepare=prepare) == []
    with pytest.raises(ValueError):
        bridge.ingest_response(run, directory, plan_sha, scope_sha, path, prepare=prepare)
    assert jobs.get(judge_id) == before


def test_packet_bound_is_not_truncated(cohort):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    def oversized(*args):
        return {'private_input': 'x' * bridge.MAX_PACKET_BYTES}
    with pytest.raises(ValueError, match='exceeds bound'):
        bridge.export_requests(run, directory, plan_sha, scope_sha, prepare=oversized)
    assert jobs.get(judge_id)['status'] == 'READY'


@pytest.mark.parametrize('paid', [False, True])
@pytest.mark.parametrize('state,reason', [('UNKNOWN', 'UnknownProvider'),
                                         ('FAILED', 'RetryBeforeDispatch')])
def test_exact_terminal_local_completion_preserves_prior_attempt_and_billing(cohort, state, reason, paid):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    path, _ = response(cohort)
    claim = jobs.claim(judge_id, 'earlier-provider')
    if paid:
        jobs.dispatch_intent(judge_id, claim['owner_token'], 'earlier-paid', {'request': 'simulated'})
        jobs.record_dispatch_receipt(judge_id, claim['owner_token'], 'earlier-paid',
            {'status': 'OUTPUT_LIMIT', 'provider_request_id': 'simulated-paid'}, {'tokens': 17})
    jobs.fail(judge_id, claim['owner_token'], reason, force_unknown=state == 'UNKNOWN')
    before = jobs.get(judge_id)
    with jobs.connection() as cx:
        prior = dict(cx.execute('SELECT * FROM scheduling_attempts WHERE job_id=?', (judge_id,)).fetchone())
        dispatches = list(cx.execute('SELECT * FROM scheduling_dispatches'))
    usage = jobs.usage_summary()
    recovery = {'status': state, 'attempt_no': 1, 'failure_reason': reason}
    assert bridge.ingest_response(run, directory, plan_sha, scope_sha, path,
                                  prepare=prepare, terminal_recovery=recovery) == 'DONE'
    assert bridge.ingest_response(run, directory, plan_sha, scope_sha, path,
                                  prepare=prepare, terminal_recovery=recovery) == 'ALREADY_DONE'
    done = jobs.get(judge_id)
    assert done['status'] == 'DONE' and done['attempt_no'] == 2
    assert done['identity'] == before['identity'] and done['payload'] == before['payload']
    assert done['max_attempts'] == before['max_attempts']
    with jobs.connection() as cx:
        attempts = [dict(row) for row in cx.execute(
            'SELECT * FROM scheduling_attempts WHERE job_id=? ORDER BY attempt_no', (judge_id,))]
        assert attempts[0] == prior
        assert attempts[1]['status'] == 'DONE'
        assert attempts[1]['owner_token'].startswith('CODEX_LOCAL_JUDGE:')
        assert list(cx.execute('SELECT * FROM scheduling_dispatches')) == dispatches
        events = [json.loads(row[0]) for row in cx.execute('SELECT event_json FROM events')]
    audit = next(event['payload'] for event in events
                 if event['event_type'] == 'QA_JUDGE_TERMINAL_LOCAL_COMPLETED')
    assert audit['old_state']['status'] == state
    request = bridge.read(directory / f'codex-judge/requests/{judge_id}.json')['request']
    assert audit['proof_sha256'] == digest({'job_id': judge_id, 'old_state': audit['old_state'],
        'identity': before['identity'], 'payload': before['payload'], 'request': request,
        'result': done['result']})
    assert jobs.usage_summary() == usage


@pytest.mark.parametrize('fault', ['stale_attempt', 'wrong_reason', 'wrong_state', 'extra_field',
                                  'output', 'lease', 'dispatch', 'provider_grade', 'scope'])
def test_terminal_local_completion_rejects_ineligible_history(cohort, fault):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    path, _ = response(cohort)
    claim = jobs.claim(judge_id)
    if fault in {'dispatch', 'provider_grade'}:
        jobs.dispatch_intent(judge_id, claim['owner_token'], 'unresolved', {'request': 'simulated'})
        if fault == 'provider_grade':
            jobs.record_dispatch_receipt(judge_id, claim['owner_token'], 'unresolved',
                {'status': 'SCORED', 'verdict': {'answer_grade': 'COMPLETE_CORRECT'}})
    jobs.fail(judge_id, claim['owner_token'], 'UnknownProvider', force_unknown=True)
    recovery = {'status': 'UNKNOWN', 'attempt_no': 1, 'failure_reason': 'UnknownProvider'}
    if fault == 'stale_attempt':
        recovery['attempt_no'] = 2
    elif fault == 'wrong_reason':
        recovery['failure_reason'] = 'RetryBeforeDispatch'
    elif fault == 'wrong_state':
        recovery.update(status='FAILED', failure_reason='RetryBeforeDispatch')
    elif fault == 'extra_field':
        recovery['retry'] = True
    elif fault in {'output', 'lease'}:
        with jobs.transaction() as cx:
            if fault == 'output':
                cx.execute('UPDATE scheduling_jobs SET output_json=? WHERE job_id=?',
                           (canonical({'verdict': 'CORE_ONLY'}).decode(), judge_id))
            else:
                cx.execute('UPDATE scheduling_jobs SET lease_until=? WHERE job_id=?', (1, judge_id))
    elif fault == 'scope':
        write(directory / 'scope.json', {'qids': ['different']})
    before = jobs.get(judge_id)
    with jobs.connection() as cx:
        attempts = [dict(row) for row in cx.execute('SELECT * FROM scheduling_attempts')]
        events = [dict(row) for row in cx.execute('SELECT * FROM events')]
    with pytest.raises(ValueError):
        bridge.ingest_response(run, directory, plan_sha, scope_sha, path,
                               prepare=prepare, terminal_recovery=recovery)
    assert jobs.get(judge_id) == before
    with jobs.connection() as cx:
        assert [dict(row) for row in cx.execute('SELECT * FROM scheduling_attempts')] == attempts
        assert [dict(row) for row in cx.execute('SELECT * FROM events')] == events


def test_nullable_legacy_config_and_native_configuration_fingerprint(cohort):
    run, directory, plan_sha, scope_sha, jobs, judge_id, prepare = cohort
    # Current native receipts retain configuration_fingerprint; older provider
    # Judge receipts intentionally permit absent config_sha256.
    qa_job = jobs.get(jobs.get(judge_id)['payload']['qa_job_id'])
    raw = dict(qa_job['result']['receipt'])
    raw.pop('config_sha256')
    raw['configuration_fingerprint'] = 'f' * 64
    write(run / 'qa.json', raw)
    qa = {**qa_job['result'], 'receipt': raw, 'receipt_sha256': bridge.file_hash(run / 'qa.json')}
    with jobs.transaction() as cx:
        cx.execute('UPDATE scheduling_jobs SET output_json=? WHERE job_id=?',
                   (canonical(qa).decode(), qa_job['job_id']))
    path, _ = response(cohort)
    bridge.ingest_response(run, directory, plan_sha, scope_sha, path, prepare=prepare)
    receipt = jobs.get(judge_id)['result']['receipt']
    assert receipt['config_sha256'] is None
    assert receipt['configuration_fingerprint'] == 'f' * 64


def test_wsl_prepare_uses_fixed_windows_child_without_jobs(monkeypatch):
    expected = {'prepared': {'private_input': {'answer': '答案', 'gold': '参考'}},
                'messages': [{'role': 'system', 'content': 'Frozen rubric'}]}
    captured = {}
    def fail_jobs(*args, **kwargs):
        raise AssertionError('Windows preparation must not open Jobs')
    def host_path(path):
        value = str(path).replace('\\', '/')
        if value.startswith('/mnt/d/'):
            return 'D:/' + value[len('/mnt/d/'):]
        return value
    def run_child(argv, **kwargs):
        captured['argv'] = argv
        captured['body'] = json.loads(kwargs['input'])
        assert kwargs['check'] is True
        assert kwargs['timeout'] == 120
        return SimpleNamespace(stdout=canonical(expected))
    monkeypatch.setattr(bridge, 'os', SimpleNamespace(name='posix'))
    monkeypatch.setattr(bridge, 'windows_path', host_path)
    monkeypatch.setattr(bridge, 'Jobs', fail_jobs)
    monkeypatch.setattr(bridge.subprocess, 'run', run_child)
    qa = {'receipt_path': 'D:/RSI-local/run/qa.json', 'answer': '答案'}
    result = bridge.prepare_native_input('/mnt/d/RSI-local/run', '/mnt/d/RSI-local/run/stage',
                                         {'identity': {'qid': 'q1'}}, qa)
    assert result == expected
    assert digest(result) == digest(expected)
    assert captured['argv'][0] == '/mnt/d/RAG knowledge/.venv/Scripts/python.exe'
    assert 'prepare_only' in captured['argv'][2]
    assert captured['body']['run'] == 'D:/RSI-local/run'
    assert captured['body']['directory'] == 'D:/RSI-local/run/stage'
    assert captured['body']['qa'] == qa


def test_windows_prepare_only_cannot_access_jobs(monkeypatch):
    body = {'run': 'D:/run', 'directory': 'D:/run/stage', 'row': {}, 'qa': {},
            'tools': 'D:/tools', 'helpers': 'C:/helpers'}
    expected = {'prepared': {'private_input': {'answer': 'Exact answer'}}, 'messages': []}
    output = io.BytesIO()
    def fail_jobs(*args, **kwargs):
        raise AssertionError('prepare-only must not access Jobs')
    def prepared(**kwargs):
        assert kwargs == body
        return expected
    monkeypatch.setattr(bridge, 'Jobs', fail_jobs)
    monkeypatch.setattr(bridge, 'prepare_windows_input', prepared)
    monkeypatch.setattr(bridge.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(canonical(body))))
    monkeypatch.setattr(bridge.sys, 'stdout', SimpleNamespace(buffer=output))
    bridge.prepare_only()
    assert json.loads(output.getvalue()) == expected

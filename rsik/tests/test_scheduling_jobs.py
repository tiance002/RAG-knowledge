"""Offline crash/replay and concurrent ownership contracts for scheduling."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from rsik.events import EventLog
from rsik.scheduling_jobs import Jobs, LostLease


def setup_job(tmp_path):
    clock = [100.0]
    jobs = Jobs(tmp_path / 'events.sqlite', clock=lambda: clock[0])
    job_id = jobs.enqueue('qa', {'experiment_id': 'e', 'case_id': 'c'}, {'question': 'q'})
    return jobs, job_id, clock


def test_additive_schema_and_identity(tmp_path):
    jobs, job_id, _ = setup_job(tmp_path)
    assert jobs.enqueue('qa', {'case_id': 'c', 'experiment_id': 'e'}, {'question': 'q'}) == job_id
    with pytest.raises(ValueError):
        jobs.enqueue('qa', {'experiment_id': 'e', 'case_id': 'c'}, {'question': 'changed'})
    assert len(jobs.list('e')) == 1
    assert jobs.get(job_id)['queue'] == 'rsi.generate'
    assert EventLog(jobs.path).read()[0]['event_type'] == 'QA_JOB_ENQUEUED'
    with jobs.transaction() as cx:
        jobs.claim_scheduler('e', 'celery', cx=cx)
    assert jobs.claim_scheduler('e', 'celery') == 'celery'
    with pytest.raises(RuntimeError, match='SCHEDULER_OWNER_CONFLICT'):
        jobs.claim_scheduler('e', 'legacy')


def test_concurrent_claim_and_expired_fence(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda n: jobs.claim(job_id, str(n), lease_seconds=10), range(4)))
    claimed = [row for row in claims if row]
    assert len(claimed) == 1
    old = claimed[0]['owner_token']
    clock[0] += 11
    assert not jobs.heartbeat(job_id, old)
    newer = jobs.claim(job_id, 'new')
    with pytest.raises(LostLease):
        jobs.complete(job_id, old, {})
    jobs.complete(job_id, newer['owner_token'], {'answer': 'ok'})
    assert jobs.get(job_id)['state'] == 'DONE'
    assert len(EventLog(jobs.path).read()) == 5


def test_successors_and_submission_rollback(tmp_path):
    jobs, job_id, _ = setup_job(tmp_path)
    token = jobs.claim(job_id)['owner_token']
    successor = {'kind': 'judge', 'identity': {'case_id': 'c'}, 'payload': {'answer': 'a'}}
    jobs.enqueue(**successor)
    conflicting = dict(successor, payload={'answer': 'other'})
    with pytest.raises(ValueError):
        jobs.complete(job_id, token, {}, successors=[
            {'kind': 'control', 'identity': {'x': 1}, 'payload': {}}, conflicting])
    assert len(jobs.list()) == 2
    assert jobs.get(job_id)['state'] == 'RUNNING'
    following = jobs.complete(job_id, token, {'answer': 'a'}, successors=[successor])
    assert jobs.get(following[0])['queue'] == 'rsi.grade'
    with pytest.raises(RuntimeError):
        with jobs.transaction() as cx:
            jobs.claim_scheduler('other', 'celery', cx=cx)
            jobs.enqueue('qa', {'case_id': 'new'}, {}, cx=cx)
            raise RuntimeError('rollback')
    assert len(jobs.list()) == 2
    assert jobs.claim_scheduler('other', 'legacy') == 'legacy'


def test_unknown_dispatch_never_retried(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    token = jobs.claim(job_id, lease_seconds=10)['owner_token']
    assert jobs.dispatch_intent(job_id, token, 'req', {'model': 'fake'})
    assert jobs.dispatch_intent(job_id, token, 'req', {'model': 'fake'}) is None
    with pytest.raises(RuntimeError, match='PROVIDER_DISPATCH_UNRESOLVED'):
        jobs.complete(job_id, token, {})
    clock[0] += 11
    assert jobs.recover_expired() == 1
    assert jobs.get(job_id)['state'] == 'UNKNOWN'
    assert jobs.get_dispatch('req')['status'] == 'UNKNOWN'
    assert jobs.claim(job_id) is None
    with pytest.raises(LostLease):
        jobs.record_dispatch_receipt(job_id, token, 'req', {'late': True})
    assert jobs.publish_ready(lambda *args: pytest.fail('unknown republished'))['published'] == []


@pytest.mark.parametrize('dispatch', [False, True])
def test_unsettled_native_expiry_closes_same_attempt_without_retry(tmp_path, dispatch):
    jobs, job_id, clock = setup_job(tmp_path)
    claimed = jobs.claim(job_id, 'native', lease_seconds=10)
    if dispatch:
        jobs.dispatch_intent(job_id, claimed['owner_token'], 'native-request', {})
    old_events = EventLog(jobs.path).read()
    clock[0] = claimed['lease_until']
    evidence = ((job_id, claimed['attempt_no'], claimed['owner_token']),)
    assert jobs.recover_expired(uncertain_attempts=evidence) == 1
    recovered = jobs.get(job_id)
    assert recovered['status'] == 'UNKNOWN'
    assert recovered['failure_reason'] == 'NATIVE_PRIOR_LAUNCH_UNSETTLED'
    assert recovered['attempt_no'] == claimed['attempt_no']
    assert recovered['result'] is None
    assert recovered['owner_token'] is None and recovered['lease_until'] is None
    with jobs.connection() as cx:
        attempts = cx.execute('SELECT * FROM scheduling_attempts WHERE job_id=?', (job_id,)).fetchall()
    assert len(attempts) == 1
    assert attempts[0]['owner_token'] == claimed['owner_token']
    assert attempts[0]['status'] == 'UNKNOWN'
    assert attempts[0]['failure_reason'] == 'NATIVE_PRIOR_LAUNCH_UNSETTLED'
    assert attempts[0]['finished_at'] == clock[0]
    events = EventLog(jobs.path).read()
    assert events[:-1] == old_events
    assert events[-1]['event_type'] == 'QA_JOB_UNKNOWN'
    assert events[-1]['payload']['result'] is None
    if dispatch:
        assert jobs.get_dispatch('native-request')['status'] == 'UNKNOWN'
    assert jobs.claim(job_id) is None
    assert jobs.recover_expired(uncertain_attempts=evidence) == 0
    assert jobs.publish_ready(lambda *_: pytest.fail('unsettled native attempt republished'))['published'] == []


@pytest.mark.parametrize('mismatch', ['job_id', 'attempt_no', 'owner_token', 'prior_owner'])
def test_unsettled_native_expiry_requires_exact_current_attempt(tmp_path, mismatch):
    jobs, job_id, clock = setup_job(tmp_path)
    claimed = jobs.claim(job_id, 'native', lease_seconds=10)
    evidence = (job_id, claimed['attempt_no'], claimed['owner_token'])
    clock[0] = claimed['lease_until']
    if mismatch == 'prior_owner':
        claimed = jobs.claim(job_id, 'replacement', lease_seconds=10)
        assert claimed['attempt_no'] == 2
        clock[0] = claimed['lease_until']
    else:
        field = ['job_id', 'attempt_no', 'owner_token'].index(mismatch)
        changed = list(evidence)
        changed[field] = 99 if mismatch == 'attempt_no' else 'different'
        evidence = tuple(changed)
    assert jobs.recover_expired(uncertain_attempts=(evidence,)) == 1
    recovered = jobs.get(job_id)
    assert recovered['status'] == 'READY'
    assert recovered['failure_reason'] == 'OWNER_EXPIRED'
    assert jobs.claim(job_id)['attempt_no'] == claimed['attempt_no'] + 1


def test_unsettled_native_expiry_honors_scope_and_live_lease(tmp_path):
    clock = [100.0]
    jobs = Jobs(tmp_path / 'scoped.sqlite', clock=lambda: clock[0])
    scope = {'experiment_id': 'e', 'round_id': 'r', 'stage': 's'}
    outside = jobs.enqueue('qa', dict(scope, stage='other'), {})
    native = jobs.enqueue('qa', dict(scope, case_id='native'), {})
    broker = jobs.enqueue('qa', dict(scope, case_id='broker'), {})
    renewed = jobs.enqueue('qa', dict(scope, case_id='renewed'), {})
    claimed = {job_id: jobs.claim(job_id, lease_seconds=10)
               for job_id in (outside, native, broker, renewed)}
    clock[0] += 5
    assert jobs.heartbeat(renewed, claimed[renewed]['owner_token'], lease_seconds=20)
    clock[0] += 5
    evidence = tuple((job_id, row['attempt_no'], row['owner_token'])
                     for job_id, row in claimed.items() if job_id != broker)
    assert jobs.recover_expired(scope=scope, uncertain_attempts=evidence) == 2
    assert jobs.get(native)['status'] == 'UNKNOWN'
    assert jobs.get(broker)['status'] == 'READY'
    assert jobs.get(outside)['status'] == 'RUNNING'
    assert jobs.get(renewed)['status'] == 'RUNNING'
    assert jobs.get(renewed)['lease_until'] == 125.0


def test_settled_receipt_survives_crash_and_deduplicates_usage(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    token = jobs.claim(job_id, lease_seconds=10)['owner_token']
    receipt, usage = {'raw': {'answer': 'a'}, 'provider_id': 'r1'}, {'tokens': 7}
    jobs.dispatch_intent(job_id, token, 'req', {'model': 'fake'})
    jobs.record_dispatch_receipt(job_id, token, 'req', receipt, usage)
    assert jobs.record_dispatch_receipt(job_id, token, 'req', receipt, usage)['usage'] == usage
    with pytest.raises(ValueError):
        jobs.record_dispatch_receipt(job_id, token, 'req', {'changed': True}, usage)
    clock[0] += 11
    jobs = Jobs(jobs.path, clock=lambda: clock[0])
    next_token = jobs.claim(job_id)['owner_token']
    assert jobs.dispatch_intent(job_id, next_token, 'req', {'model': 'fake'}) is None
    assert jobs.get_dispatch('req')['receipt'] == receipt
    jobs.complete(job_id, next_token, {'answer': 'a'})
    with jobs.connection() as cx:
        assert cx.execute('SELECT COUNT(*) FROM scheduling_dispatches').fetchone()[0] == 1


def test_outbox_reservation_backpressure_and_recovery(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    grade = jobs.enqueue('judge', {'case_id': 'j'}, {})
    sent = []
    def send(job, queue):
        assert jobs.publish_ready(lambda *args: pytest.fail('double publish'), window=1)['published'] == []
        sent.append((job, queue))
    assert jobs.publish_ready(send, window=1)['published'] == [grade]
    assert sent == [(grade, 'rsi.grade')]
    assert jobs.publish_ready(send, window=1)['published'] == []
    clock[0] += 61
    jobs.claim(grade)
    jobs.complete(grade, jobs.get(grade)['owner_token'], {})
    assert jobs.publish_ready(lambda *_: None)['published'] == [job_id]
    clock[0] += 61
    result = jobs.publish_ready(lambda *_: (_ for _ in ()).throw(ConnectionError('broker offline')))
    assert result['published'] == []
    assert 'broker offline' in result['failed'][0]['reason']


def test_safe_retry_and_attempt_exhaustion(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    for attempt in range(3):
        token = jobs.claim(job_id)['owner_token']
        state = jobs.fail(job_id, token, 'offline', retryable=True, delay=0)
        assert state == ('READY' if attempt < 2 else 'FAILED')
    assert jobs.claim(job_id) is None
    assert len(EventLog(jobs.path).read()) == 7


def test_publisher_crash_republishes_and_window_is_shared(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        jobs.publish_ready(lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()), lease_seconds=10)
    assert Jobs(jobs.path, clock=lambda: clock[0]).publish_ready(lambda *_: None)['published'] == []
    clock[0] += 11
    assert jobs.publish_ready(lambda *_: None)['published'] == [job_id]
    for number in range(8):
        jobs.enqueue('qa', {'case_id': number}, {})
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: jobs.publish_ready(lambda *_: None, window=3), range(4)))
    delivered = [job for result in results for job in result['published']]
    assert len(delivered) == 2  # the previously published job occupies one durable slot
    assert len(set(delivered)) == 2


def test_projection_expiry_rolls_back_every_effect(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    token = jobs.claim(job_id, lease_seconds=10)['owner_token']
    def project(cx):
        cx.execute('INSERT INTO scheduling_owners VALUES (?,?)', ('projection', 'test'))
        clock[0] += 11
    with pytest.raises(LostLease):
        jobs.complete(job_id, token, {}, project=project, successors=[
            {'kind': 'judge', 'identity': {'case_id': 'c'}, 'payload': {}}])
    assert len(jobs.list()) == 1
    assert jobs.claim_scheduler('projection', 'other') == 'other'


def test_usage_projection_deduplicates_provider_identity_across_jobs(tmp_path):
    jobs, job_id, _ = setup_job(tmp_path)
    first_token = jobs.claim(job_id)['owner_token']
    jobs.dispatch_intent(job_id, first_token, 'request-a', {})
    receipt = {'provider_request_id': 'provider-shared', 'receipt': {'raw': 'full'}}
    jobs.record_dispatch_receipt(job_id, first_token, 'request-a', receipt, {'tokens': 9})
    second = jobs.enqueue('judge', {'case_id': 'other'}, {})
    second_token = jobs.claim(second)['owner_token']
    jobs.dispatch_intent(second, second_token, 'request-b', {})
    with pytest.raises(ValueError, match='PROVIDER_USAGE_CONFLICT'):
        jobs.record_dispatch_receipt(second, second_token, 'request-b', receipt, {'tokens': 10})
    assert jobs.get_dispatch('request-b')['status'] == 'DISPATCHING'
    jobs.record_dispatch_receipt(second, second_token, 'request-b', receipt, {'tokens': 9})
    jobs.dispatch_intent(second, second_token, 'request-no-usage', {})
    jobs.record_dispatch_receipt(second, second_token, 'request-no-usage',
                                 {'provider_request_id': 'provider-missing', 'receipt': {}}, None)
    assert jobs.get_dispatch('request-no-usage')['usage'] is None
    jobs.dispatch_intent(second, second_token, 'request-unknown', {})
    summary = jobs.usage_summary()
    assert summary['request_count'] == 4
    assert summary['settled_request_count'] == 2
    assert summary['duplicate_receipt_count'] == 1
    assert summary['unknown_request_count'] == 1
    assert summary['usage_missing_count'] == 1
    assert summary['totals'] == {'tokens': 9}
    assert summary['usage_by_provider_request_id']['provider-missing'] is None

def test_recover_verified_qa_once_and_enqueue_grade(tmp_path):
    jobs, job_id, _ = setup_job(tmp_path)
    row = jobs.claim(job_id, 'worker')
    assert jobs.fail(job_id, row['owner_token'], 'UnknownProvider', force_unknown=True) == 'UNKNOWN'
    successor = {'kind': 'judge', 'identity': row['identity'], 'payload': {'qa_job_id': job_id}}
    jobs.reconcile_terminal(job_id, 1, 'a' * 64, result={'answer': 'retained'}, successors=(successor,))
    assert jobs.get(job_id)['result'] == {'answer': 'retained'}
    assert [(item['kind'], item['status']) for item in jobs.list() if item['kind'] == 'judge'] == [('judge', 'READY')]
    with pytest.raises(ValueError):
        jobs.reconcile_terminal(job_id, 1, 'a' * 64, result={'answer': 'replace'})
    events = EventLog(jobs.path).read()
    assert any(event['event_type'] == 'QA_JOB_RECONCILED' for event in events)


def test_repaired_judge_preserves_pre_dispatch_attempts(tmp_path):
    jobs, _, _ = setup_job(tmp_path)
    judge = jobs.enqueue('judge', {'experiment_id': 'e', 'case_id': 'c'}, {'input': 'x'}, max_attempts=1)
    attempt = jobs.claim(judge, 'worker')
    assert jobs.fail(judge, attempt['owner_token'], 'RetryBeforeDispatch', retryable=True) == 'FAILED'
    jobs.retry_repaired_judge(judge, 1, 'b' * 64)
    retry = jobs.claim(judge, 'worker')
    assert retry['attempt_no'] == 2
    assert retry['max_attempts'] == 4


def test_reconcile_expired_qa_preserves_attempt_and_binds_successor(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    claimed = jobs.claim(job_id, 'abandoned', lease_seconds=10)
    receipt = {'provider_request_id': 'settled', 'answer': 'original'}
    jobs.dispatch_intent(job_id, claimed['owner_token'], 'settled-request', {})
    jobs.record_dispatch_receipt(job_id, claimed['owner_token'], 'settled-request', receipt)
    clock[0] = claimed['lease_until']
    result = {'answer': 'verified', 'receipt_sha256': 'a' * 64}
    successor = {'kind': 'judge', 'identity': claimed['identity'],
                 'payload': {'qa_job_id': job_id, 'qa_result': result}}
    jobs.reconcile_terminal(job_id, 1, 'a' * 64, result=result,
                            successors=(successor,), confirmed_owner_expiry=True)
    completed = jobs.get(job_id)
    assert completed['status'] == 'DONE'
    assert completed['result'] == result
    assert completed['attempt_no'] == 1
    assert completed['owner_token'] is None and completed['lease_until'] is None
    assert completed['failure_reason'] is None
    assert jobs.get_dispatch('settled-request')['receipt'] == receipt
    with jobs.connection() as cx:
        attempts = cx.execute('SELECT * FROM scheduling_attempts WHERE job_id=?', (job_id,)).fetchall()
    assert len(attempts) == 1
    assert attempts[0]['owner_token'] == claimed['owner_token']
    assert attempts[0]['status'] == 'UNKNOWN'
    assert attempts[0]['failure_reason'] == 'OWNER_EXPIRED'
    assert attempts[0]['finished_at'] == clock[0]
    judges = jobs.list(kind='judge')
    assert len(judges) == 1
    assert judges[0]['payload'] == successor['payload']
    events = EventLog(jobs.path).read()
    closed = [event for event in events if event['event_type'] == 'QA_JOB_UNKNOWN']
    assert len(closed) == 1
    assert closed[0]['payload']['reason'] == 'OWNER_EXPIRED'
    assert closed[0]['payload']['result'] is None
    with pytest.raises(LostLease):
        jobs.complete(job_id, claimed['owner_token'], {'answer': 'late'})
    with pytest.raises(ValueError, match='no longer eligible'):
        jobs.reconcile_terminal(job_id, 1, 'a' * 64, result=result, confirmed_owner_expiry=True)


@pytest.mark.parametrize('case', ['default', 'live', 'wrong_attempt', 'no_result', 'wrong_kind', 'bad_proof'])
def test_reconcile_expired_qa_rejects_ineligible_owner(tmp_path, case):
    jobs, job_id, clock = setup_job(tmp_path)
    if case == 'wrong_kind':
        job_id = jobs.enqueue('judge', {'case_id': 'judge'}, {})
    claimed = jobs.claim(job_id, lease_seconds=10)
    clock[0] = claimed['lease_until'] - (1 if case == 'live' else 0)
    before = jobs.get(job_id)
    events = EventLog(jobs.path).read()
    with pytest.raises(ValueError):
        jobs.reconcile_terminal(job_id, 2 if case == 'wrong_attempt' else 1,
                                'bad' if case == 'bad_proof' else 'a' * 64,
                                result=None if case == 'no_result' else {'answer': 'verified'},
                                confirmed_owner_expiry=case != 'default')
    assert jobs.get(job_id) == before
    assert EventLog(jobs.path).read() == events
    with jobs.connection() as cx:
        attempt = cx.execute('SELECT * FROM scheduling_attempts WHERE job_id=?', (job_id,)).fetchone()
    assert attempt['status'] == 'RUNNING' and attempt['finished_at'] is None


@pytest.mark.parametrize('dispatch_status', ['DISPATCHING', 'UNKNOWN'])
def test_reconcile_expired_qa_blocks_unresolved_native_dispatch(tmp_path, dispatch_status):
    jobs, job_id, clock = setup_job(tmp_path)
    claimed = jobs.claim(job_id, lease_seconds=10)
    jobs.dispatch_intent(job_id, claimed['owner_token'], 'unresolved', {})
    if dispatch_status == 'UNKNOWN':
        with jobs.transaction() as cx:
            cx.execute("UPDATE scheduling_dispatches SET status='UNKNOWN' WHERE request_key='unresolved'")
    clock[0] = claimed['lease_until']
    before = jobs.get(job_id)
    with pytest.raises(ValueError, match='Unresolved native dispatch prevents reconciliation'):
        jobs.reconcile_terminal(job_id, 1, 'a' * 64, result={}, confirmed_owner_expiry=True)
    assert jobs.get(job_id) == before
    assert jobs.get_dispatch('unresolved')['status'] == dispatch_status
    assert not any(event['event_type'] == 'QA_JOB_UNKNOWN' for event in EventLog(jobs.path).read())


def test_reconcile_expired_qa_successor_conflict_rolls_back_owner_close(tmp_path):
    jobs, job_id, clock = setup_job(tmp_path)
    claimed = jobs.claim(job_id, lease_seconds=10)
    successor = {'kind': 'judge', 'identity': {'case_id': 'c'}, 'payload': {'answer': 'existing'}}
    jobs.enqueue(**successor)
    clock[0] = claimed['lease_until']
    before = jobs.get(job_id)
    events = EventLog(jobs.path).read()
    with pytest.raises(ValueError, match='immutable input'):
        jobs.reconcile_terminal(job_id, 1, 'a' * 64, result={'answer': 'verified'},
                                confirmed_owner_expiry=True, successors=(
                                    {'kind': 'control', 'identity': {'new': True}, 'payload': {}},
                                    dict(successor, payload={'answer': 'conflicting'})))
    assert jobs.get(job_id) == before
    assert len(jobs.list()) == 2
    assert EventLog(jobs.path).read() == events
    with jobs.connection() as cx:
        attempt = cx.execute('SELECT * FROM scheduling_attempts WHERE job_id=?', (job_id,)).fetchone()
    assert attempt['status'] == 'RUNNING' and attempt['finished_at'] is None


def test_reconcile_expired_qa_group_uses_callers_transaction(tmp_path):
    jobs, first, clock = setup_job(tmp_path)
    second = jobs.enqueue('qa', {'case_id': 'second'}, {})
    for job_id in (first, second):
        jobs.claim(job_id, lease_seconds=10)
    clock[0] += 10
    events = EventLog(jobs.path).read()
    with pytest.raises(ValueError, match='no longer eligible'):
        with jobs.transaction() as cx:
            jobs.reconcile_terminal(first, 1, 'a' * 64, result={}, confirmed_owner_expiry=True, cx=cx)
            assert jobs.get(first, cx=cx)['status'] == 'DONE'
            jobs.reconcile_terminal(second, 2, 'b' * 64, result={}, confirmed_owner_expiry=True, cx=cx)
    assert all(jobs.get(job_id)['status'] == 'RUNNING' for job_id in (first, second))
    assert EventLog(jobs.path).read() == events
    with jobs.transaction() as cx:
        for job_id in (first, second):
            jobs.reconcile_terminal(job_id, 1, 'a' * 64, result={}, confirmed_owner_expiry=True, cx=cx)
    assert all(jobs.get(job_id)['status'] == 'DONE' for job_id in (first, second))


def test_concurrent_queue_admission_is_transactional_and_honors_downgrade(tmp_path):
    jobs = Jobs(tmp_path / 'admission.sqlite')
    ids = [jobs.enqueue('judge', {'qid': str(i)}, {}) for i in range(8)]
    cap = [4]
    guard = lambda queue, slots: queue == 'rsi.grade' and slots <= cap[0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda job_id: jobs.claim(job_id, admission=guard), ids))
    running = [row for row in claims if row]
    assert len(running) == 4
    cap[0] = 1
    ready = jobs.list(kind='judge', status='READY')[0]
    assert jobs.claim(ready['job_id'], admission=guard) is None
    for row in running[:3]:
        jobs.complete(row['job_id'], row['owner_token'], {})
    assert jobs.claim(ready['job_id'], admission=guard) is None
    jobs.complete(running[3]['job_id'], running[3]['owner_token'], {})
    assert jobs.claim(ready['job_id'], admission=guard) is not None
    assert len(jobs.list(status='RUNNING')) == 1

"""Lease supervision uses local SQLite and subprocess fixtures; no provider calls."""
import asyncio
import threading
import time
from unittest.mock import AsyncMock, Mock, patch

from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import RetryBeforeDispatch, _run_one, run_delivery


LEASE = .6


def claimed(tmp_path):
    jobs = Jobs(tmp_path / 'events.sqlite')
    identity = {'experiment_id': 'lease-test', 'round_id': 'R', 'stage': 'DEV20',
                'candidate_id': 'P', 'qid': 'one', 'repeat_id': '1'}
    job_id = jobs.enqueue('role', identity, {})
    return jobs, jobs.claim(job_id, 'worker', lease_seconds=LEASE)


def run(coroutine):
    return asyncio.run(asyncio.wait_for(coroutine, 4))


def test_fence_loss_cancels_handler_and_preserves_successor_owner(tmp_path):
    jobs, job = claimed(tmp_path)
    cancelled, terminal = Mock(), Mock()

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()

    def lose_fence(*_, **__):
        with jobs.connection(write=True) as cx:
            cx.execute('UPDATE scheduling_jobs SET owner_token=? WHERE job_id=?',
                       ('successor', job['job_id']))
        return False

    with patch.object(jobs, 'heartbeat', side_effect=lose_fence), patch.object(jobs, 'fail') as fail:
        run(_run_one(jobs, job, {'role': handler}, LEASE, 3, terminal))
    cancelled.assert_called_once()
    fail.assert_not_called()
    terminal.assert_not_called()
    current = jobs.get(job['job_id'])
    assert current['status'] == 'RUNNING' and current['owner_token'] == 'successor'
    assert current['result'] is None


def test_transient_heartbeat_error_recovers_without_cancelling_handler(tmp_path):
    jobs, job = claimed(tmp_path)
    terminal = Mock()
    original = jobs.heartbeat

    async def scenario():
        loop = asyncio.get_running_loop()
        renewed = asyncio.Event()
        attempts = []

        def heartbeat(*args, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError('temporary fixture database failure')
            result = original(*args, **kwargs)
            loop.call_soon_threadsafe(renewed.set)
            return result

        async def handler(*_):
            await renewed.wait()
            return {'value': 'completed after successful renewal'}

        with patch.object(jobs, 'heartbeat', side_effect=heartbeat):
            await _run_one(jobs, job, {'role': handler}, LEASE, 3, terminal)
        assert len(attempts) == 2

    run(scenario())
    terminal.assert_called_once()
    assert jobs.get(job['job_id'])['status'] == 'DONE'


def test_persistent_heartbeat_error_cancels_by_safe_deadline(tmp_path):
    jobs, job = claimed(tmp_path)
    cancelled, terminal = Mock(), Mock()

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()

    with patch.object(jobs, 'heartbeat', side_effect=OSError('temporary failure')) as beat:
        run(_run_one(jobs, job, {'role': handler}, LEASE, 3, terminal))
    assert beat.call_count >= 2
    cancelled.assert_called_once()
    terminal.assert_not_called()
    assert jobs.get(job['job_id'])['status'] == 'RUNNING'
    recovered = Jobs(jobs.path, clock=lambda: time.time() + 10)
    assert recovered.recover_expired() == 1
    assert recovered.get(job['job_id'])['status'] == 'READY'


def test_blocked_heartbeat_does_not_block_handler_cancellation(tmp_path):
    jobs, job = claimed(tmp_path)
    release = threading.Event()
    cancelled = Mock()

    def heartbeat(*_, **__):
        assert release.wait(3), 'handler cleanup must release the fixture heartbeat'
        return True

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()
            release.set()

    started = time.monotonic()
    try:
        with patch.object(jobs, 'heartbeat', side_effect=heartbeat):
            run(_run_one(jobs, job, {'role': handler}, LEASE, 3, None))
    finally:
        release.set()
    assert time.monotonic() - started < 2
    cancelled.assert_called_once()
    assert jobs.get(job['job_id'])['status'] == 'RUNNING'


def test_inflight_dispatch_remains_unknown_after_lease_cancellation_and_recovery(tmp_path):
    jobs, job = claimed(tmp_path)
    cancelled = Mock()

    async def transport(_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()

    async def handler(_, context):
        return await context.call_provider('fixture', {'local': True}, transport)

    with patch.object(jobs, 'heartbeat', return_value=False):
        run(_run_one(jobs, job, {'role': handler}, LEASE, 3, None))
    cancelled.assert_called_once()
    recovered = Jobs(jobs.path, clock=lambda: time.time() + 10)
    assert recovered.recover_expired() == 1
    assert recovered.get(job['job_id'])['status'] == 'UNKNOWN'
    with jobs.connection() as cx:
        statuses = [row[0] for row in cx.execute('SELECT status FROM scheduling_dispatches')]
    assert statuses == ['UNKNOWN']


def test_business_exception_is_not_replaced_by_heartbeat_exception(tmp_path):
    jobs, job = claimed(tmp_path)
    terminal = Mock()

    async def scenario():
        loop = asyncio.get_running_loop()
        attempted = asyncio.Event()

        def heartbeat(*_, **__):
            loop.call_soon_threadsafe(attempted.set)
            raise OSError('independent heartbeat error')

        async def handler(*_):
            await attempted.wait()
            raise RetryBeforeDispatch('business retry before any provider send')

        with patch.object(jobs, 'heartbeat', side_effect=heartbeat):
            await _run_one(jobs, job, {'role': handler}, LEASE, 3, terminal)

    run(scenario())
    current = jobs.get(job['job_id'])
    assert current['status'] == 'READY'
    assert current['failure_reason'] == 'RetryBeforeDispatch'
    terminal.assert_called_once()


def test_handler_timeout_keeps_existing_failure_and_terminal_callback(tmp_path):
    jobs, job = claimed(tmp_path)
    terminal, cancelled = Mock(), Mock()

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()

    run(_run_one(jobs, job, {'role': handler}, LEASE, .02, terminal))
    current = jobs.get(job['job_id'])
    assert current['status'] == 'FAILED' and current['failure_reason'] == 'TimeoutError'
    cancelled.assert_called_once()
    terminal.assert_called_once()


def test_lost_owner_cannot_publish_handler_cancellation_cleanup_result(tmp_path):
    jobs, job = claimed(tmp_path)
    terminal = Mock()

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return {'retained_receipt': 'cleanup fixture'}

    with patch.object(jobs, 'heartbeat', return_value=False):
        run(_run_one(jobs, job, {'role': handler}, LEASE, 3, terminal))
    assert jobs.get(job['job_id'])['status'] == 'RUNNING'
    assert jobs.get(job['job_id'])['result'] is None
    terminal.assert_not_called()


def test_expired_safe_deadline_never_enters_handler(tmp_path):
    jobs, job = claimed(tmp_path)
    handler = AsyncMock(return_value={})
    job['lease_until'] = jobs.clock() - 1
    run(_run_one(jobs, job, {'role': handler}, LEASE, 3, None))
    handler.assert_not_awaited()



def test_late_successful_heartbeat_cannot_revive_expired_safety_window(tmp_path):
    jobs, job = claimed(tmp_path)
    now = [0.0]
    cancelled = Mock()

    def heartbeat(*_, **__):
        now[0] = 10.0
        return True

    async def handler(*_):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled()

    with patch('rsik.scheduling_runtime._lease_monotonic', side_effect=lambda: now[0]), patch.object(
            jobs, 'heartbeat', side_effect=heartbeat):
        run(_run_one(jobs, job, {'role': handler}, LEASE, 3, None))
    cancelled.assert_called_once()
    assert jobs.get(job['job_id'])['status'] == 'RUNNING'


def test_parent_cancellation_awaits_handler_cleanup(tmp_path):
    jobs, job = claimed(tmp_path)
    cancelled, terminal = Mock(), Mock()

    async def scenario():
        entered = asyncio.Event()

        async def handler(*_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled()

        task = asyncio.create_task(_run_one(jobs, job, {'role': handler}, LEASE, 3, terminal))
        await entered.wait()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError('parent cancellation must propagate')

    run(scenario())
    cancelled.assert_called_once()
    terminal.assert_not_called()
    assert jobs.get(job['job_id'])['status'] == 'RUNNING'


def test_delivery_lease_loss_reaches_native_process_kill_and_wait(tmp_path):
    from rsik.scheduling_local_f5 import _runner

    jobs, old_job = claimed(tmp_path)
    # Reuse the job identity, but leave admission and claim to the normal entry.
    jobs.fail(old_job['job_id'], old_job['owner_token'], 'fixture setup', retryable=True, delay=0)
    attempt = tmp_path / 'fixture-a1'
    attempt.mkdir()
    process = Mock(returncode=None)
    process.wait = AsyncMock(return_value=-9)

    async def communicate():
        await asyncio.Event().wait()

    process.communicate = AsyncMock(side_effect=communicate)

    async def handler(*_):
        return await _runner('f5_local_live_qa.py', [], attempt)

    with patch.dict('os.environ', {'RSI_F5_WINDOWS_PYTHON': 'fixture-python'}), patch(
            'rsik.scheduling_local_f5._host_tools_directory', return_value=str(tmp_path)), patch(
            'rsik.scheduling_local_f5.asyncio.create_subprocess_exec', AsyncMock(return_value=process)), patch(
            'rsik.scheduling_local_f5._retained_result', return_value=None), patch.object(
            jobs, 'heartbeat', return_value=False):
        picked = run(run_delivery(jobs, old_job['job_id'], 'rsi.generate', 'worker',
                     {'role': handler}, lambda *_: True, lease_seconds=LEASE, timeout_seconds=3))
    assert picked == [old_job['job_id']]
    assert (attempt / 'started').is_file()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    assert jobs.get(old_job['job_id'])['status'] == 'RUNNING'

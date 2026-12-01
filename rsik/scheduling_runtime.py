"""Independent RSI task execution over the existing experiment SQLite."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from time import monotonic as _qa_monotonic
from time import monotonic as _lease_monotonic

from .events import digest
from .scheduling_jobs import Jobs, LostLease, SCHEDULE_SCOPE


QUEUES = {'qa': 'rsi.generate', 'role': 'rsi.generate',
          'judge': 'rsi.grade', 'control': 'rsi.control', 'code_replay': 'rsi.control'}
TERMINAL = {'DONE', 'FAILED', 'UNKNOWN'}
BINDINGS = ('gold_sha256', 'rubric_sha256', 'judge_prompt_sha256')
IDENTITY = ('experiment_id', 'round_id', 'candidate_id', 'stage', 'qid', 'repeat_id')


class RetryBeforeDispatch(RuntimeError):
    """No request crossed the provider boundary, so a bounded retry is safe."""


class UnknownProvider(RuntimeError):
    """The request may have reached the provider. A new send is unsafe."""


def _sha(value):
    return isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def submit_plan(plan, db_path):
    """Bind one immutable pilot stage and register its individual QA work together."""
    if not isinstance(plan, dict) or set(plan) != {'mode', 'cases'} or plan['mode'] not in {'OFFLINE', 'LOCAL_LIVE_F5'}:
        raise ValueError('Expected a supported frozen schedule plan')
    live = plan['mode'] == 'LOCAL_LIVE_F5'
    if live and digest(plan) != os.getenv('RSI_APPROVED_LOCAL_PLAN_SHA256'):
        raise ValueError('Local live schedule differs from the approved plan SHA-256')
    if not isinstance(plan['cases'], list) or not plan['cases']:
        raise ValueError('A nonempty frozen case list is required')
    groups, seen = set(), set()
    for row in plan['cases']:
        if not isinstance(row, dict) or set(row) != {'identity', 'qa', 'judge'}:
            raise ValueError('Expected exact case plan fields')
        identity = row['identity']
        if not isinstance(identity, dict) or set(identity) != set(IDENTITY):
            raise ValueError('Expected exact experiment, candidate, stage and case identity')
        if any(not isinstance(identity[key], str) or not identity[key].strip() for key in IDENTITY):
            raise ValueError('Identity values must be nonempty strings')
        if identity['qid'] == '__stage__' or digest(identity) in seen:
            raise ValueError('Duplicate or reserved case identity')
        seen.add(digest(identity))
        groups.add(tuple(identity[key] for key in SCHEDULE_SCOPE))
        if not isinstance(row['qa'], dict) or not isinstance(row['judge'], dict):
            raise ValueError('QA and Judge payloads must be objects')
        if any(not _sha(row['judge'].get(key)) for key in BINDINGS):
            raise ValueError('Judge evidence versions must be pinned before dispatch')
    if len(groups) != 1:
        raise ValueError('A submission binds exactly one experiment, round and stage')
    experiment, _, _ = next(iter(groups))
    jobs = Jobs(db_path)
    plan_sha = digest(plan)
    with jobs.transaction() as db:
        jobs.claim_scheduler(experiment, 'CELERY', cx=db)
        # The plan pin also prevents adding cases to a stage after its barrier has closed.
        db.execute('''CREATE TABLE IF NOT EXISTS rsi_schedule_plans (
            experiment_id TEXT NOT NULL, round_id TEXT NOT NULL, stage TEXT NOT NULL,
            plan_sha TEXT NOT NULL, PRIMARY KEY(experiment_id, round_id, stage))''')
        group = next(iter(groups))
        saved = db.execute('SELECT plan_sha FROM rsi_schedule_plans WHERE experiment_id=? AND round_id=? AND stage=?',
                           group).fetchone()
        if saved is not None and saved[0] != plan_sha:
            raise ValueError('Frozen schedule plan differs')
        db.execute('INSERT OR IGNORE INTO rsi_schedule_plans VALUES (?,?,?,?)', (*group, plan_sha))
        return [jobs.enqueue('qa', row['identity'], {'qa':row['qa'], 'judge':row['judge'],
                     **({'live_plan_sha256':plan_sha} if live else {})}, cx=db)
                for row in plan['cases']]


@dataclass
class TaskContext:
    jobs: Jobs
    job: dict

    async def call_provider(self, request_key, request, transport):
        if self.job['kind'] == 'code_replay':
            raise ValueError('OFFLINE_CODE_PROVIDER_CALL_DENIED')
        job_id, token = self.job['job_id'], self.job['owner_token']
        if not isinstance(request_key, str) or not request_key:
            raise ValueError('Provider request key required')
        # Scope the semantic request key without tying it to the transient lease.
        key = digest({'job_id': job_id, 'request_key': request_key})
        created = self.jobs.dispatch_intent(job_id, token, key, request)
        if created is None:
            existing = self.jobs.get_dispatch(key)
            if existing is None or existing.get('receipt') is None:
                raise UnknownProvider('Provider request already entered dispatch')
            return existing['receipt']
        response = await transport(request)
        if not isinstance(response, dict) or not isinstance(response.get('provider_request_id'), str):
            raise UnknownProvider('Missing provider request identity')
        if not isinstance(response.get('receipt'), dict):
            raise UnknownProvider('Missing original provider receipt')
        self.jobs.record_dispatch_receipt(job_id, token, key, response, usage=response.get('usage'))
        return response


def _state(job):
    return job['status']


def _judge_job(jobs, qa):
    if _state(qa) != 'DONE':
        return None
    payload = qa['payload']
    binding = {'answer_sha256':qa['result']['answer_sha256'],
               **{name:payload['judge'][name] for name in BINDINGS}}
    return {'kind':'judge', 'identity':qa['identity'],
            'payload':{'qa_job_id':qa['job_id'],'binding':binding,'judge':payload['judge'],
                       **({'live_plan_sha256':payload['live_plan_sha256']}
                          if 'live_plan_sha256' in payload else {})}}


def _approved_scope(jobs):
    pin = os.getenv('RSI_APPROVED_LOCAL_PLAN_SHA256')
    return jobs.plan_scope(pin) if pin is not None else {}


def ensure_controls(jobs):
    """Idempotently register the stage barrier once all QA and Judge work is terminal."""
    if os.getenv("RSI_ADAPTER_FACTORY") == "rsik.scheduling_code_replay:offline_code_factory":
        return
    scope = _approved_scope(jobs)
    if scope is None:
        return
    groups, grades, controls = {}, {}, {}
    for job in jobs.list(scope=scope, include_results=False):
        identity = job['identity']
        if job['kind'] == 'qa':
            group = tuple(identity[key] for key in IDENTITY[:4])
            groups.setdefault(group, []).append(job)
        elif job['kind'] == 'judge':
            grades[job['payload']['qa_job_id']] = job
        elif job['kind'] == 'control':
            controls[digest(identity)] = job['payload']
    for group, answers in groups.items():
        if any(_state(qa) not in TERMINAL or (_state(qa) == 'DONE' and
                (qa['job_id'] not in grades or _state(grades[qa['job_id']]) not in TERMINAL)) for qa in answers):
            continue
        identity = dict(zip(IDENTITY, (*group, '__stage__', '__stage__'), strict=True))
        ids = sorted(qa['job_id'] for qa in answers)
        evidence = {'qa_ids':ids, 'judge_ids':{qa_id:grades[qa_id]['job_id'] for qa_id in ids if qa_id in grades}}
        previous = controls.get(digest(identity))
        if previous is not None and previous != evidence:
            # A formally reconciled QA completion may add a Judge successor.
            # Retain the earlier closure receipt and register the new projection.
            identity['repeat_id'] = '__stage__:' + digest(evidence)[:16]
        if controls.get(digest(identity)) == evidence:
            continue
        jobs.enqueue('control', identity, evidence)


def _handler_input(jobs, job):
    kind, payload = job['kind'], job['payload']
    if kind == 'judge':
        qa = jobs.get(payload['qa_job_id'])
        expected = _judge_job(jobs, qa) if qa is not None else None
        if expected is None or qa['identity'] != job['identity'] or expected['payload'] != payload:
            raise ValueError('Judge input does not match the immutable QA result')
        return {'qa_result':qa['result'], 'qa_job_id':qa['job_id']}
    if kind == 'control':
        qa_ids = payload['qa_ids']
        grade_ids = [payload['judge_ids'].get(qa_id) for qa_id in qa_ids]
        linked = jobs.get_many([*qa_ids, *(grade_id for grade_id in grade_ids if grade_id)])
        rows = []
        for qa_id, grade_id in zip(qa_ids, grade_ids):
            # Missing required QA retains the existing failure on identity access.
            qa = linked.get(qa_id)
            grade = linked.get(grade_id) if grade_id else None
            rows.append({'identity':qa['identity'], 'qa_status':_state(qa), 'qa':qa['result'],
                         'judge_status':_state(grade) if grade else 'UNKNOWN',
                         'judge':grade['result'] if grade else None})
        return {'cases':rows}
    return {}


async def _run_one(jobs, job, handlers, lease_seconds, timeout_seconds, on_terminal):
    identity, token = job['job_id'], job['owner_token']
    # Convert the persisted wall-clock expiry once; retries must not gain time
    # when the wall clock moves backwards or when a renewal blocks on SQLite.
    margin = min(1.0, lease_seconds / 10)
    safe_until = _lease_monotonic() + max(0, job['lease_until'] - jobs.clock()) - margin

    async def renew():
        nonlocal safe_until
        delay, backoff = lease_seconds / 3, min(.05, lease_seconds / 10)
        while True:
            remaining = safe_until - _lease_monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(delay, remaining))
            remaining = safe_until - _lease_monotonic()
            if remaining <= 0:
                return
            started = _lease_monotonic()
            try:
                # A slow/locked database must not block handler cancellation.
                renewed = await asyncio.wait_for(asyncio.to_thread(
                    jobs.heartbeat, identity, token, lease_seconds=lease_seconds), remaining)
            except Exception:
                # Heartbeat failures are independent of handler failures. Retry
                # only inside the last confirmed lease's conservative deadline.
                delay = min(backoff, 1.0)
                backoff = min(backoff * 2, 1.0)
                continue
            if not renewed or _lease_monotonic() >= safe_until:
                return
            safe_until = started + lease_seconds - margin
            delay, backoff = lease_seconds / 3, min(.05, lease_seconds / 10)

    async def execute():
        return await asyncio.wait_for(handlers[job['kind']](
            {**job,'inputs':_handler_input(jobs,job)}, TaskContext(jobs,job)), timeout_seconds)

    if _lease_monotonic() >= safe_until:
        return
    beat = asyncio.create_task(renew())
    handler = asyncio.create_task(execute())
    try:
        completed, _ = await asyncio.wait((handler, beat), return_when=asyncio.FIRST_COMPLETED)
        if beat in completed or _lease_monotonic() >= safe_until:
            # Leave the authoritative row/dispatch state for fenced recovery.
            # Even a cancellation cleanup that returns a receipt cannot publish
            # through this owner after execution authority became uncertain.
            return
        result = await handler
        if not isinstance(result, dict):
            raise ValueError('Task result must be an object')
        successors = ()
        if job['kind'] == 'qa':
            if (not isinstance(result.get('answer'), str) or not result['answer'].strip()
                    or not isinstance(result.get('sse'), (str,list)) or not result['sse']
                    or not isinstance(result.get('receipt'), (dict,list)) or not result['receipt']):
                raise ValueError('QA lacks raw answer, SSE, or provider evidence')
            sha = digest(result['answer'])
            if result.get('answer_sha256',sha) != sha:
                raise ValueError('QA answer hash mismatch')
            result = {**result,'answer_sha256':sha}
            successors = (_judge_job(jobs,{**job,'status':'DONE','result':result}),)
        if job['kind'] == 'judge':
            if result.get('verdict') not in ('COMPLETE_CORRECT','CORE_ONLY','INCORRECT','UNKNOWN','INCOMPLETE'):
                raise ValueError('Unsupported Judge verdict')
            binding = job['payload']['binding']
            if result.get('binding',binding) != binding:
                raise ValueError('Judge result binding mismatch')
            result = {**result,'binding':binding}
        jobs.complete(identity,token,result,successors=successors)
    except LostLease:
        return
    except Exception as error:
        try:
            jobs.fail(identity,token,type(error).__name__,retryable=isinstance(error, RetryBeforeDispatch),
                      force_unknown=isinstance(error, UnknownProvider))
        except LostLease:
            return
    finally:
        handler.cancel()
        beat.cancel()
        await asyncio.gather(handler, beat, return_exceptions=True)
    if on_terminal is not None:
        # Publish QA's successor immediately. A slow sibling must not hold it.
        await asyncio.to_thread(on_terminal)


async def _run_rolling_qa(jobs, first, queue, worker_id, handlers, capacity, *,
                          scope, qa_concurrency, lease_seconds, timeout_seconds,
                          publish, refill_seconds):
    """Reuse private slots only within this envelope's bounded visibility window."""
    from .scheduling_local_f5 import _check_authority

    deadline = _qa_monotonic() + refill_seconds
    running, claimed, attempted = {}, [], set()

    def admission(queue, slots):
        # Jobs.claim counts persisted RUNNING rows inside its write transaction.
        return (_qa_monotonic() < deadline
                and slots <= qa_concurrency and capacity(queue, slots))

    def admit(candidate, slot):
        if _qa_monotonic() >= deadline or _approved_scope(jobs) != scope:
            return None
        if (candidate['payload'].get('live_plan_sha256') != os.getenv('RSI_APPROVED_LOCAL_PLAN_SHA256')
                or any(candidate['identity'].get(key) != value for key, value in scope.items())):
            return None
        try:
            row = _check_authority(candidate, Path(os.environ['RSI_F5_LOCAL_RUN']).resolve(strict=True))
            if row['qa'] != candidate['payload']['qa']:
                return None
        except (OSError, ValueError, KeyError, StopIteration):
            return None
        attempted.add(candidate['job_id'])
        row = jobs.claim(candidate['job_id'], worker_id, lease_seconds=lease_seconds,
                         admission=admission, scope=scope)
        if row is not None:
            claimed.append(row['job_id'])
            task = asyncio.create_task(_run_one(jobs, {**row, 'qa_slot': slot}, handlers,
                lease_seconds, timeout_seconds, on_terminal if publish else None))
            running[task] = (slot, row['identity']['candidate_id'])
        return row

    def on_terminal():
        ensure_controls(jobs)
        publish_available(jobs, publish, capacity)

    def fill():
        for slot in range(qa_concurrency):
            if slot in {value[0] for value in running.values()}:
                continue
            if (_qa_monotonic() >= deadline
                    or _approved_scope(jobs) != scope or not admission(queue, len(running) + 1)):
                return
            arms = {value[1] for value in running.values()}
            pending = [row for row in jobs.list(first['identity']['experiment_id'], kind='qa',
                        status='READY', scope=scope, include_results=False)
                       if row['job_id'] not in attempted]
            pending.sort(key=lambda row: row['identity']['candidate_id'] in arms)
            for candidate in pending:
                if admit(candidate, slot) is not None:
                    break

    try:
        # A stale/duplicate envelope never grants authority to start other cases.
        if admit(first, 0) is None:
            return []
        fill()
        while running:
            completed, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
            for task in completed:
                task.result()  # Complete handler cleanup/publication before slot reuse.
                del running[task]
            fill()
    finally:
        tasks = tuple(running)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    ensure_controls(jobs)
    return claimed


async def run_delivery(jobs, job_id, queue, worker_id, handlers, capacity, *,
                       qa_concurrency=2, lease_seconds=120, timeout_seconds=300, publish=None,
                       qa_refill_seconds=None):
    if type(qa_concurrency) is not int or not 1 <= qa_concurrency <= 4:
        raise ValueError('QA concurrency must be between one and four')
    scope = _approved_scope(jobs)
    if scope is None:
        return []
    first = jobs.get(job_id)
    if first is None or QUEUES.get(first['kind']) != queue or _state(first) != 'READY':
        return []
    if (os.getenv('RSI_ADAPTER_FACTORY') == 'rsik.scheduling_code_replay:offline_code_factory'
            and first['kind'] != 'code_replay'):
        return []
    if first['kind'] == 'code_replay':
        from .scheduling_code_replay import check_offline_authority
        check_offline_authority()
    if any(first['identity'].get(key) != value for key, value in scope.items()):
        return []
    slot_lock = None
    if first['kind'] == 'qa' and (os.getenv('RSI_ADAPTER_FACTORY') ==
            'rsik.scheduling_local_f5:local_factory' or (scope and
            type(qa_refill_seconds) in (int, float) and 0 < qa_refill_seconds < float('inf'))):
        from .locking import WorkspaceLock

        root = Path(os.environ['RSI_F5_LOCAL_RUN']).resolve(strict=True)
        slot_lock = WorkspaceLock(root / 'rolling-qa-slots.lock', worker_id)
        try:
            slot_lock.__enter__()
        except RuntimeError:
            # Another native delivery owns the slots; leave READY for republish.
            return []
    try:
        if (first['kind'] == 'qa' and scope and type(qa_refill_seconds) in (int, float)
                and 0 < qa_refill_seconds < float('inf')):
            return await _run_rolling_qa(jobs, first, queue, worker_id, handlers, capacity,
                scope=scope, qa_concurrency=qa_concurrency, lease_seconds=lease_seconds,
                timeout_seconds=timeout_seconds, publish=publish, refill_seconds=qa_refill_seconds)
        # A solo QA worker consumes one broker envelope while asyncio runs sibling cases.
        # Each sibling retains its own persisted claim and broker delivery remains idempotent.
        candidates = [first]
        if first['kind'] == 'qa':
            experiment = first['identity']['experiment_id']
            candidate_id = first['identity']['candidate_id']
            pending = [job for job in jobs.list(experiment, kind='qa', status='READY', scope=scope,
                                                include_results=False)
                       if job['job_id'] != job_id]
            # Give another candidate the second slot even when plans are grouped by arm.
            pending.sort(key=lambda job: job['identity']['candidate_id'] == candidate_id)
            candidates.extend(pending)
        claimed = []
        limit = qa_concurrency if first['kind'] == 'qa' else 1
        for candidate in candidates:
            if len(claimed) >= limit or not capacity(queue, len(claimed)+1):
                break
            row = jobs.claim(candidate['job_id'],worker_id,lease_seconds=lease_seconds,
                             admission=capacity,scope=scope)
            if row is not None:
                claimed.append(row)
        def on_terminal():
            ensure_controls(jobs)
            publish_available(jobs, publish, capacity)
        if len(claimed) > 1 and all('live_plan_sha256' in row['payload'] for row in claimed):
            wave = [f"{row['job_id'][:16]}-a{row['attempt_no']}" for row in claimed]
            wave_id = digest([row['owner_token'] for row in claimed])
            claimed = [{**row, 'wave': {'id': wave_id, 'attempt_ids': wave, 'slot': slot}}
                       for slot, row in enumerate(claimed)]
        await asyncio.gather(*(_run_one(jobs, row, handlers,lease_seconds,timeout_seconds,
                              on_terminal if publish else None) for row in claimed))
        ensure_controls(jobs)
        return [row['job_id'] for row in claimed]
    finally:
        if slot_lock is not None:
            slot_lock.__exit__(None, None, None)


def publish_available(jobs, publish, guard):
    scope = _approved_scope(jobs)
    if scope is None:
        return {'published': [], 'failed': []}
    if os.getenv('RSI_ADAPTER_FACTORY') == 'rsik.scheduling_code_replay:offline_code_factory':
        from .scheduling_code_replay import check_offline_authority
        check_offline_authority()
        return jobs.publish_ready(publish, queue_windows={'rsi.control': int(guard('rsi.control', 1))},
                                  allowed_queues={'rsi.control'}, scope=scope, kind='code_replay')
    qa_limit = int(os.getenv('RSI_QA_CONCURRENCY','2'))
    if not 1 <= qa_limit <= 4:
        raise ValueError('QA concurrency must be between one and four')
    permitted_qa = sum(guard('rsi.generate', n) for n in range(1, qa_limit+1))
    judge_limit = judge_concurrency()
    publish_limit = int(os.getenv('RSI_JUDGE_PUBLISH_WINDOW', str(judge_limit)))
    if not 1 <= publish_limit <= 4:
        raise ValueError('Judge publish window must be between one and four')
    permitted_judge = sum(guard('rsi.grade', n) for n in range(1, min(judge_limit, publish_limit)+1))
    windows = {'rsi.generate':permitted_qa, 'rsi.grade':permitted_judge,
               'rsi.control':1}
    return jobs.publish_ready(publish,queue_windows=windows,scope=scope)


def judge_concurrency():
    value = int(os.getenv('RSI_JUDGE_CONCURRENCY', '1'))
    if not 1 <= value <= 4:
        raise ValueError('Judge concurrency must be between one and four')
    return value


def capacity_from_observation(data, *, now_ns=None):
    """Resource snapshot is supplied by the trusted deployment capacity sampler."""
    now_ns = time.time_ns() if now_ns is None else now_ns
    try:
        names = ('observed_unix_ns','available_memory_bytes','disk_total_bytes','disk_free_bytes',
                 'projected_write_bytes','database_slots','provider_slots','budget_slots','judge_backlog')
        values = {name:data[name] for name in names}
        if any(type(value) is not int or value < 0 for value in values.values()):
            return 0
        if not 0 <= now_ns-values['observed_unix_ns'] <= 30_000_000_000:
            return 0
        if (values['available_memory_bytes'] < 1024**3 or values['disk_total_bytes'] <= 0
                or values['disk_free_bytes'] > values['disk_total_bytes']
                or (values['disk_free_bytes']-values['projected_write_bytes'])*5 < values['disk_total_bytes']):
            return 0
        return max(0,min(values['database_slots'],values['provider_slots'],
                         values['budget_slots'],120-values['judge_backlog']))
    except (KeyError, TypeError):
        return 0


def capacity(queue, slots):
    if (queue == 'rsi.control' and os.getenv('RSI_ADAPTER_FACTORY') !=
            'rsik.scheduling_code_replay:offline_code_factory'):
        return True
    try:
        data = json.loads(Path(os.environ['RSI_SCHEDULER_CAPACITY']).read_bytes())
        # Local disk measurement is an extra check against a stale generous estimate.
        disk = shutil.disk_usage(Path(os.environ['RSI_SCHEDULER_DB']).resolve().parent)
        if (disk.free - data['projected_write_bytes'])*5 < disk.total:
            return False
        meminfo = Path('/proc/meminfo')
        if meminfo.is_file():
            measured = next((int(line.split()[1])*1024 for line in meminfo.read_text().splitlines()
                             if line.startswith('MemAvailable:')), 0)
            data['available_memory_bytes'] = min(data['available_memory_bytes'],measured)
        # Queue observations share freshness/memory/disk checks, while the trusted
        # sampler can supply independent Judge database/provider/budget limits.
        resources = data.get('queue_resources', {}).get(queue, {})
        if not isinstance(resources, dict) or set(resources) - {'database_slots', 'provider_slots', 'budget_slots'}:
            return False
        data = dict(data, **resources)
        caps = data.get('queue_caps', {})
        queue_cap = caps.get(queue, slots)
        return (type(queue_cap) is int and min(queue_cap, capacity_from_observation(data),
                judge_concurrency() if queue == 'rsi.grade' else 4) >= slots)
    except (KeyError, ValueError, OSError, TypeError):
        return False


def execute_job(job_id, queue, worker_id):
    from .scheduling_app import send_job
    module, _, name = os.environ['RSI_ADAPTER_FACTORY'].partition(':')
    if not module.startswith('rsik.') or not name.isidentifier():
        raise ValueError('Trusted rsik module factory required')
    handlers = getattr(importlib.import_module(module),name)()
    lease = int(os.getenv('RSI_SCHEDULER_LEASE_SECONDS','120'))
    timeout = int(os.getenv('RSI_SCHEDULER_TIMEOUT_SECONDS','300'))
    if not 1 <= lease <= 1200 or not 1 <= timeout <= 3600:
        raise ValueError('Invalid worker lease/timeout')
    refill = None
    if (module == 'rsik.scheduling_local_f5' and name == 'local_factory'
            and queue == 'rsi.generate' and os.getenv('RSI_LOCAL_QA_ROLLING') == '1'):
        # Leave one full handler timeout plus publication/acknowledgment margin.
        headroom = int(os.getenv('RSI_VISIBILITY_TIMEOUT', '900')) - timeout - 60
        if headroom > 0:
            refill = headroom
    return asyncio.run(run_delivery(Jobs(os.environ['RSI_SCHEDULER_DB']),job_id,queue,worker_id,
                                    handlers,capacity,qa_concurrency=int(os.getenv('RSI_QA_CONCURRENCY','2')),
                                    publish=send_job,lease_seconds=lease,timeout_seconds=timeout,
                                    qa_refill_seconds=refill))


def recover_interrupted_jobs(jobs, scope):
    if os.getenv("RSI_ADAPTER_FACTORY") == "rsik.scheduling_code_replay:offline_code_factory":
        from .scheduling_code_replay import check_offline_authority
        check_offline_authority()
        return jobs.recover_expired(scope=scope, kind="code_replay")
    uncertain = []
    if scope and os.getenv('RSI_ADAPTER_FACTORY') == 'rsik.scheduling_local_f5:local_factory':
        from .scheduling_local_f5 import native_qa_requires_review

        root = Path(os.environ['RSI_F5_LOCAL_RUN']).resolve(strict=True)
        now = jobs.clock()
        for job in jobs.list(scope=scope,kind='qa',status='RUNNING',include_results=False):
            if (job['lease_until'] is not None and job['lease_until'] <= now
                    and native_qa_requires_review(job,root)):
                uncertain.append((job['job_id'],job['attempt_no'],job['owner_token']))
    return jobs.recover_expired(scope=scope,uncertain_attempts=uncertain)


def reconcile(publish):
    jobs = Jobs(os.environ['RSI_SCHEDULER_DB'])
    scope = _approved_scope(jobs)
    if scope is None:
        return {'recovered': 0, 'outbox': {'published': [], 'failed': []}}
    recovered = recover_interrupted_jobs(jobs,scope)
    ensure_controls(jobs)
    return {'recovered':recovered,'outbox':publish_available(jobs,publish,capacity)}

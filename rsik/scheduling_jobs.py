"""Durable, lease-fenced jobs and outbox in the existing EventLog database.

Broker delivery is at least once. A durable provider intent is deliberately
at most once: an interrupted dispatch must be reconciled, never blindly resent.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from collections.abc import Mapping
from datetime import datetime, timezone
import json
import time
import uuid

from .events import EventLog, canonical, digest


QUEUES = ('rsi.generate', 'rsi.grade', 'rsi.control')
SCHEDULE_SCOPE = ('experiment_id', 'round_id', 'stage')


def _scope_sql(scope):
    if not scope:
        return '', ()
    return (' AND ' + ' AND '.join(f"json_extract(identity_json, '$.{key}')=?"
                                 for key in SCHEDULE_SCOPE),
            tuple(scope[key] for key in SCHEDULE_SCOPE))


def queue_for(kind):
    return 'rsi.generate' if kind in {'generate', 'propose', 'qa', 'role'} else (
        'rsi.grade' if kind in {'grade', 'judge'} else 'rsi.control')


class LostLease(RuntimeError):
    pass


class Jobs:
    def __init__(self, path, *, clock=time.time):
        self.store = path if isinstance(path, EventLog) else EventLog(path)
        self.path = self.store.path
        self.clock = clock
        with self.connection(write=True) as cx:
            cx.executescript('''
                CREATE TABLE IF NOT EXISTS scheduling_jobs(
                    job_id TEXT PRIMARY KEY, kind TEXT NOT NULL, queue TEXT NOT NULL,
                    identity_json TEXT NOT NULL, input_json TEXT NOT NULL,
                    status TEXT NOT NULL, attempt_no INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL, not_before REAL NOT NULL,
                    owner_token TEXT, lease_until REAL, output_json TEXT,
                    failure_reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    publish_token TEXT, publish_lease_until REAL, next_publish_at REAL NOT NULL DEFAULT 0,
                    publish_count INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS scheduling_jobs_ready
                    ON scheduling_jobs(status,not_before,next_publish_at);
                CREATE TABLE IF NOT EXISTS scheduling_attempts(
                    job_id TEXT NOT NULL, attempt_no INTEGER NOT NULL, owner_token TEXT NOT NULL,
                    started_at REAL NOT NULL, finished_at REAL, status TEXT NOT NULL,
                    failure_reason TEXT, PRIMARY KEY(job_id,attempt_no));
                CREATE TABLE IF NOT EXISTS scheduling_dispatches(
                    request_key TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                    request_json TEXT NOT NULL, owner_token TEXT NOT NULL,
                    status TEXT NOT NULL, receipt_json TEXT, usage_json TEXT,
                    created_at REAL NOT NULL, finished_at REAL);
                CREATE TABLE IF NOT EXISTS scheduling_owners(
                    experiment_id TEXT PRIMARY KEY, mode TEXT NOT NULL);
            ''')

    @contextmanager
    def connection(self, *, write=False):
        cx = self.store.connect()
        try:
            if write:
                cx.execute('BEGIN IMMEDIATE')
            yield cx
            if write:
                cx.commit()
        finally:
            if cx.in_transaction:
                cx.rollback()
            cx.close()

    def transaction(self):
        return self.connection(write=True)

    def plan_scope(self, plan_sha):
        with self.connection() as cx:
            if not cx.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rsi_schedule_plans'").fetchone():
                return None
            rows = cx.execute('SELECT experiment_id,round_id,stage FROM rsi_schedule_plans WHERE plan_sha=?',
                              (plan_sha,)).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def claim_scheduler(self, experiment_id, mode, cx=None):
        if not experiment_id or not mode:
            raise ValueError('experiment_id and mode are required')
        if cx is None:
            with self.transaction() as conn:
                return self.claim_scheduler(experiment_id, mode, cx=conn)
        old = cx.execute('SELECT mode FROM scheduling_owners WHERE experiment_id=?', (experiment_id,)).fetchone()
        if old and old['mode'] != mode:
            raise RuntimeError('SCHEDULER_OWNER_CONFLICT')
        cx.execute('INSERT OR IGNORE INTO scheduling_owners VALUES (?,?)', (experiment_id, mode))
        return mode

    def _event(self, cx, key, event_type, payload):
        actor, evidence = 'scheduling', []
        request_hash = digest({'event_type': event_type, 'payload': payload, 'actor': actor,
                               'evidence_hashes': evidence})
        old = cx.execute('SELECT request_hash FROM events WHERE idempotency_key=?', (key,)).fetchone()
        if old:
            if old['request_hash'] != request_hash:
                raise RuntimeError('IDEMPOTENCY_CONFLICT')
            return
        last = cx.execute('SELECT sequence,event_hash FROM events ORDER BY sequence DESC LIMIT 1').fetchone()
        event = {'schema_version': 'rsi-event/v2.2', 'event_id': digest({'key': key, 'request_hash': request_hash}),
                 'idempotency_key': key, 'sequence': last['sequence']+1 if last else 1,
                 'event_type': event_type, 'occurred_at': datetime.now(timezone.utc).isoformat(),
                 'actor': actor, 'evidence_hashes': evidence, 'payload': payload,
                 'previous_event_hash': last['event_hash'] if last else '0'*64}
        event['event_hash'] = digest(event)
        cx.execute('INSERT INTO events VALUES (?,?,?,?,?)',
                   (event['sequence'], key, request_hash, canonical(event).decode(), event['event_hash']))

    @staticmethod
    def _decode(row):
        if row is None:
            return None
        result = dict(row)
        result['state'] = row['status']
        result['identity'] = json.loads(row['identity_json'])
        result['payload'] = json.loads(row['input_json'])
        result['result'] = json.loads(row['output_json']) if row['output_json'] else None
        return result

    def enqueue(self, kind, identity, payload, *, not_before=0, max_attempts=3, cx=None):
        if not isinstance(identity, Mapping) or not identity or not kind or max_attempts < 1:
            raise ValueError('invalid job identity or attempt bound')
        identity = dict(identity)
        if cx is None:
            with self.connection(write=True) as conn:
                return self.enqueue(kind, identity, payload, not_before=not_before,
                                    max_attempts=max_attempts, cx=conn)
        job_id = digest({'schema': 'rsi-scheduled-job/v1', 'kind': kind, 'identity': identity})
        encoded = canonical(payload).decode()
        existing = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (job_id,)).fetchone()
        if existing:
            if existing['input_json'] != encoded or existing['max_attempts'] != max_attempts:
                raise ValueError('job identity conflicts with immutable input')
            return job_id
        stamp = self.clock()
        cx.execute('INSERT INTO scheduling_jobs(job_id,kind,queue,identity_json,input_json,status,'
                   'max_attempts,not_before,created_at,updated_at) VALUES (?,?,?,?,?,\'READY\',?,?,?,?)',
                   (job_id, kind, queue_for(kind), canonical(identity).decode(), encoded,
                    max_attempts, not_before, stamp, stamp))
        self._event(cx, f'job:{job_id}:enqueued', 'QA_JOB_ENQUEUED',
                    {'job_id': job_id, 'kind': kind, 'identity': identity})
        return job_id

    def get(self, job_id, *, cx=None):
        with self.connection() if cx is None else nullcontext(cx) as connection:
            return self._decode(connection.execute('SELECT * FROM scheduling_jobs WHERE job_id=?',
                                                   (job_id,)).fetchone())

    def get_many(self, job_ids):
        """Decode known jobs in one bounded, consistent read snapshot."""
        ids = tuple(dict.fromkeys(job_ids))
        if not ids:
            return {}
        result = {}
        with self.connection() as cx:
            cx.execute('PRAGMA query_only=ON')
            cx.execute('BEGIN')
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                placeholders = ','.join('?' for _ in batch)
                for row in cx.execute(
                        f'SELECT * FROM scheduling_jobs WHERE job_id IN ({placeholders})', batch):
                    result[row['job_id']] = self._decode(row)
        return result

    def list(self, experiment_id=None, *, status=None, state=None, kind=None, identity=None,
             include_results=True, scope=None):
        status = status or state
        columns = '*' if include_results else (
            'job_id,kind,queue,identity_json,input_json,status,attempt_no,max_attempts,not_before,'
            'owner_token,lease_until,NULL AS output_json,failure_reason,created_at,updated_at,'
            'publish_token,publish_lease_until,next_publish_at,publish_count')
        scope_sql, scope_args = _scope_sql(scope)
        with self.connection() as cx:
            rows = [self._decode(row) for row in cx.execute(
                f'SELECT {columns} FROM scheduling_jobs WHERE 1=1' + scope_sql + ' ORDER BY created_at,job_id',
                scope_args)]
        return [row for row in rows if (status is None or row['status'] == status)
                and (experiment_id is None or row['identity'].get('experiment_id') == experiment_id)
                and (kind is None or row['kind'] == kind)
                and (identity is None or all(row['identity'].get(key) == value for key, value in identity.items()))]

    def _owned(self, cx, job_id, owner_token):
        row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=? AND status=\'RUNNING\' '
                         'AND owner_token=? AND lease_until>?', (job_id, owner_token, self.clock())).fetchone()
        if row is None:
            raise LostLease(job_id)
        return row

    def claim(self, job_id, worker_id=None, *, lease_seconds=120, admission=None, scope=None):
        if lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive')
        scope_sql, scope_args = _scope_sql(scope)
        with self.connection(write=True) as cx:
            row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?' + scope_sql,
                             (job_id, *scope_args)).fetchone()
            if row is None:
                return None
            stamp = self.clock()
            if row['status'] == 'RUNNING' and row['lease_until'] <= stamp:
                self._recover(cx, row, stamp)
                row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (job_id,)).fetchone()
            if row['status'] != 'READY' or row['not_before'] > stamp:
                return None
            if admission is not None:
                # BEGIN IMMEDIATE serializes count/admit/claim across processes.
                # Count all RUNNING rows conservatively, including expired leases
                # until recovery has established that they can safely be released.
                running = cx.execute("SELECT COUNT(*) FROM scheduling_jobs WHERE queue=? AND status='RUNNING'" + scope_sql,
                                     (row['queue'], *scope_args)).fetchone()[0]
                if not admission(row['queue'], running + 1):
                    return None
            token = f'{worker_id or "worker"}:{uuid.uuid4().hex}'
            cx.execute('UPDATE scheduling_jobs SET status=\'RUNNING\',owner_token=?,lease_until=?,'
                       'attempt_no=attempt_no+1,publish_token=NULL,publish_lease_until=NULL,updated_at=? WHERE job_id=?',
                       (token, stamp + lease_seconds, stamp, job_id))
            cx.execute('INSERT INTO scheduling_attempts VALUES (?,?,?,?,NULL,\'RUNNING\',NULL)',
                       (job_id, row['attempt_no'] + 1, token, stamp))
            self._event(cx, f'job:{job_id}:claim:{row["attempt_no"]+1}', 'QA_JOB_CLAIMED',
                        {'job_id': job_id, 'owner_token': token, 'attempt_no': row['attempt_no']+1})
            return self._decode(cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (job_id,)).fetchone())

    def heartbeat(self, job_id, owner_token, *, lease_seconds=120):
        if lease_seconds <= 0:
            raise ValueError('lease_seconds must be positive')
        with self.connection(write=True) as cx:
            stamp = self.clock()
            return cx.execute('UPDATE scheduling_jobs SET lease_until=?,updated_at=? WHERE job_id=? '
                              'AND status=\'RUNNING\' AND owner_token=? AND lease_until>?',
                              (stamp + lease_seconds, stamp, job_id, owner_token, stamp)).rowcount == 1

    def complete(self, job_id, owner_token, result, *, successors=(), project=None):
        with self.connection(write=True) as cx:
            self._owned(cx, job_id, owner_token)
            if cx.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND status IN '
                          '(\'DISPATCHING\',\'UNKNOWN\')', (job_id,)).fetchone():
                raise RuntimeError('PROVIDER_DISPATCH_UNRESOLVED')
            if project:
                project(cx)
            following = [self.enqueue(cx=cx, **spec) for spec in successors]
            self._owned(cx, job_id, owner_token)
            self._finish(cx, job_id, owner_token, 'DONE', result=result)
            return following

    def complete_terminal_local_judge(self, job_id, result, *, terminal_recovery, request, scope):
        """Complete a new local attempt without reopening terminal provider work."""
        if (not isinstance(terminal_recovery, Mapping)
                or set(terminal_recovery) != {'status', 'attempt_no', 'failure_reason'}
                or type(terminal_recovery['attempt_no']) is not int
                or terminal_recovery['attempt_no'] < 1
                or (terminal_recovery['status'], terminal_recovery['failure_reason']) not in {
                    ('UNKNOWN', 'UnknownProvider'), ('FAILED', 'RetryBeforeDispatch')}):
            raise ValueError('Expected an exact eligible terminal Judge lifecycle')
        if not scope or set(scope) != set(SCHEDULE_SCOPE):
            raise ValueError('Exact native Judge scope required')
        scope_sql, scope_args = _scope_sql(scope)
        with self.connection(write=True) as cx:
            row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?' + scope_sql,
                             (job_id, *scope_args)).fetchone()
            if (row is None or row['kind'] != 'judge'
                    or any(row[key] != value for key, value in terminal_recovery.items())
                    or row['output_json'] is not None or row['owner_token'] is not None
                    or row['lease_until'] is not None):
                raise ValueError('Terminal Judge lifecycle is stale or ineligible')
            if cx.execute("SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND status IN "
                          "('DISPATCHING','UNKNOWN')", (job_id,)).fetchone():
                raise ValueError('Unresolved native dispatch prevents local Judge completion')
            for dispatch in cx.execute('SELECT receipt_json FROM scheduling_dispatches '
                                       'WHERE job_id=? AND receipt_json IS NOT NULL', (job_id,)):
                receipt = json.loads(dispatch['receipt_json'])
                if (isinstance(receipt, Mapping) and receipt.get('status') == 'SCORED'
                        and isinstance(receipt.get('verdict'), Mapping)
                        and receipt['verdict'].get('answer_grade') in {
                            'COMPLETE_CORRECT', 'CORE_ONLY', 'INCORRECT'}):
                    raise ValueError('Existing provider Judge grade cannot be replaced')
            identity, payload = json.loads(row['identity_json']), json.loads(row['input_json'])
            if (request.get('job_id') != job_id or request.get('identity') != identity
                    or request.get('binding') != payload.get('binding')
                    or request.get('qa_job_id') != payload.get('qa_job_id')
                    or request.get('plan_sha256') != payload.get('live_plan_sha256')
                    or result.get('evidence_mode') != 'CODEX_LOCAL_JUDGE'
                    or result.get('binding') != payload.get('binding')):
                raise ValueError('Local Judge input differs from retained immutable input')
            old_state = {key: row[key] for key in (
                'status', 'attempt_no', 'failure_reason', 'max_attempts', 'output_json',
                'owner_token', 'lease_until')}
            proof = {'job_id': job_id, 'old_state': old_state, 'identity': identity,
                     'payload': payload, 'request': request, 'result': result}
            stamp, attempt_no = self.clock(), row['attempt_no'] + 1
            token = 'CODEX_LOCAL_JUDGE:' + uuid.uuid4().hex
            changed = cx.execute(
                "UPDATE scheduling_jobs SET status='RUNNING',owner_token=?,lease_until=?,"
                'attempt_no=?,max_attempts=MAX(max_attempts,?),publish_token=NULL,'
                'publish_lease_until=NULL,updated_at=? WHERE job_id=? AND kind=\'judge\' '
                'AND status=? AND attempt_no=? AND failure_reason=? AND output_json IS NULL '
                'AND owner_token IS NULL AND lease_until IS NULL',
                (token, stamp + 120, attempt_no, attempt_no, stamp, job_id,
                 terminal_recovery['status'], terminal_recovery['attempt_no'],
                 terminal_recovery['failure_reason'])).rowcount
            if changed != 1:
                raise ValueError('Terminal Judge lifecycle changed during completion')
            cx.execute("INSERT INTO scheduling_attempts VALUES (?,?,?,?,NULL,'RUNNING',NULL)",
                       (job_id, attempt_no, token, stamp))
            self._event(cx, f'job:{job_id}:claim:{attempt_no}', 'QA_JOB_CLAIMED',
                        {'job_id': job_id, 'owner_token': token, 'attempt_no': attempt_no})
            self._event(cx, f'job:{job_id}:local-judge-recovery:{attempt_no}',
                        'QA_JUDGE_TERMINAL_LOCAL_COMPLETED',
                        {'job_id': job_id, 'attempt_no': attempt_no, 'old_state': old_state,
                         'proof_sha256': digest(proof)})
            self._finish(cx, job_id, token, 'DONE', result=result)

    def _finish(self, cx, job_id, owner_token, status, *, result=None, reason=None, delay=0):
        stamp = self.clock()
        cx.execute('UPDATE scheduling_jobs SET status=?,output_json=?,failure_reason=?,owner_token=NULL,'
                   'lease_until=NULL,not_before=?,next_publish_at=0,updated_at=? WHERE job_id=?',
                   (status, canonical(result).decode() if result is not None else None, reason,
                    stamp + max(0, delay), stamp, job_id))
        cx.execute('UPDATE scheduling_attempts SET status=?,finished_at=?,failure_reason=? WHERE '
                   'job_id=? AND owner_token=? AND status=\'RUNNING\'', (status, stamp, reason, job_id, owner_token))
        self._event(cx, f'job:{job_id}:finish:{owner_token}', 'QA_JOB_'+status,
                    {'job_id': job_id, 'state': status, 'reason': reason, 'result': result})

    def fail(self, job_id, owner_token, reason, *, retryable=False, retry=None, delay=5, force_unknown=False):
        with self.connection(write=True) as cx:
            row = self._owned(cx, job_id, owner_token)
            pending = cx.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND status '
                                 'IN (\'DISPATCHING\',\'UNKNOWN\')', (job_id,)).fetchone()
            status = 'UNKNOWN' if pending or force_unknown else ('READY' if (retryable if retry is None else retry)
                     and row['attempt_no'] < row['max_attempts'] else 'FAILED')
            if pending:
                cx.execute('UPDATE scheduling_dispatches SET status=\'UNKNOWN\' WHERE job_id=? '
                           'AND status=\'DISPATCHING\'', (job_id,))
            self._finish(cx, job_id, owner_token, status, reason=str(reason), delay=delay)
            return status

    def reconcile_terminal(self, job_id, attempt_no, proof_sha256, *, result=None, successors=(),
                           confirmed_owner_expiry=False, cx=None):
        """Project a verified prior QA receipt, optionally closing an expired owner.

        Owner expiry never grants a new attempt or permission to resend a request.
        A supplied connection keeps grouped projections in the caller's transaction.
        """
        if not isinstance(proof_sha256, str) or len(proof_sha256) != 64:
            raise ValueError('Verified receipt SHA-256 required')
        with self.connection(write=True) if cx is None else nullcontext(cx) as cx:
            row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (job_id,)).fetchone()
            expired_owner = (confirmed_owner_expiry and row is not None and row['status'] == 'RUNNING'
                             and row['lease_until'] is not None and row['lease_until'] <= self.clock()
                             and result is not None)
            if (row is None or (row['status'] != 'UNKNOWN' and not expired_owner) or row['kind'] != 'qa'
                    or row['attempt_no'] != attempt_no):
                raise ValueError('QA attempt is no longer eligible for reconciliation')
            if result is None and row['attempt_no'] >= row['max_attempts']:
                raise ValueError('The QA retry allowance is exhausted')
            if cx.execute("SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND status IN ('DISPATCHING','UNKNOWN')",
                          (job_id,)).fetchone():
                raise ValueError('Unresolved native dispatch prevents reconciliation')
            if expired_owner:
                self._finish(cx, job_id, row['owner_token'], 'UNKNOWN', reason='OWNER_EXPIRED')
            status = 'DONE' if result is not None else 'READY'
            stamp = self.clock()
            cx.execute('UPDATE scheduling_jobs SET status=?, output_json=?, failure_reason=NULL, '
                       'not_before=?, next_publish_at=0, updated_at=? WHERE job_id=?',
                       (status, canonical(result).decode() if result is not None else None,
                        stamp, stamp, job_id))
            self._event(cx, f'job:{job_id}:reconcile:{attempt_no}', 'QA_JOB_RECONCILED',
                        {'job_id': job_id, 'attempt_no': attempt_no, 'state': status,
                         'proof_sha256': proof_sha256, 'result': result})
            for successor in successors:
                self.enqueue(cx=cx, **successor)

    def retry_repaired_judge(self, job_id, attempt_no, proof_sha256, *, confirmed_owner_expiry=False):
        """Reopen one corrected Judge task whose prior attempts never dispatched."""
        allowed = {'RetryBeforeDispatch'}
        if confirmed_owner_expiry:
            allowed.add('OWNER_EXPIRED')
        with self.connection(write=True) as cx:
            row = cx.execute('SELECT * FROM scheduling_jobs WHERE job_id=?', (job_id,)).fetchone()
            if (row is None or row['kind'] != 'judge' or row['status'] != 'FAILED'
                    or row['attempt_no'] != attempt_no or row['failure_reason'] not in allowed
                    or cx.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=?', (job_id,)).fetchone()):
                raise ValueError('Repaired Judge does not have a verified no-send history')
            stamp = self.clock()
            cx.execute("UPDATE scheduling_jobs SET status='READY', max_attempts=?, failure_reason=NULL, "
                       "not_before=?, next_publish_at=0, updated_at=? WHERE job_id=?",
                       (attempt_no+3, stamp, stamp, job_id))
            self._event(cx, f'job:{job_id}:repair:{attempt_no}', 'QA_JUDGE_BINDING_REPAIRED',
                        {'job_id':job_id, 'attempt_no':attempt_no, 'proof_sha256':proof_sha256})

    def _recover(self, cx, row, stamp, *, uncertain=False):
        pending = cx.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND status '
                             'IN (\'DISPATCHING\',\'UNKNOWN\')', (row['job_id'],)).fetchone()
        status = 'UNKNOWN' if pending or uncertain else ('READY' if row['attempt_no'] < row['max_attempts'] else 'FAILED')
        cx.execute('UPDATE scheduling_dispatches SET status=\'UNKNOWN\' WHERE job_id=? '
                   'AND status=\'DISPATCHING\'', (row['job_id'],))
        reason = 'NATIVE_PRIOR_LAUNCH_UNSETTLED' if uncertain else 'OWNER_EXPIRED'
        self._finish(cx, row['job_id'], row['owner_token'], status, reason=reason)

    def recover_expired(self, *, limit=100, scope=None, uncertain_attempts=(), kind=None):
        """Recover expired owners, fencing exact externally inspected native attempts."""
        uncertain_attempts = set(uncertain_attempts)
        scope_sql, scope_args = _scope_sql(scope)
        if kind is not None:
            if not isinstance(kind, str) or not kind:
                raise ValueError("Explicit nonempty job kind required")
            scope_sql += " AND kind=?"
            scope_args = (*scope_args, kind)
        with self.connection(write=True) as cx:
            rows = cx.execute('SELECT * FROM scheduling_jobs WHERE status=\'RUNNING\' AND lease_until<=? '
                              + scope_sql + ' ORDER BY lease_until LIMIT ?',
                              (self.clock(), *scope_args, limit)).fetchall()
            for row in rows:
                uncertain = (row['job_id'], row['attempt_no'], row['owner_token']) in uncertain_attempts
                self._recover(cx, row, self.clock(), uncertain=uncertain)
            return len(rows)

    def publish_ready(self, send, *, limit=16, lease_seconds=30, republish_seconds=60,
                      queue_windows=None, window=32, grade_backlog_limit=32, allowed_queues=None, scope=None,
                      kind=None):
        if min(limit, window, lease_seconds, republish_seconds, grade_backlog_limit) <= 0:
            raise ValueError('publisher bounds must be positive')
        stamp = self.clock()
        claimed = []
        queue_windows = queue_windows or dict.fromkeys(QUEUES, window)
        scope_sql, scope_args = _scope_sql(scope)
        if kind is not None:
            if not isinstance(kind, str) or not kind:
                raise ValueError("Explicit nonempty job kind required")
            scope_sql += " AND kind=?"
            scope_args = (*scope_args, kind)
        with self.connection(write=True) as cx:
            active = {queue: cx.execute('SELECT COUNT(*) FROM scheduling_jobs WHERE queue=? '
                      'AND (status=\'RUNNING\' OR (status=\'READY\' AND '
                      '(publish_lease_until>? OR next_publish_at>?)))' + scope_sql,
                      (queue, stamp, stamp, *scope_args)).fetchone()[0]
                      for queue in QUEUES}
            grade_backlog = cx.execute('SELECT COUNT(*) FROM scheduling_jobs WHERE queue=\'rsi.grade\' '
                                       'AND status IN (\'READY\',\'RUNNING\')' + scope_sql, scope_args).fetchone()[0]
            for queue in ('rsi.grade', 'rsi.control', 'rsi.generate'):
                if allowed_queues is not None and queue not in allowed_queues:
                    continue
                capacity = min(limit-len(claimed), max(0, window-sum(active.values())),
                               max(0, queue_windows.get(queue, 0)-active[queue]))
                if queue == 'rsi.generate' and grade_backlog >= grade_backlog_limit:
                    continue
                rows = cx.execute('SELECT job_id FROM scheduling_jobs WHERE status=\'READY\' '
                                  'AND queue=? AND not_before<=? AND next_publish_at<=? AND '
                                  '(publish_lease_until IS NULL OR publish_lease_until<=?) '
                                  + scope_sql + ' ORDER BY created_at,job_id LIMIT ?',
                                  (queue, stamp, stamp, stamp, *scope_args, capacity)).fetchall()
                for row in rows:
                    token = uuid.uuid4().hex
                    cx.execute('UPDATE scheduling_jobs SET publish_token=?,publish_lease_until=? WHERE job_id=?',
                               (token, stamp+lease_seconds, row['job_id']))
                    claimed.append((row['job_id'], queue, token))
                active[queue] += len(rows)
        delivered, failed = [], []
        for job_id, queue, token in claimed:
            try:
                send(job_id, queue)
            except Exception as exc:
                failed.append({'job_id': job_id, 'reason': f'{type(exc).__name__}: {exc}'})
                sent = False
            else:
                delivered.append(job_id)
                sent = True
            with self.connection(write=True) as cx:
                cx.execute('UPDATE scheduling_jobs SET publish_token=NULL,publish_lease_until=NULL,'
                           'next_publish_at=?,publish_count=publish_count+? WHERE job_id=? AND publish_token=? '
                           'AND publish_lease_until>?',
                           (self.clock()+republish_seconds, int(sent), job_id, token, self.clock()))
        return {'published': delivered, 'failed': failed}

    publish_ready_jobs = publish_ready

    @staticmethod
    def _dispatch_decode(row):
        if row is None:
            return None
        value = dict(row)
        for name in ('request', 'receipt', 'usage'):
            value[name] = json.loads(row[name+'_json']) if row[name+'_json'] else None
        return value

    def get_dispatch(self, request_key):
        with self.connection() as cx:
            return self._dispatch_decode(cx.execute('SELECT * FROM scheduling_dispatches WHERE request_key=?',
                                                    (request_key,)).fetchone())

    def dispatch_intent(self, job_id, owner_token, request_key, request):
        """Return a new intent only once; None means transport must not be repeated."""
        if not request_key:
            raise ValueError('request_key is required')
        with self.connection(write=True) as cx:
            self._owned(cx, job_id, owner_token)
            encoded = canonical(request).decode()
            old = cx.execute('SELECT * FROM scheduling_dispatches WHERE request_key=?', (request_key,)).fetchone()
            if old:
                if old['job_id'] != job_id or old['request_json'] != encoded:
                    raise ValueError('provider request identity conflict')
                return None
            cx.execute('INSERT INTO scheduling_dispatches VALUES (?,?,?,?,\'DISPATCHING\',NULL,NULL,?,NULL)',
                       (request_key, job_id, encoded, owner_token, self.clock()))
            return self._dispatch_decode(cx.execute('SELECT * FROM scheduling_dispatches WHERE request_key=?',
                                                    (request_key,)).fetchone())

    def record_dispatch_receipt(self, job_id, owner_token, request_key, receipt, usage=None):
        with self.connection(write=True) as cx:
            self._owned(cx, job_id, owner_token)
            row = cx.execute('SELECT * FROM scheduling_dispatches WHERE request_key=? AND job_id=?',
                             (request_key, job_id)).fetchone()
            if row is None:
                raise ValueError('provider intent missing')
            encoded, encoded_usage = canonical(receipt).decode(), canonical(usage).decode()
            provider_id = receipt.get('provider_request_id') if isinstance(receipt, Mapping) else None
            if provider_id:
                for other in cx.execute('SELECT receipt_json,usage_json FROM scheduling_dispatches '
                                        'WHERE receipt_json IS NOT NULL AND request_key<>?', (request_key,)):
                    other_receipt = json.loads(other['receipt_json'])
                    if (isinstance(other_receipt, dict) and other_receipt.get('provider_request_id') == provider_id
                            and other['usage_json'] != encoded_usage):
                        raise ValueError('PROVIDER_USAGE_CONFLICT')
            if row['receipt_json']:
                if (row['receipt_json'], row['usage_json']) != (encoded, encoded_usage):
                    raise ValueError('provider receipt conflicts with immutable receipt')
            else:
                cx.execute('UPDATE scheduling_dispatches SET status=\'COMPLETED\',receipt_json=?,usage_json=?,'
                           'finished_at=? WHERE request_key=?', (encoded, encoded_usage, self.clock(), request_key))
            return self._dispatch_decode(cx.execute('SELECT * FROM scheduling_dispatches WHERE request_key=?',
                                                    (request_key,)).fetchone())

    def usage_summary(self):
        """Project original provider usage once per provider identity, without estimates.

        request_count counts durable business intents; settled_request_count counts
        distinct provider receipts (falling back to request_key when no provider ID
        exists). Missing usage is separate from unresolved dispatches.
        """
        with self.connection() as cx:
            rows = [self._dispatch_decode(row) for row in cx.execute('SELECT * FROM scheduling_dispatches')]
        settled, identities = {}, {}
        unknown = 0
        for row in rows:
            if row['status'] != 'COMPLETED':
                unknown += 1
                continue
            receipt = row['receipt']
            provider_id = receipt.get('provider_request_id') if isinstance(receipt, dict) else None
            key = ('provider', provider_id) if provider_id else ('request', row['request_key'])
            if key in settled and canonical(settled[key]) != canonical(row['usage']):
                raise ValueError('PROVIDER_USAGE_CONFLICT')
            settled[key] = row['usage']
            if provider_id:
                identities[provider_id] = row['usage']
        totals = {}
        for usage in settled.values():
            if isinstance(usage, dict):
                for name, value in usage.items():
                    if type(value) in (int, float):
                        totals[name] = totals.get(name, 0) + value
        return {'request_count': len(rows), 'settled_request_count': len(settled),
                'unknown_request_count': unknown,
                'usage_missing_count': sum(value is None for value in settled.values()),
                'usage_by_provider_request_id': identities,
                'duplicate_receipt_count': len(rows)-unknown-len(settled), 'totals': totals}

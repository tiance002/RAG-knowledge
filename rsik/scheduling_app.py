"""Independent RSI transport. SQLite owns jobs and outcomes; Redis carries IDs only.

Deployment must explicitly attest to a checked broker namespace. This module never
imports the document Celery application or registers its queues, tasks or signals.
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

from celery import Celery, bootsteps
from kombu import Queue


QUEUES = ("rsi.generate", "rsi.grade", "rsi.control")
EXECUTE_TASK = "rsik.scheduler.execute"
RECONCILE_TASK = "rsik.scheduler.reconcile"


def broker_settings(environ=None):
    """Fail closed unless a checked, isolated Redis namespace is explicit."""
    env = os.environ if environ is None else environ
    url = env.get("RSI_BROKER_URL", "")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"redis", "rediss"} or not parsed.hostname
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/\d+", parsed.path)):
        raise ValueError("RSI_BROKER_URL requires an explicit Redis database")
    prefix = env.get("RSI_BROKER_KEY_PREFIX", "")
    if prefix and not re.fullmatch(r"(?:rsi|rsik)[.:][A-Za-z0-9_.:-]+[.:]", prefix):
        raise ValueError("RSI_BROKER_KEY_PREFIX must be an explicit rsi/rsik namespace")
    if int(parsed.path[1:]) == 0 and not prefix:
        raise ValueError("RSI requires a dedicated Redis database or key prefix")
    if env.get("RSI_BROKER_NAMESPACE_VERIFIED") != "1":
        raise ValueError("Verify namespace separation, then set RSI_BROKER_NAMESPACE_VERIFIED=1")
    visibility = int(env.get("RSI_VISIBILITY_TIMEOUT", "900"))
    interval = float(env.get("RSI_RECONCILE_SECONDS", "15"))
    if visibility < 60 or not 0 < interval <= 3600:
        raise ValueError("Invalid RSI broker visibility or reconciliation interval")
    return url, prefix, visibility, interval


def validate_worker(worker):
    queues = set(worker.app.amqp.queues.consume_from)
    if not queues or not queues.issubset(QUEUES):
        raise ValueError("RSI workers may consume only explicit rsi.* scheduler queues")
    pool_module = getattr(worker.pool_cls, "__module__", "")
    if pool_module != "celery.concurrency.solo" or worker.concurrency != 1:
        raise ValueError("RSI workers require --pool=solo --concurrency=1")


class SchedulerWorkerGuard(bootsteps.StartStopStep):
    """Bootstep exceptions abort startup; signal receiver errors can be swallowed."""

    def __init__(self, worker, **kwargs):
        validate_worker(worker)
        super().__init__(worker, **kwargs)


def create_app(environ=None):
    url, prefix, visibility, interval = broker_settings(environ)
    application = Celery("rsik.scheduler", broker=url, backend=None)
    application.conf.update(
        task_queues=tuple(Queue(queue) for queue in QUEUES),
        task_create_missing_queues=False,
        task_default_queue="rsi.control",
        task_routes={RECONCILE_TASK: {"queue": "rsi.control"}},
        task_serializer="json", accept_content=["json"], result_serializer="json",
        task_ignore_result=True, task_store_errors_even_if_ignored=False,
        worker_prefetch_multiplier=1, task_acks_late=True,
        task_reject_on_worker_lost=True, task_publish_retry=False,
        broker_connection_timeout=3, broker_connection_retry_on_startup=True,
        broker_transport_options={
            "visibility_timeout": visibility, "global_keyprefix": prefix,
            "socket_timeout": 3, "socket_connect_timeout": 3,
            "retry_on_timeout": False,
        },
        beat_schedule={"rsik-durable-outbox": {
            "task": RECONCILE_TASK, "schedule": interval,
            # Periodic wakeups are replaceable: discard stale ready messages
            # before they rescan SQLite and delay durable control jobs. Redis
            # does not remove ready messages on expiry; Celery skips them when
            # consumed. The next tick still recovers the durable outbox/leases.
            "options": {"queue": "rsi.control", "expires": interval},
        }},
    )
    application.steps["worker"].add(SchedulerWorkerGuard)

    @application.task(bind=True, name=EXECUTE_TASK, ignore_result=True, shared=False)
    def execute(task, job_id):
        from . import scheduling_runtime
        if not isinstance(job_id, str) or not job_id or len(job_id) > 256:
            raise ValueError("A durable scheduler job ID is required")
        queue = (task.request.delivery_info or {}).get("routing_key")
        if queue not in QUEUES:
            raise ValueError("Unexpected scheduler delivery queue")
        worker_id = f"{task.request.hostname}:{task.request.id}"
        return scheduling_runtime.execute_job(job_id, queue, worker_id)

    @application.task(name=RECONCILE_TASK, ignore_result=True, shared=False)
    def reconcile():
        from . import scheduling_runtime
        return scheduling_runtime.reconcile(
            lambda job_id, queue: send_job(job_id, queue, application=application))

    return application


def send_job(job_id, queue, *, application=None):
    if queue not in QUEUES:
        raise ValueError("An explicit RSI scheduler queue is required")
    if not isinstance(job_id, str) or not job_id or len(job_id) > 256:
        raise ValueError("A durable scheduler job ID is required")
    application = application or get_app()
    return application.send_task(EXECUTE_TASK, args=[job_id], queue=queue,
                                 task_id=job_id, retry=False, ignore_result=True)


_app = None


def get_app():
    global _app
    if _app is None:
        _app = create_app()
    return _app


def __getattr__(name):
    # Supports `celery -A rsik.scheduling_app:app` without opening Redis at import.
    if name == "app":
        return get_app()
    raise AttributeError(name)

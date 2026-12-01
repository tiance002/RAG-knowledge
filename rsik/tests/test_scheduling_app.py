"""Transport boundaries with local Celery objects; no Redis or model calls."""
import sys
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from celery.worker.request import Request
from kombu import Message

from rsik.scheduling_app import (
    EXECUTE_TASK, QUEUES, RECONCILE_TASK, broker_settings, create_app,
    send_job, validate_worker,
)


def isolated_env(**overrides):
    return {"RSI_BROKER_URL": "redis://127.0.0.1:6379/12",
            "RSI_BROKER_NAMESPACE_VERIFIED": "1", **overrides}


class SchedulingAppTests(unittest.TestCase):
    def test_namespace_fails_closed(self):
        invalid = ({}, isolated_env(RSI_BROKER_NAMESPACE_VERIFIED="0"),
                   isolated_env(RSI_BROKER_URL="redis://127.0.0.1:6379/0"),
                   isolated_env(RSI_BROKER_KEY_PREFIX="document:"),
                   isolated_env(RSI_BROKER_URL="memory://"))
        for config in invalid:
            with self.subTest(config=config), self.assertRaises(ValueError):
                broker_settings(config)
        self.assertEqual(broker_settings(isolated_env())[1], "")
        prefixed = isolated_env(RSI_BROKER_URL="redis://127.0.0.1:6379/0",
                                RSI_BROKER_KEY_PREFIX="rsik:test:")
        self.assertEqual(broker_settings(prefixed)[1], "rsik:test:")

    def test_app_is_independent_and_beat_uses_control(self):
        app = create_app(isolated_env())
        self.assertEqual(set(app.amqp.queues), set(QUEUES))
        self.assertTrue(app.conf.task_ignore_result)
        self.assertFalse(app.conf.task_create_missing_queues)
        self.assertIsNone(app.conf.result_backend)
        schedule = app.conf.beat_schedule["rsik-durable-outbox"]
        self.assertEqual(schedule["task"], RECONCILE_TASK)
        self.assertEqual(schedule["options"], {"queue": "rsi.control", "expires": 15})

    def test_periodic_wakeups_expire_with_the_configured_interval(self):
        app = create_app(isolated_env(RSI_RECONCILE_SECONDS="30"))
        schedule = app.conf.beat_schedule["rsik-durable-outbox"]
        self.assertEqual(schedule["schedule"], 30)
        self.assertEqual(schedule["options"]["expires"], 30)
        self.assertIsNone(app.tasks[EXECUTE_TASK].expires)

    def test_reconcile_wakeup_still_delegates_recovery_and_publication(self):
        app = create_app(isolated_env(RSI_RECONCILE_SECONDS="30"))
        with patch("rsik.scheduling_runtime.reconcile") as reconcile, \
                patch.object(app, "send_task") as publish:
            reconcile.return_value = {"recovered": 1, "outbox": 1}
            self.assertEqual(app.tasks[RECONCILE_TASK].run(), {"recovered": 1, "outbox": 1})
            reconcile.assert_called_once()
            reconcile.call_args.args[0]("recovered-job", "rsi.control")
        publish.assert_called_once_with(
            EXECUTE_TASK, args=["recovered-job"], queue="rsi.control",
            task_id="recovered-job", retry=False, ignore_result=True)

    def test_worker_discards_stale_wakeup_before_scanning(self):
        app = create_app(isolated_env(RSI_RECONCILE_SECONDS="30"))
        message = app.amqp.create_task_message(
            "stale-reconcile-wakeup", RECONCILE_TASK,
            expires=datetime.now(timezone.utc) - timedelta(seconds=1))
        acknowledge = Mock()
        request = Request(
            Message(body=message.body, headers=message.headers,
                    properties=message.properties,
                    delivery_info={"routing_key": "rsi.control"}),
            app=app, decoded=True, on_ack=acknowledge)
        with patch("rsik.scheduling_runtime.reconcile") as reconcile:
            request.execute()
        reconcile.assert_not_called()
        acknowledge.assert_called_once()
        self.assertTrue(request.acknowledged)

    def test_publish_transports_only_job_id(self):
        app = Mock()
        send_job("job-123", "rsi.generate", application=app)
        app.send_task.assert_called_once_with(
            EXECUTE_TASK, args=["job-123"], queue="rsi.generate", task_id="job-123",
            retry=False, ignore_result=True)
        for queue in ("celery", "document.ingest", ""):
            with self.assertRaises(ValueError):
                send_job("job-123", queue, application=app)
        with self.assertRaises(ValueError):
            send_job({"payload": "not allowed"}, "rsi.generate", application=app)

    def test_worker_guard_rejects_document_queue_and_parallel_pool(self):
        worker = SimpleNamespace(
            app=SimpleNamespace(amqp=SimpleNamespace(queues=SimpleNamespace(consume_from={"rsi.generate": None}))),
            pool_cls=type("TaskPool", (), {"__module__": "celery.concurrency.solo"}), concurrency=1)
        validate_worker(worker)
        worker.app.amqp.queues.consume_from = {"document.ingest": None}
        with self.assertRaises(ValueError):
            validate_worker(worker)
        worker.app.amqp.queues.consume_from = {"rsi.generate": None}
        worker.concurrency = 2
        with self.assertRaises(ValueError):
            validate_worker(worker)

    def test_task_delegates_to_native_runtime_with_delivery_queue(self):
        app = create_app(isolated_env())
        runtime = ModuleType("rsik.scheduling_runtime")
        runtime.execute_job = Mock(return_value={"claimed": False})
        with patch("rsik.scheduling_runtime.execute_job", runtime.execute_job):
            task = app.tasks[EXECUTE_TASK]
            task.push_request(delivery_info={"routing_key": "rsi.grade"}, hostname="judge", id="delivery")
            try:
                self.assertEqual(task.run("job-123"), {"claimed": False})
            finally:
                task.pop_request()
        runtime.execute_job.assert_called_once_with("job-123", "rsi.grade", "judge:delivery")


if __name__ == "__main__":
    unittest.main()

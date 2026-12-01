"""Provider-free tests of CODE scheduling; evaluator substitution is explicit."""
import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from rsik.business_code_patch import RETRIEVAL_PATH
from rsik.scheduling_code_replay import FACTORY, SCHEMA, offline_code_factory, submit_code_plan
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import TaskContext, capacity, run_delivery, reconcile


class CodeSchedulingTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.parent = self.root / "parent"
        self.scratch = self.root / "scratch"
        self.scratch.mkdir()
        source = self.parent / RETRIEVAL_PATH
        source.parent.mkdir(parents=True)
        source.write_text("source bootstrap", encoding="utf-8")
        self.source = source
        self.env = patch.dict(os.environ, {
            "RSI_ADAPTER_FACTORY": FACTORY,
            "RSI_CODE_PARENT_ROOT": str(self.parent),
            "RSI_CODE_SCRATCH_ROOT": str(self.scratch),
            "RSI_APPROVED_LOCAL_PLAN_SHA256": "", "RSI_F5_LOCAL_RUN": "",
        })
        self.env.start()
        os.environ.pop("RSI_APPROVED_LOCAL_PLAN_SHA256", None)
        os.environ.pop("RSI_F5_LOCAL_RUN", None)
        self.addCleanup(self.env.stop)
        self.plan = {
            "schema_id": SCHEMA, "mode": "OFFLINE",
            "identity": dict(zip(("experiment_id", "round_id", "candidate_id", "stage", "qid", "repeat_id"),
                                 ("code", "r1", "candidate", "OFFLINE_CODE", "repair", "1"))),
            "parent": {"source_sha256": sha256(source.read_bytes()).hexdigest()},
        }
        for name, value in (("panel", []), ("proposal", {})):
            path = self.root / (name + ".json")
            path.write_text(json.dumps(value), encoding="utf-8")
            self.plan[name] = {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest()}
        self.db = self.root / "events.sqlite3"
        self.jobs = Jobs(self.db)
        os.environ["RSI_SCHEDULER_DB"] = str(self.db)

    def submit(self):
        return submit_code_plan(self.plan, self.db)

    def evaluate_stub(self, parent, work, panel, propose):
        self.assertEqual(Path(parent), self.parent)
        self.assertEqual(panel, [])
        self.assertEqual(propose({}), {})
        work.mkdir(exist_ok=False)
        result = {"status": "OFFLINE_VERIFIED", "provider_calls": 0,
                  "candidate_id": "replay-candidate", "candidate_sha256": "c" * 64}
        (work / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (work / "input.json").write_text("{}", encoding="utf-8")
        return result

    def delivery(self, job_id, queue="rsi.control"):
        return asyncio.run(run_delivery(self.jobs, job_id, queue, "test", offline_code_factory(),
                                        lambda queue, slots: True, lease_seconds=10))

    def test_real_handler_with_stub_evaluator_and_duplicate_delivery(self):
        job_id = self.submit()
        self.assertEqual(self.submit(), job_id)
        with patch("rsik.business_code_replay.evaluate_repair", side_effect=self.evaluate_stub) as evaluator:
            self.assertEqual(self.delivery(job_id), [job_id])
            self.assertEqual(self.delivery(job_id), [])
            evaluator.assert_called_once()
        job = self.jobs.get(job_id)
        self.assertEqual(job["status"], "DONE")
        receipt = job["result"]
        self.assertEqual(receipt["actual_model_calls"], 0)
        self.assertFalse(receipt["live_admission"])
        self.assertFalse(receipt["formal_parent_admitted"])
        path = Path(receipt["replay_result_path"])
        self.assertEqual(path.parent, self.scratch / job_id / "attempt-1")
        self.assertEqual(receipt["replay_result_sha256"], sha256(path.read_bytes()).hexdigest())
        self.assertEqual([row["kind"] for row in self.jobs.list()], ["code_replay"])
        self.assertEqual(self.jobs.usage_summary()["request_count"], 0)

    def test_wrong_queue_leaves_job_ready(self):
        job_id = self.submit()
        with patch("rsik.business_code_replay.evaluate_repair") as evaluator:
            self.assertEqual(self.delivery(job_id, "rsi.generate"), [])
            evaluator.assert_not_called()
        self.assertEqual(self.jobs.get(job_id)["status"], "READY")

    def test_material_drift_before_submission_and_before_delivery(self):
        original = Path(self.plan["proposal"]["path"]).read_bytes()
        Path(self.plan["proposal"]["path"]).write_text("{ }", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "MATERIAL_PIN_DRIFT"):
            self.submit()
        Path(self.plan["proposal"]["path"]).write_bytes(original)
        job_id = self.submit()
        Path(self.plan["panel"]["path"]).write_text("[ ]", encoding="utf-8")
        with patch("rsik.business_code_replay.evaluate_repair") as evaluator:
            self.delivery(job_id)
            evaluator.assert_not_called()
        self.assertEqual(self.jobs.get(job_id)["status"], "FAILED")

    def test_source_drift_blocks_submission_and_dispatch(self):
        self.source.write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SOURCE_PIN_DRIFT"):
            self.submit()
        self.source.write_text("source bootstrap", encoding="utf-8")
        job_id = self.submit()
        self.source.write_text("changed again", encoding="utf-8")
        with patch("rsik.business_code_replay.evaluate_repair") as evaluator:
            self.delivery(job_id)
            evaluator.assert_not_called()
        self.assertEqual(self.jobs.get(job_id)["status"], "FAILED")

    def test_live_scope_and_wrong_factory_cannot_submit_or_execute(self):
        job_id = self.submit()
        for variable, value in (("RSI_APPROVED_LOCAL_PLAN_SHA256", "a" * 64),
                                ("RSI_F5_LOCAL_RUN", str(self.root)),
                                ("RSI_ADAPTER_FACTORY", "rsik.scheduling_local_f5:local_factory")):
            with self.subTest(variable=variable), patch.dict(os.environ, {variable: value}):
                with self.assertRaisesRegex(ValueError, "AUTHORITY_REQUIRED"):
                    self.submit()
                with self.assertRaisesRegex(ValueError, "AUTHORITY_REQUIRED"):
                    offline_code_factory()
        self.assertEqual(self.jobs.get(job_id)["status"], "READY")

    def test_strict_schema_and_untrusted_roots_rejected(self):
        for name, value in (("schema_id", "other"), ("mode", "LOCAL_LIVE_F5"),
                            ("parent_root", str(self.parent))):
            with self.subTest(name=name):
                plan = deepcopy(self.plan)
                plan[name] = value
                with self.assertRaises(ValueError):
                    submit_code_plan(plan, self.db)
        self.plan["parent"]["replay"] = {"run": "../elsewhere", "result_sha256": "a" * 64,
                                            "input_sha256": "b" * 64}
        with self.assertRaisesRegex(ValueError, "PINNED_REPLAY_PARENT"):
            self.submit()

    def test_recovered_attempt_preserves_previous_artifacts(self):
        job_id = self.submit()
        old_jobs = Jobs(self.db, clock=lambda: 1)
        first = old_jobs.claim(job_id, "expired", lease_seconds=1)
        self.assertIsNotNone(first)
        old = self.scratch / job_id / "attempt-1"
        old.mkdir(parents=True)
        (old / "partial.json").write_text("first-attempt", encoding="utf-8")
        self.jobs.recover_expired()
        with patch("rsik.business_code_replay.evaluate_repair", side_effect=self.evaluate_stub):
            self.delivery(job_id)
        self.assertEqual(self.jobs.get(job_id)["result"]["attempt_no"], 2)
        self.assertEqual((old / "partial.json").read_text(), "first-attempt")
        self.assertTrue((self.scratch / job_id / "attempt-2" / "result.json").exists())

    def test_context_denies_provider_dispatch(self):
        job_id = self.submit()
        row = self.jobs.claim(job_id, "test")
        async def transport(_):
            self.fail("provider transport must never be called")
        with self.assertRaisesRegex(ValueError, "PROVIDER_CALL_DENIED"):
            asyncio.run(TaskContext(self.jobs, row).call_provider("request", {}, transport))
        self.assertEqual(self.jobs.usage_summary()["request_count"], 0)

    def test_descendant_uses_verified_parent_and_pinned_ancestor_api(self):
        prior = self.scratch / "prior" / "attempt-1"
        candidate = prior / "candidate"
        target = candidate / RETRIEVAL_PATH
        target.parent.mkdir(parents=True)
        target.write_text("candidate parent", encoding="utf-8")
        result_pin, input_pin = "a" * 64, "b" * 64
        self.plan["parent"] = {
            "source_sha256": sha256(target.read_bytes()).hexdigest(),
            "replay": {"run": "prior/attempt-1", "result_sha256": result_pin,
                       "input_sha256": input_pin}}
        def descendant(parent_run, work, panel, propose, **pins):
            self.assertEqual(parent_run, prior)
            self.assertEqual(pins, {"parent_result_sha256": result_pin, "parent_input_sha256": input_pin})
            return self.evaluate_stub(self.parent, work, panel, propose)
        with patch("rsik.business_code_replay.verify_replay_parent", create=True,
                   return_value=(candidate, "prior-id", [])) as verify:
            job_id = self.submit()
            with patch("rsik.business_code_replay.evaluate_descendant", create=True,
                       side_effect=descendant) as evaluator:
                self.delivery(job_id)
                evaluator.assert_called_once()
            self.assertEqual(verify.call_count, 2)
            verify.assert_called_with(prior, parent_result_sha256=result_pin, parent_input_sha256=input_pin)
        self.assertEqual(self.jobs.get(job_id)["status"], "DONE")

    def test_shared_ledger_foreign_control_and_expired_qa_are_untouched(self):
        job_id = self.submit()
        foreign_identity = {**self.plan["identity"], "qid": "foreign"}
        control_id = self.jobs.enqueue("control", foreign_identity, {"qa_ids": [], "judge_ids": {}})
        qa_id = self.jobs.enqueue("qa", foreign_identity, {})
        expired = Jobs(self.db, clock=lambda: 1)
        qa_claim = expired.claim(qa_id, "foreign-expired", lease_seconds=1)
        sent = []
        with patch("rsik.scheduling_runtime.capacity", return_value=True):
            outcome = reconcile(lambda identity, queue: sent.append((identity, queue)))
        self.assertEqual(outcome["recovered"], 0)
        self.assertEqual(sent, [(job_id, "rsi.control")])
        self.assertEqual(self.jobs.get(qa_id)["owner_token"], qa_claim["owner_token"])
        self.assertEqual(self.jobs.get(qa_id)["status"], "RUNNING")
        self.assertEqual(self.jobs.get(control_id)["publish_count"], 0)
        self.assertEqual(self.delivery(control_id), [])
        self.assertEqual(self.jobs.get(control_id)["status"], "READY")

    def test_code_control_capacity_fails_closed_without_snapshot(self):
        with patch.dict(os.environ, {"RSI_SCHEDULER_CAPACITY": str(self.root / "missing.json")}):
            self.assertFalse(capacity("rsi.control", 1))
        with patch.dict(os.environ, {"RSI_ADAPTER_FACTORY": "rsik.scheduling_adapters:offline_fixture_factory"}):
            self.assertTrue(capacity("rsi.control", 1))


if __name__ == "__main__":
    unittest.main()

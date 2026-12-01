import asyncio
from hashlib import sha256
import json

import pytest

from rsik import scheduling_local_f5 as local


ARGUMENTS = [
    "--qid", "q1", "--qa-receipt-sha256", "a" * 64, "--answer-sha256", "b" * 64,
]


def publish_score(directory, **changes):
    directory.mkdir(exist_ok=True)
    receipt = {
        "schema": "F5_LOCAL_NATIVE_JUDGE_V1",
        "status": "SCORED",
        "execution_status": "EXECUTED",
        "qid": "q1",
        "qa_receipt_sha256": "a" * 64,
        "answer_sha256": "b" * 64,
        "verdict": {"answer_grade": "CORE_ONLY"},
        **changes,
    }
    raw = json.dumps(receipt).encode()
    (directory / "result.json").write_bytes(raw)
    (directory / "result.sha256").write_text(sha256(raw).hexdigest(), encoding="ascii")


def test_judge_redelivery_reuses_score_after_process_receipt_is_lost(tmp_path, monkeypatch):
    first = tmp_path / "test-judge-a1"
    publish_score(first)
    (first / "started").touch()
    monkeypatch.setattr(local, "_windows_path", str)

    async def no_launch(*args, **kwargs):
        pytest.fail("a persisted score must not trigger another process or provider call")

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", no_launch)
    recovered = asyncio.run(local._runner("f5_local_live_judge.py", ARGUMENTS, tmp_path / "test-judge-a2"))
    assert recovered["verdict"] == {"answer_grade": "CORE_ONLY"}
    assert recovered["result_path"] == str(first / "result.json")
    assert recovered["result_sha256"] == local._file_hash(first / "result.json")


def test_judge_worker_recovers_published_score_after_nonzero_exit(tmp_path, monkeypatch):
    attempt = tmp_path / "test-judge-a1"
    attempt.mkdir()

    class CrashedProcess:
        returncode = 3

        async def communicate(self):
            publish_score(attempt)
            return b"", b"interrupted after durable result"

    async def launch(*args, **kwargs):
        return CrashedProcess()

    monkeypatch.setenv("RSI_F5_WINDOWS_PYTHON", "unused")
    monkeypatch.setattr(local, "_windows_path", str)
    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", launch)
    recovered = asyncio.run(local._runner("f5_local_live_judge.py", ARGUMENTS, attempt))
    assert recovered["verdict"]["answer_grade"] == "CORE_ONLY"
    assert (attempt / "exit.txt").read_text(encoding="utf-8") == "3"


def test_judge_worker_reuses_published_score_on_supervisor_timeout(tmp_path, monkeypatch):
    attempt = tmp_path / "test-judge-a1"
    attempt.mkdir()

    async def run():
        published = asyncio.Event()

        class HungProcess:
            returncode = None

            async def communicate(self):
                publish_score(attempt)
                published.set()
                await asyncio.Future()

            def kill(self):
                self.returncode = 1

            async def wait(self):
                return self.returncode

        async def launch(*args, **kwargs):
            return HungProcess()

        monkeypatch.setattr(local.asyncio, "create_subprocess_exec", launch)
        task = asyncio.create_task(local._runner("f5_local_live_judge.py", ARGUMENTS, attempt))
        await published.wait()
        task.cancel()
        return await task

    monkeypatch.setenv("RSI_F5_WINDOWS_PYTHON", "unused")
    monkeypatch.setattr(local, "_windows_path", str)
    assert asyncio.run(run())["verdict"]["answer_grade"] == "CORE_ONLY"


@pytest.mark.parametrize("damage", ["hash", "qa_hash", "unknown"])
def test_judge_redelivery_holds_unproven_grade_without_resending(tmp_path, monkeypatch, damage):
    first = tmp_path / "test-judge-a1"
    changes = {
        "hash": {},
        "qa_hash": {"qa_receipt_sha256": "c" * 64},
        "unknown": {"status": "EVIDENCE_UNKNOWN", "verdict": None},
    }
    publish_score(first, **changes[damage])
    if damage == "hash":
        (first / "result.sha256").write_text("0" * 64, encoding="ascii")
    (first / "started").touch()

    async def no_launch(*args, **kwargs):
        pytest.fail("an interrupted prior send cannot be blindly repeated")

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", no_launch)
    with pytest.raises(local.UnknownProvider, match="did not settle"):
        asyncio.run(local._runner("f5_local_live_judge.py", ARGUMENTS, tmp_path / "test-judge-a2"))


@pytest.mark.parametrize("confirmed", [True, False])
def test_native_judge_preserves_bound_output_limit_without_new_launch(tmp_path, monkeypatch, confirmed):
    config = dict.fromkeys(("panel_manifest", "panel_sha256", "source_csv", "source_sha256",
                            "dev20_selection", "dev20_sha256", "judge_ledger", "authorization_file"), "unused")
    (tmp_path / "local-config.json").write_text(json.dumps(config), encoding="ascii")
    job_id = "job-output-limit"
    first = tmp_path / "launcher" / f"{job_id}-judge-a1"
    first.parent.mkdir()
    answer = "Bound answer"
    attempts = [{"safe_retry_reason": "SETTLED_PROVIDER_OUTPUT_LIMIT"}] if confirmed else []
    publish_score(first, status="OUTPUT_LIMIT", verdict=None, attempts=attempts,
                  answer_sha256=sha256(answer.encode()).hexdigest())
    (first / "started").touch()
    monkeypatch.setenv("RSI_F5_LOCAL_RUN", str(tmp_path))
    monkeypatch.setattr(local, "_check_authority", lambda job, root: {"qa": {}, "judge": {}})

    async def no_launch(*args, **kwargs):
        pytest.fail("a settled or unverified prior send cannot be repeated")

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", no_launch)
    job = {"identity": {"qid": "q1"}, "job_id": job_id, "attempt_no": 2, "payload": {"judge": {}},
           "inputs": {"qa_result": {"receipt_path": "unused", "receipt_sha256": "a" * 64, "answer": answer}}}
    judge = local.local_factory()["judge"]
    if not confirmed:
        with pytest.raises(local.UnknownProvider, match="did not settle"):
            asyncio.run(judge(job, None))
        return
    recovered = asyncio.run(judge(job, None))
    assert recovered["verdict"] == "INCOMPLETE"
    assert recovered["receipt"]["execution_status"] == "EXECUTED"
    assert recovered["receipt"]["verdict"] is None
    assert recovered["receipt_sha256"] == local._file_hash(first / "result.json")

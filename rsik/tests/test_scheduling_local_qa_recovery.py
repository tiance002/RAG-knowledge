import asyncio
from hashlib import sha256
import json
import sqlite3

import pytest

from rsik import scheduling_local_f5 as local
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import recover_interrupted_jobs


def save(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.mark.parametrize("launch, expected", [
    ("not_started", "READY"), ("confirmed_no_send", "READY"),
    ("verified_reusable", "READY"), ("partial", "UNKNOWN"), ("missing_stdout", "UNKNOWN"),
    ("malformed_stdout", "UNKNOWN"), ("missing_receipt", "UNKNOWN"),
])
def test_native_lease_scan_uses_durable_launch_evidence(tmp_path, monkeypatch, launch, expected):
    now = [100]
    jobs = Jobs(tmp_path / "events.sqlite", clock=lambda: now[0])
    scope = {"experiment_id": "local-f5", "stage": "dev60", "round_id": "r1"}
    job_id = jobs.enqueue("qa", {**scope, "qid": "test-qa", "candidate_id": "PROMPT", "repeat_id": "1"}, {})
    claimed = jobs.claim(job_id, "old-owner", lease_seconds=5)
    attempt, payload = command(tmp_path, f"{job_id[:16]}-a1")
    if launch != "not_started":
        (attempt / "started").touch()
    if launch == "confirmed_no_send":
        (attempt / "exit.txt").write_text("2", encoding="ascii")
    if launch == "verified_reusable":
        publish(tmp_path, attempt.name, payload)
    if launch in ("missing_stdout", "malformed_stdout", "missing_receipt"):
        (attempt / "exit.txt").write_text("0", encoding="ascii")
    if launch == "malformed_stdout":
        save(attempt / "stdout.log", {})
    if launch == "missing_receipt":
        save(attempt / "stdout.log", {"receipt_path": str(tmp_path / "absent.json")})
    monkeypatch.setenv("RSI_F5_LOCAL_RUN", str(tmp_path))
    monkeypatch.setenv("RSI_ADAPTER_FACTORY", "rsik.scheduling_local_f5:local_factory")
    monkeypatch.setattr(local, "_windows_path", str)
    assert recover_interrupted_jobs(jobs, scope) == 0
    now[0] = claimed["lease_until"]
    assert recover_interrupted_jobs(jobs, scope) == 1
    job = jobs.get(job_id)
    assert job["status"] == expected and job["attempt_no"] == 1
    if expected == "UNKNOWN":
        assert job["failure_reason"] == "NATIVE_PRIOR_LAUNCH_UNSETTLED"


def command(root, name, **changes):
    target = root / "launcher" / name
    target.mkdir(parents=True)
    args = {"qid": "test-qa", "arm_id": "PROMPT", "attempt_id": name, "mode": "LIVE_METERED",
            "working_chroma_dir": f"scope-{name}", "timeout_seconds": 50,
            "followup_expansion_scope_sha256": "a" * 64, **changes}
    save(target / "command.json", args)
    return target, args


def publish(root, name, args):
    key = sha256(args["qid"].encode()).hexdigest()[:20]
    directory = root / "qa-attempts" / args["arm_id"] / key / name
    directory.mkdir(parents=True)
    save(directory / "command.json", args)
    answer = "Retained content"
    stream = b'event: answer_chunk\ndata: {"content":"Retained content"}\n\nevent: done\ndata: {}\n\n'
    (directory / "raw.sse").write_bytes(stream)
    (directory / "answer.txt").write_bytes(answer.encode())
    settled = {"status": "ok", "usage": None, "wire_id": "f5-test"}
    evidence = {
        "case_id": args["qid"], "local_arm": args["arm_id"], "attempt_id": name,
        "status": "RETURNED", "evidence_mode": "LIVE_METERED", "validation_errors": [],
        "errors": [], "http_status": 200, "effective_retrieval_deadline_seconds": 50,
        "events": [{"event": "answer_chunk", "data": {"content": answer}}, {"event": "done", "data": {}}],
        "sse_sha256": sha256(stream).hexdigest(),
        "observations": {"provider": [{"wire_id": "f5-test", "receipt": settled}]},
    }
    save(directory / "receipt.json", evidence)
    save(directory / "summary.json", {
        "receipt_path": str(directory / "receipt.json"), "qid": args["qid"], "arm_id": args["arm_id"],
        "attempt_id": name, "status": "RETURNED", "evidence_mode": "LIVE_METERED",
        "valid_live_answer": True, "completion_unknown": False, "validation_errors": [],
        "effective_retrieval_deadline_seconds": 50, "provider_receipt_ids": ["f5-test"],
    })
    with sqlite3.connect(root / "f5-billing-receipts.sqlite3") as db:
        db.execute("CREATE TABLE receipts(wire_id PRIMARY KEY,payload)")
        db.execute("INSERT INTO receipts VALUES (?,?)", ("f5-test", json.dumps(settled)))
    return directory


def test_redelivery_reuses_final_answer_without_worker(tmp_path, monkeypatch):
    first, payload = command(tmp_path, "frozen-a1")
    second, _ = command(tmp_path, "frozen-a2")
    directory = publish(tmp_path, first.name, payload)
    (first / "started").touch()
    monkeypatch.setattr(local, "_windows_path", str)

    async def no_send(*args, **kwargs):
        pytest.fail("retained answer must not start a new provider process")

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", no_send)
    actual = asyncio.run(local._runner("f5_local_live_qa.py", ["--command", str(second / "command.json")], second,
                                       before_launch=no_send))
    assert actual["receipt_path"] == str(directory / "receipt.json")
    assert actual["receipt_sha256"] == local._file_hash(directory / "receipt.json")
    assert not (second / "started").exists()


def test_retained_case_does_not_block_fresh_wave_member(tmp_path):
    async def release():
        task = asyncio.create_task(local._release_wave(tmp_path, ("retained", "fresh")))
        (tmp_path / "finished-retained").touch()
        await asyncio.sleep(0)
        assert not (tmp_path / "release").exists()
        (tmp_path / "ready-fresh").touch()
        await asyncio.wait_for(task, 1)
        assert (tmp_path / "release").is_file()

    asyncio.run(release())


@pytest.mark.parametrize("damage", ["scope", "stream", "answer", "wire"])
def test_unverified_recovery_remains_unknown_without_resending(tmp_path, monkeypatch, damage):
    first, payload = command(tmp_path, "frozen-a1")
    changes = {"followup_expansion_scope_sha256": "b" * 64} if damage == "scope" else {}
    second, _ = command(tmp_path, "frozen-a2", **changes)
    directory = publish(tmp_path, first.name, payload)
    (first / "started").touch()
    if damage == "stream":
        (directory / "raw.sse").write_text("partial bytes", encoding="utf-8")
    elif damage == "answer":
        file = directory / "receipt.json"
        receipt = json.loads(file.read_bytes())
        receipt["events"][0]["data"]["content"] = "different"
        save(file, receipt)
        (directory / "answer.txt").write_text("different", encoding="utf-8")
    elif damage == "wire":
        with sqlite3.connect(tmp_path / "f5-billing-receipts.sqlite3") as db:
            db.execute("UPDATE receipts SET payload='{}'")
    monkeypatch.setattr(local, "_windows_path", str)

    async def no_send(*args, **kwargs):
        pytest.fail("indeterminate attempt must not release a new provider request")

    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", no_send)
    with pytest.raises(local.UnknownProvider, match="Earlier process launch did not settle"):
        asyncio.run(local._runner("f5_local_live_qa.py", ["--command", str(second / "command.json")], second))


def test_subprocess_lost_stdout_reuses_durable_answer(tmp_path, monkeypatch):
    attempt, payload = command(tmp_path, "frozen-a1")

    class LostStdout:
        returncode = 0

        async def communicate(self):
            publish(tmp_path, attempt.name, payload)
            return b"", b""

    async def launch(*args, **kwargs):
        return LostStdout()

    monkeypatch.setenv("RSI_F5_WINDOWS_PYTHON", "unused")
    monkeypatch.setattr(local.asyncio, "create_subprocess_exec", launch)
    result = asyncio.run(local._runner("f5_local_live_qa.py", ["--command", str(attempt / "command.json")], attempt))
    assert result["valid_live_answer"] is True
    assert result["receipt_sha256"]


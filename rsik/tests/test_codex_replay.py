import asyncio
from hashlib import sha256

import pytest

from rsik import codex_replay as replay
from rsik.events import EventLog, canonical, digest


def plan():
    refs = {"gold": "Expected answer", "rubric": "Grade each case independently",
            "judge_prompt": "Text verdict only"}
    return {"mode": "OFFLINE", "cases": [
        {"identity": {"experiment_id": "local-case", "round_id": "round1", "stage": "dev20",
                      "candidate_id": candidate, "qid": "qa1", "repeat_id": "1"},
         "qa": {"messages": [{"role": "system", "content": f"Evidence for {candidate}"},
                             {"role": "user", "content": "A question"}],
                "evidence_sha256": sha256(candidate.encode()).hexdigest()},
         "judge": {**refs, **{key: replay.text_hash(refs[field])
                             for key, field in replay.JUDGE_FIELDS.items()}}}
        for candidate in ("parent", "candidate")]}


@pytest.fixture
def run(tmp_path):
    manifest = plan()
    source = tmp_path / "prepared.json"
    source.write_bytes(canonical(manifest))
    run = tmp_path / "codex"
    replay.init(run, source, digest(manifest))
    return run


def write_response(path, request, result, **override):
    body = {"mode": replay.MODE, "job_id": request["request"]["job_id"],
            "request_sha256": request["request_sha256"], "result": result, **override}
    path.write_bytes(canonical(body))
    return path


def requests(run):
    return [replay.read_json(r["path"]) for r in replay.export_requests(run)]


def test_qa_judge_and_control_use_same_durable_identity(run, tmp_path):
    exports = requests(run)
    assert len(exports) == 2
    for request in exports:
        assert set(request["request"]["input"]) == {"messages", "evidence_sha256"}
    first, second = exports
    response = write_response(tmp_path/"qa.json", first, {"answer": "A local answer."})
    assert asyncio.run(replay.ingest_response(run, response)) == "DONE"
    judge, = [r for r in requests(run) if r["request"]["kind"] == "judge"]
    payload = judge["request"]["input"]
    assert payload["answer"] == "A local answer."
    assert payload["binding"]["answer_sha256"] == digest(payload["answer"])
    assert payload["gold"] == plan()["cases"][0]["judge"]["gold"]
    scored = write_response(tmp_path/"grade.json", judge,
                            {"verdict": "CORE_ONLY", "reason": "The supporting detail is absent."})
    assert asyncio.run(replay.ingest_response(run, scored)) == "DONE"
    assert replay.status(run)["counts"] == {
        "qa:DONE": 1, "qa:READY": 1, "judge:DONE": 1, "control:DONE": 1}
    assert asyncio.run(replay.ingest_response(run, response)) == "ALREADY_DONE"
    changed = write_response(tmp_path/"different.json", first, {"answer": "Different"})
    with pytest.raises(ValueError, match="different completed response"):
        asyncio.run(replay.ingest_response(run, changed))
    jobs, _ = replay.load_run(run)
    qa = jobs.get(first["request"]["job_id"])
    assert qa["result"]["provider_sse_status"] == "NOT_RUN"
    assert qa["result"]["usage"] is None and qa["attempt_no"] == 1
    updated = replay.status(run)
    assert updated["provider_requests"] == 0 and updated["actual_provider_tokens"] is None
    assert updated["formal_parent_admitted"] is False
    assert EventLog(jobs.path).read()
    assert jobs.get(second["request"]["job_id"])["attempt_no"] == 0


def test_missing_or_tampered_export_never_claims_job(run, tmp_path):
    request, _ = requests(run)
    job_id = request["request"]["job_id"]
    path = run/"requests"/(job_id+".json")
    path.write_bytes(canonical({**request, "request_sha256": "0"*64}))
    answer = write_response(tmp_path/"qa.json", request, {"answer": "A valid answer"})
    with pytest.raises(ValueError, match="modified local request"):
        asyncio.run(replay.ingest_response(run, answer))
    jobs, _ = replay.load_run(run)
    assert jobs.get(job_id)["attempt_no"] == 0


def test_pin_and_live_mode_rejected_before_directory_created(tmp_path):
    source = tmp_path/"plan.json"
    initial = plan()
    source.write_bytes(canonical(initial))
    run = tmp_path/"codex"
    with pytest.raises(ValueError, match="Plan SHA-256"):
        replay.init(run, source, "0"*64)
    live = {**initial, "mode": "LOCAL_LIVE_F5"}
    source.write_bytes(canonical(live))
    with pytest.raises(ValueError, match="OFFLINE plan"):
        replay.init(run, source, digest(live))
    assert not run.exists()


def test_unknown_grade_keeps_zero_valid_grade_count(run, tmp_path):
    first, _ = requests(run)
    answer = write_response(tmp_path/"qa.json", first, {"answer": "Possible answer"})
    asyncio.run(replay.ingest_response(run, answer))
    judge, = [r for r in requests(run) if r["request"]["kind"] == "judge"]
    crossed = write_response(tmp_path/"grade.json", judge, {"verdict": "UNKNOWN", "reason": "Ambiguous"},
                             request_sha256=first["request_sha256"])
    with pytest.raises(ValueError, match="does not bind"):
        asyncio.run(replay.ingest_response(run, crossed))
    unknown = write_response(tmp_path/"unknown.json", judge, {"verdict": "UNKNOWN", "reason": "Ambiguous"})
    asyncio.run(replay.ingest_response(run, unknown))
    jobs, _ = replay.load_run(run)
    control, = jobs.list(kind="control")
    assert control["result"]["verified_grade_count"] == 0
    assert control["result"]["decision"] == "DIAGNOSTIC_ONLY"


def test_ready_file_reused_after_expired_lease_without_provider(run, tmp_path):
    first, _ = requests(run)
    job_id = first["request"]["job_id"]
    jobs, _ = replay.load_run(run)
    claim = jobs.claim(job_id, "interrupted", lease_seconds=120)
    assert claim["status"] == "RUNNING"
    body = write_response(tmp_path/"retained.json", first, {"answer": "Recovered"})
    replay.retain(run/"responses"/(job_id+".json"), replay.read_json(body))
    with jobs.transaction() as db:
        db.execute("UPDATE scheduling_jobs SET lease_until=0 WHERE job_id=?", (job_id,))
    assert replay.status(run, recover=True)["counts"] == {"qa:READY": 2}
    assert asyncio.run(replay.ingest_response(run, body)) == "DONE"
    assert jobs.get(job_id)["attempt_no"] == 2
    assert jobs.usage_summary()["request_count"] == 0


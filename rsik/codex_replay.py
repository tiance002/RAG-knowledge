"""Run a frozen DEV comparison with Codex responses and the existing Jobs ledger.

The CLI exchanges local request and response files. It never dispatches a model
request or emits an admission record. Its local answer event is not HTTP SSE.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from .events import canonical, digest
from .locking import atomic_write, restrict_directory
from .scheduling_jobs import Jobs
from .scheduling_runtime import BINDINGS, QUEUES, run_delivery, submit_plan


MODE = "CODEX_OFFLINE_REPLAY"
GRADES = {"COMPLETE_CORRECT", "CORE_ONLY", "INCORRECT"}
JUDGE_FIELDS = {"gold_sha256": "gold", "rubric_sha256": "rubric",
                "judge_prompt_sha256": "judge_prompt"}


def text_hash(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty text")
    return sha256(value.encode("utf-8")).hexdigest()


def read_json(path):
    return json.loads(Path(path).read_bytes())


def retain(path, value):
    raw = canonical(value)
    try:
        atomic_write(path, raw, exclusive=True)
    except FileExistsError:
        if path.read_bytes() != raw:
            raise ValueError(f"Conflicting retained artifact: {path.name}") from None


def validate_plan(plan):
    if not isinstance(plan, dict) or plan.get("mode") != "OFFLINE":
        raise ValueError("Codex replay requires an OFFLINE plan")
    cases = plan.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("Replay plan requires at least one case")
    for case in cases:
        qa, judge = case["qa"], case["judge"]
        if set(qa) != {"messages", "evidence_sha256"} or not isinstance(qa["messages"], list):
            raise ValueError("Expected frozen QA messages and evidence hash")
        messages = qa["messages"]
        if ([message.get("role") for message in messages] != ["system", "user"]
                or any(set(message) != {"role", "content"} for message in messages)):
            raise ValueError("Only frozen single-turn text messages are supported")
        for message in messages:
            text_hash(message["content"])
        pin = qa["evidence_sha256"]
        if not isinstance(pin, str) or len(pin) != 64 or any(c not in "0123456789abcdef" for c in pin):
            raise ValueError("Expected SHA-256 evidence identity")
        if set(judge) != set(JUDGE_FIELDS) | set(JUDGE_FIELDS.values()):
            raise ValueError("Expected locally bound Judge materials")
        if any(judge[key] != text_hash(judge[value]) for key, value in JUDGE_FIELDS.items()):
            raise ValueError("Judge materials differ from their frozen pins")


def init(run, plan_path, expected_sha):
    plan = read_json(plan_path)
    validate_plan(plan)
    if digest(plan) != expected_sha:
        raise ValueError("Plan SHA-256 mismatch")
    manifest = run / "codex-plan.json"
    if not manifest.exists():
        run.mkdir(exist_ok=False)
        restrict_directory(run)
    retain(manifest, {"mode": MODE, "plan": plan, "plan_sha256": expected_sha})
    return submit_plan(plan, run / "events.sqlite")


def load_run(run):
    manifest = read_json(run / "codex-plan.json")
    plan = manifest["plan"]
    if manifest["mode"] != MODE or manifest["plan_sha256"] != digest(plan):
        raise ValueError("Invalid Codex replay manifest")
    validate_plan(plan)
    experiment = plan["cases"][0]["identity"]["experiment_id"]
    db = run / "events.sqlite"
    if not db.is_file() or db.is_symlink():
        raise ValueError("Replay ledger missing or outside its run")
    jobs = Jobs(db)
    with jobs.connection() as conn:
        pins = conn.execute("SELECT plan_sha FROM rsi_schedule_plans WHERE experiment_id=?",
                            (experiment,)).fetchall()
        if [row[0] for row in pins] != [manifest["plan_sha256"]]:
            raise ValueError("Ledger does not belong to the frozen Codex plan")
    return jobs, experiment


def request_for(jobs, job):
    kind = job["kind"]
    payload = job["payload"]
    if "live_plan_sha256" in payload or kind not in {"qa", "judge"}:
        raise ValueError("Unsupported Codex replay job")
    request = {"mode": MODE, "job_id": job["job_id"], "kind": kind,
               "identity": job["identity"]}
    if kind == "qa":
        request["input"] = payload["qa"]
    else:
        qa = jobs.get(payload["qa_job_id"])
        answer = qa["result"]["answer"]
        if (qa["identity"] != job["identity"] or qa["result"]["evidence_mode"] != MODE
                or payload["binding"] != {"answer_sha256": digest(answer),
                                           **{key: qa["payload"]["judge"][key] for key in BINDINGS}}
                or payload["judge"] != qa["payload"]["judge"]):
            raise ValueError("Judge does not bind the local QA result")
        # The grader receives the same rendered evidence as generation plus its
        # frozen reference. Generation exports never contain these Judge fields.
        request["input"] = {"qa_input": qa["payload"]["qa"], "answer": answer,
                            "binding": payload["binding"], **payload["judge"]}
    return {"request": request, "request_sha256": digest(request)}


def export_requests(run):
    jobs, experiment = load_run(run)
    outputs = []
    for job in jobs.list(experiment, status="READY", include_results=False):
        if job["kind"] not in {"qa", "judge"}:
            continue
        path = run / "requests" / f"{job['job_id']}.json"
        retain(path, request_for(jobs, job))
        outputs.append({"path": str(path), "kind": job["kind"], "identity": job["identity"]})
    return outputs


def validated_result(request, body):
    receipt = {"evidence_mode": MODE, "actual_external_calls": 0, "usage_status": "NOT_MEASURED",
               "request_sha256": request["request_sha256"], "response_sha256": digest(body)}
    result = body["result"]
    if not isinstance(result, dict):
        raise ValueError("Response result must be an object")
    if request["request"]["kind"] == "qa":
        if set(result) != {"answer"}:
            raise ValueError("Expected exactly one answer field")
        answer = result["answer"]
        text_hash(answer)
        return {"answer": answer, "answer_sha256": digest(answer), "evidence_mode": MODE, "receipt": receipt,
                "usage": None, "provider_sse_status": "NOT_RUN",
                "sse": [{"event": "codex_local_answer", "data": {"content": answer}}]}
    if set(result) != {"verdict", "reason"} or result["verdict"] not in GRADES | {"UNKNOWN", "INCOMPLETE"}:
        raise ValueError("Expected a three-tier verdict or explicit unknown")
    text_hash(result["reason"])
    return {**result, "binding": request["request"]["input"]["binding"],
            "evidence_mode": MODE, "receipt": receipt, "usage": None}


async def ingest_response(run, response_path):
    jobs, experiment = load_run(run)
    body = read_json(response_path)
    if not isinstance(body, dict) or set(body) != {"mode", "job_id", "request_sha256", "result"}:
        raise ValueError("Expected Codex replay response")
    if body["mode"] != MODE or not isinstance(body["job_id"], str):
        raise ValueError("Invalid response mode or job identity")
    job = jobs.get(body["job_id"])
    if job is None or job["identity"]["experiment_id"] != experiment:
        raise ValueError("Response is outside the frozen experiment")
    request = request_for(jobs, job)
    if request["request_sha256"] != body["request_sha256"]:
        raise ValueError("Response does not bind the exported request")
    exported = run / "requests" / f"{job['job_id']}.json"
    if not exported.is_file() or read_json(exported) != request:
        raise ValueError("Missing or modified local request export")
    result = validated_result(request, body)
    if job["status"] == "DONE":
        if job["result"] != result:
            raise ValueError("A different completed response already exists")
        await close_ready_controls(jobs, experiment)
        return "ALREADY_DONE"
    if job["status"] != "READY":
        raise ValueError("Response requires a ready job; use lease recovery after an interruption")
    retain(run / "responses" / f"{job['job_id']}.json", body)

    async def adapter(claim, _context):
        if request_for(jobs, claim) != request:
            raise ValueError("Claim differs from the Codex request")
        return result

    claimed = await run_delivery(jobs, job["job_id"], QUEUES[job["kind"]], MODE,
                                 {job["kind"]: adapter}, lambda *_: True, qa_concurrency=1)
    saved = jobs.get(job["job_id"])
    if saved["status"] != "DONE" or saved["result"] != result:
        raise RuntimeError(f"Response not committed: {saved['status']}")
    await close_ready_controls(jobs, experiment)
    return "DONE" if claimed else "ALREADY_DONE"


async def close_ready_controls(jobs, experiment):
    async def control(job, _context):
        rows = job["inputs"]["cases"]
        if any(result.get("evidence_mode") != MODE
               for row in rows for result in (row["qa"], row["judge"]) if result is not None):
            raise ValueError("Stage contains non-Codex evidence")
        return {
            "decision": "DIAGNOSTIC_ONLY",
            "evidence_mode": MODE,
            "actual_external_calls": 0,
            "case_count": len(rows),
            "verified_grade_count": sum(
                row["judge_status"] == "DONE" and row["judge"]["verdict"] in GRADES for row in rows),
            "formal_parent_admitted": False,
        }
    for job in jobs.list(experiment, kind="control", status="READY"):
        await run_delivery(jobs, job["job_id"], QUEUES["control"], MODE,
                           {"control": control}, lambda *_: True)

def status(run, recover=False):
    jobs, experiment = load_run(run)
    if recover:
        # This run never creates dispatch intents. Expired local claims can release
        # their lease through the existing recovery path and reuse the same file.
        jobs.recover_expired()
    rows = jobs.list(experiment)
    grades = {}
    for job in rows:
        if job["kind"] == "judge" and job["status"] == "DONE":
            grades.setdefault(job["identity"]["candidate_id"], Counter())[job["result"]["verdict"]] += 1
    usage = jobs.usage_summary()
    if usage["request_count"]:
        raise RuntimeError("Unexpected provider request in a Codex replay ledger")
    return {"evidence_mode": MODE, "counts": dict(Counter(f"{r['kind']}:{r['status']}" for r in rows)),
            "grades": grades, "provider_requests": 0, "actual_provider_tokens": None,
            "formal_parent_admitted": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("init")
    prepare.add_argument("plan", type=Path)
    prepare.add_argument("plan_sha256")
    commands.add_parser("export")
    ingest = commands.add_parser("ingest")
    ingest.add_argument("response", type=Path)
    inspect = commands.add_parser("status")
    inspect.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        result = init(args.run, args.plan, args.plan_sha256)
    elif args.command == "export":
        result = export_requests(args.run)
    elif args.command == "ingest":
        result = asyncio.run(ingest_response(args.run, args.response))
    else:
        result = status(args.run, recover=args.recover)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()




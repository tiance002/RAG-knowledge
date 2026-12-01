"""Recover a verified Windows QA answer into durable queue state without rerunning QA."""
import argparse
from contextlib import closing
from hashlib import file_digest, sha256
import json
from pathlib import Path
import sqlite3
import time

from rsik.events import digest
from rsik.scheduling_jobs import Jobs, SCHEDULE_SCOPE
from rsik.scheduling_runtime import _judge_job
from rsik.scheduling_local_f5 import _answer, _retained_qa_summary, _windows_path


def sha(file):
    with file.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def recover_migrated_answers(run):
    jobs = Jobs(run/"events.sqlite")
    with sqlite3.connect((run/"f5-billing-receipts.sqlite3").as_uri()+"?mode=ro", uri=True) as db:
        wires = {wire_id:json.loads(payload) for wire_id,payload in db.execute("SELECT wire_id,payload FROM receipts")}
    for proof_path in run.glob("qa-attempts/*/*/*/revalidation-local-migration.json"):
        proof = json.loads(proof_path.read_bytes())
        receipt_path = proof_path.parent/"receipt.json"
        if proof["status"] != "VERIFIED" or sha(receipt_path) != proof["receipt_sha256"]:
            continue
        receipt = json.loads(receipt_path.read_bytes())
        if receipt.get("status") != "RETURNED" or not receipt.get("actual_external_calls"):
            raise ValueError("Only an already returned provider answer can be recovered")
        for row in receipt["observations"]["provider"]:
            if row.get("receipt") is None or row["receipt"] != wires.get(row.get("wire_id")):
                raise ValueError("Provider claim differs from authoritative ledger")
        qid, arm = receipt["case_id"], proof_path.parents[2].name
        matches = [row for row in jobs.list() if row["kind"]=="qa" and row["identity"]["qid"]==qid
                   and row["payload"]["qa"]["arm"]==arm
                   and receipt["arm_id"] in {arm, row["identity"]["candidate_id"]} and proof_path.parent.name==
                   f"{row['job_id'][:16]}-a{row['attempt_no']}"]
        if len(matches)!=1:
            raise ValueError("Revalidation does not bind the active scheduler attempt")
        job = matches[0]
        if job["status"] == "DONE":
            continue
        answer = _answer(receipt)
        result = {"answer":answer, "answer_sha256":digest(answer), "sse":receipt["events"],
            "receipt":receipt, "receipt_path":_windows_path(receipt_path),"receipt_sha256":sha(receipt_path)}
        successor = _judge_job(jobs,{**job,"status":"DONE","result":result})
        jobs.reconcile_terminal(job["job_id"],job["attempt_no"],sha(proof_path),result=result,successors=(successor,))
        print(json.dumps({"qid":qid,"arm":arm,"status":"REUSED_RETURNED_ANSWER","new_qa_requests":0}))


def retained_baseline(run, job, entry, planned, scope_sha):
    """Bind the audit to the original command, terminal SSE and settled provider receipts."""
    from scripts.prepare_rsi_local_latency_dev20 import SOURCE_SHA

    identity = job["identity"]
    copies = [row for row in entry["attempts"] if row.get("qa_verified") is True]
    if (len(copies) != 1 or identity["qid"] != entry["qid"]
            or identity["candidate_id"] != "BASELINE" or job["payload"]["qa"] != planned["qa"]
            or job["payload"]["judge"] != planned["judge"]):
        raise ValueError("Audit does not bind one verified baseline for this job")
    original = copies[0]
    prefix = job["job_id"][:16] + "-a"
    attempt = original["attempt"]
    number = attempt.removeprefix(prefix)
    if not attempt.startswith(prefix) or not number.isascii() or not number.isdecimal():
        raise ValueError("Retained launcher does not match this baseline job")
    expected = entry["job_attempt"]
    if not 1 <= int(number) <= expected or job["attempt_no"] != expected:
        raise ValueError("Current and retained attempt identities differ from the audit")
    old = run / "launcher" / attempt
    if not (old / "started").is_file():
        raise ValueError("Verified answer has no original launch marker")
    for later in range(int(number) + 1, expected + 1):
        if (old.parent / f"{prefix}{later}" / "started").exists():
            raise ValueError("A later provider launch cannot be ruled out")
    current = old.parent / f"{prefix}{expected}" / "command.json"
    summary = _retained_qa_summary(old, ["--command", _windows_path(current)])
    if summary is None or summary["receipt_sha256"] != original["receipt_sha256"]:
        raise ValueError("Original command, SSE, answer or usage evidence failed revalidation")
    path = Path(summary["receipt_path"]).resolve(strict=True)
    if path != Path(original["receipt_path"]).resolve(strict=True) or not path.is_relative_to(run):
        raise ValueError("Verified retained receipt path changed")
    command = json.loads((old / "command.json").read_bytes())
    receipt = json.loads(path.read_bytes())
    if (command.get("followup_expansion_scope_sha256") != scope_sha
            or command.get("arm_id") != "BASELINE" or command.get("qid") != identity["qid"]
            or receipt.get("source", {}).get("source_manifest_sha256") != SOURCE_SHA
            or receipt.get("effective_retrieval_deadline_seconds") != 50):
        raise ValueError("Retained answer does not belong to the exact native E50 scope")
    answer = _answer(receipt)
    if sha256(answer.encode("utf-8")).hexdigest() != original["answer_sha256"]:
        raise ValueError("Retained answer hash differs from the verified original")
    return {"answer":answer,"answer_sha256":digest(answer),"sse":receipt["events"],
            "receipt":receipt,"receipt_path":_windows_path(path),"receipt_sha256":summary["receipt_sha256"]}


def recover_expansion_baselines(run, plan_pin, audit_path, audit_pin, *, apply=False):
    from scripts.prepare_rsi_followup_expansion import guard_expansion_plan

    if (run / "live-enabled").exists():
        raise ValueError("Drain the native experiment before reconciling retained baselines")
    stage = run / "stage1-prompt-parameter-next/expand-60"
    plan = json.loads((stage / "plan.json").read_bytes())
    if digest(plan) != plan_pin or (stage / "plan.sha256").read_text().strip() != plan_pin:
        raise ValueError("Frozen DEV60 plan pin differs")
    guard_expansion_plan(run, 60, plan)
    scope_sha = sha(stage / "scope.json")
    if sha(audit_path) != audit_pin:
        raise ValueError("Recovery audit hash differs")
    audit = json.loads(audit_path.read_bytes())
    if type(audit.get("project_api_requests")) is not int or audit["project_api_requests"] != 0:
        raise ValueError("Expected a verified no-send QA recovery audit")
    db = run / "events.sqlite"
    billing = run / "f5-billing-receipts.sqlite3"
    for ledger in (db, billing):
        journal = ledger.with_name(ledger.name + "-wal")
        if journal.exists() and journal.stat().st_size:
            raise ValueError("Native ledger has an outstanding WAL; drain it before reconciliation")
    before = {path.name:sha(path) for path in (db,billing)}
    if before[billing.name] != audit["authoritative_ledgers_sha256"][billing.name]:
        raise ValueError("Provider usage ledger differs from the recovery audit")
    units = {digest(case["identity"]):case for case in plan["cases"]}
    recoveries, already = [], []
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        scopes = connection.execute('SELECT experiment_id,round_id,stage FROM rsi_schedule_plans WHERE plan_sha=?',
                                    (plan_pin,)).fetchall()
        if (len(scopes) != 1 or tuple(scopes[0]) != tuple(plan["cases"][0]["identity"][key]
                                                         for key in SCHEDULE_SCOPE)):
            raise ValueError("Approved plan is not registered as the matching native stage")
        for entry in audit["jobs"]:
            if entry["candidate_id"] != "BASELINE" or not any(a.get("qa_verified") is True for a in entry["attempts"]):
                continue
            job = Jobs._decode(connection.execute('SELECT * FROM scheduling_jobs WHERE job_id=?',
                                                 (entry["job_id"],)).fetchone())
            if job is None or job["kind"] != "qa" or job["payload"].get("live_plan_sha256") != plan_pin:
                raise ValueError("Recovery audit job does not belong to the approved native plan")
            planned = units.get(digest(job["identity"]))
            if planned is None:
                raise ValueError("Audited baseline job is outside the frozen cases")
            result = retained_baseline(run,job,entry,planned,scope_sha)
            successor = _judge_job(None,{**job,"status":"DONE","result":result})
            if job["status"] == "DONE":
                matches = connection.execute('SELECT input_json FROM scheduling_jobs WHERE kind=\'judge\' '
                    'AND identity_json=?',(job["identity_json"],)).fetchall()
                if job["result"] != result or len(matches) != 1 or json.loads(matches[0][0]) != successor["payload"]:
                    raise ValueError("Completed baseline or its Judge task differs from the verified recovery")
                already.append(entry["qid"])
                continue
            expired = (job["status"] == "RUNNING" and job["lease_until"] is not None
                       and job["lease_until"] <= time.time())
            if job["status"] != entry["job_status"] or not (expired or job["status"] == "UNKNOWN"):
                raise ValueError("Baseline ownership differs from the recovery audit")
            pending = connection.execute('SELECT 1 FROM scheduling_dispatches WHERE job_id=? AND '
                'status IN (\'DISPATCHING\',\'UNKNOWN\')',(job["job_id"],)).fetchone()
            if pending:
                raise ValueError("Unresolved provider dispatch prevents baseline recovery")
            recoveries.append((job,result,successor,expired))
    if not recoveries and not already:
        raise ValueError("No verified baseline recovery in this E50 audit")
    if recoveries and (already or before != audit["authoritative_ledgers_sha256"]):
        raise ValueError("Native ledger changed since the paired recovery was verified")
    if apply and recoveries:
        jobs = Jobs(db)
        with jobs.transaction() as connection:
            if (run / "live-enabled").exists() or {path.name:sha(path) for path in (db,billing)} != before:
                raise ValueError("Native run changed before committing verified baseline recovery")
            for job,result,successor,expired in recoveries:
                jobs.reconcile_terminal(job["job_id"],job["attempt_no"],audit_pin,result=result,
                    successors=(successor,),confirmed_owner_expiry=expired,cx=connection)
    after = {path.name:sha(path) for path in (db,billing)}
    return {"mode":"APPLY" if apply else "PREVIEW","plan_sha256":plan_pin,"audit_sha256":audit_pin,
            "baseline_qids":[job["identity"]["qid"] for job,_,_,_ in recoveries],
            "already_reconciled_qids":already,"judge_actions":"ENQUEUE_ONLY" if apply and recoveries else "NONE",
            "prior_ledger_sha256":before,"current_ledger_sha256":after,"new_project_api_requests":0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run",type=Path)
    parser.add_argument("--plan-sha256")
    parser.add_argument("--recovery-audit",type=Path)
    parser.add_argument("--recovery-audit-sha256")
    parser.add_argument("--apply",action="store_true")
    args = parser.parse_args()
    run = args.run.resolve(strict=True)
    pins = (args.plan_sha256,args.recovery_audit,args.recovery_audit_sha256)
    if any(pins) or args.apply:
        if not all(pins):
            parser.error("Exact plan and recovery audit pins are required")
        print(json.dumps(recover_expansion_baselines(run,*pins,apply=args.apply),indent=2))
    else:
        recover_migrated_answers(run)


if __name__ == "__main__":
    main()

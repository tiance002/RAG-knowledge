"""Requeue only Judge jobs proven not to have crossed the provider boundary."""
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
import sys

from rsik.scheduling_jobs import Jobs


def main():
    run = Path(sys.argv[1])
    smoke = run/"windows-acl-no-send"/"private-judge-responses"
    if not smoke.is_dir():
        raise ValueError("Judge worker ACL repair has not been verified")
    config = json.loads((run/"local-config.json").read_bytes())
    location = config["judge_ledger"]
    ledger = Path(f"/mnt/{location[0].lower()}{location[2:]}")
    with sqlite3.connect(ledger.as_uri()+"?mode=ro",uri=True) as db:
        launched = {row[0] for row in db.execute("SELECT wire_id FROM receipts")}
    jobs=Jobs(run/"events.sqlite")
    for row in jobs.list():
        if row["kind"]!="judge" or row["status"]!="FAILED" or row["failure_reason"]!="RetryBeforeDispatch":
            continue
        job, count = row["job_id"], row["attempt_no"]
        evidence=[]
        for number in range(1,count+1):
            path=run/"launcher"/f"{job[:16]}-judge-a{number}"
            result=path/"result.json"
            raw=(result if result.is_file() else path/"stdout.log").read_bytes()
            data=json.loads(raw)
            if (data["execution_status"]!="NOT_EXECUTED"
                    or any(attempt.get("send_entered") or attempt.get("wire_id") in launched
                           for attempt in data.get("attempts",[]))
                    or data.get("error_type") not in {"ConfirmedNotExecuted","AttributeError"}):
                break
            evidence.append({"path":str(path),"status":data["status"],"sha256":__import__("hashlib").sha256(raw).hexdigest()})
        else:
            proof=run/"launcher"/f"{job[:16]}-judge-repair-through-a{count}.json"
            with proof.open("x",encoding="utf-8") as output:
                json.dump({"prior_attempts":evidence,"scope":"confirmed_local_setup_no_send"},output)
            with proof.open("rb") as source:
                pin=file_digest(source,"sha256").hexdigest()
            jobs.retry_repaired_judge(job,count,pin)
            print(json.dumps({"status":"REQUEUED","qid":row["identity"]["qid"],"prior_nonexecution_attempts":count}))


if __name__=="__main__":
    main()

"""Release verified pre-generation timeouts for remaining approved QA attempts."""
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys

from rsik.scheduling_jobs import Jobs


def main():
    run=Path(sys.argv[1])
    if (run/"live-enabled").exists():
        raise ValueError("Drain the QA process before reopening historical attempts")
    sys.path.insert(1, "/mnt/d/RSI-local/local-f5-tools")
    from f5_panel_case_retry import may_retry
    jobs=Jobs(run/"events.sqlite")
    with sqlite3.connect((run/"f5-billing-receipts.sqlite3").as_uri()+"?mode=ro", uri=True) as db:
        wires={k:json.loads(v) for k,v in db.execute("SELECT wire_id,payload FROM receipts")}
    for job in jobs.list():
        if job["status"]!="UNKNOWN" or job["kind"]!="qa" or job["attempt_no"]>=job["max_attempts"]:
            continue
        name=f"{job['job_id'][:16]}-a{job['attempt_no']}"
        matches=list(run.glob(f"qa-attempts/*/*/{name}/receipt.json"))
        if len(matches)!=1:
            continue
        path=matches[0]
        raw=path.read_bytes()
        receipt=json.loads(raw)
        if (receipt.get("case_id")!=job["identity"]["qid"] or not may_retry(receipt)
                or any(wires.get(row.get("wire_id"))!=row.get("receipt") for row in receipt["observations"]["provider"])):
            continue
        pin=sha256(raw).hexdigest()
        proof=run/"launcher"/name/"verified-retry.json"
        with proof.open("x",encoding="utf-8") as dst:
            json.dump({"receipt":str(path),"sha256":pin,"policy":"settled-retrieval-deadline-generation-not-run"},dst)
        jobs.reconcile_terminal(job["job_id"],job["attempt_no"],pin)
        print(json.dumps({"status":"REQUEUED","qid":job["identity"]["qid"],"prior_attempt":job["attempt_no"]}))


if __name__=="__main__":
    main()

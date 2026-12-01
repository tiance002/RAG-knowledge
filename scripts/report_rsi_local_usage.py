"""Reconcile the native batch's observed QA and Judge usage, including retry attempts."""
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys


def read(path):
    return json.loads(path.read_bytes())


def ledger(path):
    with sqlite3.connect(path.as_uri()+"?mode=ro",uri=True) as db:
        return {key:json.loads(raw) for key,raw in db.execute("SELECT wire_id,payload FROM receipts")}


def aggregate(values):
    calls=list(values)
    known=[row['usage'] for row in calls if row.get('usage') is not None]
    return {"requests":len(calls),"usage_known":len(known),"usage_unknown":len(calls)-len(known),
            "input_tokens_known":sum(row['input_tokens'] for row in known),
            "output_tokens_known":sum(row['output_tokens'] for row in known),
            "status":dict(Counter(row['status'] for row in calls))}


run=Path(sys.argv[1]).resolve()
output=Path(sys.argv[2])
old_qa=ledger(run.parent.parent/"historical/f5-billing-receipts.sqlite3")
new_qa=ledger(run/"f5-billing-receipts.sqlite3")
changed={key:row for key,row in new_qa.items() if key not in old_qa}
if any(new_qa.get(key)!=row for key,row in old_qa.items()):
    raise ValueError("Historical QA ledger entries changed")
arms={}
seen=set()
for path in run.glob("qa-attempts/*/*/*/receipt.json"):
    arm=path.parents[2].name
    for observed in read(path).get("observations",{}).get("provider",[]):
        wire=observed.get("wire_id")
        if wire in changed:
            arms.setdefault(arm,{})[wire]=changed[wire]
            seen.add(wire)
judge_ledger=ledger(Path(read(run/"local-config.json")["judge_ledger"]))
judged={}
for result in run.glob("launcher/*-judge-a*/result.json"):
    grade=read(result)
    for attempt in grade.get("attempts",[]):
        key=attempt.get("wire_id")
        if attempt.get("send_entered") and key in judge_ledger:
            judged[key]=judge_ledger[key]
payload={"qa_all_attempts":aggregate(changed.values()),"qa_by_arm":{name:aggregate(rows.values()) for name,rows in arms.items()},
         "qa_missing_attempt_attribution":len(set(changed)-seen),"judge_all_attempts":aggregate(judged.values()),
         "judge_known_settled_charge_usd":str(sum((Decimal(row["charged"]) for row in judged.values() if row["status"]=="ok"),Decimal(0))),
         "judge_unknown_reservation_usd":str(sum((Decimal(row["charged"]) for row in judged.values() if row["status"]=="unknown"),Decimal(0)))}
with output.open("x",encoding="utf-8") as file:
    json.dump(payload,file,indent=2)
print(json.dumps(payload))

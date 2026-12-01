"""Select a strictly qualified local DEV60 parent and invoke the existing proposer."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from rsik.events import digest
from rsik.scheduling_jobs import Jobs
from scripts.rsi_candidates import put, record


def read(path):
    return json.loads(path.read_bytes())


def file_sha(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, obj):
    with path.open("x",encoding="utf-8") as output:
        json.dump(obj,output,ensure_ascii=False,indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report-dir",type=Path,required=True)
    parser.add_argument("--run",type=Path,required=True)
    parser.add_argument("--live-proposer",action="store_true")
    args=parser.parse_args()
    report=args.report_dir/"comparison.json"
    qualification=args.report_dir/"parent-eligibility.json"
    gate, source = read(qualification), read(report)
    if not gate["stage_settled"] or gate["comparison_sha256"] != file_sha(report):
        raise ValueError("Only settled and bound native evidence can select a development parent")
    status=gate["decisions"]["PROMPT"]
    if not status["eligible_for_development_parent"] or status["same_deadline_gate"]["decision"]!="ADVANCE":
        raise ValueError("Prompt parent does not pass the existing strict DEV60 gate")
    root = Path("var/rsi-first-stage/f5").resolve()
    helpers = Path(os.environ.get("RSI_F5_HOST_TOOLS",
        str(Path(__file__).resolve().parent / "rsi_host_tools")))
    sys.path.insert(1, str(helpers))
    from f5_descendant_proposer import run_selection
    from f5_judge_runner import read_authorization, trusted_proxy
    from f5_candidate_runner import validate_descendant

    pilot=args.run/"descendant-pilot"
    pilot.mkdir(exist_ok=False)
    artifact=root/"f5-uplift-proposer-revalidated-r1/prompt-candidate.json"
    candidate=read(artifact)
    report_arm=source["arms"]["PROMPT"]["summary"]
    qrel=(report_arm["qrel_macro_mean"] or {}).get("search")
    selection={"schema":"F5_NATIVE_DEV60_DEVELOPMENT_SELECTION_V1",
        "selected_candidate_id":candidate["candidate_id"],"candidate_sha256":file_sha(artifact),
        "comparison_sha256":file_sha(report),"qualification_sha256":file_sha(qualification),
        "method":"strict 30-second DEV60 paired gate with positive effect",
        "development_only":True,"formal_admitted":False}
    registry=pilot/"registry"
    put(registry,artifact.read_bytes())
    selection_sha=record(registry,selection)
    parent={"candidate_id":candidate["candidate_id"],"direction":"PROMPT","candidate":candidate,
        "candidate_sha256":selection["candidate_sha256"],"selection_sha256":selection_sha,
        "assessment_result":status["same_deadline_gate"],
        "aggregate_metrics":{"qrel":{"search":{"denominator":report_arm["qrel_case_count"],"means":qrel}},
            # Local/ECS latency is measured for reporting but excluded from proposal facts.
            "qa_latency":{"mean_without_slowest_s":None},"provider_usage":report_arm["provider_usage"]}}
    receipt=pilot/"parent.json"
    write(receipt,parent)
    write(pilot/"selection.json",selection)
    reference=read(args.run.parents[1]/"frozen/router-dev200-20261117-r3/source_fingerprint.json")
    base_request=dict(reference["config_body"],stream=True)
    config=read(args.run/"local-config.json")
    from contextlib import nullcontext
    import httpx
    transport = nullcontext() if not args.live_proposer else httpx.Client(
        transport=httpx.HTTPTransport(proxy=trusted_proxy(
            {"RSI_OPENAI_HTTPS_PROXY":"http://127.0.0.1:7890"}),retries=0),
        trust_env=False,follow_redirects=False,timeout=180)
    with transport as client:
        result=run_selection(parent, base_request, pilot/"proposer", config["judge_ledger"],
            run_live=args.live_proposer,sender=client.send if client is not None else None,
            authorization=read_authorization(config["authorization_file"]) if client is not None else None)
    print(json.dumps({"parent":candidate["candidate_id"],"selection_sha256":selection_sha,
                      "proposal":result["status"],"new_proposer_requests":result["new_wire_count"]}))
    if not args.live_proposer or result["status"]!="NATIVE_CHILD_VALIDATED":
        return
    child_file=pilot/"proposer/child-candidate.json"
    child=read(child_file)
    validate_descendant(child,candidate,base_request,parent["candidate_sha256"],selection_sha)
    jobs=Jobs(args.run/"events.sqlite")
    qa={row["identity"]["qid"]:row for row in jobs.list("f5-dev60-local-native-r1")
        if row["kind"]=="qa" and row["identity"]["candidate_id"]==candidate["candidate_id"] and row["status"]=="DONE"}
    judge={row["identity"]["qid"]:row for row in jobs.list("f5-dev60-local-native-r1")
        if row["kind"]=="judge" and row["identity"]["candidate_id"]==candidate["candidate_id"] and row["status"]=="DONE"
        and row["result"]["verdict"] in {"COMPLETE_CORRECT","CORE_ONLY","INCORRECT"}}
    pairs=[]
    for qid, row in sorted(qa.items()):
        if qid in judge and row["result"]["receipt"].get("effective_retrieval_deadline_seconds")==50:
            pairs.append({"qid":qid,"parent_job_id":row["job_id"],"parent_grade_job_id":judge[qid]["job_id"]})
    if not pairs:
        return
    authority={"schema":"F5_LOCAL_DESCENDANT_PILOT_V1","parent":str(receipt),"parent_sha256":file_sha(receipt),
        "qualification":str(qualification),"qualification_sha256":file_sha(qualification),
        "child":str(child_file),"child_sha256":file_sha(child_file),"pairs":pairs}
    authority_file=pilot/"authority.json"
    write(authority_file,authority)
    cases=[]
    for pair in pairs:
        previous=qa[pair["qid"]]
        cases.append({"identity":{**previous["identity"],"experiment_id":"f5-dev60-native-descendant-pilot",
                                 "round_id":"r2","candidate_id":child["candidate_id"],"stage":"matched-50s-pilot"},
           "qa":{**previous["payload"]["qa"],"descendant_authority_sha256":file_sha(authority_file)},
           "judge":previous["payload"]["judge"]})
    plan={"mode":"LOCAL_LIVE_F5","cases":cases}
    write(pilot/"plan.json",plan)
    (pilot/"plan.sha256").write_text(digest(plan),encoding="ascii")
    print(json.dumps({"child":child["candidate_id"],"matched_pairs":len(cases),"plan_sha256":digest(plan)}))


if __name__=="__main__":
    main()

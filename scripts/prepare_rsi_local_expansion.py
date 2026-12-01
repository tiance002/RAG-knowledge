"""Freeze only missing QA work for the approved local 100-to-160 expansion."""
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys

from rsik.events import digest


CANDIDATE = "F5-PROMPT-9f348388b741"


def load(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, payload):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)


def prepare(root, size):
    preflight = root / "dev100-200-expansion-preflight.json"
    audit = load(preflight)
    config = load(root / "local-config.json")
    manifest_path = Path(config["panel_manifest"])
    if file_hash(manifest_path) != audit["manifest_sha256"] or audit["new_retrieval_deadline_seconds"] != 50:
        raise ValueError("The audited panel or E50 configuration changed")
    report60 = Path((root / "final-report-directory.txt").read_text().strip())
    gate60 = load(report60 / "parent-eligibility.json")
    screened = gate60["decisions"]["PROMPT"]
    if not gate60["stage_settled"] or not screened["eligible_for_expansion"] or screened["eligible_for_development_parent"]:
        raise ValueError("A closed DEV60 screening receipt must authorize expansion only")
    if gate60["comparison_sha256"] != file_hash(report60 / "comparison.json"):
        raise ValueError("DEV60 comparison changed")
    panel = audit["plans"][str(size)]["cases"]
    previous_size = 60 if size == 100 else 100
    previous = {row["qid"] for row in audit["plans"][str(previous_size)]["cases"]} if size==160 else {
        row["qid"] for row in panel if row["reuse_from_dev60"]}
    if len(previous) != previous_size or not previous.issubset({row["qid"] for row in panel}):
        raise ValueError("The larger panel must contain the earlier cohort")
    objective = screened["frozen_objective"]
    scope = {
        "schema": "F5_LOCAL_EXPANSION_SCOPE_V1", "size": size,
        "candidate_id": CANDIDATE, "panel_qids": [row["qid"] for row in panel],
        "candidate_qids": [], "baseline_qids": [], "objective": objective,
        "comparison_profile": {"router":"DYNAMIC/RISK_E/0.45","retrieval_deadline_seconds":50},
        "dev60_report_dir": str(report60), "manifest_sha256": file_hash(manifest_path),
        "preflight_sha256": file_hash(preflight), "minimum_valid_pairs": 92 if size==100 else 152,
    }
    if size == 160:
        prior_report = root / "expansion-100/report/comparison.json"
        data = load(prior_report)
        if data.get("screen_passed") is not True:
            raise ValueError("DEV100 has not passed")
        scope.update(prior_report=str(prior_report),prior_report_sha256=file_hash(prior_report))
    new = [row for row in panel if row["qid"] not in previous]
    if len(new)!=size-previous_size or any(row["gold_review_required"] for row in new):
        raise ValueError("Unexpected incremental size or unreviewed Gold")
    with sqlite3.connect((root/"events.sqlite").as_uri()+"?mode=ro",uri=True) as db:
        current = {(j["candidate_id"],j["qid"]) for raw, in db.execute("SELECT identity_json FROM scheduling_jobs")
                   for j in [json.loads(raw)]}
    for row in new:
        qid = row["qid"]
        if any((arm,qid) in current for arm in ("BASELINE",CANDIDATE)):
            raise ValueError("Incremental qid already has queue history, reconcile before planning")
        if row["baseline"] != "MISSING_SAME_CHAIN":
            raise ValueError("Existing eligible baseline evidence must be reused")
        scope["candidate_qids"].append(qid)
        scope["baseline_qids"].append(qid)

    scripts = Path(os.environ.get("RSI_F5_HOST_TOOLS",
        str(Path(__file__).resolve().parent / "rsi_host_tools"))).resolve(strict=True)
    sys.path.insert(1, str(scripts))
    from f5_judge_inputs import RUBRIC
    from f5_nested_panel_inputs import load_nested_panels
    nested=load_nested_panels(manifest_path,expected_manifest_sha256=config["panel_sha256"],
        archive_csv=Path(config["source_csv"]),expected_source_sha256=config["source_sha256"],
        dev20_selection_path=Path(config["dev20_selection"]),expected_dev20_sha256=config["dev20_sha256"])
    by_id={case.case.item_id:case for case in nested.cases}
    directory=root/f"expansion-{size}"
    directory.mkdir(exist_ok=False)
    write(directory/"scope.json",scope)
    pin=file_hash(directory/"scope.json")
    cases=[]
    for row in new:
        qid=row["qid"]
        gold=by_id[qid]
        if gold.review_required or gold.ordinal!=row["ordinal"]:
            raise ValueError("Frozen audited Gold does not bind expansion ordinal")
        judge={"gold_sha256":sha256(gold.case.gold.encode()).hexdigest(),
               "rubric_sha256":sha256(RUBRIC.encode()).hexdigest(),
               "judge_prompt_sha256":file_hash(scripts/"f5_judge_runner.py")}
        for arm,candidate in (("BASELINE","BASELINE"),("PROMPT",CANDIDATE)):
            cases.append({"identity":{"experiment_id":f"f5-local-expansion-{size}","round_id":f"dev{size}",
                "candidate_id":candidate,"stage":f"dev{size}","qid":qid,"repeat_id":"1"},
                "qa":{"arm":arm,"ordinal":row["ordinal"],"expansion_size":size,
                      "expansion_scope_sha256":pin},"judge":judge})
    plan={"mode":"LOCAL_LIVE_F5","cases":cases}
    write(directory/"plan.json",plan)
    (directory/"plan.sha256").write_text(digest(plan),encoding="ascii")
    print(json.dumps({"status":"PREPARED_NO_SEND","stage":size,"candidate_qa":len(new),
                      "missing_baseline_qa":len(new),"max_initial_grades":len(cases),"plan_sha256":digest(plan)}))


if __name__=="__main__":
    prepare(Path(sys.argv[1]).resolve(), int(sys.argv[2]))

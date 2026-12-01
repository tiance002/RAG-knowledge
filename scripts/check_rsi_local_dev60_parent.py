"""Evaluate a pinned native comparison with the existing DEV60 gate, without sending."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from rsik.events import digest
from rsik.f5_pair_gate import adjudicate_pairs


def read(path):
    return json.loads(path.read_bytes())


def main():
    report_path = Path(sys.argv[1])
    output_path = Path(sys.argv[2])
    report = read(report_path)
    f5 = Path("var/rsi-first-stage/f5")
    frozen_path = f5/"f5-dev20-r3-frozen-run.json"
    frozen_raw = frozen_path.read_bytes()
    assert sha256(frozen_raw).hexdigest() == "25f670b9062612a0f3176989173b317f69d56460fbd8b3f103f285f1fcb51702"
    frozen = json.loads(frozen_raw)
    assert report["panel_sha256"] == frozen["panel_sha256"]
    status = report["native_queue_snapshot"].get("qa_judge_status_counts",report["native_queue_snapshot"]["job_status_counts"])
    stage_settled = not any(value and key.rsplit(":",1)[-1] in {"READY","RUNNING"}
                            for key,value in status.items())
    results = {}
    for arm in ("PROMPT","PARAMETER"):
        evidence = report["paired_vs_baseline"][arm]["rows"]
        assert len(evidence) == 60
        objective = next(row["objectives"]["dev60"] for row in frozen["arms"] if row["direction"]==arm)
        strict = []
        mismatches = 0
        for observed in evidence:
            compatible = observed["parent_retrieval_deadline_seconds"] == observed["candidate_retrieval_deadline_seconds"] == 30
            if observed["grade_pair_state"] == "PAIRED" and not compatible:
                mismatches += 1
            parent_metrics, candidate_metrics = {}, {}
            for key, old, new in (
                ("end_to_end_seconds", observed.get("baseline_latency_s"), observed.get("candidate_latency_s")),
                ("answer_input_tokens", observed.get("baseline_input_tokens"), observed.get("candidate_input_tokens")),
            ):
                if compatible and isinstance(old,(int,float)) and isinstance(new,(int,float)):
                    parent_metrics[key],candidate_metrics[key]=old,new
            strict.append({"qid":observed["qid"],"strata":[],
                           "parent_grade":observed.get("assessment_parent_grade") if compatible else None,
                           "candidate_grade":observed.get("candidate_grade") if compatible else None,
                           "parent_metrics":parent_metrics,"candidate_metrics":candidate_metrics})
        gate = adjudicate_pairs(phase=60, rows=strict, objective=objective)
        results[arm] = {"same_deadline_gate":gate,"frozen_objective":objective,
                        "excluded_profile_mismatch_grade_pairs":mismatches,
                        "eligible_for_expansion":stage_settled and gate["decision"]=="ADVANCE",
                        "eligible_for_development_parent":False,
                        "parent_admission_status":"REQUIRES_LARGER_PAIRED_STAGE"}
    with output_path.open("x",encoding="utf-8") as output:
        json.dump({"schema":"F5_LOCAL_DEV60_PARENT_QUALIFICATION_V1",
                   "comparison_sha256":sha256(report_path.read_bytes()).hexdigest(),
                   "panel_sha256":frozen["panel_sha256"],"stage_settled":stage_settled,
                   "decisions":results,"new_model_calls":0},output,indent=2,ensure_ascii=False)
    print(json.dumps({arm:{"valid_pairs":info["same_deadline_gate"]["valid_pairs"],
                          "decision":info["same_deadline_gate"]["decision"],
                          "expansion_eligible":info["eligible_for_expansion"],
                          "parent_eligible":info["eligible_for_development_parent"]}
                      for arm,info in results.items()}))


if __name__ == "__main__":
    main()

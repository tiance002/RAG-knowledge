"""Project a settled sibling assessment using the existing offline metrics."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path

from report_dev60_native import case_metrics, sha256_file
from report_expansion import markdown_table, require
from report_latency_dev20 import augment, summary


GROUPS = ("BASELINE", "PROMPT", "PARAMETER")


def checked_json(path, expected):
    raw = path.read_bytes()
    require(sha256(raw).hexdigest() == expected, f"Receipt digest mismatch: {path}")
    return json.loads(raw)


def projected_case(qid, row, *, arm, source_sha256, qrel, root):
    entry = {"qid": qid, "grade": row.get("grade"), "metrics": {}}
    if not row.get("qa_path"):
        require(entry["grade"] is None and row.get("status") in {"FAILED", "UNKNOWN"},
                f"Missing QA provenance: {qid}")
        return {**entry, "qa_status": row["status"]}
    path = Path(row["qa_path"]).resolve(strict=True)
    require(path.is_relative_to(root), f"QA receipt outside the frozen run: {qid}")
    receipt = checked_json(path, row["qa_receipt_sha256"])
    require(receipt.get("status") == "RETURNED" and receipt.get("evidence_mode") == "LIVE_METERED"
            and type(receipt.get("actual_external_calls")) is int and receipt["actual_external_calls"] > 0
            and receipt.get("case_id") == qid and receipt.get("arm_id") == arm
            and receipt.get("effective_retrieval_deadline_seconds") == 50
            and receipt.get("source", {}).get("source_manifest_sha256") == source_sha256,
            f"QA receipt does not match the measured cohort: {qid}")
    entry.update(qa_path=str(path), qa_receipt_sha256=row["qa_receipt_sha256"],
                 qa_status=receipt["status"], judge_job_id=row.get("judge_job_id"))
    validated = receipt.get("validation_errors") == []
    entry["metrics"] = case_metrics({**receipt, "dev60_guard": {"complete": validated}}, qrel)
    augment(entry, receipt)
    return entry


def project(root):
    directory = root / "stage1-prompt-parameter-next"
    scope_path = directory / "siblings/scope.json"
    assessment_path = directory / "siblings/initial-assessment.json"
    assessment_hash = sha256_file(assessment_path)
    assessment = checked_json(assessment_path, assessment_hash)
    require(assessment["schema"] == "F5_LOCAL_FOLLOWUP_SCREEN_V1", "Unexpected assessment schema")
    scope = checked_json(scope_path, assessment["scope_sha256"])
    readiness = checked_json(directory / "readiness-r2.json", scope["readiness_sha256"])
    overlay = checked_json(root / "latency-dev20/judge-recovery-overlay.json",
                           readiness["judge_recovery_sha256"])
    historical = checked_json(Path(overlay["original_report"]), overlay["original_report_sha256"])
    binding = historical["qrel_binding"]
    document = checked_json(Path(binding["path"]), binding["sha256"])
    for field in ("schema", "panel_sha256", "snapshot_ready_sha256"):
        require(document[field] == binding[field], f"Qrel binding mismatch: {field}")
    qrels = {row["qid"]: {**row, "snapshot_ready_sha256": binding["snapshot_ready_sha256"]}
             for row in document["rows"]}
    require(len(qrels) == len(document["rows"]), "Duplicate Qrel qid")
    qids = scope["qids"]
    require(len(qids) == len(set(qids)) == 20, "Expected exactly twenty unique qids")
    measurements = {"BASELINE": assessment["baseline"], **assessment["candidates"]}
    require(set(measurements) == set(GROUPS), "Unexpected evaluation arms")
    arms = {}
    for group in GROUPS:
        rows = measurements[group]
        require(set(rows) == set(qids), f"Different question population: {group}")
        arm = group if group == "BASELINE" else scope["candidates"][group]["candidate_id"]
        cases = [projected_case(qid, rows[qid], arm=arm, source_sha256=scope["candidate_source_sha256"],
                                qrel=qrels.get(qid), root=root) for qid in qids]
        arms[group] = {"status": "REPORTED", "candidate_id": arm, "cases": cases,
                       "summary": summary(cases)}
    common_qrel = set.intersection(*({row["qid"] for row in group["cases"]
                                     if row["metrics"].get("qrel")} for group in arms.values()))
    for group in arms.values():
        group["common_qrel_macro_mean"] = summary(
            [row for row in group["cases"] if row["qid"] in common_qrel])["qrel_macro_mean"]
    arms["CODE（暂停）"] = {"status": "NOT_RUN", "cases": [], "summary": summary([])}
    return {"schema": "F5_SIBLING_OBSERVED_METRICS_V1", "assessment_sha256": assessment_hash,
            "scope_sha256": assessment["scope_sha256"], "qrel_binding": binding,
            "common_qrel_qids": sorted(common_qrel), "arms": arms, "new_model_calls": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    report = project(root)
    directory = root / "stage1-prompt-parameter-next/siblings"
    (directory / "comparison-metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    grades = ["| 组别 | 完全正确 | 只核心正确 | 错误 | 未判定 |",
              "|---|---:|---:|---:|---:|"]
    for label, arm in report["arms"].items():
        values = arm["summary"]
        counts = values["grade_counts"]
        result = (f"{counts['COMPLETE_CORRECT']} | {counts['CORE_ONLY']} | "
                  f"{counts['INCORRECT']} | {values['unknown_or_ungraded_cases']}"
                  if arm["status"] != "NOT_RUN" else "— | — | — | —")
        grades.append(f"| {label} | {result} |")
    (directory / "comparison-metrics.zh.md").write_text(
        "\n".join(grades) + "\n\n" + markdown_table(report) + "\n\nToken 列为问答链路已观测用量。"
        "各组共用的 Qrel 子集及分阶段耗时见 JSON。代码组暂停。\n", encoding="utf-8")


if __name__ == "__main__":
    main()

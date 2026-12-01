#!/usr/bin/env python3
"""Read-only DEV100/160 expansion reporting; never dispatches QA or model calls."""
from __future__ import annotations

import argparse
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import time

from report_dev60_native import case_metrics, metric_summary, read_json, sha256_file, GRADES

DEFAULT_RUN = Path(r"D:\RSI-local\runs\dev60-native-r1")
GATE_PATH = Path(r"D:\RSI-local\historical\dev20-r3\kit\rsik\f5_pair_gate.py")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def pin(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": sha256_file(path), "bytes": path.stat().st_size}


def read_jobs_snapshot(database, experiment_id):
    """Retry transient Windows journal recovery without opening SQLite writable."""
    retries = []
    for attempt in range(5):
        try:
            with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro", uri=True,
                                         timeout=2)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                version = connection.execute("PRAGMA data_version").fetchone()[0]
                jobs, statuses = {}, {}
                for record in connection.execute("SELECT * FROM scheduling_jobs"):
                    identity = json.loads(record["identity_json"])
                    if identity.get("experiment_id") != experiment_id:
                        continue
                    statuses[record["status"]] = statuses.get(record["status"], 0)+1
                    key = (record["kind"], json.dumps(identity, sort_keys=True))
                    require(key not in jobs, "Duplicate native job identity")
                    jobs[key] = dict(record)
            return jobs, statuses, version, retries
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 255
            transient = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY)
            if not transient or attempt == 4:
                raise
            retries.append({"attempt": attempt+1, "error": str(error), "sqlite_errorcode": code})
            time.sleep((0.1, 0.25, 0.5, 1.0)[attempt])


def excluded_observation(run_dir, arm, qa, identity, entry, scope_path, panel_sha):
    """Retain terminal raw observations separately; never promote them into metrics/grades."""
    artifacts = []
    for directory in sorted((run_dir/"qa-attempts"/arm).glob(f"**/{qa['job_id'][:16]}-a*")):
        receipt_path, summary_path, command_path = (directory/name for name in
                                                   ("receipt.json", "summary.json", "command.json"))
        if not all(path.is_file() for path in (receipt_path, summary_path, command_path)):
            continue
        receipt, summary, command = map(read_json, (receipt_path, summary_path, command_path))
        pins = receipt.get("frozen_input_pins", {})
        exact_identity = (receipt.get("case_id") == identity["qid"]
            and receipt.get("arm_id") == identity["candidate_id"]
            and receipt.get("attempt_id") == directory.name
            and summary.get("qid") == identity["qid"]
            and summary.get("arm_id") == arm
            and summary.get("attempt_id") == directory.name
            and command.get("qid") == identity["qid"]
            and command.get("arm_id") == arm
            and command.get("attempt_id") == directory.name
            and pins.get("ordinal") == entry["qa"]["ordinal"]
            and pins.get("manifest_sha256") == panel_sha
            and pins.get("expansion_scope_sha256") == sha256_file(scope_path))
        raw_sse = directory/"raw.sse"
        sse_bound = raw_sse.is_file() and sha256_file(raw_sse) == receipt.get("sse_sha256")
        files = [pin(path) for path in (receipt_path, summary_path, command_path)]
        if raw_sse.is_file():
            files.append(pin(raw_sse))
        verified = exact_identity and sse_bound
        artifacts.append({"job_id": qa["job_id"], "attempt_id": directory.name,
            "excluded_from_main_summary": True, "excluded_from_gate": True,
            "grade": None, "native_status": qa["status"],
            "reason": qa.get("failure_reason") or "NON_DONE_QA",
            "validation_errors": receipt.get("validation_errors"),
            "unknown_wire_ids": receipt.get("unknown_wire_ids"),
            "raw_receipt_status": receipt.get("status"),
            "identity_verified": exact_identity, "sse_hash_verified": sse_bound,
            "observation_metrics": case_metrics(receipt, None) if verified else None,
            "metric_retention_reason": "Verified raw terminal observation; billing/eligibility remains unresolved"
                if verified else "Raw evidence retained; identity or SSE hash binding insufficient for metric use",
            "source_lookups": files})
    return artifacts


def group_summary(rows):
    result = metric_summary(rows)
    usage_rows = [row for row in rows if row.get("metrics", {}).get("usage")]
    measured = sum(row["metrics"]["usage"].get("known_wire_count", 0) > 0 for row in usage_rows)
    result["provider_usage"].update(measured_cases=measured,
        fully_measured_cases=sum(row["metrics"]["usage"].get("known_wire_count", 0) > 0
            and row["metrics"]["usage"].get("unknown_wire_count", 0) == 0 for row in usage_rows),
        planned_cases=len(rows), unmeasured_cases=len(rows)-measured)
    result["end_to_end_seconds"]["trimmed_n"] = max(0, result["end_to_end_seconds"]["n"]-1)
    return result


def markdown_table(report):
    def number(value, percent=False):
        if value is None:
            return "N/A"
        return f"{value:.2%}" if percent else f"{value:.3f}"
    lines = ["| 组别 | 评价覆盖 | 完全正确（已评价/计划） | 检索 Recall / Precision | 交付 Recall / Precision | Qrel 样本 | 输入 / 输出 Tokens（实测样本） | 去掉单次最大延迟后均值（秒） | 延迟样本（裁剪后） |",
             "|---|---|---|---|---|---|---|---|---|"]
    for arm, data in report["arms"].items():
        summary = data["summary"]
        qrel = summary["qrel_macro_mean"] or {}
        retrieval = qrel.get("search", {})
        delivered = qrel.get("delivered", {})
        usage, latency = summary["provider_usage"], summary["end_to_end_seconds"]
        tokens = (f"{usage['input_tokens']} / {usage['output_tokens']}"
                  if usage["known_unique_wires"] else "N/A")
        known_rate = summary['complete_correct_rate_known']
        planned_rate = summary['complete_correct_rate_all_planned'] if summary['graded_cases'] else None
        label = arm + ("（归档，未扩评）" if data["status"] == "ARCHIVED_NOT_EXPANDED" else "")
        lines.append(f"| {label} | {summary['graded_cases']}/{summary['planned_cases']} | "
            f"{number(known_rate, True)} / {number(planned_rate, True)} | "
            f"{number(retrieval.get('recall'), True)} / {number(retrieval.get('precision'), True)} | "
            f"{number(delivered.get('recall'), True)} / {number(delivered.get('precision'), True)} | "
            f"{summary['qrel_case_count']}/{summary['planned_cases']} | {tokens} ({usage['measured_cases']}/{usage['planned_cases']}) | "
            f"{number(latency['mean_drop_single_longest'])} | {latency['n']} ({latency['trimmed_n']}) |")
    lines.extend(["", "Recall/Precision 为有已绑定 Qrel 且原始检索与引用证据充分的样本宏平均。Tokens 来自去重后的实际调用 usage，缺失 usage 不按零计算；实测样本可能仅含部分调用，完整覆盖与缺失调用数见 comparison.json。延迟仅对实测样本删除一次最大值；单样本无法计算裁剪均值。归档组新增题保持未评价，与主候选覆盖范围不同。"])
    return "\n".join(lines)


def gate_rows(rows, objective, size, gate_path=GATE_PATH):
    """Run original engine, deriving only DEV100 panel/coverage policy explicitly."""
    spec = importlib.util.spec_from_file_location("f5_original_pair_gate", gate_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.adjudicate_pairs(phase="DEV200", rows=rows, objective=objective,
                                     final_panel_size=160)
    if size == 160:
        return result
    # Original engine still computes every objective/protection/stratum guard.
    # Remove just its DEV160 panel-size requirements for this diagnostic screen.
    reasons = [reason for reason in result["reason_codes"]
               if reason not in {"INCOMPLETE_PANEL", "INSUFFICIENT_VALID_PAIRS"}]
    if len(rows) != 100:
        reasons.insert(0, "INCOMPLETE_PANEL")
    if result["valid_pairs"] < 92:
        reasons.insert(0, "INSUFFICIENT_VALID_PAIRS")
    incomplete = any(reason.startswith(("INSUFFICIENT_", "INCOMPLETE_"))
                     or reason.endswith("_INCOMPLETE") for reason in reasons)
    result.update(phase="DEV100_DIAGNOSTIC", expected_pairs=100,
                  minimum_valid_pairs=92, missing_pairs=100-len(rows), reason_codes=reasons,
                  decision="INCONCLUSIVE" if incomplete else "REJECTED" if reasons else "ADVANCE",
                  policy="92 exact-profile pairs permit 152 final pairs after 60 further cases; diagnostic only")
    return result


def build_report(size, run_dir=DEFAULT_RUN, expansion_dir=None, policy_path=None,
                 output_dir=None):
    require(size in (100, 160), "size must be 100 or 160")
    run_dir = Path(run_dir)
    expansion_dir = Path(expansion_dir) if expansion_dir else run_dir / f"expansion-{size}"
    scope_path, plan_path = expansion_dir / "scope.json", expansion_dir / "plan.json"
    scope, plan = read_json(scope_path), read_json(plan_path)
    require(scope.get("schema") == "F5_LOCAL_EXPANSION_SCOPE_V1", "Unexpected scope schema")
    require(scope.get("size") == size, "Scope size mismatch")
    panel = scope["panel_qids"]
    require(len(panel) == size and len(set(panel)) == size, "Panel must contain exact unique qids")
    candidate_id = scope["candidate_id"]
    require(candidate_id == "F5-PROMPT-9f348388b741", "Only frozen PRIMARY prompt may expand")
    initial_dir = Path((run_dir / "final-report-directory.txt").read_text(encoding="utf-8-sig").strip())
    initial_path = initial_dir / "comparison.json"
    initial = read_json(initial_path)
    eligibility_path = initial_dir / "parent-eligibility.json"
    eligibility = read_json(eligibility_path)
    require(eligibility["comparison_sha256"] == sha256_file(initial_path), "Initial report pin mismatch")
    objective = eligibility["decisions"]["PROMPT"]["frozen_objective"]
    require(scope.get("objective") == objective, "Scope objective differs from frozen PRIMARY objective")
    require(objective["metric"] == "complete_correct" and objective["direction"] == "maximize",
            "PRIMARY complete_correct objective required")
    sources = [pin(initial_path), pin(eligibility_path), pin(scope_path), pin(plan_path), pin(GATE_PATH), pin(__file__)]
    qrel_path = Path(initial["qrel_binding"]["path"])
    require(sha256_file(qrel_path) == initial["qrel_binding"]["sha256"], "Frozen rebound Qrel hash mismatch")
    qrel_document = read_json(qrel_path)
    require(qrel_document.get("schema") == "F5_REBOUND_QREL_IDS_V1"
            and qrel_document.get("panel_sha256") == initial["panel_sha256"], "Qrel panel/schema mismatch")
    qrel_rows = {row["qid"]: row for row in qrel_document["rows"]}
    require(len(qrel_rows) == len(qrel_document["rows"]), "Duplicate Qrel qid")
    sources.append(pin(qrel_path))
    if policy_path:
        supplied = read_json(Path(policy_path))
        require(supplied["objective"] == objective and supplied["dev100_minimum_valid_pairs"] == 92
                and supplied["dev160_minimum_valid_pairs"] == 152, "Policy override changes frozen guards")
        sources.append(pin(policy_path))
    prior = initial
    if scope.get("prior_report"):
        prior_path = Path(scope["prior_report"])
        require(scope.get("prior_report_sha256") == sha256_file(prior_path), "Prior report pin mismatch")
        prior = read_json(prior_path)
        require(prior.get("candidate_id") == candidate_id, "Prior report candidate mismatch")
        require(prior.get("panel_qids") == panel[:prior["cohort_size_per_arm"]], "Prior panel is not exact prefix")
        sources.append(pin(prior_path))
    require([row["qid"] for row in initial["arms"]["BASELINE"]["cases"]] == panel[:60],
            "Initial DEV60 panel is not exact expansion prefix")
    groups = {arm: {row["qid"]: deepcopy(row) for row in prior["arms"][arm]["cases"]}
              for arm in ("BASELINE", "PROMPT", "PARAMETER", "CODE_ARCHIVE")}
    for arm, field in (("BASELINE", "baseline_qids"), ("PROMPT", "candidate_qids")):
        incremental = scope[field]
        require(len(set(incremental)) == len(incremental) and set(incremental) <= set(panel),
                f"Invalid {field}")
        require(not any(qid in groups[arm] for qid in incremental),
                f"Scope attempts to rerun a prior {arm} case (including unresolved evidence)")
    entries = plan["cases"]
    expected = {(arm, qid) for arm, field in (("BASELINE", "baseline_qids"),
                (candidate_id, "candidate_qids")) for qid in scope[field]}
    identities = [(entry["identity"]["candidate_id"], entry["identity"]["qid"]) for entry in entries]
    require(len(identities) == len(set(identities)) and set(identities) == expected,
            "Plan must match scope incremental cases exactly")
    experiment_id = f"f5-local-expansion-{size}"
    database = run_dir / "events.sqlite"
    jobs, statuses, data_version, read_retries = read_jobs_snapshot(database, experiment_id)
    planned_jobs = []
    for entry in entries:
        identity = entry["identity"]
        require(identity["experiment_id"] == experiment_id, "Wrong plan experiment id")
        qid = identity["qid"]
        arm = "BASELINE" if identity["candidate_id"] == "BASELINE" else "PROMPT"
        ordinal = entry["qa"]["ordinal"]
        require(type(ordinal) is int and ordinal > 0, "Invalid frozen plan ordinal")
        canonical = json.dumps(identity, sort_keys=True)
        qa, judge = jobs.get(("qa", canonical)), jobs.get(("judge", canonical))
        row = {"qid": qid, "ordinal": ordinal, "panel_position": panel.index(qid)+1,
               "grade": None, "metrics": {},
               "grade_state": "QA_" + (qa["status"] if qa else "MISSING"),
               "grade_source": None, "provenance": {"experiment_id": experiment_id}}
        planned_jobs.append({"qid": qid, "arm": arm, "qa_status": qa["status"] if qa else None,
                             "judge_status": judge["status"] if judge else None})
        if qa and qa["status"] in ("UNKNOWN", "FAILED", "CANCELLED"):
            row["excluded_observations"] = excluded_observation(run_dir, arm, qa, identity, entry,
                                                               scope_path, initial["panel_sha256"])
            row["exclusion_reason"] = qa.get("failure_reason") or "NON_DONE_QA"
            for observation in row["excluded_observations"]:
                sources.extend(observation["source_lookups"])
        if qa and qa["status"] == "DONE":
            output = json.loads(qa["output_json"])
            receipt_path = Path(output["receipt_path"])
            require(sha256_file(receipt_path) == output["receipt_sha256"], "QA receipt hash mismatch")
            receipt = read_json(receipt_path)
            receipt_pins = receipt.get("frozen_input_pins", {})
            require(receipt == output["receipt"] and receipt["case_id"] == qid
                    and receipt["arm_id"] == identity["candidate_id"]
                    and receipt_pins.get("ordinal") == ordinal
                    and receipt_pins.get("manifest_sha256") == initial["panel_sha256"]
                    and receipt_pins.get("expansion_scope_sha256") == sha256_file(scope_path),
                    "QA receipt identity/scope mismatch")
            qrel = qrel_rows.get(qid)
            require(qrel is not None and qrel.get("ordinal") == ordinal,
                    "Native QA qid/ordinal differs from frozen rebound Qrel panel")
            bound_qrel = {**qrel, "snapshot_ready_sha256": qrel_document["snapshot_ready_sha256"]}
            # Native runner records its verified checks as validation_errors and
            # frozen_input_pins rather than the historical dev60_guard field.
            # Adapt only this guard for the shared calculation; preserve raw receipt.
            native_valid = receipt.get("status") == "RETURNED" and receipt.get("validation_errors") == []
            metric_view = {**receipt, "dev60_guard": {"complete": native_valid}}
            row.update(metrics=case_metrics(metric_view, bound_qrel), qa_source=str(receipt_path),
                       qa_receipt_sha256=output["receipt_sha256"], grade_state="JUDGE_MISSING")
            row["qrel_evidence"] = {"path": str(qrel_path), "qid": qid, "ordinal": ordinal,
                "qrel_defined": qrel.get("qrel_defined"),
                "snapshot_matches": receipt.get("snapshot_ready_sha256") == qrel_document["snapshot_ready_sha256"],
                "guard_source": "native validation_errors empty plus exact frozen_input_pins and receipt hash",
                "metrics_measured": row["metrics"]["qrel"] is not None}
            sources.append(pin(receipt_path))
            if judge:
                row["grade_state"] = "JUDGE_" + judge["status"]
                if judge["status"] == "DONE":
                    grade_output = json.loads(judge["output_json"])
                    require(grade_output["binding"] == {"answer_sha256": output["answer_sha256"], **entry["judge"]},
                            "Judge binding differs from QA and frozen plan")
                    detail = grade_output["receipt"]
                    require(detail["qid"] == qid and detail["qa_receipt_sha256"] == output["receipt_sha256"],
                            "Judge receipt identity mismatch")
                    verdict = grade_output["verdict"]
                    grade = verdict.get("answer_grade") if isinstance(verdict, dict) else verdict
                    row.update(grade=grade if grade in GRADES else None, grade_source="NATIVE_PAID_JUDGE")
                    row["provenance"].update(qa_job_id=qa["job_id"], judge_job_id=judge["job_id"])
                    row["native_judge_evidence"] = {"receipt": detail,
                        "binding": grade_output["binding"], "verdict": verdict}
        groups[arm][qid] = row
    for arm in groups:
        for ordinal, qid in enumerate(panel, 1):
            groups[arm].setdefault(qid, {"qid": qid, "ordinal": ordinal, "grade": None,
                "metrics": {}, "grade_state": "ARCHIVED_NOT_EXPANDED" if arm in ("PARAMETER", "CODE_ARCHIVE") else "MISSING"})
    initial_pairs = {row["qid"]: row for row in initial["paired_vs_baseline"]["PROMPT"]["rows"]}
    pairs = []
    for qid in panel:
        baseline, candidate = groups["BASELINE"][qid], groups["PROMPT"][qid]
        parent_grade = baseline.get("grade")
        parent_source = baseline.get("grade_source")
        if qid in initial_pairs:
            parent_grade = initial_pairs[qid]["assessment_parent_grade"]
            parent_source = initial_pairs[qid].get("parent_grade_source")
        parent_metrics, candidate_metrics = baseline.get("metrics", {}), candidate.get("metrics", {})
        deadline = parent_metrics.get("retrieval_deadline_seconds")
        matched = deadline in (30, 50) and deadline == candidate_metrics.get("retrieval_deadline_seconds")
        numeric = lambda metrics: {name: value for name, value in metrics.items()
                                  if isinstance(value, (int, float)) and not isinstance(value, bool)}
        pairs.append({"qid": qid, "strata": scope.get("strata_by_qid", {}).get(qid, []),
                      "parent_grade": parent_grade if matched else None,
                      "candidate_grade": candidate.get("grade") if matched else None,
                      "parent_metrics": numeric(parent_metrics), "candidate_metrics": numeric(candidate_metrics),
                      "parent_grade_source": parent_source, "candidate_grade_source": candidate.get("grade_source"),
                      "profile": f"both_{int(deadline)}s" if matched else "MISMATCH_OR_UNKNOWN",
                      "parent_deadline_seconds": deadline,
                      "candidate_deadline_seconds": candidate_metrics.get("retrieval_deadline_seconds")})
    gate = gate_rows(pairs, objective, size)
    settled = all(row["qa_status"] in ("DONE", "FAILED", "UNKNOWN", "CANCELLED")
                  and (row["qa_status"] != "DONE" or row["judge_status"] in ("DONE", "FAILED", "UNKNOWN", "CANCELLED"))
                  for row in planned_jobs)
    report = {"schema": "F5_LOCAL_EXPANSION_COMPARISON_V1", "size": size,
        "created_utc": datetime.now(timezone.utc).isoformat(), "candidate_id": candidate_id,
        "cohort_size_per_arm": size, "panel_qids": panel, "objective": objective,
        "model_calls": 0, "stage_settled": settled,
        "screen_passed": size == 100 and settled and gate["decision"] == "ADVANCE",
        "parent_eligible": size == 160 and settled and gate["decision"] == "ADMITTED",
        "gate": gate, "paired_vs_baseline": {"PROMPT": {"rows": pairs}},
        "profile_valid_pairs": {profile: sum(row["profile"] == profile and row["parent_grade"] in GRADES
            and row["candidate_grade"] in GRADES for row in pairs) for profile in ("both_30s", "both_50s")},
        "arms": {arm: {"label": initial["arms"][arm]["label"],
            "config_sha256": initial["arms"][arm].get("config_sha256"),
            "status": "ARCHIVED_NOT_EXPANDED" if arm in ("PARAMETER", "CODE_ARCHIVE") else "PRIMARY_COMPARISON",
            "summary": group_summary(list(rows.values())), "cases": [rows[qid] for qid in panel]}
            for arm, rows in groups.items()},
        "policy": {"dev100_minimum_valid_pairs": 92, "dev160_minimum_valid_pairs": 152,
            "dev100_diagnostic_only": True, "deadline_policy": "exact per-qid 30/30 or 50/50; no cross-profile pairs"},
        "native_queue_snapshot": {"db_path": str(database), "read_only": True,
            "data_version": data_version, "read_retries": read_retries,
            "statuses": statuses, "planned_jobs": planned_jobs},
        "excluded_observation_policy": "Terminal non-DONE QA raw usage/timing are retained per case in excluded_observations only; excluded from main group summaries, paired metrics, grade and eligibility.",
        "source_lookups": sources,
        "qrel_binding": {**pin(qrel_path), "schema": qrel_document["schema"],
            "panel_sha256": qrel_document["panel_sha256"],
            "snapshot_ready_sha256": qrel_document["snapshot_ready_sha256"],
            "eligible_panel_qids": sum(bool(qrel_rows.get(qid, {}).get("qrel_defined")) for qid in panel)},
        "limitations": ["Development panel only; this report alone does not authorize release or production switching.",
            "PARAMETER and CODE remain archived and were not expanded; added rows are unavailable.",
            "Qrel metrics require exact frozen qid/ordinal and snapshot plus raw retrieval/citation evidence; missing Qrels are unavailable, not zero."]}
    if output_dir:
        destination = Path(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "comparison.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
        (destination / "comparison.md").write_text(
            f"# DEV{size} expansion\n\nGate: {gate['decision']}; valid pairs: {gate['valid_pairs']}/{size}; "
            f"required: {gate['minimum_valid_pairs']}.\n\n"
            f"Settled: {settled}; screen passed: {report['screen_passed']}; parent eligible: {report['parent_eligible']}.\n\n"
            "PARAMETER and CODE are archived, not expanded. Profile cohorts, per-case provenance and original guard results are in comparison.json.\n\n"
            + markdown_table(report) + "\n",
            encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, choices=(100, 160), required=True)
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--expansion-dir", type=Path)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    expansion = args.expansion_dir or args.run_dir / f"expansion-{args.size}"
    destination = args.output_dir or expansion / "reports" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    report = build_report(args.size, args.run_dir, expansion, args.policy, destination)
    print(json.dumps({"output_dir": str(destination), "gate": report["gate"]["decision"],
                      "screen_passed": report["screen_passed"], "parent_eligible": report["parent_eligible"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

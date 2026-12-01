#!/usr/bin/env python3
"""Build a repeatable read-only DEV60 comparison from native and archived F5 evidence.

No provider, Celery, Redis, or application calls are made. Each invocation writes
only a new uniquely named report directory below --output-root.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import hashlib
import json
import math
import sqlite3
from pathlib import Path
from statistics import mean, median
from typing import Any

DEFAULT_ROOT = Path(r"D:\RSI-local")
DEFAULT_RUN = DEFAULT_ROOT / "runs" / "dev60-native-r1"
DEFAULT_AUDIT = DEFAULT_ROOT / "runs" / "dev60-historical-judge-audit.json"
DEFAULT_BASELINE_ADDON = DEFAULT_ROOT / "historical" / "dev60-missing-baseline-30s-r1" / "BASELINE"
DEFAULT_PROMPT_R7 = DEFAULT_ROOT / "historical" / "dev60-r7" / "receipts" / "F5-PROMPT-9f348388b741"
DEFAULT_PARAMETER_R7 = DEFAULT_ROOT / "historical" / "dev60-r7" / "receipts" / "F5-PARAMETER-9f348388b741"
DEFAULT_PROMPT_R8 = DEFAULT_ROOT / "historical" / "dev60-r8" / "receipts" / "F5-PROMPT-9f348388b741"
DEFAULT_OUTPUT = DEFAULT_ROOT / "runs" / "dev60-native-r1-reports"
WORKTREE_F5 = Path(r"C:\Users\22088\.codex\worktrees\rsi-s2\RAG knowledge\var\rsi-first-stage\f5")
GRADES = ("COMPLETE_CORRECT", "CORE_ONLY", "INCORRECT")
ARMS = {
    "BASELINE": ("Baseline", "403087418fe6cc6fecb2cccef3a2670cf74145e86cd711be55e111dabbb5817a"),
    "PROMPT": ("Prompt", "b7893c7ba1eb835797e16b1fe98efda3f2fa5a6e642fbc645b0b9ff39a8de521"),
    "PARAMETER": ("Parameter", "9bc8a40bca77465bca4420c9b12a17a079be3932d16c8226dce3ce508664f702"),
    "CODE_ARCHIVE": ("Code archival / N/A", None),
}


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def result_grade(value: Any) -> str | None:
    return value if value in GRADES else None


def extract_usage(case: dict[str, Any]) -> dict[str, Any]:
    """Sum actual metered usage once per wire; retain absent usage as unknown."""
    wires: dict[str, dict[str, Any]] = {}
    unknown_wires = set(case.get("unknown_wire_ids", []))
    for attempt in case.get("observations", {}).get("provider", []):
        wire_id = attempt.get("wire_id")
        receipt = attempt.get("receipt")
        if not isinstance(wire_id, str) or not isinstance(receipt, dict):
            continue
        if receipt.get("wire_id") != wire_id:
            continue
        usage = receipt.get("usage")
        if isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0
                                          for key in ("input_tokens", "output_tokens")):
            wires[wire_id] = usage
        elif receipt.get("status") in {"unknown", "pending"} or wire_id in unknown_wires:
            unknown_wires.add(wire_id)
    return {
        "known_wire_count": len(wires),
        "unknown_wire_count": len(unknown_wires),
        "input_tokens": sum(row["input_tokens"] for row in wires.values()),
        "output_tokens": sum(row["output_tokens"] for row in wires.values()),
        "wire_ids": sorted(wires),
        "wire_usage": wires,
        "unknown_wire_ids": sorted(unknown_wires),
    }


def qrel_metrics(case: dict[str, Any], qrel: dict[str, Any] | None) -> dict[str, Any] | None:
    if not qrel or not qrel.get("qrel_defined") or case.get("status") != "RETURNED":
        return None
    if case.get("snapshot_ready_sha256") != qrel.get("snapshot_ready_sha256"):
        return None
    if case.get("dev60_guard", {}).get("complete") is not True:
        return None
    relevant = set(qrel.get("relevant_chunk_ids", []))
    if not relevant:
        return None
    retrievals = case.get("observations", {}).get("retrieval", [])
    if len(retrievals) != 1 or not isinstance(retrievals[0].get("returned_ids"), list):
        return None
    returned = retrievals[0]["returned_ids"]
    if any(not isinstance(chunk, str) or not chunk for chunk in returned):
        return None
    rag = next((event.get("data") for event in reversed(case.get("events", []))
                if event.get("event") == "rag_result"), None)
    if not isinstance(rag, dict) or not isinstance(rag.get("citations"), list):
        return None
    search_groups = [{chunk} for chunk in returned if isinstance(chunk, str) and chunk]
    delivered_groups: dict[str, set[str]] = {}
    for citation in rag["citations"]:
        if not isinstance(citation, dict):
            return None
        chunk = citation.get("chunk_id")
        if not isinstance(chunk, str) or not chunk:
            return None
        members = delivered_groups.setdefault(chunk, {chunk})
        if citation.get("source_mapping_status") == "VERIFIED":
            seeds = citation.get("seed_evidence_ids") or []
            if not isinstance(seeds, list) or any(not isinstance(seed, str) or not seed for seed in seeds):
                return None
            members.update(seeds)

    def score(groups: list[set[str]]) -> dict[str, float]:
        matches = [relevant & group for group in groups]
        hit_count = len(set().union(*matches)) if matches else 0
        return {
            "recall": hit_count / len(relevant),
            "precision": sum(bool(match) for match in matches) / len(groups) if groups else 0.0,
            "rr": next((1.0 / rank for rank, match in enumerate(matches, 1) if match), 0.0),
        }

    return {"search": score(search_groups), "delivered": score(list(delivered_groups.values()))}


def case_metrics(case: dict[str, Any], qrel: dict[str, Any] | None) -> dict[str, Any]:
    retrieval_deadlines = []
    for retrieval in case.get("observations", {}).get("retrieval", []):
        deadline = retrieval.get("metrics", {}).get("retrieval_deadline_seconds")
        if finite_number(deadline):
            retrieval_deadlines.append(deadline)
    metrics: dict[str, Any] = {"end_to_end_seconds": case.get("end_to_end_seconds")
                               if finite_number(case.get("end_to_end_seconds")) else None,
                               "retrieval_deadline_seconds": retrieval_deadlines[0]
                               if retrieval_deadlines and len(set(retrieval_deadlines)) == 1 else None}
    timing = case.get("application_answer_timing")
    metrics["application_first_answer_sse_ms"] = (
        timing.get("application_first_answer_sse_ms")
        if isinstance(timing, dict) and timing.get("status") == "MEASURED"
        and finite_number(timing.get("application_first_answer_sse_ms")) else None)
    metrics["usage"] = extract_usage(case)
    metrics["qrel"] = qrel_metrics(case, qrel)
    metrics["qa_status"] = case.get("status")
    return metrics


def metric_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    grades = [row.get("grade") for row in rows]
    known = [grade for grade in grades if grade in GRADES]
    times = [row["metrics"]["end_to_end_seconds"] for row in rows
             if finite_number(row.get("metrics", {}).get("end_to_end_seconds"))]
    app_times = [row["metrics"]["application_first_answer_sse_ms"] for row in rows
                 if finite_number(row.get("metrics", {}).get("application_first_answer_sse_ms"))]
    qrels = [row["metrics"]["qrel"] for row in rows if row.get("metrics", {}).get("qrel")]
    usage = [row["metrics"]["usage"] for row in rows if row.get("metrics", {}).get("usage")]
    known_by_wire: dict[str, dict[str, int]] = {}
    unknown_wire_ids: set[str] = set()
    known_wires = unknown_wires = 0
    for value in usage:
        for wire_id, wire_usage in value.get("wire_usage", {}).items():
            previous = known_by_wire.setdefault(wire_id, wire_usage)
            if previous != wire_usage:
                raise ValueError(f"Conflicting provider usage for wire {wire_id}")
        unknown_wire_ids.update(value.get("unknown_wire_ids", []))
        known_wires += value["known_wire_count"]
        unknown_wires += value["unknown_wire_count"]
    input_tokens = sum(value["input_tokens"] for value in known_by_wire.values())
    output_tokens = sum(value["output_tokens"] for value in known_by_wire.values())
    grade_counts = {grade: sum(value == grade for value in grades) for grade in GRADES}
    grade_sources: dict[str, int] = {}
    deadline_counts: dict[str, int] = {}
    axes_counts: dict[str, dict[str, int]] = {axis: {} for axis in
                                               ("core_correctness", "faithfulness", "citation_support")}
    for row in rows:
        source = row.get("grade_source")
        if row.get("grade") in GRADES and source:
            grade_sources[source] = grade_sources.get(source, 0) + 1
        deadline = row.get("metrics", {}).get("retrieval_deadline_seconds")
        deadline_key = str(deadline) if finite_number(deadline) else "UNKNOWN"
        deadline_counts[deadline_key] = deadline_counts.get(deadline_key, 0) + 1
        for axis, axis_value in row.get("metrics", {}).get("grade_axes", {}).items():
            if axis in axes_counts and axis_value in {"PASS", "FAIL", "UNKNOWN"}:
                axes_counts[axis][axis_value] = axes_counts[axis].get(axis_value, 0) + 1
    result = {
        "planned_cases": len(rows), "graded_cases": len(known),
        "unknown_or_ungraded_cases": len(rows) - len(known), "grade_counts": grade_counts,
        "grade_source_counts": grade_sources, "retrieval_deadline_case_counts": deadline_counts,
        "graded_axes": axes_counts,
        "complete_correct_rate_known": grade_counts["COMPLETE_CORRECT"] / len(known) if known else None,
        "complete_correct_rate_all_planned": grade_counts["COMPLETE_CORRECT"] / len(rows) if rows else None,
        "at_least_core_rate_known": (grade_counts["COMPLETE_CORRECT"] + grade_counts["CORE_ONLY"]) / len(known) if known else None,
        "end_to_end_seconds": distribution(times),
        "application_first_answer_sse_ms": distribution(app_times),
        "provider_usage": {"known_unique_wires": len(known_by_wire),
                            "unknown_usage_wires": len(unknown_wire_ids) if unknown_wire_ids else unknown_wires,
                            "input_tokens": input_tokens, "output_tokens": output_tokens},
        "qrel_case_count": len(qrels), "qrel_macro_mean": {
            stage: {metric: mean(item[stage][metric] for item in qrels)
                    for metric in ("recall", "precision", "rr")}
            for stage in ("search", "delivered")} if qrels else None,
    }
    return result


def distribution(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "p50": None, "p95": None, "mean": None,
                "mean_drop_single_longest": None, "single_longest": None}
    ordered = sorted(values)
    p95_index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    trimmed = ordered[:-1] if len(ordered) > 1 else []
    return {"n": len(ordered), "p50": median(ordered), "p95": ordered[p95_index],
            "mean": mean(ordered), "mean_drop_single_longest": mean(trimmed) if trimmed else None,
            "single_longest": ordered[-1]}


def add_case(group: dict[int, dict[str, Any]], ordinal: int, qid: str,
             grade: str | None, metrics: dict[str, Any], source: str,
             grade_state: str | None = None, grade_source: str | None = None) -> None:
    current = group.setdefault(ordinal, {"ordinal": ordinal, "qid": qid})
    if current.get("qid") != qid:
        raise ValueError(f"Ordinal/qid mismatch at {ordinal}: {current.get('qid')} != {qid}")
    current.update({"grade": result_grade(grade), "grade_state": grade_state or ("SCORED" if grade in GRADES else "UNKNOWN"),
                    "grade_source": grade_source, "metrics": metrics, "source": source})


def load_plan(run_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    plan_path = run_dir / "plan.json"
    plan = read_json(plan_path)
    if plan.get("mode") != "LOCAL_LIVE_F5" or not isinstance(plan.get("cases"), list):
        raise ValueError("Unexpected native plan schema")
    return plan, plan["cases"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--run-dir", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--worktree-f5", type=Path, default=WORKTREE_F5)
    args = parser.parse_args()

    plan, planned = load_plan(args.run_dir)
    event_db = args.run_dir / "events.sqlite"
    audit = read_json(args.audit)
    if audit.get("model_calls") != 0 or audit.get("ledger_integrity_errors"):
        raise ValueError("Historical audit failed its no-call/integrity checks")
    if audit.get("panel_sha256") != "0187ea2746ecffefd64c722839eac0a1a78fe4ec47df2554baab307100c6b3be":
        raise ValueError("Historical audit panel differs from F5 DEV60 panel")

    f5 = args.worktree_f5
    packet = f5 / "f5-dev60-r7-evidence-packet"
    assessments = {
        "PROMPT": read_json(packet / "F5-PROMPT-9f348388b741-assessment.json"),
        "PARAMETER": read_json(packet / "F5-PARAMETER-9f348388b741-assessment.json"),
    }
    for arm, assessment in assessments.items():
        if assessment.get("phase") != 20 or assessment.get("candidate_id") != f"F5-{arm}-9f348388b741":
            raise ValueError(f"Unexpected DEV20 assessment identity for {arm}")
    baseline_final_path = f5 / "f5-baseline-judge-final-verified.json"
    baseline_final = read_json(baseline_final_path)
    panel_report = read_json(f5 / "dev60-compare-validation-20261121T044538427027Z" / "actual20-only-report.json")
    panel_rows = panel_report["groups"]["BASELINE"]["per_case"]
    qids = {int(row["ordinal"]): row["item_id"] for row in panel_rows}
    if len(qids) != 60 or set(qids) != set(range(1, 61)):
        raise ValueError("Expected exact ordered DEV60 panel identities")
    if panel_report.get("panel_sha256") != audit.get("panel_sha256"):
        raise ValueError("Panel report and historical Judge audit mismatch")

    # Qrels are accepted only when the exact frozen qid/ordinal and snapshot bind.
    qrel_path = f5 / "f5-dev200-rebound-qrels-r2.json"
    qrel_doc = read_json(qrel_path)
    if qrel_doc.get("schema") != "F5_REBOUND_QREL_IDS_V1" or qrel_doc.get("panel_sha256") != audit["panel_sha256"]:
        raise ValueError("Qrel binding identity mismatch")
    qrel_by_qid: dict[str, dict[str, Any]] = {}
    for qrow in qrel_doc.get("rows", []):
        ordinal, qid = qrow.get("ordinal"), qrow.get("qid")
        if type(ordinal) is int and qids.get(ordinal) == qid:
            qrel_by_qid[qid] = {**qrow, "snapshot_ready_sha256": qrel_doc.get("snapshot_ready_sha256")}

    groups: dict[str, dict[int, dict[str, Any]]] = {key: {} for key in ARMS}
    # Keep latest provider-only baseline grades separate from the reviewed direct-pair
    # parent grades used by the historical DEV20 assessments.
    baseline_final_rows = {int(row["ordinal"]): row for row in baseline_final.get("per_case", [])
                           if type(row.get("ordinal")) is int}
    baseline_pair_parent: dict[int, dict[str, Any]] = {}
    for ordinal, qid in qids.items():
        if ordinal > 20:
            continue
        parent = assessments["PROMPT"]["evidence"]["parent"].get(qid)
        official = baseline_final_rows.get(ordinal, {})
        if official and official.get("grade") not in GRADES:
            official_grade = None
        else:
            official_grade = official.get("grade")
        if parent is not None:
            baseline_pair_parent[ordinal] = parent
            add_case(groups["BASELINE"], ordinal, qid, official_grade,
                     {**parent.get("metrics", {}), "qrel": None, "usage": None,
                      "retrieval_deadline_seconds": assessments["PROMPT"]["comparison_profile"]["retrieval_deadline_seconds"],
                      "qa_status": "BOUND_BY_DEV20_ASSESSMENT"},
                     str(baseline_final_path),
                     official.get("state", "SCORED" if official_grade else "UNKNOWN"),
                     "PROVIDER_JUDGE_FINAL_VERIFIED")
            baseline_case = f5 / "live-baseline-r2-receipts" / f"{ordinal:02d}-case.json"
            if baseline_case.is_file() and sha256_file(baseline_case) == parent.get("case_receipt_sha256"):
                raw = read_json(baseline_case)
                if raw.get("case_id") != qid:
                    raise ValueError("DEV20 raw baseline receipt does not bind its qid")
                groups["BASELINE"][ordinal]["metrics"].update(case_metrics(raw, qrel_by_qid.get(qid)))
                groups["BASELINE"][ordinal]["qa_receipt_sha256"] = sha256_file(baseline_case)
                groups["BASELINE"][ordinal]["qa_source"] = str(baseline_case)
            groups["BASELINE"][ordinal]["assessment_parent_grade"] = result_grade(parent.get("grade"))
            groups["BASELINE"][ordinal]["assessment_parent_grade_source"] = parent.get("grade_provenance")
            archived_case = next((row for row in panel_report["groups"]["BASELINE"]["per_case"]
                                  if row.get("ordinal") == ordinal and row.get("item_id") == qid), None)
            if (archived_case and archived_case.get("case_receipt_sha256") == parent.get("case_receipt_sha256")
                    and archived_case.get("qrel")):
                groups["BASELINE"][ordinal]["metrics"]["qrel"] = archived_case["qrel"]
        for arm in ("PROMPT", "PARAMETER"):
            item = assessments[arm]["evidence"]["candidate"].get(qid)
            if item is not None:
                add_case(groups[arm], ordinal, qid, item.get("grade"),
                         {**item.get("metrics", {}), "qrel": None, "usage": None,
                          "retrieval_deadline_seconds": assessments[arm]["comparison_profile"]["retrieval_deadline_seconds"],
                          "qa_status": "BOUND_BY_DEV20_ASSESSMENT"},
                         f"f5-dev60-r7-evidence-packet/F5-{arm}-9f348388b741-assessment.json",
                         item.get("grade_state"), item.get("grade_provenance", "DEV20 assessment candidate evidence"))
                for revision in ("r6","r5","r3"):
                    candidate_case = (args.root / "historical" / f"dev20-{revision}" / "receipts"
                                      / f"F5-{arm}-9f348388b741" / f"{ordinal:02d}-case.json")
                    if candidate_case.is_file() and sha256_file(candidate_case) == item.get("case_receipt_sha256"):
                        raw = read_json(candidate_case)
                        if raw.get("case_id") != qid:
                            raise ValueError("DEV20 raw candidate receipt does not bind its qid")
                        groups[arm][ordinal]["metrics"].update(case_metrics(raw, qrel_by_qid.get(qid)))
                        groups[arm][ordinal]["qa_receipt_sha256"] = sha256_file(candidate_case)
                        groups[arm][ordinal]["qa_source"] = str(candidate_case)
                        break

    # Baseline DEV21-60 raw QA receipts have no usable Judge grades in the audited add-on.
    baseline_dir = args.root / "historical" / "dev60-missing-baseline-30s-r1" / "BASELINE"
    baseline_independent_path = args.run_dir / "baseline-independent-reuse.json"
    baseline_independent = read_json(baseline_independent_path)
    if baseline_independent.get("status") != "VERIFIED_REUSED_BASELINE":
        raise ValueError("Independent baseline review reuse artifact is not verified")
    independent_rows = {int(row["ordinal"]): row for row in baseline_independent.get("rows", [])
                        if type(row.get("ordinal")) is int}
    if len(independent_rows) != baseline_independent.get("reviewed"):
        raise ValueError("Independent review rows/count mismatch")
    for ordinal in range(21, 61):
        path = baseline_dir / f"{ordinal}-case.json"
        if path.is_file():
            case = read_json(path)
            if case.get("case_id") != qids[ordinal] or case.get("ordinal") != ordinal:
                raise ValueError(f"Baseline QA identity mismatch: {path}")
            metrics = case_metrics(case, qrel_by_qid.get(qids[ordinal]))
            review = independent_rows.get(ordinal)
            grade = None
            grade_source = None
            grade_state = "NO_INDEPENDENT_REVIEW"
            if review is not None:
                actual_sha = sha256_file(path)
                if (review.get("qid") != qids[ordinal]
                        or review.get("qa_receipt_sha256") != actual_sha
                        or review.get("evidence_status") != "SUFFICIENT"
                        or review.get("answer_grade") not in GRADES):
                    raise ValueError(f"Independent review does not bind baseline QA receipt {path}")
                grade = review["answer_grade"]
                grade_source = "INDEPENDENT_REVIEW_REUSE"
                grade_state = "SCORED_INDEPENDENT_REVIEW"
                metrics["grade_axes"] = {axis: review.get(axis) for axis in
                                          ("core_correctness", "faithfulness", "citation_support")}
            add_case(groups["BASELINE"], ordinal, qids[ordinal], grade, metrics, str(path),
                     grade_state, grade_source)

    audit_rows: dict[tuple[str, int], dict[str, Any]] = {}
    for row in audit.get("rows", []):
        arm, ordinal, qid = row.get("arm_id"), row.get("ordinal"), row.get("qid")
        if arm not in {"F5-PROMPT-9f348388b741", "F5-PARAMETER-9f348388b741"}:
            continue
        if type(ordinal) is not int or qids.get(ordinal) != qid:
            raise ValueError("Historical Judge audit case identity mismatch")
        arm_key = "PROMPT" if arm.startswith("F5-PROMPT") else "PARAMETER"
        audit_rows[(arm_key, ordinal)] = row
        qa_path = Path(row["qa_receipt_path"])
        if qa_path.is_file():
            case = read_json(qa_path)
            if case.get("case_id") != qid or case.get("ordinal") != ordinal:
                raise ValueError(f"Historical candidate QA mismatch: {qa_path}")
            metrics = case_metrics(case, qrel_by_qid.get(qid))
            result_path = Path(row["result_path"]) if row.get("result_path") else None
            if result_path and result_path.is_file() and row.get("result_sha256") == sha256_file(result_path):
                result_doc = read_json(result_path)
                metrics["grade_axes"] = {axis: result_doc.get(axis) for axis in
                                          ("core_correctness", "faithfulness", "citation_support")}
            grade = row.get("answer_grade") if row.get("classification") == "KNOWN_GRADE_REUSABLE" else None
            add_case(groups[arm_key], ordinal, qid, grade, metrics, str(qa_path),
                     row.get("terminal") if grade else "JUDGE_UNKNOWN")

    # Native jobs are inspected through SQLite read-only mode and attached to the planned qid.
    native_jobs: dict[tuple[str, str], dict[str, Any]] = {}
    native_grades: dict[tuple[str, str], dict[str, Any]] = {}
    qa_judge_counts: dict[str,int] = {}
    with sqlite3.connect(event_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        data_version = db.execute("PRAGMA data_version").fetchone()[0]
        job_rows = db.execute("SELECT job_id, kind, status, attempt_no, identity_json, output_json, failure_reason, updated_at FROM scheduling_jobs").fetchall()
        counts: dict[str, int] = {}
        for job in job_rows:
            counts[job["status"]] = counts.get(job["status"], 0) + 1
            identity = json.loads(job["identity_json"])
            if job["kind"] in {"qa","judge"} and identity.get("experiment_id")=="f5-dev60-local-native-r1":
                key=f"{job['kind']}:{job['status']}"
                qa_judge_counts[key]=qa_judge_counts.get(key,0)+1
                destination=native_jobs if job["kind"]=="qa" else native_grades
                destination[(identity.get("candidate_id", ""), identity.get("qid", ""))] = {
                    "job_id": job["job_id"], "status": job["status"], "attempt_no": job["attempt_no"],
                    "output_json": job["output_json"], "failure_reason": job["failure_reason"],
                    "updated_at": job["updated_at"],
                }
        dispatch_count = db.execute("SELECT count(*) FROM scheduling_dispatches").fetchone()[0]
        attempt_count = db.execute("SELECT count(*) FROM scheduling_attempts").fetchone()[0]
    planned_native: list[dict[str, Any]] = []
    for entry in planned:
        identity = entry.get("identity", {})
        candidate, qid = identity.get("candidate_id"), identity.get("qid")
        job = native_jobs.get((candidate, qid))
        if not job:
            continue
        arm_key = "PROMPT" if candidate.startswith("F5-PROMPT") else "PARAMETER"
        ordinal = entry.get("qa", {}).get("ordinal")
        artifact_dirs = sorted((args.run_dir / "qa-attempts" / arm_key).glob(f"**/{job['job_id'][:16]}-a*"))
        attempt_artifacts = []
        for artifact_dir in artifact_dirs:
            for artifact in sorted(artifact_dir.glob("*")):
                if artifact.is_file() and artifact.name in {"raw.sse", "command.json", "runtime-resource.json"}:
                    attempt_artifacts.append({"path": str(artifact), "bytes": artifact.stat().st_size,
                                              "sha256": sha256_file(artifact) if job["status"] != "RUNNING" else None,
                                              "hash_omitted_while_running": job["status"] == "RUNNING"})
        planned_native.append({"arm": arm_key, "ordinal": ordinal, "qid": qid, **job,
                               "attempt_artifacts": attempt_artifacts})
        if type(ordinal) is int:
            existing = groups[arm_key].setdefault(ordinal, {"ordinal": ordinal, "qid": qid})
            existing["native_job"] = {key: value for key, value in job.items() if key != "output_json"}
            existing["native_output_present"] = bool(job.get("output_json"))
            grade_job=native_grades.get((candidate,qid))
            if job["status"]=="DONE":
                output=json.loads(job["output_json"])
                qa_source=Path(output["receipt_path"])
                if sha256_file(qa_source)!=output["receipt_sha256"]:
                    raise ValueError("Native QA raw receipt hash mismatch")
                case=read_json(qa_source)
                if case!=output["receipt"] or case["case_id"]!=qid or case["arm_id"]!=candidate:
                    raise ValueError("Native QA raw receipt identity mismatch")
                existing.update(metrics=case_metrics(case,qrel_by_qid.get(qid)),
                    qa_source=str(qa_source),qa_receipt_sha256=output["receipt_sha256"],
                    grade=None,grade_state="NO_NATIVE_GRADE_YET")
                if grade_job is not None:
                    existing["grade_state"]="NATIVE_JUDGE_"+grade_job["status"]
                    if grade_job["status"]=="DONE":
                        grade_out=json.loads(grade_job["output_json"])
                        if grade_out["binding"]!={"answer_sha256":output["answer_sha256"],**entry["judge"]}:
                            raise ValueError("Native grade binding differs from exact QA and plan")
                        detail=grade_out["receipt"]
                        if detail["qid"]!=qid or detail["qa_receipt_sha256"]!=output["receipt_sha256"]:
                            raise ValueError("Native grade receipt identity mismatch")
                        native_verdict=detail.get("verdict") or {}
                        existing.update(grade=result_grade(grade_out["verdict"]),grade_source="NATIVE_PAID_JUDGE")
                        existing["metrics"]["grade_axes"]={axis:native_verdict.get(axis)
                            for axis in ("core_correctness","faithfulness","citation_support")}
            if not existing.get("metrics"):
                existing["metrics"] = {"end_to_end_seconds": None,
                                        "application_first_answer_sse_ms": None,
                                        "usage": None, "qrel": None,
                                        "qa_status": f"NATIVE_{job['status']}"}
                existing["grade"] = None
                existing["grade_state"] = "NO_NATIVE_GRADE_YET"
                existing["source"] = "native scheduling_jobs (read-only snapshot)"
    # Ensure each cohort has exactly 60 ordinal rows, including unavailable evidence.
    for arm in groups:
        for ordinal, qid in qids.items():
            groups[arm].setdefault(ordinal, {"ordinal": ordinal, "qid": qid, "grade": None,
                                             "grade_state": "NOT_AVAILABLE",
                                             "metrics": {"end_to_end_seconds": None,
                                                         "application_first_answer_sse_ms": None,
                                                         "usage": None, "qrel": None,
                                                         "qa_status": "NOT_AVAILABLE"},
                                             "source": None})

    # A fourth row is deliberately represented as N/A: this current native plan has no CODE arm.
    for ordinal, qid in qids.items():
        groups["CODE_ARCHIVE"][ordinal] = {"ordinal": ordinal, "qid": qid, "grade": None,
                                           "grade_state": "N_A_NOT_IN_PLAN",
                                           "metrics": {"end_to_end_seconds": None,
                                                       "application_first_answer_sse_ms": None,
                                                       "usage": None, "qrel": None,
                                                       "qa_status": "N_A_NOT_IN_PLAN"},
                                           "source": None}

    summaries = {arm: metric_summary(list(rows.values())) for arm, rows in groups.items()}
    paired = {}
    for arm in ("PROMPT", "PARAMETER", "CODE_ARCHIVE"):
        rows = []
        for ordinal, qid in qids.items():
            base = groups["BASELINE"][ordinal]
            candidate = groups[arm][ordinal]
            # On DEV20, use the exact assessment parent bound to that candidate.
            # On DEV21-60, the baseline receipt and candidate receipt are distinct
            # archived runs; pair only on exact qid/panel plus their observed 30s
            # deadline and label the independent-review grade provenance.
            paired_parent = baseline_pair_parent.get(ordinal)
            base_grade = (paired_parent.get("grade") if paired_parent is not None
                          else base.get("grade"))
            candidate_grade = candidate.get("grade")
            # The baseline group carries DEV20 assessment metrics and the pinned
            # 30-second profile; add-on metrics come from exact archived QA receipts.
            parent_metrics = base.get("metrics", {})
            candidate_metrics = candidate.get("metrics", {})
            parent_deadline = parent_metrics.get("retrieval_deadline_seconds")
            candidate_deadline = candidate_metrics.get("retrieval_deadline_seconds")
            same_strict_deadline = parent_deadline == 30 and candidate_deadline == 30
            row = {"ordinal": ordinal, "qid": qid,
                   "baseline_grade": base.get("grade"),
                   "assessment_parent_grade": result_grade(base_grade),
                   "parent_grade_source": (paired_parent.get("grade_provenance")
                                           if paired_parent is not None else base.get("grade_source")),
                   "assessment_parent_grade_source": baseline_pair_parent.get(ordinal, {}).get("grade_provenance"),
                   "candidate_grade": candidate_grade,
                   "grade_pair_state": "PAIRED" if base_grade in GRADES and candidate_grade in GRADES
                   else "N_A" if arm == "CODE_ARCHIVE" else "UNPAIRED_MISSING_GRADE",
                   "baseline_latency_s": base.get("metrics", {}).get("end_to_end_seconds"),
                   "candidate_latency_s": candidate.get("metrics", {}).get("end_to_end_seconds"),
                   "baseline_input_tokens": (base.get("metrics", {}).get("usage") or {}).get("input_tokens"),
                   "candidate_input_tokens": (candidate.get("metrics", {}).get("usage") or {}).get("input_tokens"),
                   "baseline_qrel": base.get("metrics", {}).get("qrel"),
                   "candidate_qrel": candidate.get("metrics", {}).get("qrel"),
                   "candidate_native_status": (candidate.get("native_job") or {}).get("status"),
                   "candidate_grade_source": candidate.get("grade_source"),
                   "candidate_grade_state": candidate.get("grade_state"),
                   "parent_metrics": parent_metrics, "candidate_metrics": candidate_metrics,
                   "parent_retrieval_deadline_seconds": parent_deadline,
                   "candidate_retrieval_deadline_seconds": candidate_deadline,
                   "strict_30s_pair": same_strict_deadline}
            if row["grade_pair_state"] == "PAIRED":
                score = {"COMPLETE_CORRECT": 2, "CORE_ONLY": 1, "INCORRECT": 0}
                row["grade_delta"] = score[candidate_grade] - score[base_grade]
            else:
                row["grade_delta"] = None
            rows.append(row)
        valid_all = [row for row in rows if row["grade_pair_state"] == "PAIRED"]
        valid = [row for row in valid_all if row["strict_30s_pair"]]
        paired[arm] = {"expected_pairs": 60, "valid_grade_pairs_all_deadlines": len(valid_all),
                       "valid_strict_30s_grade_pairs": len(valid),
                       "excluded_non_30s_or_unknown_deadline_pairs": len(valid_all) - len(valid),
                       "candidate_wins": sum(row["grade_delta"] > 0 for row in valid),
                       "candidate_losses": sum(row["grade_delta"] < 0 for row in valid),
                       "ties": sum(row["grade_delta"] == 0 for row in valid),
                       "rows": rows}

    source_paths = [args.run_dir / "plan.json", args.audit, baseline_dir / "completion.json",
                    baseline_independent_path, qrel_path, baseline_final_path,
                    packet / "F5-PROMPT-9f348388b741-assessment.json",
                    packet / "F5-PARAMETER-9f348388b741-assessment.json",
                    f5 / "dev60-compare-validation-20261121T044538427027Z" / "actual20-only-report.json"]
    source_paths.extend(Path(row["qa_receipt_path"]) for row in audit.get("rows", [])
                        if row.get("qa_receipt_path") and Path(row["qa_receipt_path"]).is_file())
    source_paths.extend(baseline_dir / f"{ordinal}-case.json" for ordinal in range(21, 61)
                        if (baseline_dir / f"{ordinal}-case.json").is_file())
    source_records = [{"path": str(event_db.resolve()), "read_only_snapshot": True,
                       "data_version": data_version, "dispatch_count": dispatch_count,
                       "attempt_count": attempt_count,
                       "note": "Live SQLite input; whole-file hash intentionally omitted while native workers may be writing."}]
    for row in planned_native:
        for artifact in row.get("attempt_artifacts", []):
            source_records.append({**artifact, "native_arm": row["arm"], "ordinal": row["ordinal"],
                                   "qid": row["qid"], "job_status": row["status"]})
    seen_paths: set[str] = set()
    for path in source_paths:
        path = path.resolve()
        if path.is_file() and str(path).casefold() not in seen_paths:
            seen_paths.add(str(path).casefold())
            source_records.append({"path": str(path), "sha256": sha256_file(path), "bytes": path.stat().st_size})

    created = datetime.now(timezone.utc)
    output_dir = args.output_root / f"dev60-comparison-{created.strftime('%Y%m%dT%H%M%S%fZ')}"
    output_dir.mkdir(parents=True, exist_ok=False)
    report = {
        "schema": "F5_DEV60_NATIVE_COMPARISON_V1",
        "created_utc": created.isoformat(),
        "run_mode": plan.get("mode"), "panel_sha256": audit["panel_sha256"],
        "cohort_size_per_arm": 60,
        "arms": {arm: {"label": ARMS[arm][0], "config_sha256": ARMS[arm][1],
                        "summary": summaries[arm], "cases": [groups[arm][n] for n in sorted(groups[arm])]}
                 for arm in ARMS},
        "paired_vs_baseline": paired,
        "native_queue_snapshot": {"db_path": str(event_db), "data_version": data_version,
                                   "job_status_counts": counts, "qa_judge_status_counts": qa_judge_counts, "dispatch_count": dispatch_count,
                                   "attempt_count": attempt_count,
                                   "planned_native_jobs": len(planned_native),
                                   "planned_native_by_arm": {arm: sum(row["arm"] == arm for row in planned_native)
                                                              for arm in ("PROMPT", "PARAMETER")},
                                   "planned_jobs": planned_native},
        "baseline_grade_sources": {
            "dev20_assessment_parent": "Used only in paired deltas where it is bound to the exact candidate assessment; this includes independent review provenance and is not interchangeable with the provider-only final summary.",
            "latest_provider_only_final_verified": {"path": str(baseline_final_path),
                "sha256": sha256_file(baseline_final_path), "cases": baseline_final.get("cases"),
                "scored": baseline_final.get("scored"), "technical_or_evidence_unknown": baseline_final.get("technical_or_evidence_unknown"),
                "grade_counts": baseline_final.get("grade_counts")},
            "baseline_addon_21_60": "No usable Judge grades; QA-only receipts retained.",
        },
        "judge_audit": {"path": str(args.audit), "summary": audit.get("summary"),
                        "row_count": len(audit.get("rows", [])),
                        "ledger_receipt_count": audit.get("ledger_receipt_count"),
                        "ledger_status_counts": audit.get("ledger_status_counts"),
                        "baseline_addon_grade_status": "39 verified independent review grades reused from baseline-independent-reuse.json (38 COMPLETE_CORRECT, 1 CORE_ONLY); 0 formal paid Judge grades; 1 of 40 add-on cases remains ungraded"},
        "baseline_independent_review": {"path": str(baseline_independent_path),
            "sha256": sha256_file(baseline_independent_path), "status": baseline_independent.get("status"),
            "reviewed": baseline_independent.get("reviewed"), "grade_counts": baseline_independent.get("counts"),
            "origination": "gpt-6-luna/max offline independent rubric review; zero provider API calls added; not a paid Judge grade"},
        "metric_rules": {
            "grade_denominator": "60 planned cases per arm; report known-grade denominator separately; UNKNOWN and ungraded remain in planned denominator",
            "paired_grade_comparison": "DEV20 pair deltas use the baseline parent evidence pinned inside the same R7 assessment as each candidate; the displayed baseline group uses latest provider-only DEV20 grades plus exact-pinned independent DEV21-60 review reuse. These sources remain distinct by provenance. Strict paired deltas only count qids with both parent and candidate retrieval deadlines exactly 30 seconds.",
            "usage": "sum actual usage from unique wire-linked provider receipts in archived QA cases; unknown usage wires counted separately",
            "latency": "p50, nearest-rank p95, arithmetic mean and mean after dropping only the single longest observed value; n is measured cases",
            "qrels": "only bound qrels with exact qid/ordinal/panel/snapshot; qrel metrics computed only when raw returned retrieval and citation evidence are present",
            "application_timing": "ASGI first nonempty answer chunk only; client/network TTFT remains separate and is not inferred",
            "fourth_arm": "CODE archival row is N/A because no CODE arm is present in this native plan",
        },
        "qrel_binding": {"path": str(qrel_path), "sha256": sha256_file(qrel_path),
                         "schema": qrel_doc.get("schema"), "defined_qids": sum(bool(row.get("qrel_defined")) for row in qrel_doc.get("rows", [])),
                         "eligible_panel_qids": sum(bool(qrel_by_qid.get(qid, {}).get("qrel_defined")) for qid in qids.values())},
        "source_lookups": source_records,
        "limitations": [
            "The DEV20 direct-pair assessment's parent grades include independent review rows; the provider-only final-verified baseline summary is separately reported to prevent mixing provenance.",
            "This is a read-only evidence snapshot while native Celery work may still be in progress; rerun to refresh.",
            "Baseline DEV21-60 supplemental grades are 39 exact-receipt-bound independent reviews, not formal paid Judge grades; one invalid QA case remains ungraded.",
            "Historical Judge audit covers 54 known reusable grades plus one settled-billing unusable reply; remaining planned candidate cases require native QA/Judge outputs.",
            "CODE is not part of the current native plan and is shown only as an N/A archival slot.",
        ],
    }
    (output_dir / "comparison.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (output_dir / "paired-rows.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        columns = ["arm", "ordinal", "qid", "baseline_grade", "assessment_parent_grade",
                   "parent_grade_source", "candidate_grade", "candidate_grade_source", "grade_pair_state",
                   "grade_delta", "strict_30s_pair", "parent_retrieval_deadline_seconds",
                   "candidate_retrieval_deadline_seconds", "baseline_latency_s", "candidate_latency_s",
                   "baseline_input_tokens", "candidate_input_tokens", "candidate_native_status",
                   "candidate_grade_state", "parent_metrics", "candidate_metrics"]
        writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for arm, comparison in paired.items():
            for row in comparison["rows"]:
                writer.writerow({"arm": arm, **row})

    lines = ["# DEV60 native comparison", "", f"Generated UTC: {report['created_utc']}",
             f"Panel: `{report['panel_sha256']}`", "",
             "| Arm | Graded / planned | Complete | Core only | Incorrect | Unknown/ungraded | Strict 30s valid pairs vs baseline |", "|---|---:|---:|---:|---:|---:|---:|"]
    for arm, details in report["arms"].items():
        summary = details["summary"]
        grades = summary["grade_counts"]
        valid_pairs = paired.get(arm, {}).get("valid_strict_30s_grade_pairs", "N/A")
        lines.append(f"| {details['label']} | {summary['graded_cases']} / {summary['planned_cases']} | {grades['COMPLETE_CORRECT']} | {grades['CORE_ONLY']} | {grades['INCORRECT']} | {summary['unknown_or_ungraded_cases']} | {valid_pairs} |")
    lines.extend(["", "## Evidence notes", "",
                  f"Native queue snapshot: {json.dumps(report['native_queue_snapshot']['job_status_counts'], sort_keys=True)}; dispatched={dispatch_count}; attempts={attempt_count}.",
                  f"Historical Judge audit: {audit.get('summary')} (rows={len(audit.get('rows', []))}); baseline add-on has {baseline_independent.get('reviewed')} verified independent reviews and zero formal paid Judge grades.",
                  "Latency distributions, actual provider usage, qrel coverage, and application timing are reported in `comparison.json` with observed-case counts.",
                  "Per-qid paired rows are in `paired-rows.csv`; missing evidence stays blank/UNKNOWN.", "",
                  "## Source lookups", ""])
    lines.extend(f"- `{source['path']}`" +
                 (f" (sha256 `{source['sha256']}`)" if source.get("sha256") else
                  f" ({source.get('note', 'sha256 omitted for live source')})")
                 for source in source_records)
    lines.extend(["", "## Limitations", ""])
    lines.extend(f"- {item}" for item in report["limitations"])
    (output_dir / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


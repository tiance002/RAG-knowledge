"""Run a hash-bound, provider-free experiment against the retrieval CODE seam."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "rsik"

from .business_code_patch import RETRIEVAL_PATH, stage_business_patch
from .events import EventLog, canonical, digest
from .locking import atomic_write


def _checked_panel(panel):
    stable = json.loads(canonical(panel))
    if not isinstance(stable, list) or not 2 <= len(stable) <= 60:
        raise ValueError("INVALID_OFFLINE_CODE_PANEL")
    ids = set()
    groups = set()
    for case in stable:
        if (not isinstance(case, dict)
                or set(case) != {"case_id", "cohort", "rows", "expected_ids"}
                or not isinstance(case["case_id"], str) or not case["case_id"]
                or case["case_id"] in ids
                or case["cohort"] not in ("target", "guard")
                or not isinstance(case["rows"], list) or not 1 <= len(case["rows"]) <= 40
                or not isinstance(case["expected_ids"], list)
                or not case["expected_ids"]):
            raise ValueError("INVALID_OFFLINE_CODE_CASE")
        for row in case["rows"]:
            if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                    or not row["id"] or not isinstance(row.get("content"), str)
                    or len(row["content"]) > 10000):
                raise ValueError("INVALID_OFFLINE_CODE_ROW")
        if any(not isinstance(expected, str) or expected not in {r["id"] for r in case["rows"]}
               for expected in case["expected_ids"]):
            raise ValueError("INVALID_OFFLINE_CODE_EXPECTATION")
        ids.add(case["case_id"])
        groups.add(case["cohort"])
    if groups != {"target", "guard"}:
        raise ValueError("OFFLINE_CODE_TARGET_AND_GUARD_REQUIRED")
    return stable


def _run_arm(root, experiment, panel):
    # Start a separate interpreter for each arm, with no project env or credentials.
    arm_environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "LD_LIBRARY_PATH"}
    }
    arm_environment.update({
        "TEMP": str(experiment), "TMP": str(experiment), "TMPDIR": str(experiment),
        "USERPROFILE": str(experiment), "DATABASE_URL": "sqlite://", "LANGFUSE_ENABLED": "false",
        "RAG_OBSERVABILITY_ENABLED": "false", "RAG_SNAPSHOTS_ENABLED": "false",
    })
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()), "--worker", str(root)],
        input=canonical(panel), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=experiment, env=arm_environment, timeout=90, check=False,
    )
    if result.returncode:
        diagnostic = result.stderr.decode("utf-8", errors="replace")[-8000:]
        raise RuntimeError(f"OFFLINE_CODE_ARM_FAILED ({result.returncode}): {diagnostic}")
    return json.loads(result.stdout)


def evaluate_repair(parent_root, work_root, panel, propose):
    """Give a trusted proposer the observed fault; never dispatch a model internally."""
    parent_root = Path(parent_root).resolve(strict=True)
    work_root = Path(work_root).resolve()
    if parent_root.is_relative_to(work_root) or work_root.is_relative_to(parent_root):
        raise ValueError("BUSINESS_POLICY_ISOLATION_REQUIRED")
    stable = _checked_panel(panel)
    parent_file = parent_root / RETRIEVAL_PATH
    parent_sha = sha256(parent_file.read_bytes()).hexdigest()
    work_root.mkdir(parents=True, exist_ok=False)
    log = EventLog(work_root / "events.sqlite3")

    def record(name, payload):
        data = canonical(payload)
        atomic_write(work_root / f"{name}.json", data)
        log.append(name, "OFFLINE_CODE_" + name.upper(), payload,
                   evidence_hashes=[sha256(data).hexdigest()])

    record("input", {"panel_sha256": digest(stable), "panel": stable, "parent_sha256": parent_sha})
    try:
        before = _run_arm(parent_root, work_root, stable)
        if before["source_sha256"] != parent_sha:
            raise ValueError("OFFLINE_CODE_PARENT_MOVED")
        record("parent", before)
        if any(row["status"] != "SUCCESS" for row in before["cases"]):
            raise ValueError("OFFLINE_CODE_PARENT_INCOMPLETE")
        failed_targets = [
            row for row, case in zip(before["cases"], stable, strict=True)
            if case["cohort"] == "target" and row["result_ids"] != case["expected_ids"]
        ]
        if not failed_targets:
            raise ValueError("OFFLINE_CODE_FAULT_NOT_REPRODUCED")
        if any(row["result_ids"] != case["expected_ids"]
               for row, case in zip(before["cases"], stable, strict=True) if case["cohort"] == "guard"):
            raise ValueError("OFFLINE_CODE_PARENT_GUARD_FAILED")

        diagnosis = {
            "component": "retrieval_dedup", "path": RETRIEVAL_PATH.as_posix(),
            "function": "same_source_duplicate_score", "parent_sha256": parent_sha,
            "panel_sha256": digest(stable), "failed_targets": failed_targets,
        }
        record("diagnosis", diagnosis)
        proposal = propose(deepcopy(diagnosis))
        if (not isinstance(proposal, dict)
                or proposal.get("component") != diagnosis["component"]
                or proposal.get("parent_sha256") != parent_sha):
            raise ValueError("OFFLINE_CODE_PROPOSAL_SCOPE_MISMATCH")
        record("proposal", proposal)
        candidate_root = work_root / "candidate"
        manifest = stage_business_patch(parent_root, candidate_root, proposal)
        after = _run_arm(candidate_root, work_root, stable)
        if (after["source_sha256"] != manifest["candidate_sha256"]
                or sha256(parent_file.read_bytes()).hexdigest() != parent_sha):
            raise ValueError("OFFLINE_CODE_SOURCE_MOVED")
        record("candidate", after)
        comparisons = []
        for case, left, right in zip(stable, before["cases"], after["cases"], strict=True):
            if case["case_id"] != left["case_id"] or left["case_id"] != right["case_id"]:
                raise ValueError("OFFLINE_CODE_CASE_MISMATCH")
            matches = right["result_ids"] == case["expected_ids"] and right["status"] == "SUCCESS"
            if case["cohort"] == "guard":
                matches = matches and left["rows"] == right["rows"] and left["transitions"] == right["transitions"]
            comparisons.append({
                "case_id": case["case_id"], "cohort": case["cohort"],
                "parent_ids": left["result_ids"], "candidate_ids": right["result_ids"],
                "expected_ids": case["expected_ids"], "passed": matches,
            })
        result = {
            "status": "OFFLINE_VERIFIED" if all(row["passed"] for row in comparisons) else "OFFLINE_REJECTED",
            "candidate_id": manifest["candidate_id"],
            "parent_sha256": parent_sha, "candidate_sha256": manifest["candidate_sha256"],
            "measurement": "offline_retrieval_search_with_frozen_route_rows",
            "provider_calls": 0, "final_answer_quality": "NOT_RUN", "cases": comparisons,
        }
        record("result", result)
        log.anchor(work_root / "event-anchor.json")
        return result
    except Exception as exc:
        record("failure", {"error_type": type(exc).__name__, "detail": str(exc)})
        log.anchor(work_root / "event-anchor.json")
        raise


def _worker(root):
    root = Path(root).resolve(strict=True)
    panel = json.loads(sys.stdin.buffer.read())
    sys.path.insert(0, str(root / "backend"))

    def no_external_effect(name, _):
        if name.startswith(("socket.connect", "socket.getaddrinfo", "socket.sendto",
                            "subprocess.Popen", "os.system")):
            raise RuntimeError("OFFLINE_CODE_EXTERNAL_EFFECT_DENIED")

    # Create the asyncio self-pipe before installing the network audit guard.
    loop = asyncio.new_event_loop()
    sys.addaudithook(no_external_effect)
    with redirect_stdout(sys.stderr):
        from app.services import retrieval
    captured = []

    def observe(name, **values):
        if name == "rag.candidate_transition":
            captured.append(values)

    retrieval.event = observe
    retrieval.enabled = lambda: True
    retrieval.candidates = lambda *args, **kwargs: None
    service = retrieval.RetrievalService.__new__(retrieval.RetrievalService)
    receipts = []
    try:
        for case in panel:
            captured.clear()
            async def route(*args, **kwargs):
                return deepcopy(case["rows"]), {}
            service._bm25_search = route
            rows, metrics = loop.run_until_complete(service.search(
                SimpleNamespace(), "offline replay", ["kb"], search_mode="fulltext",
                top_k=len(case["rows"]), log_retrieval=False,
            ))
            receipts.append({
                "case_id": case["case_id"], "status": metrics["retrieval_status"],
                "rows": rows, "result_ids": [row["id"] for row in rows],
                "transitions": list(captured),
            })
    finally:
        loop.close()
    return {
        "source_sha256": sha256(Path(retrieval.__file__).read_bytes()).hexdigest(),
        "cases": receipts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parent-root", type=Path, required=True)
    parser.add_argument("--work-root", type=Path, required=True)
    parser.add_argument("--panel", type=Path, required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    args = parser.parse_args()
    artifact = json.loads(args.proposal.read_text(encoding="utf-8-sig"))
    panel = json.loads(args.panel.read_text(encoding="utf-8-sig"))
    result = evaluate_repair(args.parent_root, args.work_root, panel, lambda diagnosis: artifact)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "OFFLINE_VERIFIED" else 1


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        print(json.dumps(_worker(sys.argv[2]), ensure_ascii=True))
    else:
        raise SystemExit(main())


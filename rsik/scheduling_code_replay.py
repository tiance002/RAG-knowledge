"""Trusted, provider-free CODE replay adapter for the existing durable Jobs queue.

Plan paths name pinned JSON materials only. Executable roots come exclusively
from deployment configuration, never from job payloads.
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
from uuid import uuid4

from .events import EventLog, canonical, digest
from .locking import atomic_write
from .scheduling_jobs import Jobs
from .scheduling_runtime import IDENTITY, _sha

SCHEMA = "rsi-offline-code-schedule/v1"
FACTORY = "rsik.scheduling_code_replay:offline_code_factory"


def check_offline_authority():
    if (os.environ.get("RSI_ADAPTER_FACTORY") != FACTORY
            or os.environ.get("RSI_APPROVED_LOCAL_PLAN_SHA256")
            or os.environ.get("RSI_F5_LOCAL_RUN")):
        raise ValueError("OFFLINE_CODE_AUTHORITY_REQUIRED")


def _roots():
    check_offline_authority()
    paths = []
    for name in ("RSI_CODE_PARENT_ROOT", "RSI_CODE_SCRATCH_ROOT"):
        raw = os.environ.get(name, "")
        if not raw or not Path(raw).is_absolute():
            raise ValueError("OFFLINE_CODE_TRUSTED_ABSOLUTE_ROOT_REQUIRED")
        paths.append(Path(raw).resolve(strict=True))
    parent, scratch = paths
    if (not parent.is_dir() or not scratch.is_dir()
            or parent.is_relative_to(scratch) or scratch.is_relative_to(parent)):
        raise ValueError("OFFLINE_CODE_ROOT_ISOLATION_REQUIRED")
    return parent, scratch


def _material(ref):
    if (not isinstance(ref, dict) or set(ref) != {"path", "sha256"}
            or not isinstance(ref["path"], str) or not Path(ref["path"]).is_absolute()
            or not _sha(ref["sha256"])):
        raise ValueError("OFFLINE_CODE_PINNED_MATERIAL_REQUIRED")
    path = Path(ref["path"]).resolve(strict=True)
    if not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("OFFLINE_CODE_INVALID_MATERIAL_FILE")
    data = path.read_bytes()
    if len(data) > 4 * 1024 * 1024 or sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError("OFFLINE_CODE_MATERIAL_PIN_DRIFT")
    return json.loads(data.decode("utf-8-sig"))


def _validate_plan(plan):
    if (not isinstance(plan, dict)
            or set(plan) != {"schema_id", "mode", "identity", "parent", "panel", "proposal"}
            or plan["schema_id"] != SCHEMA or plan["mode"] != "OFFLINE"):
        raise ValueError("OFFLINE_CODE_EXACT_PLAN_REQUIRED")
    identity = plan["identity"]
    if (not isinstance(identity, dict) or set(identity) != set(IDENTITY)
            or any(not isinstance(value, str) or not value.strip() for value in identity.values())
            or identity["qid"] == "__stage__"):
        raise ValueError("OFFLINE_CODE_EXACT_IDENTITY_REQUIRED")
    parent = plan["parent"]
    if (not isinstance(parent, dict) or set(parent) not in ({"source_sha256"}, {"source_sha256", "replay"})
            or not _sha(parent["source_sha256"])):
        raise ValueError("OFFLINE_CODE_PINNED_PARENT_REQUIRED")
    replay = parent.get("replay")
    if "replay" in parent:
        if (not isinstance(replay, dict) or set(replay) != {"run", "result_sha256", "input_sha256"}
                or not isinstance(replay["run"], str) or not replay["run"]
                or "\\" in replay["run"] or ":" in replay["run"]
                or PurePosixPath(replay["run"]).is_absolute()
                or any(part in {".", ".."} for part in replay["run"].split("/"))
                or not _sha(replay["result_sha256"]) or not _sha(replay["input_sha256"])):
            raise ValueError("OFFLINE_CODE_PINNED_REPLAY_PARENT_REQUIRED")


def _inputs(plan):
    from . import business_code_replay as replay_module
    from .business_code_patch import RETRIEVAL_PATH

    _validate_plan(plan)
    parent, scratch = _roots()
    prior_run = None
    prior = plan["parent"].get("replay")
    if prior is not None:
        prior_run = (scratch / prior["run"]).resolve(strict=True)
        if prior_run == scratch or not prior_run.is_relative_to(scratch):
            raise ValueError("OFFLINE_CODE_REPLAY_PARENT_ESCAPED")
        parent, _, _ = replay_module.verify_replay_parent(
            prior_run, parent_result_sha256=prior["result_sha256"],
            parent_input_sha256=prior["input_sha256"])
        parent = Path(parent).resolve(strict=True)
        if not parent.is_relative_to(prior_run):
            raise ValueError("OFFLINE_CODE_REPLAY_CANDIDATE_ESCAPED")
    if sha256((parent / RETRIEVAL_PATH).read_bytes()).hexdigest() != plan["parent"]["source_sha256"]:
        raise ValueError("OFFLINE_CODE_SOURCE_PIN_DRIFT")
    panel, proposal = _material(plan["panel"]), _material(plan["proposal"])
    if not isinstance(panel, list) or not isinstance(proposal, dict):
        raise ValueError("OFFLINE_CODE_MATERIAL_TYPE_MISMATCH")
    return parent, scratch, prior_run, panel, proposal


def submit_code_plan(plan, db_path):
    # Freeze mutable caller input before verification or enqueue.
    plan = json.loads(canonical(plan))
    _inputs(plan)
    jobs = Jobs(db_path)
    with jobs.transaction() as db:
        jobs.claim_scheduler(plan["identity"]["experiment_id"], "CELERY", cx=db)
        return jobs.enqueue("code_replay", plan["identity"], plan, cx=db)


class _ReadOnlyReplayLog(EventLog):
    """Inspect recovery evidence without creating or migrating an old database."""

    def __init__(self, path):
        self.path = path

    def connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db


def _artifact_path(work, name):
    path = work / name
    if path.is_symlink() or path.resolve(strict=True) != path:
        raise ValueError("OFFLINE_CODE_RECOVERY_ARTIFACT_REDIRECTED")
    return path


def _artifact(work, name):
    return _artifact_path(work, name).read_bytes()


def _recover_result(work, job_id, plan, parent, panel, proposal, prior_run):
    """Require exact scheduler binding and a complete anchored offline conclusion."""
    from . import business_code_replay as replay_module
    from .business_code_patch import RETRIEVAL_PATH, read_application_sources

    binding = json.loads(_artifact(work.parent, work.name + ".binding.json"))
    attempt = int(work.name.split("-")[1])
    if binding != {"schema": "rsi-offline-code-attempt/v1", "job_id": job_id,
                   "plan_sha256": digest(plan), "attempt_no": attempt, "work": work.name}:
        raise ValueError("OFFLINE_CODE_RECOVERY_BINDING_MISMATCH")
    log = _ReadOnlyReplayLog(_artifact_path(work, "events.sqlite3"))
    events = log.read()
    anchor = json.loads(_artifact(work, "event-anchor.json"))
    if (not events or anchor != {"sequence": len(events), "event_hash": events[-1]["event_hash"]}
            or events[-1]["event_type"] != "OFFLINE_CODE_RESULT"):
        raise ValueError("OFFLINE_CODE_RECOVERY_UNANCHORED")
    saved = {}
    for name in ("input", "parent", "diagnosis", "proposal", "candidate", "result"):
        matches = [event for event in events if event["idempotency_key"] == name]
        raw = _artifact(work, name + ".json")
        value = json.loads(raw)
        if (len(matches) != 1 or matches[0]["event_type"] != "OFFLINE_CODE_" + name.upper()
                or matches[0]["payload"] != value
                or matches[0]["evidence_hashes"] != [sha256(raw).hexdigest()]):
            raise ValueError("OFFLINE_CODE_RECOVERY_RECEIPT_CHANGED")
        saved[name] = value
    expected_panel = panel
    lineage = {}
    if prior_run is not None:
        prior = plan["parent"]["replay"]
        _, parent_id, inherited = replay_module.verify_replay_parent(
            prior_run, parent_result_sha256=prior["result_sha256"],
            parent_input_sha256=prior["input_sha256"])
        expected_panel = panel + [{**case, "cohort": "guard"} for case in inherited]
        lineage = {"parent_candidate_id": parent_id,
                   "parent_replay_result_sha256": prior["result_sha256"],
                   "parent_replay_input_sha256": prior["input_sha256"]}
    expected_panel = replay_module._checked_panel(expected_panel)
    result = saved["result"]
    if (saved["input"] != {"panel": expected_panel, "panel_sha256": digest(expected_panel),
                           "parent_sha256": plan["parent"]["source_sha256"], **lineage}
            or saved["proposal"] != proposal
            or result.get("status") not in {"OFFLINE_VERIFIED", "OFFLINE_REJECTED"}
            or type(result.get("provider_calls")) is not int or result["provider_calls"] != 0
            or result.get("measurement") != "offline_retrieval_search_with_frozen_route_rows"
            or result.get("final_answer_quality") != "NOT_RUN"
            or result.get("live_parent_eligible") is not False
            or any(result.get(key) != value for key, value in lineage.items())):
        raise ValueError("OFFLINE_CODE_RECOVERY_RESULT_MISMATCH")
    manifest = json.loads(_artifact(work, "candidate/rsi-business-patch.json"))
    candidate_id = manifest.pop("candidate_id")
    sources = {name: sha256(data).hexdigest()
               for name, data in read_application_sources(work / "candidate").items()}
    parent_sources = {name: sha256(data).hexdigest()
                      for name, data in read_application_sources(parent).items()}
    if (candidate_id != "RSI-BOUNDED-CODE-" + digest(manifest)[:20]
            or candidate_id != result.get("candidate_id")
            or manifest.get("schema") != "rsi-bounded-business-patch/v1"
            or manifest.get("component") != "retrieval_dedup"
            or manifest.get("path") != RETRIEVAL_PATH.as_posix()
            or manifest.get("parent_sha256") != plan["parent"]["source_sha256"]
            or result.get("parent_sha256") != manifest.get("parent_sha256")
            or manifest.get("parent_files") != parent_sources
            or manifest.get("candidate_files") != sources
            or manifest.get("candidate_sha256") != sources.get(RETRIEVAL_PATH.as_posix())
            or result.get("candidate_sha256") != manifest.get("candidate_sha256")):
        raise ValueError("OFFLINE_CODE_RECOVERY_SOURCE_CHANGED")
    return result, attempt


def offline_code_factory():
    _roots()

    async def code_replay(job, context):
        from . import business_code_replay as replay_module

        check_offline_authority()
        if job["kind"] != "code_replay" or job["queue"] != "rsi.control":
            raise ValueError("OFFLINE_CODE_QUEUE_REQUIRED")
        plan = job["payload"]
        parent, scratch, prior_run, panel, proposal = _inputs(plan)
        if job["identity"] != plan["identity"]:
            raise ValueError("OFFLINE_CODE_IDENTITY_MISMATCH")
        job_id, attempt = job["job_id"], job["attempt_no"]
        if not _sha(job_id) or type(attempt) is not int or attempt < 1:
            raise ValueError("OFFLINE_CODE_ATTEMPT_REQUIRED")
        job_root = scratch / job_id
        job_root.mkdir(exist_ok=True)
        if job_root.resolve(strict=True) != job_root:
            raise ValueError("OFFLINE_CODE_ATTEMPT_ESCAPED")
        result = None
        result_attempt = attempt
        for prior_work in sorted(job_root.glob("attempt-*")):
            match = re.fullmatch(r"attempt-([1-9][0-9]*)(?:-[0-9a-f]{32})?", prior_work.name)
            if (not match or int(match[1]) >= attempt or not prior_work.is_dir()
                    or prior_work.resolve() != prior_work):
                continue
            try:
                result, result_attempt = await asyncio.to_thread(
                    _recover_result, prior_work, job_id, plan, parent, panel, proposal, prior_run)
            except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError,
                    RuntimeError, sqlite3.Error):
                # An incomplete or corrupt attempt is evidence, never disposable scratch.
                continue
            work = prior_work
            break
        if result is None:
            work = job_root / f"attempt-{attempt}"
            while work.exists() or work.with_name(work.name + ".binding.json").exists():
                work = job_root / f"attempt-{attempt}-{uuid4().hex}"
            atomic_write(work.with_name(work.name + ".binding.json"), canonical({
                "schema": "rsi-offline-code-attempt/v1", "job_id": job_id,
                "plan_sha256": digest(plan), "attempt_no": attempt, "work": work.name,
            }), exclusive=True)
            # Keep lease heartbeats responsive while isolated subprocesses run.
            # Late writes after cancellation stay fenced into this attempt directory.
            if prior_run is None:
                result = await asyncio.to_thread(
                    replay_module.evaluate_repair, parent, work, panel, lambda _: proposal)
            else:
                prior = plan["parent"]["replay"]
                result = await asyncio.to_thread(
                    replay_module.evaluate_descendant, prior_run, work, panel, lambda _: proposal,
                    parent_result_sha256=prior["result_sha256"],
                    parent_input_sha256=prior["input_sha256"])
        if (not isinstance(result, dict) or result.get("status") not in {"OFFLINE_VERIFIED", "OFFLINE_REJECTED"}
                or result.get("provider_calls") != 0):
            raise ValueError("OFFLINE_CODE_RESULT_REQUIRED")
        result_path = work / "result.json"
        durable = result_path.read_bytes()
        if json.loads(durable) != result:
            raise ValueError("OFFLINE_CODE_DURABLE_RESULT_MISMATCH")
        return {"status": result["status"], "provider_calls": 0, "actual_model_calls": 0,
                "formal_parent_admitted": False, "live_admission": False,
                "replay_result_path": str(result_path),
                "replay_result_sha256": sha256(durable).hexdigest(),
                "replay_input_sha256": sha256((work / "input.json").read_bytes()).hexdigest(),
                "candidate_id": result["candidate_id"],
                "candidate_sha256": result["candidate_sha256"], "attempt_no": attempt,
                "replay_attempt_no": result_attempt, "recovered": result_attempt != attempt}

    return {"code_replay": code_replay}

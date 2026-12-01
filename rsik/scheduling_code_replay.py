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

from .events import canonical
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
        job_root = job_root.resolve(strict=True)
        if job_root.parent != scratch:
            raise ValueError("OFFLINE_CODE_ATTEMPT_ESCAPED")
        work = job_root / f"attempt-{attempt}"
        if work.exists():
            raise ValueError("OFFLINE_CODE_ATTEMPT_ALREADY_EXISTS")
        # Keep lease heartbeats responsive while the isolated subprocesses run.
        # Late writes after cancellation remain fenced into this attempt directory.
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
                "candidate_sha256": result["candidate_sha256"], "attempt_no": attempt}

    return {"code_replay": code_replay}

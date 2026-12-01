"""Supervise the pinned local DEV60 batch with a private Redis and four Celery processes."""
from __future__ import annotations

from contextlib import ExitStack, closing
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

from rsik.events import canonical, digest
from rsik.locking import atomic_write
from rsik.scheduling_jobs import Jobs
from rsik.scheduling_runtime import TERMINAL, submit_plan, judge_concurrency


def prompt_pilot_live_marker(plan_path, plan_sha256, approval_path, approval_sha256):
    """Bind the Windows worker to the exact independently approved pilot batch."""
    raw = approval_path.read_bytes()
    if sha256(raw).hexdigest() != approval_sha256:
        raise ValueError("Prompt pilot authorization changed after validation")
    return canonical({"schema": "F5_LOCAL_PROMPT_PILOT_LIVE_V1",
                      "plan_sha256": plan_sha256,
                      "scope_sha256": sha256(plan_path.with_name("scope.json").read_bytes()).hexdigest(),
                      "approval_sha256": approval_sha256, "approval_json": raw.decode("utf-8")})


def ledger_slots(ledger, budget, cap, reserved, ceiling=2):
    try:
        with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            rows = (json.loads(row[0]) for row in db.execute("SELECT payload FROM receipts"))
            spent = sum((Decimal(row["charged"]) for row in rows if row["budget"] == budget), Decimal(0))
        return min(ceiling, max(0, int((cap-spent) // reserved)))
    except sqlite3.Error:
        return 0


def snapshot_capacity(run, jobs, config, output=None, *, scope=None, codex_judge=False):
    qa_slots = ledger_slots(run/"f5-billing-receipts.sqlite3", "glm", Decimal("8"), Decimal("0.86"))
    judge_slots = 0
    if not codex_judge:
        usd_ledger = config["judge_ledger"].replace("\\", "/")
        usd_ledger = Path(f"/mnt/{usd_ledger[0].lower()}{usd_ledger[2:]}")
        # Read the same pinned cumulative policy as the Windows metered wire.
        helpers = Path(os.environ.get("RSI_F5_HOST_TOOLS",
            str(Path(__file__).resolve().parent / "rsi_host_tools")))
        if str(helpers) not in sys.path:
            sys.path.insert(1, str(helpers))
        from f5_budget_policy import caps_for, UPLIFT_CONFIG
        judge_cap = caps_for(usd_ledger, UPLIFT_CONFIG)["gpt_judge"]
        judge_slots = ledger_slots(usd_ledger, "gpt_judge", judge_cap, Decimal("0.55"), ceiling=judge_concurrency())
    mem = next(int(line.split()[1])*1024 for line in Path("/proc/meminfo").read_text().splitlines()
               if line.startswith("MemAvailable:"))
    disk = shutil.disk_usage(run)
    rows = jobs.list(include_results=False, scope=scope)
    backlog = sum(row["kind"] == "judge" and row["status"] in {"READY", "RUNNING"} for row in rows)
    frame = {
        "observed_unix_ns": time.time_ns(), "available_memory_bytes": mem,
        "disk_total_bytes": disk.total, "disk_free_bytes": disk.free,
        "projected_write_bytes": 3 * 2**30, "database_slots": 2 if mem >= 4*2**30 else 1,
        "provider_slots": 2, "budget_slots": 2, "judge_backlog": 0 if codex_judge else backlog,
        "queue_caps": {"rsi.generate": qa_slots, "rsi.grade": judge_slots},
        "queue_resources": {"rsi.grade": {
            "database_slots": min(judge_concurrency(), max(1, mem // (1024**3))),
            "provider_slots": judge_concurrency(), "budget_slots": judge_slots}},
    }
    if codex_judge:
        # External local grading deliberately leaves durable Judge jobs pending.
        # They must neither publish to the provider nor block QA after 120 cases.
        frame.update(codex_judge=True, observed_judge_backlog=backlog)
    if (run/"provider-cooldown-until").is_file():
        until = float((run/"provider-cooldown-until").read_text(encoding="ascii"))
        if time.time() < until:
            frame["provider_slots"] = 1
    if (run/"judge-provider-cooldown-until").is_file():
        until = float((run/"judge-provider-cooldown-until").read_text(encoding="ascii"))
        if time.time() < until:
            frame["queue_resources"]["rsi.grade"]["provider_slots"] = 1
    # A shared provider cooldown remains binding for both queues.
    if frame["provider_slots"] == 1:
        frame["queue_resources"]["rsi.grade"]["provider_slots"] = 1
    output = output or run/"capacity.json"
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(json.dumps(frame), encoding="utf-8")
    tmp.replace(output)
    return rows, frame



def worker_commands(cli, judge_workers, *, codex_judge=False):
    """Build independently addressable solo worker launches without starting them."""
    if type(judge_workers) is not int or not 1 <= judge_workers <= 4:
        raise ValueError("Judge worker count must be between one and four")
    roles = [("qa", "rsi.generate"), ("control", "rsi.control")]
    if not codex_judge:
        roles.extend(("judge" if number == 1 else f"judge-{number}", "rsi.grade")
                     for number in range(1, judge_workers+1))
    return {role: [*cli, "worker", "--queue", queue, "--hostname", f"local-{role}@%h"]
            for role, queue in roles}


def codex_qa_finished(rows, expected_cases):
    """Keep uncertain QA terminal for review without granting another attempt."""
    qa = [row for row in rows if row["kind"] == "qa"]
    return len(qa) == expected_cases and all(row["status"] in TERMINAL for row in qa)


def prior_supervisor_blocks_resume(run, old_pid, proc_root=Path("/proc")):
    if old_pid <= 0 or (run / "live-enabled").exists():
        return True
    proc = proc_root / str(old_pid)
    if not proc.exists():
        return False
    # WSL can restart between batches and assign the old PID to a system service.
    # Only recognize reuse if the prior run closed and this PID is positively identified.
    if not (run / "live-closed").is_file():
        return True
    try:
        executable = (proc / "exe").resolve(strict=True).name
    except (OSError, RuntimeError):
        return True
    return executable not in {"login", "systemd", "agetty"}


def main():
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("Usage: python -m scripts.run_rsi_local_dev60 RUN_DIR REDIS_BINARY WINDOWS_PYTHON PLAN_SHA256 [stage options]")
        print("Use scripts.run_rsi_prompt_parameter to prepare or resume an authorized batch.")
        return
    # The dedicated local supervisor opts into four independent solo Judge workers;
    # generic scheduler deployments retain their default of one.
    os.environ.setdefault("RSI_JUDGE_CONCURRENCY", "4")
    judge_workers = judge_concurrency()
    os.environ.setdefault("RSI_JUDGE_PUBLISH_WINDOW", str(judge_workers))
    if len(sys.argv) == 4 and sys.argv[1] == "--capacity-only":
        run = Path(sys.argv[2]).resolve(strict=True)
        output = Path(sys.argv[3]).resolve()
        if not output.is_relative_to(run) or output == run/"capacity.json":
            raise ValueError("Hot-scale sampler requires a separate capacity path inside run")
        config = json.loads((run/"local-config.json").read_bytes())
        if digest(config) != (run/"local-config.sha256").read_text():
            raise ValueError("Native configuration changed")
        jobs = Jobs(run/"events.sqlite")
        while True:
            snapshot_capacity(run, jobs, config, output=output)
            time.sleep(3)
    run, redis_path, win_python = map(Path, sys.argv[1:4])
    approved = sys.argv[4]
    descendant = "--descendant-pilot" in sys.argv[5:]
    latency = "--latency-dev20" in sys.argv[5:]
    followup = "--followup-baseline" in sys.argv[5:]
    siblings = "--followup-siblings" in sys.argv[5:]
    codex_judge = "--codex-judge" in sys.argv[5:]
    active_child = None
    if "--active-descendant" in sys.argv[5:]:
        from scripts.prepare_rsi_active_descendant import experiment_id
        active_child = sys.argv[sys.argv.index("--active-descendant") + 1]
        experiment_id(active_child)
    prompt_pilot = None
    prompt_pilot_expanded = "--prompt-pilot-size" in sys.argv[5:]
    if prompt_pilot_expanded and ("--prompt-pilot" not in sys.argv[5:]
            or sys.argv[sys.argv.index("--prompt-pilot-size") + 1] != "60"):
        raise ValueError("Prompt pilot expansion requires a candidate ID and size 60")
    if "--prompt-pilot" in sys.argv[5:]:
        from scripts.prepare_rsi_prompt_pilot import FOLDER, experiment_id
        prompt_pilot = sys.argv[sys.argv.index("--prompt-pilot") + 1]
        experiment_id(prompt_pilot)
        if not codex_judge:
            raise ValueError("Prompt pilot requires local Codex grading")
    followup_size = None
    if "--followup-expansion" in sys.argv[5:]:
        followup_size = int(sys.argv[sys.argv.index("--followup-expansion")+1])
        if followup_size not in (60, 100, 160):
            raise ValueError("Expected native DEV60, DEV100 or DEV160")
    scoped_modes = (latency, descendant, followup, siblings, followup_size is not None,
                    active_child is not None, prompt_pilot is not None)
    if sum(scoped_modes) > 1:
        raise ValueError("Scoped local run modes cannot mix")
    expansion = None
    if "--expansion" in sys.argv[5:]:
        expansion = int(sys.argv[sys.argv.index("--expansion")+1])
        if expansion not in (100, 160) or any(scoped_modes):
            raise ValueError("Expected DEV100 or DEV160 expansion")
    expansion_dir = run/f"expansion-{expansion}" if expansion else None
    plan_path = expansion_dir/"plan.json" if expansion_dir else run/("descendant-pilot/plan.json" if descendant else "plan.json")
    if latency:
        plan_path = run/"latency-dev20/plan.json"
    if followup:
        plan_path = run/"stage1-prompt-parameter-next/baseline-fill/plan.json"
    if siblings:
        plan_path = run/"stage1-prompt-parameter-next/siblings/plan.json"
    if followup_size is not None:
        plan_path = run/f"stage1-prompt-parameter-next/expand-{followup_size}/plan.json"
    if active_child is not None:
        plan_path = run/f"stage1-prompt-parameter-next/descendants/{active_child}/plan.json"
    if prompt_pilot_expanded:
        from scripts.prepare_rsi_prompt_pilot_expansion import stage_directory
        plan_path = stage_directory(run, prompt_pilot) / "plan.json"
    elif prompt_pilot is not None:
        plan_path = run / FOLDER / prompt_pilot / "plan.json"
    plan = json.loads(plan_path.read_bytes())
    config = json.loads((run/"local-config.json").read_bytes())
    if digest(plan) != approved or digest(config) != (run/"local-config.sha256").read_text():
        raise ValueError("Run config or frozen plan has changed")
    count = len(plan["cases"])
    if not win_python.is_file():
        raise ValueError("The approved Windows QA Python is unavailable")
    active_experiment = plan["cases"][0]["identity"]["experiment_id"]
    live_authority = None
    if prompt_pilot is not None:
        if prompt_pilot_expanded:
            from scripts.prepare_rsi_prompt_pilot_expansion import validate_execution_authorization
        else:
            from scripts.prepare_rsi_prompt_pilot import validate_execution_authorization
        authorization = "--prompt-pilot-authorization"
        authorization_sha = "--prompt-pilot-authorization-sha256"
        if authorization not in sys.argv[5:] or authorization_sha not in sys.argv[5:]:
            raise ValueError("Prompt pilot requires an external batch authorization and its SHA256")
        approval_path = Path(sys.argv[sys.argv.index(authorization) + 1])
        approval_pin = sys.argv[sys.argv.index(authorization_sha) + 1]
        validate_execution_authorization(run, prompt_pilot, plan, approval_path, approval_pin, judge_workers)
        live_authority = prompt_pilot_live_marker(plan_path, approved, approval_path, approval_pin)
    elif active_child is not None:
        from scripts.prepare_rsi_active_descendant import validate_execution_authorization
        authorization = "--active-descendant-authorization"
        authorization_sha = "--active-descendant-authorization-sha256"
        if authorization not in sys.argv[5:] or authorization_sha not in sys.argv[5:]:
            raise ValueError("Active descendant requires an external batch authorization and its SHA256")
        validate_execution_authorization(run, active_child, plan,
            Path(sys.argv[sys.argv.index(authorization)+1]),
            sys.argv[sys.argv.index(authorization_sha)+1], judge_workers)
    elif followup_size is not None:
        from scripts.prepare_rsi_followup_expansion import validate_expansion_authorization
        authorization = "--followup-expansion-authorization"
        authorization_sha = "--followup-expansion-authorization-sha256"
        if authorization not in sys.argv[5:] or authorization_sha not in sys.argv[5:]:
            raise ValueError("Native expansion requires an external batch authorization and its SHA256")
        validate_expansion_authorization(run, followup_size, plan,
            Path(sys.argv[sys.argv.index(authorization)+1]),
            sys.argv[sys.argv.index(authorization_sha)+1], judge_workers)
    elif siblings:
        from hashlib import sha256
        scope_raw = (plan_path.parent/"scope.json").read_bytes()
        scope = json.loads(scope_raw)
        readiness_raw = (plan_path.parent.parent/"readiness-r2.json").read_bytes()
        readiness = json.loads(readiness_raw)
        qids = [row["qid"] for row in readiness["reuse_candidates"] + readiness["baseline_gaps"]]
        candidates = scope.get("candidates", {})
        expected = {(arm, qid) for arm in ("PROMPT", "PARAMETER") for qid in qids}
        actual = {(row["qa"]["arm"], row["identity"]["qid"]) for row in plan["cases"]}
        if (scope.get("schema") != "F5_LOCAL_FOLLOWUP_SIBLINGS_V1"
                or active_experiment != "f5-local-followup-siblings-r1"
                or scope.get("experiment_id") != active_experiment
                or count != 40 or len(qids) != 20 or len(set(qids)) != 20
                or scope.get("qids") != qids or actual != expected
                or set(candidates) != {"PROMPT", "PARAMETER"}
                or scope.get("readiness_sha256") != sha256(readiness_raw).hexdigest()
                or scope.get("candidate_source_sha256") != "6bfe94bbf8c0c61ffc20b8edea3f4f80066c1335e1600b2a9da450cc28127e98"
                or scope.get("retrieval_deadline_seconds") != 50
                or any(row["identity"]["experiment_id"] != active_experiment
                       or row["identity"]["candidate_id"] != candidates[row["qa"]["arm"]]["candidate_id"]
                       or row["qa"].get("followup_siblings_scope_sha256") != sha256(scope_raw).hexdigest()
                       or any(key in row["qa"] for key in ("latency_dev20_scope_sha256", "followup_baseline_scope_sha256", "expansion_size", "descendant_authority_sha256"))
                       for row in plan["cases"])):
            raise ValueError("Sibling plan differs from exact audited 40-case scope")
    elif followup:
        from hashlib import sha256
        scope_raw = (plan_path.parent/"scope.json").read_bytes()
        scope = json.loads(scope_raw)
        readiness_raw = (plan_path.parent.parent/"readiness-r2.json").read_bytes()
        qids = [row["qid"] for row in json.loads(readiness_raw)["baseline_gaps"]]
        if (scope.get("schema") != "F5_LOCAL_FOLLOWUP_BASELINE_V1"
                or active_experiment != "f5-local-followup-baseline-r1"
                or scope.get("experiment_id") != active_experiment
                or count != 2 or len(qids) != 2 or len(set(qids)) != 2
                or scope.get("qids") != qids
                or scope.get("readiness_sha256") != sha256(readiness_raw).hexdigest()
                or scope.get("candidate_source_sha256") != "6bfe94bbf8c0c61ffc20b8edea3f4f80066c1335e1600b2a9da450cc28127e98"
                or scope.get("retrieval_deadline_seconds") != 50
                or [row["identity"]["qid"] for row in plan["cases"]] != qids
                or any(row["identity"]["experiment_id"] != active_experiment
                       or row["identity"]["candidate_id"] != "BASELINE"
                       or row["qa"]["arm"] != "BASELINE"
                       or row["qa"].get("followup_baseline_scope_sha256") != sha256(scope_raw).hexdigest()
                       or any(key in row["qa"] for key in ("followup_siblings_scope_sha256", "latency_dev20_scope_sha256", "expansion_size", "descendant_authority_sha256"))
                       for row in plan["cases"])):
            raise ValueError("Followup baseline plan differs from exact audited gaps")
    elif latency:
        from hashlib import sha256
        scope_path = run/"latency-dev20/scope.json"
        scope_raw = scope_path.read_bytes()
        scope = json.loads(scope_raw)
        frozen = Path(config["snapshot_ws_path"])/"selected-runtime-questions.json"
        qids = [row["item_id"] for row in json.loads(frozen.read_bytes())]
        if (active_experiment != "f5-local-latency-dev20-r1" or count != 20
                or len(qids) != 20 or scope["qids"] != qids
                or scope["first20_sha256"] != sha256(frozen.read_bytes()).hexdigest()
                or scope["candidate_source_sha256"] != "6bfe94bbf8c0c61ffc20b8edea3f4f80066c1335e1600b2a9da450cc28127e98"
                or [row["identity"]["qid"] for row in plan["cases"]] != qids
                or any(row["identity"]["experiment_id"] != active_experiment
                       or row["identity"]["candidate_id"] != "BASELINE"
                       or row["qa"]["arm"] != "BASELINE"
                       or row["qa"].get("latency_dev20_scope_sha256") != sha256(scope_raw).hexdigest()
                       for row in plan["cases"])):
            raise ValueError("Latency DEV20 plan differs from exact frozen first20 scope")
    elif expansion_dir:
        from hashlib import sha256
        raw_scope = (expansion_dir/"scope.json").read_bytes()
        scope = json.loads(raw_scope)
        expected = {(arm,qid) for arm,key in (("BASELINE","baseline_qids"),("PROMPT","candidate_qids"))
                    for qid in scope[key]}
        actual = {(row["qa"]["arm"],row["identity"]["qid"]) for row in plan["cases"]}
        if (active_experiment != f"f5-local-expansion-{expansion}"
                or scope["size"] != expansion or len(scope["panel_qids"]) != expansion
                or len(scope["candidate_qids"]) != (40 if expansion == 100 else 60)
                or count != len(expected) or actual != expected
                or any(row["qa"].get("expansion_scope_sha256") != sha256(raw_scope).hexdigest()
                       or row["qa"].get("expansion_size")!=expansion for row in plan["cases"])):
            raise ValueError("Expansion schedule differs from the audited case scope")
        if expansion == 160:
            previous=expansion_dir.parent/"expansion-100/report/comparison.json"
            raw_previous=previous.read_bytes()
            if sha256(raw_previous).hexdigest()!=scope["prior_report_sha256"] or json.loads(raw_previous).get("screen_passed") is not True:
                raise ValueError("A verified passing DEV100 screen is required")
    elif ((not descendant and (count!=25 or active_experiment!="f5-dev60-local-native-r1"))
          or (descendant and (not 1<=count<=2 or active_experiment!="f5-dev60-native-descendant-pilot"))):
        raise ValueError("Live launch count or identity differs from its approved scope")
    lock_path = run/"native-supervisor.lock"
    if "--resume" in sys.argv[5:]:
        old_pid = int(lock_path.read_text(encoding="ascii"))
        if prior_supervisor_blocks_resume(run, old_pid):
            raise ValueError("Wait for the old supervisor and its workers to drain")
        lock_path.rename(run/f"native-supervisor.{old_pid}.closed")
        closed = run/"live-closed"
        if closed.exists():
            closed.rename(run/f"live-closed.{old_pid}")
    with lock_path.open("x", encoding="ascii") as lock:
        lock.write(str(os.getpid()))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    os.environ.update(
        RSI_APPROVED_LOCAL_PLAN_SHA256=approved, RSI_F5_LOCAL_RUN=str(run), RSI_F5_PLAN_PATH=str(plan_path),
        RSI_F5_WINDOWS_PYTHON=str(win_python), RSI_ADAPTER_FACTORY="rsik.scheduling_local_f5:local_factory",
        RSI_BROKER_URL=f"redis://127.0.0.1:{port}/5", RSI_BROKER_NAMESPACE_VERIFIED="1",
        RSI_BROKER_KEY_PREFIX="rsi.localdev60:", RSI_QA_CONCURRENCY="2",
        RSI_LOCAL_QA_ROLLING="1",
        RSI_SCHEDULER_DB=str(run/"events.sqlite"), RSI_SCHEDULER_CAPACITY=str(run/"capacity.json"),
        # WSL scans on the mounted SQLite database measured ~10s at p95.
        # Leave headroom so periodic scans do not saturate the control worker.
        RSI_RECONCILE_SECONDS="30", RSI_VISIBILITY_TIMEOUT="1900",
        RSI_SCHEDULER_LEASE_SECONDS="120", RSI_SCHEDULER_TIMEOUT_SECONDS="1100",
    )
    jobs = Jobs(run/"events.sqlite")
    submit_plan(plan,jobs.path)
    scope = jobs.plan_scope(approved)
    if scope is None:
        raise ValueError("Approved schedule scope was not registered")
    commands = {
        "redis": [str(redis_path), "--bind", "127.0.0.1", "--port", str(port),
                  "--save", "", "--appendonly", "no", "--protected-mode", "yes"],
    }
    cli = [sys.executable, "-B", "scripts/run_rsi_scheduler.py"]
    commands.update(worker_commands(cli, judge_workers, codex_judge=codex_judge))
    commands["beat"] = [*cli,"beat","--schedule",str(run/"beat-schedule")]
    required_controls = (len({row["identity"]["candidate_id"] for row in plan["cases"]})
                         if followup_size is not None else
                         (1 if descendant or latency or followup or active_child is not None
                          or prompt_pilot is not None else 2))
    children = {}
    with ExitStack() as stack:
        try:
            snapshot_capacity(run,jobs,config,scope=scope,codex_judge=codex_judge)
            for role, command in commands.items():
                log = stack.enter_context((run/f"{role}.log").open("ab"))
                children[role] = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
            live_marker = run / "live-enabled"
            if live_authority is None:
                live_marker.touch(exist_ok=False)
            else:
                atomic_write(live_marker, live_authority, exclusive=True)
            previous_counts = None
            while True:
                if any(process.poll() is not None for process in children.values()):
                    raise RuntimeError("A local worker exited; review worker logs and durable receipts")
                rows, frame = snapshot_capacity(run,jobs,config,scope=scope,codex_judge=codex_judge)
                counts = {}
                for row in rows:
                    key = row["kind"] + ":" + row["status"]
                    counts[key] = counts.get(key,0)+1
                if counts != previous_counts:
                    print(json.dumps({"jobs":counts, "qa_slots":frame["queue_caps"]["rsi.generate"],
                                      "judge_slots":frame["queue_caps"]["rsi.grade"]}),flush=True)
                    previous_counts = counts
                if codex_judge and codex_qa_finished(rows, count):
                    break
                if not codex_judge and sum(count for key,count in counts.items() if key.startswith("control:")) >= required_controls and not any(
                    row["status"] in {"READY","RUNNING"} for row in rows
                ):
                    break
                time.sleep(3)
        finally:
            for process in reversed(tuple(children.values())):
                if process.poll() is None:
                    process.terminate()
                # Keep private Redis alive until each worker has drained and exited.
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            if (run/"live-enabled").exists():
                (run/"live-enabled").rename(run/"live-closed")


if __name__ == "__main__":
    main()

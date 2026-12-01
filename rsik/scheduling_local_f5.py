"""Run pinned F5 providers through the isolated Windows QA and Judge processes."""
from __future__ import annotations

import asyncio
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import sqlite3

from .events import digest
from .local_chroma_slot import restore_slot
from .scheduling_runtime import RetryBeforeDispatch, UnknownProvider


def _file_hash(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def _host_tools_directory():
    override = os.environ.get("RSI_F5_HOST_TOOLS")
    if override:
        return override
    return _windows_path(Path(__file__).resolve().parents[1] / "scripts/rsi_host_tools")


def _restore_in_host():
    requested = os.getenv("RSI_F5_RESTORE_IN_HOST")
    if requested is not None:
        return requested == "1"
    # Bundled and previously maintained tools support this launch flag.
    # Custom tool directories require an explicit opt-in.
    tool_dir = _host_tools_directory().replace("\\", "/").rstrip("/").casefold()
    bundled = _windows_path(Path(__file__).resolve().parents[1] / "scripts/rsi_host_tools")
    return tool_dir in {bundled.replace("\\", "/").rstrip("/").casefold(),
                        "d:/rsi-local/local-f5-tools"}


def _windows_path(path):
    if os.name == "nt":
        return str(path)
    normalized = Path(path).as_posix()
    match = re.fullmatch(r"/mnt/([a-z])(/.*)", normalized)
    if not match:
        raise ValueError("Live F5 can use only the designated Windows volume")
    return f"{match[1].upper()}:{match[2]}"


def _file_in_run(value, root):
    supplied = value.replace("\\", "/")
    if os.name != "nt" and re.match(r"^[A-Za-z]:/", supplied):
        supplied = f"/mnt/{supplied[0].lower()}{supplied[2:]}"
    file = Path(supplied).resolve(strict=True)
    if not file.is_relative_to(root) or not file.is_file():
        raise ValueError("F5 output escaped the isolated run")
    return file


def _check_authority(job, root):
    pin = os.environ.get("RSI_APPROVED_LOCAL_PLAN_SHA256")
    plan_path = Path(os.getenv("RSI_F5_PLAN_PATH", str(root / "plan.json")))
    plan = json.loads(plan_path.read_bytes())
    if not pin or digest(plan) != pin or not (root / "live-enabled").is_file():
        raise ValueError("Approved local plan pin or launch marker is missing")
    if job["payload"].get("live_plan_sha256") != pin:
        raise ValueError("Job does not originate from the approved live plan")
    return next(row for row in plan["cases"] if row["identity"] == job["identity"])


async def _release_wave(directory, attempt_ids):
    while not all((directory / f"ready-{attempt_id}").is_file()
                  or (directory / f"finished-{attempt_id}").is_file() for attempt_id in attempt_ids):
        await asyncio.sleep(0.2)
    (directory / "release").touch(exist_ok=True)


def _judge_output_limit(receipt):
    attempts = receipt.get("attempts")
    return (
        receipt.get("status") == "OUTPUT_LIMIT"
        and receipt.get("execution_status") == "EXECUTED"
        and receipt.get("verdict") is None
        and isinstance(attempts, list) and bool(attempts)
        and isinstance(attempts[-1], dict)
        and attempts[-1].get("safe_retry_reason") == "SETTLED_PROVIDER_OUTPUT_LIMIT"
    )


def _retained_judge_result(attempt, arguments):
    """Recover a published, bound score or settled output limit without resending."""
    path = attempt / "result.json"
    try:
        receipt_bytes = path.read_bytes()
        receipt_hash = sha256(receipt_bytes).hexdigest()
        if (attempt / "result.sha256").read_text(encoding="ascii").strip() != receipt_hash:
            return None
        receipt = json.loads(receipt_bytes)
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict):
        return None
    bindings = {
        key: arguments[arguments.index(flag) + 1]
        for key, flag in (
            ("qid", "--qid"), ("qa_receipt_sha256", "--qa-receipt-sha256"),
            ("answer_sha256", "--answer-sha256"),
        )
    }
    verdict = receipt.get("verdict")
    scored = (receipt.get("status") == "SCORED" and receipt.get("execution_status") == "EXECUTED"
              and isinstance(verdict, dict) and verdict.get("answer_grade")
              in {"COMPLETE_CORRECT", "CORE_ONLY", "INCORRECT"})
    if (receipt.get("schema") != "F5_LOCAL_NATIVE_JUDGE_V1"
            or any(receipt.get(key) != value for key, value in bindings.items())
            or not (scored or _judge_output_limit(receipt))):
        return None
    return {"status": receipt["status"], "execution_status": receipt["execution_status"],
            "verdict": verdict, "result_path": _windows_path(path), "result_sha256": receipt_hash}


def _retained_qa_summary(attempt, arguments):
    """Recover a worker-validated answer if the subprocess reply was lost."""
    try:
        root = attempt.parent.parent.resolve()
        current_path = _file_in_run(arguments[arguments.index("--command") + 1], root)
        current = json.loads(current_path.read_bytes())
        launched = json.loads((attempt / "command.json").read_bytes())
        per_attempt = {"attempt_id", "working_chroma_dir", "start_barrier_dir"}
        if (launched["mode"] != "LIVE_METERED" or launched["arm_id"] not in {"BASELINE", "PROMPT", "PARAMETER"}
                or launched["attempt_id"] != attempt.name
                or {k: v for k, v in launched.items() if k not in per_attempt}
                != {k: v for k, v in current.items() if k not in per_attempt}):
            return None
        case_key = sha256(launched["qid"].encode()).hexdigest()[:20]
        directory = root / "qa-attempts" / launched["arm_id"] / case_key / attempt.name
        if directory.resolve(strict=True) != directory:
            return None
        stored_command = directory / "command-received.json"
        if not stored_command.exists():
            stored_command = directory / "command.json"
        if json.loads(stored_command.read_bytes()) != launched:
            return None
        effective = json.loads((directory / "command.json").read_bytes())
        summary_path = directory / "summary.json"
        summary = json.loads(summary_path.read_bytes())
        receipt_path = _file_in_run(summary["receipt_path"], root)
        if receipt_path != directory / "receipt.json":
            return None
        receipt_bytes = receipt_path.read_bytes()
        receipt = json.loads(receipt_bytes)
        if (summary_path.resolve(strict=True) != summary_path
                or summary["qid"] != launched["qid"] or summary["arm_id"] != launched["arm_id"]
                or summary["attempt_id"] != attempt.name or summary["status"] != "RETURNED"
                or summary["evidence_mode"] != "LIVE_METERED" or summary["valid_live_answer"] is not True
                or summary["completion_unknown"] is not False or summary["validation_errors"] != []
                or receipt["case_id"] != launched["qid"] or receipt["local_arm"] != launched["arm_id"]
                or receipt["attempt_id"] != attempt.name or receipt["status"] != "RETURNED"
                or receipt["evidence_mode"] != "LIVE_METERED" or receipt["validation_errors"] != []
                or receipt["errors"] != [] or receipt["http_status"] != 200
                or receipt["effective_retrieval_deadline_seconds"] != effective["timeout_seconds"]
                or summary["effective_retrieval_deadline_seconds"] != effective["timeout_seconds"]):
            return None
        events = receipt["events"]
        stream = (directory / "raw.sse").read_bytes()
        if sha256(stream).hexdigest() != receipt["sse_sha256"]:
            return None
        parsed = []
        for block in stream.decode("utf-8").replace("\r\n", "\n").split("\n\n"):
            names = [line[6:].strip() for line in block.splitlines() if line.startswith("event:")]
            values = [line[5:].strip() for line in block.splitlines() if line.startswith("data:")]
            if names and values:
                parsed.append({"event": names[0], "data": json.loads("\n".join(values))})
        if (parsed != events or not events or events[-1]["event"] != "done"
                or sum(event["event"] == "done" for event in events) != 1
                or any(event["event"] == "error" for event in events)
                or (directory / "answer.txt").read_bytes() != _answer(receipt).encode("utf-8")):
            return None
        providers = receipt["observations"]["provider"]
        if not providers or [call["wire_id"] for call in providers] != summary["provider_receipt_ids"]:
            return None
        billing = root / "f5-billing-receipts.sqlite3"
        with sqlite3.connect(billing.as_uri() + "?mode=ro", uri=True) as db:
            for call in providers:
                wire = call["wire_id"]
                row = db.execute("SELECT payload FROM receipts WHERE wire_id=?", (wire,)).fetchone()
                if row is None or json.loads(row[0]) != call["receipt"]:
                    return None
        return {**summary, "receipt_sha256": sha256(receipt_bytes).hexdigest()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, sqlite3.Error, UnknownProvider):
        return None


def _retained_result(name, attempt, arguments):
    if name == "f5_local_live_qa.py":
        return _retained_qa_summary(attempt, arguments)
    if name == "f5_local_live_judge.py":
        return _retained_judge_result(attempt, arguments)
    return None


def _review_prior_launch(name, arguments, attempt):
    if not (attempt / "started").exists():
        return None
    retained = _retained_result(name, attempt, arguments)
    if retained is not None:
        return retained
    exit_path = attempt / "exit.txt"
    if not exit_path.is_file():
        raise UnknownProvider("Earlier process launch did not settle")
    try:
        code = int(exit_path.read_text(encoding="utf-8"))
        if code == 2:
            return None
        if code == 0:
            result = json.loads((attempt / "stdout.log").read_text(encoding="utf-8").splitlines()[-1])
            path_key = "receipt_path" if name == "f5_local_live_qa.py" else "result_path"
            if not isinstance(result, dict) or not isinstance(result.get(path_key), str):
                raise ValueError("Worker did not return a receipt summary")
            _file_in_run(result[path_key],attempt.parent.parent)
            return result
        proof_path = attempt / "verified-retry.json"
        if proof_path.is_file():
            proof = json.loads(proof_path.read_bytes())
            receipt = _file_in_run(proof["receipt"], attempt.parent.parent)
            if _file_hash(receipt) == proof["sha256"]:
                return None
    except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
        raise UnknownProvider("Earlier process receipt could not be verified") from exc
    raise UnknownProvider("Earlier process result did not confirm nonexecution")


def native_qa_requires_review(job, root):
    attempt = root / "launcher" / f"{job['job_id'][:16]}-a{job['attempt_no']}"
    try:
        _review_prior_launch("f5_local_live_qa.py", ["--command", _windows_path(attempt / "command.json")], attempt)
    except UnknownProvider:
        return True
    return False


async def _runner(name, arguments, attempt, *, before_launch=None):
    prefix, _, attempt_no = attempt.name.rpartition("-a")
    for number in range(1, int(attempt_no)):
        previous = attempt.parent / f"{prefix}-a{number}"
        retained = _review_prior_launch(name, arguments, previous)
        if retained is not None:
            return retained
    if before_launch is not None:
        await before_launch()
    (attempt / "started").touch(exist_ok=False)
    tool_dir = _host_tools_directory()
    python = os.environ["RSI_F5_WINDOWS_PYTHON"]
    process = await asyncio.create_subprocess_exec(python, "-B", "-X", "utf8",
        f"{tool_dir}/{name}", *arguments, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
            await process.wait()
        retained = _retained_result(name, attempt, arguments)
        if retained is not None:
            return retained
        raise
    (attempt / "stdout.log").write_bytes(stdout)
    (attempt / "stderr.log").write_bytes(stderr)
    (attempt / "exit.txt").write_text(str(process.returncode), encoding="utf-8")
    if name == "f5_local_live_judge.py" or process.returncode != 0:
        retained = _retained_result(name, attempt, arguments)
        if retained is not None:
            return retained
    if process.returncode == 2:
        raise RetryBeforeDispatch("Worker confirmed no new request was executed")
    if process.returncode != 0:
        raise UnknownProvider(f"{name} exited {process.returncode}; preserve provider ledger")
    try:
        return json.loads(stdout.decode("utf-8").splitlines()[-1])
    except (UnicodeError, ValueError, IndexError) as exc:
        retained = _retained_result(name, attempt, arguments)
        if retained is not None:
            return retained
        raise UnknownProvider("Worker completed without a parseable receipt") from exc


def _answer(receipt):
    text = "".join(event["data"].get("content", "") for event in receipt.get("events", [])
                   if event.get("event") == "answer_chunk" and isinstance(event.get("data"), dict))
    if not text.strip():
        raise UnknownProvider("QA receipt has no answer")
    return text


def local_factory():
    root = Path(os.environ["RSI_F5_LOCAL_RUN"]).resolve(strict=True)
    config = json.loads((root / "local-config.json").read_bytes())

    async def restore_chroma(slot_name):
        snapshot = Path(config["snapshot_ws_path"])
        if os.name == "nt" or not re.match(r"^/mnt/[a-z]/", root.as_posix()):
            return await asyncio.to_thread(restore_slot, snapshot, root, slot_name)
        # Reading hundreds of MiB via the WSL mount dominated QA preparation.
        helper = Path(__file__).resolve().with_name("local_chroma_slot.py")
        worker = await asyncio.create_subprocess_exec(os.environ["RSI_F5_WINDOWS_PYTHON"],
            "-B", "-X", "utf8", _windows_path(helper), _windows_path(snapshot),
            _windows_path(root), slot_name, stderr=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL)
        try:
            _, error = await worker.communicate()
        except asyncio.CancelledError:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
            raise
        if worker.returncode:
            raise RetryBeforeDispatch("Private Chroma preparation failed: " + error.decode("utf-8", "replace")[-800:])

    async def qa(job, context):
        row = _check_authority(job, root)
        if row["qa"] != job["payload"]["qa"]:
            raise ValueError("QA payload differs from the approved plan")
        settings = row["qa"]
        attempt_id = f"{job['job_id'][:16]}-a{job['attempt_no']}"
        attempt = root / "launcher" / attempt_id
        attempt.mkdir(parents=True, exist_ok=True)
        slot = job.get("qa_slot", job.get("wave", {}).get("slot", 0))
        if type(slot) is not int or not 0 <= slot < 4:
            raise ValueError("Private QA slot must be between zero and three")
        slot_name = settings["arm"] if slot == 0 else f"{settings['arm']}-slot{slot+1}"
        command = {
            "schema_version": 1, "mode": "LIVE_METERED", "run_dir": _windows_path(root),
            "arm_id": settings["arm"], "qid": job["identity"]["qid"],
            "attempt_id": attempt_id,
            "working_chroma_dir": _windows_path(root / "chroma" / slot_name),
            "timeout_seconds": 30,
        }
        if size := settings.get("expansion_size"):
            command["expansion_size"] = size
            command["expansion_scope_sha256"] = settings["expansion_scope_sha256"]
        if descendant := settings.get("descendant_authority_sha256"):
            command["descendant_authority_sha256"] = descendant
        if latency := settings.get("latency_dev20_scope_sha256"):
            command["latency_dev20_scope_sha256"] = latency
        if pin := settings.get("followup_baseline_scope_sha256"):
            command["followup_baseline_scope_sha256"] = pin
        if pin := settings.get("followup_siblings_scope_sha256"):
            command["followup_siblings_scope_sha256"] = pin
        if pin := settings.get("followup_expansion_scope_sha256"):
            command["followup_expansion_scope_sha256"] = pin
            command["followup_expansion_size"] = settings["followup_expansion_size"]
        if pin := settings.get("active_descendant_scope_sha256"):
            command["active_descendant_scope_sha256"] = pin
            command["active_descendant_id"] = settings["active_descendant_id"]
        if pin := settings.get("prompt_pilot_scope_sha256"):
            command["prompt_pilot_scope_sha256"] = pin
            command["prompt_pilot_id"] = settings["prompt_pilot_id"]
            if "prompt_pilot_size" in settings:
                command["prompt_pilot_size"] = settings["prompt_pilot_size"]
        release_task = None
        if "wave" in job and "qa_slot" not in job:
            wave = job["wave"]
            directory = root / "barriers" / wave["id"]
            directory.mkdir(parents=True, exist_ok=True)
            command["start_barrier_dir"] = _windows_path(directory)
            release_task = asyncio.create_task(_release_wave(directory, wave["attempt_ids"]))
        input_file = attempt / "command.json"
        input_file.write_text(json.dumps(command), encoding="utf-8")
        arguments = ["--command", _windows_path(input_file)]
        restore_in_host = _restore_in_host()
        if restore_in_host:
            arguments.append("--restore-chroma-in-host")
        try:
            result = await _runner("f5_local_live_qa.py", arguments, attempt,
                                   before_launch=None if restore_in_host else lambda: restore_chroma(slot_name))
        finally:
            if release_task is not None:
                (directory / f"finished-{attempt_id}").touch(exist_ok=True)
                release_task.cancel()
                await asyncio.gather(release_task, return_exceptions=True)
        receipt_file = _file_in_run(result["receipt_path"], root)
        receipt_bytes = receipt_file.read_bytes()
        receipt_hash = sha256(receipt_bytes).hexdigest()
        if result.get("receipt_sha256") and receipt_hash != result["receipt_sha256"]:
            raise UnknownProvider("QA raw receipt SHA-256 differs")
        receipt = json.loads(receipt_bytes)
        if receipt.get("case_id") != job["identity"]["qid"] or receipt.get("status") != "RETURNED":
            raise UnknownProvider("QA receipt is incomplete or belongs to a different qid")
        answer = _answer(receipt)
        return {"answer": answer, "answer_sha256": digest(answer),
                "sse": receipt.get("events", []), "receipt": receipt,
                "receipt_path": _windows_path(receipt_file), "receipt_sha256": receipt_hash}

    async def judge(job, context):
        row = _check_authority(job, root)
        if row["judge"] != job["payload"]["judge"]:
            raise ValueError("Judge payload differs from the approved plan")
        if "prompt_pilot_scope_sha256" in row["qa"]:
            raise ValueError("Prompt pilot grades must be imported from Codex")
        qa = job["inputs"]["qa_result"]
        attempt = root / "launcher" / f"{job['job_id'][:16]}-judge-a{job['attempt_no']}"
        attempt.mkdir(parents=True, exist_ok=True)
        arguments = ["--qid", job["identity"]["qid"], "--qa-receipt", qa["receipt_path"],
                     "--qa-receipt-sha256", qa["receipt_sha256"],
                     "--answer-sha256", sha256(qa["answer"].encode("utf-8")).hexdigest(),
                     "--panel-manifest", config["panel_manifest"], "--panel-sha256", config["panel_sha256"],
                     "--source-csv", config["source_csv"], "--source-sha256", config["source_sha256"],
                     "--dev20-selection", config["dev20_selection"], "--dev20-sha256", config["dev20_sha256"],
                     "--output-dir", _windows_path(attempt), "--ledger", config["judge_ledger"],
                     "--execute-live", "--authorization-file", config["authorization_file"]]
        if size := row["qa"].get("expansion_size"):
            arguments.extend(["--expansion-scope", _windows_path(root/f"expansion-{size}/scope.json"),
                              "--expansion-scope-sha256", row["qa"]["expansion_scope_sha256"]])
        if pin := row["qa"].get("latency_dev20_scope_sha256"):
            arguments.extend(["--latency-dev20-scope", _windows_path(root/"latency-dev20/scope.json"),
                              "--latency-dev20-scope-sha256", pin])
        if pin := row["qa"].get("followup_baseline_scope_sha256"):
            arguments.extend(["--followup-baseline-scope",
                              _windows_path(root/"stage1-prompt-parameter-next/baseline-fill/scope.json"),
                              "--followup-baseline-scope-sha256", pin])
        if pin := row["qa"].get("followup_siblings_scope_sha256"):
            arguments.extend(["--followup-siblings-scope",
                              _windows_path(root/"stage1-prompt-parameter-next/siblings/scope.json"),
                              "--followup-siblings-scope-sha256", pin])
            if job["identity"]["qid"] == "qst_0017":
                arguments.extend(["--reference-evidence",
                    _windows_path(root/"latency-dev20/judge-reference-qst_0017.private.json"),
                    "--reference-evidence-sha256", "dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac"])
        if pin := row["qa"].get("followup_expansion_scope_sha256"):
            size = row["qa"]["followup_expansion_size"]
            arguments.extend(["--followup-expansion-scope",
                _windows_path(root/f"stage1-prompt-parameter-next/expand-{size}/scope.json"),
                "--followup-expansion-scope-sha256", pin])
        if pin := row["qa"].get("active_descendant_scope_sha256"):
            child_id = row["qa"]["active_descendant_id"]
            arguments.extend(["--active-descendant-scope",
                _windows_path(root/f"stage1-prompt-parameter-next/descendants/{child_id}/scope.json"),
                "--active-descendant-scope-sha256", pin])
            if job["identity"]["qid"] == "qst_0017":
                arguments.extend(["--reference-evidence",
                    _windows_path(root/"latency-dev20/judge-reference-qst_0017.private.json"),
                    "--reference-evidence-sha256", "dc95adc4d9599d0f301bd94134cd39fcefddef08ee134ac3e48eca4baea063ac"])
        result = await _runner("f5_local_live_judge.py", arguments, attempt)
        result_path = _file_in_run(result["result_path"], root)
        result_bytes = result_path.read_bytes()
        result_hash = sha256(result_bytes).hexdigest()
        if result_hash != result.get("result_sha256"):
            raise UnknownProvider("Judge result changed after it was written")
        receipt = json.loads(result_bytes)
        if (receipt.get("qid") != job["identity"]["qid"]
                or receipt.get("qa_receipt_sha256") != qa["receipt_sha256"]
                or receipt.get("answer_sha256") != sha256(qa["answer"].encode("utf-8")).hexdigest()
                or receipt.get("status") != result.get("status")
                or receipt.get("execution_status") != result.get("execution_status")
                or receipt.get("verdict") != result.get("verdict")):
            raise UnknownProvider("Judge result does not belong to the approved QA answer")
        output_limited = _judge_output_limit(receipt)
        if receipt.get("status") == "OUTPUT_LIMIT" and not output_limited:
            raise UnknownProvider("Judge output limit lacks a settled attempt")
        grade = "INCOMPLETE" if output_limited else (
            (receipt.get("verdict") or {}).get("answer_grade") or "UNKNOWN")
        return {"verdict": grade,
                "receipt": receipt, "receipt_sha256": result_hash}

    async def control(job, context):
        cases = job["inputs"]["cases"]
        return {"decision": "PAIRED_COMPARISON_REQUIRED", "cases": len(cases),
                "scored": sum(row["judge_status"] == "DONE" and
                             row["judge"]["verdict"] in {"COMPLETE_CORRECT", "CORE_ONLY", "INCORRECT"}
                             for row in cases)}

    return {"qa": qa, "judge": judge, "control": control}




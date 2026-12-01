"""Offline supervisor checks; no subprocesses, credentials or provider traffic."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from rsik.events import digest
from rsik.scheduling_runtime import capacity_from_observation
from scripts import run_rsi_local_dev60 as supervisor


def test_codex_workers_preserve_qa_control_and_normal_workers():
    cli = ["python", "scheduler.py"]
    external = supervisor.worker_commands(cli, 4, codex_judge=True)
    assert set(external) == {"qa", "control"}
    normal = supervisor.worker_commands(cli, 4)
    assert set(normal) == {"qa", "control", "judge", "judge-2", "judge-3", "judge-4"}
    assert external == {role: normal[role] for role in external}
    with pytest.raises(ValueError):
        supervisor.worker_commands(cli, 0, codex_judge=True)


def test_codex_capacity_blocks_grade_without_blocking_qa_on_backlog(tmp_path, monkeypatch):
    rows = [{"kind": "judge", "status": "READY"}] * 140
    calls = []
    def slots(*args, **kwargs):
        calls.append((args, kwargs))
        return 2
    monkeypatch.setattr(supervisor, "ledger_slots", slots)
    original_read = Path.read_text
    def read_text(path, *args, **kwargs):
        if path.as_posix() == "/proc/meminfo":
            return "MemAvailable: 8388608 kB\n"
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(supervisor.shutil, "disk_usage", lambda _: SimpleNamespace(
        total=100 * 2**30, free=90 * 2**30))
    scope = {"experiment_id": "test"}
    def list_rows(**kwargs):
        assert kwargs == {"include_results": False, "scope": scope}
        return rows
    actual, frame = supervisor.snapshot_capacity(tmp_path, SimpleNamespace(list=list_rows),
                                                 {}, scope=scope, codex_judge=True)
    assert actual is rows
    assert len(calls) == 1 and calls[0][0][1] == "glm"
    assert frame["queue_caps"] == {"rsi.generate": 2, "rsi.grade": 0}
    assert frame["queue_resources"]["rsi.grade"]["budget_slots"] == 0
    assert frame["judge_backlog"] == 0 and frame["observed_judge_backlog"] == 140
    assert capacity_from_observation(frame) == 2
    assert capacity_from_observation(dict(frame, available_memory_bytes=0)) == 0
    assert capacity_from_observation(dict(frame, disk_free_bytes=3 * 2**30)) == 0
    assert capacity_from_observation(dict(frame, provider_slots=0)) == 0
    assert capacity_from_observation(dict(frame, budget_slots=0)) == 0
    assert json.loads((tmp_path / "capacity.json").read_text()) == frame
    (tmp_path / "provider-cooldown-until").write_text(str(supervisor.time.time() + 60))
    _, cooled = supervisor.snapshot_capacity(tmp_path, SimpleNamespace(list=list_rows),
                                            {}, scope=scope, codex_judge=True)
    assert capacity_from_observation(cooled) == 1
    monkeypatch.setitem(supervisor.sys.modules, "f5_budget_policy", SimpleNamespace(
        caps_for=lambda *args: {"gpt_judge": 5}, UPLIFT_CONFIG=tmp_path / "offline-policy.json"))
    _, normal = supervisor.snapshot_capacity(tmp_path, SimpleNamespace(list=list_rows),
                                             {"judge_ledger": "E:/offline.sqlite"}, scope=scope)
    assert normal["judge_backlog"] == 140
    assert normal["queue_caps"]["rsi.grade"] == 2
    assert capacity_from_observation(normal) == 0
    assert "codex_judge" not in normal


def test_codex_completion_requires_all_expected_qa_terminal():
    terminal = [{"kind": "qa", "status": state} for state in ("DONE", "FAILED", "UNKNOWN")]
    pending_grades = [{"kind": "judge", "status": "READY"}]
    assert supervisor.codex_qa_finished(terminal + pending_grades, 3)
    assert not supervisor.codex_qa_finished(terminal + pending_grades, 4)
    assert not supervisor.codex_qa_finished(terminal + [{"kind": "qa", "status": "READY"}], 4)
    assert not supervisor.codex_qa_finished(terminal + [{"kind": "qa", "status": "RUNNING"}], 4)


@pytest.mark.parametrize("changed", ["plan", "config"])
def test_codex_mode_keeps_frozen_digest_checks(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(supervisor.os, "environ", dict(supervisor.os.environ))
    config = {"offline_fixture": True}
    plan = {"cases": []}
    approved = digest(plan)
    config_pin = digest(config)
    if changed == "plan":
        plan["changed"] = True
    else:
        config["changed"] = True
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    (tmp_path / "local-config.json").write_text(json.dumps(config))
    (tmp_path / "local-config.sha256").write_text(config_pin)
    monkeypatch.setattr(supervisor.sys, "argv", ["supervisor", str(tmp_path), "offline-redis",
                                                "offline-python", approved, "--codex-judge"])
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *args, **kwargs:
                        pytest.fail("Changed frozen artifacts must never launch"))
    with pytest.raises(ValueError, match="Run config or frozen plan has changed"):
        supervisor.main()
    assert not (tmp_path / "native-supervisor.lock").exists()


@pytest.mark.parametrize("codex_judge", [True, False])
@pytest.mark.parametrize("qa_timeout", [True, False])
def test_main_preserves_normal_exit_and_codex_exits_before_grading(tmp_path, monkeypatch, codex_judge, qa_timeout):
    monkeypatch.setattr(supervisor.os, "environ", dict(supervisor.os.environ))
    config = {"offline_fixture": True}
    plan = {"cases": [{"identity": {"experiment_id": "f5-dev60-local-native-r1",
                                     "candidate_id": "BASELINE"}} for _ in range(25)]}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    (tmp_path / "local-config.json").write_text(json.dumps(config))
    (tmp_path / "local-config.sha256").write_text(digest(config))
    win_python = tmp_path / "offline-python.exe"
    win_python.touch()
    argv = ["supervisor", str(tmp_path), "offline-redis", str(win_python), digest(plan)]
    monkeypatch.setattr(supervisor.sys, "argv", argv + (["--codex-judge"] if codex_judge else []))
    monkeypatch.setattr(supervisor, "Jobs", lambda path: SimpleNamespace(
        path=path, plan_scope=lambda approved: {"experiment_id": "offline"}))
    monkeypatch.setattr(supervisor, "submit_plan", lambda *args: None)
    snapshots = []
    def snapshot(*args, **kwargs):
        snapshots.append(kwargs)
        rows = ([{"kind": "qa", "status": "DONE"}] * 25 +
                [{"kind": "judge", "status": "READY" if codex_judge else "DONE"}] * 25)
        if not codex_judge:
            rows += [{"kind": "control", "status": "DONE"}] * 2
        return rows, {"queue_caps": {"rsi.generate": 2, "rsi.grade": 0 if codex_judge else 4}}
    monkeypatch.setattr(supervisor, "snapshot_capacity", snapshot)
    children = []
    shutdown = []
    class Process:
        def __init__(self, command, **kwargs):
            self.command = command
            self.stopped = False
            children.append(self)
        def poll(self):
            return 0 if self.stopped else None
        def terminate(self):
            shutdown.append((self, "terminate"))
            self.stopped = True
        def wait(self, timeout=None):
            shutdown.append((self, "wait", timeout))
            if qa_timeout and "rsi.generate" in self.command and timeout is not None:
                raise supervisor.subprocess.TimeoutExpired(self.command, timeout)
            return 0
        def kill(self):
            shutdown.append((self, "kill"))
    monkeypatch.setattr(supervisor.subprocess, "Popen", Process)
    monkeypatch.setattr(supervisor.time, "sleep", lambda _: pytest.fail("Expected terminal QA exit"))
    supervisor.main()
    assert len(children) == (4 if codex_judge else 8)
    assert sum("rsi.grade" in child.command for child in children) == (0 if codex_judge else 4)
    assert all(child.stopped for child in children)
    expected_shutdown = []
    for child in reversed(children):
        expected_shutdown.extend([(child, "terminate"), (child, "wait", 15)])
        if qa_timeout and "rsi.generate" in child.command:
            expected_shutdown.extend([(child, "kill"), (child, "wait", None)])
    assert shutdown == expected_shutdown
    assert all(frame["codex_judge"] is codex_judge for frame in snapshots)
    assert (tmp_path / "live-closed").is_file()

@pytest.mark.parametrize("extra, expected", [
    ([], "requires local Codex grading"),
    (["--codex-judge", "--followup-siblings"], "modes cannot mix"),
    (["--codex-judge", "--expansion", "100"], "Expected DEV100 or DEV160 expansion"),
    (["--codex-judge"], "requires an external batch authorization"),
])
def test_prompt_pilot_rejects_before_scheduler(tmp_path, monkeypatch, extra, expected):
    from scripts.prepare_rsi_prompt_pilot import FOLDER, experiment_id

    candidate_id = "F5-PROMPT-806233139a56"
    plan = {"cases": [{"identity": {"experiment_id": experiment_id(candidate_id)}}]}
    directory = tmp_path / FOLDER / candidate_id
    directory.mkdir(parents=True)
    (directory / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    config = {"offline_fixture": True}
    (tmp_path / "local-config.json").write_text(json.dumps(config), encoding="utf-8")
    (tmp_path / "local-config.sha256").write_text(digest(config), encoding="ascii")
    win_python = tmp_path / "offline-python.exe"
    win_python.touch()
    monkeypatch.setattr(supervisor.os, "environ", dict(supervisor.os.environ))
    monkeypatch.setattr(supervisor.sys, "argv", [
        "supervisor", str(tmp_path), "offline-redis", str(win_python), digest(plan),
        "--prompt-pilot", candidate_id, *extra])
    monkeypatch.setattr(supervisor, "submit_plan", lambda *args: pytest.fail("Unexpected scheduler write"))
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *args, **kwargs:
                        pytest.fail("Unexpected worker launch"))
    with pytest.raises(ValueError, match=expected):
        supervisor.main()
    assert not (tmp_path / "native-supervisor.lock").exists()

@pytest.mark.parametrize("batch_size, expected", [
    ("60", "Independent expansion approval required"),
    ("20", "requires a candidate ID and size 60"),
])
def test_prompt_pilot_dev60_validates_only_its_stage_plan_and_approval(tmp_path, monkeypatch, batch_size, expected):
    from scripts.prepare_rsi_prompt_pilot import FOLDER, experiment_id
    from scripts import prepare_rsi_prompt_pilot_expansion as expanded

    candidate_id = "F5-PROMPT-806233139a56"
    stage = expanded.stage_directory(tmp_path, candidate_id)
    stage.mkdir(parents=True)
    initial = {"cases": [{"identity": {"experiment_id": experiment_id(candidate_id)}}]}
    plan = {"cases": [{"identity": {"experiment_id": experiment_id(candidate_id) + "-dev60"}}]}
    (tmp_path / FOLDER / candidate_id / "plan.json").write_text(json.dumps(initial))
    (stage / "plan.json").write_text(json.dumps(plan))
    config = {"offline_fixture": True}
    (tmp_path / "local-config.json").write_text(json.dumps(config))
    (tmp_path / "local-config.sha256").write_text(digest(config))
    win_python = tmp_path / "offline-python.exe"
    win_python.touch()
    approval = tmp_path / "approval.json"
    monkeypatch.setattr(supervisor.os, "environ", dict(supervisor.os.environ))
    monkeypatch.setattr(supervisor.sys, "argv", [
        "supervisor", str(tmp_path), "offline-redis", str(win_python), digest(plan),
        "--prompt-pilot", candidate_id, "--prompt-pilot-size", batch_size, "--codex-judge",
        "--prompt-pilot-authorization", str(approval),
        "--prompt-pilot-authorization-sha256", "f" * 64])
    validations = []

    def validate(run, checked_id, checked_plan, path, pin, judge_workers):
        assert (run, checked_id, checked_plan, path, pin) == (tmp_path, candidate_id, plan, approval, "f" * 64)
        validations.append(judge_workers)
        raise ValueError("Independent expansion approval required")

    monkeypatch.setattr(expanded, "validate_execution_authorization", validate)
    monkeypatch.setattr(supervisor, "submit_plan", lambda *args: pytest.fail("Unexpected scheduler write"))
    monkeypatch.setattr(supervisor.subprocess, "Popen", lambda *args, **kwargs:
                        pytest.fail("Unexpected worker launch"))
    with pytest.raises(ValueError, match=expected):
        supervisor.main()
    assert len(validations) == (1 if batch_size == "60" else 0)
    assert not (tmp_path / "native-supervisor.lock").exists()

def test_prompt_pilot_live_marker_retains_exact_validated_bytes(tmp_path):
    from hashlib import sha256

    scope = tmp_path / "scope.json"
    scope.write_bytes(b'{"test":"scope"}')
    approval = tmp_path / "approval.json"
    approval.write_bytes(b' { "approved": true }\r\n')
    plan_pin = "a" * 64
    approval_pin = sha256(approval.read_bytes()).hexdigest()
    marker = json.loads(supervisor.prompt_pilot_live_marker(
        tmp_path / "plan.json", plan_pin, approval, approval_pin))
    assert marker == {"schema": "F5_LOCAL_PROMPT_PILOT_LIVE_V1", "plan_sha256": plan_pin,
                      "scope_sha256": sha256(scope.read_bytes()).hexdigest(),
                      "approval_sha256": approval_pin, "approval_json": approval.read_bytes().decode("utf-8")}
    approval.write_bytes(b'{"approved": false}')
    with pytest.raises(ValueError, match="authorization changed after validation"):
        supervisor.prompt_pilot_live_marker(tmp_path / "plan.json", plan_pin, approval, approval_pin)
def test_previous_supervisor_recycled_pid_requires_closed_run_and_verified_new_owner(tmp_path, monkeypatch):
    from scripts.run_rsi_local_dev60 import prior_supervisor_blocks_resume
    from pathlib import Path

    run = tmp_path / 'run'
    proc = tmp_path / 'proc'
    run.mkdir()
    (proc / '284').mkdir(parents=True)
    assert prior_supervisor_blocks_resume(run, 284, proc)
    (run / 'live-closed').touch()
    assert prior_supervisor_blocks_resume(run, 284, proc)  # process identity unreadable
    original_resolve = Path.resolve
    exe = proc / '284' / 'exe'
    def resolve(path, *args, **kwargs):
        return Path('/bin/login') if path == exe else original_resolve(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', resolve)
    assert not prior_supervisor_blocks_resume(run, 284, proc)
    (run / 'live-enabled').touch()
    assert prior_supervisor_blocks_resume(run, 284, proc)


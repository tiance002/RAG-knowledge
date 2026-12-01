from hashlib import sha256
from pathlib import Path

import pytest

from rsik.business_code_patch import POLICY_PATH, SEAMS, prepare_business_patch, stage_business_patch


PARENT = "".join(f"def {name}(size, priorities):\n    return list(range(size))\n\n" for name in SEAMS.values()).encode()


def proposal(component="rerank", expression="list(reversed(range(size)))"):
    return {"component": component, "path": POLICY_PATH.as_posix(),
            "parent_sha256": sha256(PARENT).hexdigest(), "expression": expression}


@pytest.mark.parametrize("component", SEAMS)
def test_only_named_policy_changes(component):
    result = prepare_business_patch(PARENT, proposal(component))
    namespace = {}
    exec(result.source, namespace)
    for name, function in SEAMS.items():
        assert namespace[function](3, (0, 0, 0)) == ([2, 1, 0] if name == component else [0, 1, 2])


@pytest.mark.parametrize("change", [
    {"component": "agent_workflow"},
    {"component": "model_router"},
    {"path": "../security.py"},
    {"path": "backend/app/services/chat.py"},
    {"parent_sha256": "0" * 64},
    {"expression": "__import__('os')"},
    {"expression": "list(range(size))"},
    {"expression": "sorted(range(size), key=lambda index: priorities[index].__class__)"},
    {"expression": "list(range(size))\nraise Exception"},
])
def test_rejected_change_cannot_stage(tmp_path, change):
    parent = tmp_path / "before"
    path = parent / POLICY_PATH
    path.parent.mkdir(parents=True)
    path.write_bytes(PARENT)
    candidate = tmp_path / "after"
    with pytest.raises(ValueError):
        stage_business_patch(parent, candidate, {**proposal(), **change})
    assert path.read_bytes() == PARENT
    assert not candidate.exists()


def test_isolated_copy_and_recovery_keep_exact_parents(tmp_path):
    parent = tmp_path / "parent"
    policy = parent / POLICY_PATH
    policy.parent.mkdir(parents=True)
    policy.write_bytes(PARENT)
    protected = parent / "backend/app/other.py"
    protected.write_bytes(b"x = 1\n")
    with pytest.raises(ValueError, match="BUSINESS_POLICY_ISOLATION_REQUIRED"):
        stage_business_patch(parent, parent / "candidate", proposal())
    child = tmp_path / "child"
    first = stage_business_patch(parent, child, proposal())
    with pytest.raises(ValueError, match="BUSINESS_POLICY_ISOLATION_REQUIRED"):
        stage_business_patch(parent, child, proposal())
    recovered = tmp_path / "equivalent"
    second = stage_business_patch(parent, recovered, proposal())
    assert first == second
    assert (child / POLICY_PATH).read_bytes() != policy.read_bytes() == PARENT
    assert first["parent_files"][protected.relative_to(parent).as_posix()] == first["candidate_files"][protected.relative_to(parent).as_posix()]
    assert (child / protected.relative_to(parent)).read_bytes() == protected.read_bytes()


def test_interrupted_copy_can_retry_same_candidate_path(tmp_path, monkeypatch):
    parent = tmp_path / "parent"
    policy = parent / POLICY_PATH
    policy.parent.mkdir(parents=True)
    policy.write_bytes(PARENT)
    destination = tmp_path / "candidate"
    write = Path.write_text

    def fail_manifest(self, *args, **kwargs):
        if self.name == "rsi-business-patch.json":
            raise OSError("synthetic interrupted staging")
        return write(self, *args, **kwargs)

    with monkeypatch.context() as failing_write:
        failing_write.setattr(Path, "write_text", fail_manifest)
        with pytest.raises(OSError, match="synthetic interrupted staging"):
            stage_business_patch(parent, destination, proposal())
    assert not destination.exists()
    result = stage_business_patch(parent, destination, proposal())
    assert (destination / "rsi-business-patch.json").is_file()
    assert result["candidate_sha256"] == sha256((destination / POLICY_PATH).read_bytes()).hexdigest()
    assert policy.read_bytes() == PARENT

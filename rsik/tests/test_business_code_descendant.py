from hashlib import sha256
import json

import pytest

from rsik.business_code_patch import RETRIEVAL_PATH
from rsik.business_code_replay import evaluate_descendant, evaluate_repair, verify_replay_parent
from rsik.events import EventLog
from rsik.tests.test_business_code_replay import ROOT, _case, _proposal, example_panel, legacy_root


CRLF_BODY = r'''if not text1 or not text2:
    return 0.0
if text1.replace("\r\n", "\n") == text2.replace("\r\n", "\n"):
    return 1.0
return 0.0
'''


def _pins(run):
    return {
        "parent_result_sha256": sha256((run / "result.json").read_bytes()).hexdigest(),
        "parent_input_sha256": sha256((run / "input.json").read_bytes()).hexdigest(),
    }


@pytest.fixture(scope="module")
def first_trial(tmp_path_factory, legacy_root):
    run = tmp_path_factory.mktemp("initial") / "trial"
    result = evaluate_repair(legacy_root, run, example_panel(), _proposal)
    assert result["status"] == "OFFLINE_VERIFIED"
    return run, result, _pins(run)


def test_descendant_reuses_verified_source_and_all_guards(tmp_path, first_trial):
    prior, first, pins = first_trial
    root, candidate_id, inherited = verify_replay_parent(prior, **pins)
    assert candidate_id == first["candidate_id"]
    before = (root / RETRIEVAL_PATH).read_bytes()
    assert first["candidate_sha256"] == sha256(before).hexdigest()

    def propose(diagnosis):
        assert diagnosis["parent_candidate_id"] == first["candidate_id"]
        assert [row["case_id"] for row in diagnosis["failed_targets"]] == ["newline-format"]
        return _proposal(diagnosis, CRLF_BODY)

    trial = tmp_path / "descendant"
    panel = [
        _case("newline-format", ("First line.\r\nSecond line.", "First line.\nSecond line."), ("a",)),
        _case("new-source-guard", ("First.\r\nSecond.", "First.\nSecond."), ("a", "b"),
              cohort="guard", file_ids=("file-1", "file-2")),
    ]
    child = evaluate_descendant(prior, trial, panel, propose, **pins)
    assert child["status"] == "OFFLINE_VERIFIED"
    assert child["parent_sha256"] == first["candidate_sha256"]
    assert child["candidate_id"] != first["candidate_id"]
    assert child["parent_replay_result_sha256"] == pins["parent_result_sha256"]
    assert child["parent_replay_input_sha256"] == pins["parent_input_sha256"]
    assert child["final_answer_quality"] == "NOT_RUN"
    assert child["live_parent_eligible"] is False
    assert len(child["cases"]) == len(inherited) + 2
    assert all(row["cohort"] == "guard" and row["passed"] for row in child["cases"][2:])
    target = child["cases"][0]
    assert target["parent_ids"] == ["a", "b"] and target["candidate_ids"] == ["a"]
    assert (root / RETRIEVAL_PATH).read_bytes() == before
    assert EventLog(trial / "events.sqlite3").verify_anchor(trial / "event-anchor.json")


@pytest.mark.parametrize("proof", ["parent_result_sha256", "parent_input_sha256"])
def test_wrong_parent_pin_rejected_before_replay(first_trial, proof):
    prior, _, pins = first_trial
    with pytest.raises(ValueError, match="PARENT_RECEIPT_CHANGED"):
        verify_replay_parent(prior, **{**pins, proof: "0" * 64})


def test_manifest_and_non_target_sources_are_verified(first_trial):
    prior, _, pins = first_trial
    source = prior / "candidate/backend/app/services/bm25.py"
    old = source.read_bytes()
    try:
        source.write_bytes(old + b"\n# unrelated source changed\n")
        with pytest.raises(ValueError, match="PARENT_SOURCE_CHANGED"):
            verify_replay_parent(prior, **pins)
    finally:
        source.write_bytes(old)
    path = prior / "candidate/rsi-business-patch.json"
    old = path.read_bytes()
    try:
        manifest = json.loads(old)
        manifest["candidate_id"] = "RSI-BOUNDED-CODE-other"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with pytest.raises(ValueError, match="PARENT_MANIFEST_MISMATCH"):
            verify_replay_parent(prior, **pins)
    finally:
        path.write_bytes(old)


def test_rejected_replay_cannot_be_used_as_parent(first_trial):
    prior, result, _ = first_trial
    path = prior / "result.json"
    original = path.read_bytes()
    try:
        path.write_text(json.dumps({**result, "status": "OFFLINE_REJECTED"}), encoding="utf-8")
        with pytest.raises(ValueError, match="PARENT_NOT_VERIFIED"):
            verify_replay_parent(prior, **_pins(prior))
    finally:
        path.write_bytes(original)


def test_old_guard_cannot_be_reused_as_new_target(tmp_path, first_trial):
    prior, _, pins = first_trial
    panel = example_panel()
    trial = tmp_path / "duplicate-input"
    with pytest.raises(ValueError, match="INVALID_OFFLINE_CODE_CASE"):
        evaluate_descendant(prior, trial, panel, _proposal, **pins)
    assert not trial.exists()



@pytest.mark.parametrize("operation", [
    "text1.lower()",
    "text1.replace('Alice', 'Bob')",
    r"text2.replace('\r\n', '\n', 1)",
])
def test_body_rejects_other_string_operations(operation):
    from rsik.business_code_patch import prepare_business_patch

    source = (ROOT / RETRIEVAL_PATH).read_bytes()
    proposal = {
        "component": "retrieval_dedup",
        "path": RETRIEVAL_PATH.as_posix(),
        "parent_sha256": sha256(source).hexdigest(),
        "body": f"if {operation} == text2:\n    return 1.0\nreturn 0.0\n",
    }
    with pytest.raises(ValueError, match="DISALLOWED_BOUNDED_FUNCTION_BODY"):
        prepare_business_patch(source, proposal)

import ast
from hashlib import sha256
import json
from pathlib import Path

import pytest

from rsik.business_code_patch import RETRIEVAL_PATH, read_application_sources
from rsik.business_code_replay import evaluate_repair
from rsik.events import EventLog


ROOT = Path(__file__).resolve().parents[2]
EXACT_BODY = """if not text1 or not text2:
    return 0.0
if text1 == text2:
    return 1.0
return 0.0
"""



@pytest.fixture(scope="module")
def legacy_root(tmp_path_factory):
    """Freeze the historical scorer, keeping current routes/provenance checks.

    This test-only staged app needs no Git executable or historical checkout.
    Production defaults must not erase the historical fault being replayed.
    """
    root = tmp_path_factory.mktemp("legacy-jaccard-parent")
    sources = read_application_sources(ROOT)
    source = sources[RETRIEVAL_PATH.as_posix()].decode("utf-8")
    lines = source.splitlines(keepends=True)
    scorer = next(node for node in ast.parse(source).body
                  if isinstance(node, ast.FunctionDef) and node.name == "same_source_duplicate_score")
    lines[scorer.lineno - 1:scorer.end_lineno] = [
        'def same_source_duplicate_score(text1: str, text2: str) -> float:\n'
        '    """Frozen historical character-set Jaccard policy."""\n'
        '    return jaccard_similarity(text1, text2)\n'
    ]
    sources[RETRIEVAL_PATH.as_posix()] = "".join(lines).encode("utf-8")
    for relative, data in sources.items():
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return root


def _case(case_id, texts, expected, *, cohort="target", file_ids=("file", "file"),
          kb_ids=("kb", "kb"), row_ids=("a", "b")):
    return {
        "case_id": case_id, "cohort": cohort, "expected_ids": list(expected),
        "rows": [
            {"id": rid, "kb_id": kb_id, "file_id": file_id, "content": text, "score": score}
            for rid, kb_id, file_id, text, score in zip(
                row_ids, kb_ids, file_ids, texts, (0.91, 0.82), strict=True)
        ],
    }


def example_panel():
    prefix = "Detailed policy guidance about authorization and reporting. "
    return [
        _case("relation-order", ("允许甲，不允许乙。", "不允许甲，允许乙。"), ("a", "b")),
        _case("polarity", (prefix + "Eligible.", prefix + "Not eligible."), ("a", "b")),
        _case("entity", (prefix + "owner Alice", prefix + "owner Carol"), ("a", "b")),
        _case("identifier", (prefix + "code AB", prefix + "code AAB"), ("a", "b")),
        _case("true-copy", ("same content", "same content"), ("a",), cohort="guard"),
        _case("same-id", ("same content", "second row"), ("a",), cohort="guard",
              row_ids=("a", "a")),
        _case("different-file", ("same content", "same content"), ("a", "b"),
              cohort="guard", file_ids=("file", "other")),
        _case("different-kb", ("same content", "same content"), ("a", "b"),
              cohort="guard", kb_ids=("kb", "other")),
        _case("unknown-provenance", ("same content", "same content"), ("a", "b"),
              cohort="guard", file_ids=("file", None)),
        _case("signed-number", (prefix + "-100", prefix + "100"), ("a", "b"),
              cohort="guard"),
    ]


def _proposal(diagnosis, body=EXACT_BODY):
    return {
        "component": diagnosis["component"], "path": diagnosis["path"],
        "parent_sha256": diagnosis["parent_sha256"], "body": body,
    }


def test_the_repair_reproduces_four_faults_and_preserves_six_guards(tmp_path, legacy_root):
    before = sha256((legacy_root / RETRIEVAL_PATH).read_bytes()).hexdigest()

    def propose(diagnosis):
        assert [row["case_id"] for row in diagnosis["failed_targets"]] == [
            "relation-order", "polarity", "entity", "identifier",
        ]
        assert diagnosis["failed_targets"][0]["transitions"][1]["removed"][0]["actual_similarity"] == 1
        return _proposal(diagnosis)

    trial = tmp_path / "trial"
    result = evaluate_repair(legacy_root, trial, example_panel(), propose)
    assert result["status"] == "OFFLINE_VERIFIED"
    assert result["final_answer_quality"] == "NOT_RUN"
    assert result["provider_calls"] == 0
    assert len(result["cases"]) == 10 and all(row["passed"] for row in result["cases"])
    assert all(row["parent_ids"] == ["a"] for row in result["cases"] if row["cohort"] == "target")
    assert sha256((legacy_root / RETRIEVAL_PATH).read_bytes()).hexdigest() == before == result["parent_sha256"]
    events = EventLog(trial / "events.sqlite3")
    assert [row["idempotency_key"] for row in events.read()] == [
        "input", "parent", "diagnosis", "proposal", "candidate", "result",
    ]
    assert events.verify_anchor(trial / "event-anchor.json")
    manifest = json.loads((trial / "candidate/rsi-business-patch.json").read_bytes())
    assert [path for path, digest in manifest["parent_files"].items()
            if digest != manifest["candidate_files"][path]] == [RETRIEVAL_PATH.as_posix()]


def test_valid_syntax_does_not_override_guard_regressions(tmp_path, legacy_root):
    result = evaluate_repair(legacy_root, tmp_path / "trial", example_panel(),
                             lambda diagnosis: _proposal(diagnosis, "return 0.0"))
    assert result["status"] == "OFFLINE_REJECTED"
    assert [row["case_id"] for row in result["cases"] if not row["passed"]] == ["true-copy"]


from hashlib import sha256
import json

import pytest

from rsik.f5_reference_scoring import load_reference_evidence, with_reference_evidence


def test_verified_reference_has_separate_identity_and_does_not_change_delivered_citations(tmp_path):
    reference = {"source_id": "source-a", "chunk_sha256": "a" * 64, "excerpt": "The threshold is 7–9."}
    file = tmp_path / "reference.json"
    file.write_text(json.dumps({
        "schema": "F5_SCORING_REFERENCE_V1",
        "panel_sha256": "b" * 64,
        "snapshot_ready_sha256": "c" * 64,
        "rows": {"q1": reference},
    }), encoding="utf-8")
    digest = sha256(file.read_bytes()).hexdigest()
    rows = load_reference_evidence(file, digest, "b" * 64, "c" * 64, ["q1", "q2"])
    original = {
        "rubric": "Grade the submitted answer.",
        "private_input": {"answer": "The threshold cannot be found.", "delivered_citations": [{"text": "Rubric"}]},
        "public_receipt": {"input_sha256": "d" * 64, "rubric_sha256": "e" * 64},
    }
    augmented = with_reference_evidence(original, rows["q1"], digest)

    assert "verified_reference_evidence" not in original["private_input"]
    assert augmented["private_input"]["delivered_citations"] == original["private_input"]["delivered_citations"]
    assert augmented["private_input"]["verified_reference_evidence"] == reference
    assert "only delivered_citations" in augmented["rubric"]
    assert reference["excerpt"] not in json.dumps(augmented["public_receipt"])
    rubric_hash = sha256(augmented["rubric"].encode()).hexdigest()
    payload = json.dumps(augmented["private_input"], ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode()
    assert augmented["public_receipt"] == {
        "input_sha256": sha256(payload + bytes.fromhex(rubric_hash)).hexdigest(),
        "rubric_sha256": rubric_hash,
        "reference_evidence_sha256": digest,
    }

    with pytest.raises(ValueError, match="digest mismatch"):
        load_reference_evidence(file, "0" * 64, "b" * 64, "c" * 64, ["q1"])
    with pytest.raises(ValueError, match="scope mismatch"):
        load_reference_evidence(file, digest, "b" * 64, "0" * 64, ["q1"])
    with pytest.raises(ValueError, match="unexpected question"):
        load_reference_evidence(file, digest, "b" * 64, "c" * 64, ["q2"])


def test_verified_reference_keeps_existing_judge_input_limit():
    original = {"rubric": "Grade.", "private_input": {"answer": "x" * 300_000}, "public_receipt": {}}
    with pytest.raises(ValueError, match="byte limit"):
        with_reference_evidence(original, {"excerpt": "Relevant fact."}, "a" * 64)

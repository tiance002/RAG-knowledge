"""Offline tests for request-local fusion evidence and verified replay."""
from copy import deepcopy
from contextvars import ContextVar
import inspect

import pytest

from rsik.events import digest
from rsik.f5_fusion_rank_capture import observe_weighted_rrf, replay_weights


@pytest.fixture(scope="module")
def frozen_rrf():
    def reference(vector_results, bm25_results, vector_weight=0.7, bm25_weight=0.3):
        vector_order = sorted(vector_results, key=lambda row: (-row["score"], row["id"]))
        vector_rank = dict(zip(dict.fromkeys(row["id"] for row in vector_order), range(1, len(vector_order) + 1)))
        bm25_rank = dict(zip(dict.fromkeys(row["chunk_id"] for row in bm25_results), range(1, len(bm25_results) + 1)))
        rows = []
        for candidate_id in vector_rank.keys() | bm25_rank.keys():
            left, right = vector_rank.get(candidate_id), bm25_rank.get(candidate_id)
            score = ((vector_weight / (60 + left) if left is not None else 0)
                     + (bm25_weight / (60 + right) if right is not None else 0))
            rows.append({"id": candidate_id, "vector_rank": left, "bm25_rank": right, "rrf_score": score})
        rows.sort(key=lambda row: (-row["rrf_score"], row["id"]))
        if rows:
            high, low = rows[0]["rrf_score"], rows[-1]["rrf_score"]
            for row in rows:
                row["score"] = (row["rrf_score"] - low) / (high - low) if high != low else 1.0
        return rows

    return reference


def capture(rrf, vector, bm25, vector_weight=0.7, bm25_weight=0.3):
    context = {"_scope_open": True}
    result = observe_weighted_rrf(rrf, lambda: context)(vector, bm25, vector_weight, bm25_weight)
    return result, context["fusion_rank_proofs"][0]


def test_exact_return_and_single_call_without_answer_effect(frozen_rrf):
    vector = [{"id": "z", "score": 5.0, "content": "DO_NOT_CAPTURE"}, {"id": "a", "score": 4.0}]
    bm25 = [{"chunk_id": "a", "bm25_score": 3.0}, {"chunk_id": "b", "bm25_score": 2.0}]
    original_inputs = deepcopy((vector, bm25))
    expected = frozen_rrf(vector, bm25)
    calls = []

    def original(*args):
        calls.append(args)
        return expected

    result, proof = capture(original, vector, bm25)
    assert result is expected
    assert len(calls) == 1
    assert (vector, bm25) == original_inputs
    assert proof["status"] == "COMPLETE"
    assert proof["vector_ranked_ids"] == ["z", "a"]
    assert proof["bm25_ranked_ids"] == ["a", "b"]
    assert proof["rrf_scores"] == [row["rrf_score"] for row in expected]
    assert "DO_NOT_CAPTURE" not in str(proof)
    assert inspect.signature(observe_weighted_rrf(frozen_rrf, lambda: None)) == inspect.signature(frozen_rrf)


@pytest.mark.parametrize("vector,bm25,old,new", [
    ([{"id": "z", "score": 5}, {"id": "b", "score": 4}],
     [{"chunk_id": "a", "bm25_score": 8}, {"chunk_id": "b", "bm25_score": 3}], (0.5, 0.5), (0.2, 0.8)),
    ([{"id": "z", "score": 5}], [{"chunk_id": "a", "bm25_score": 8}], (0.5, 0.5), (0.8, 0.2)),
    ([], [{"chunk_id": "z", "bm25_score": 8}, {"chunk_id": "a", "bm25_score": 3}], (0.7, 0.3), (0, 1)),
    ([{"id": "a", "score": 1}, {"id": "a", "score": 1}, {"id": "b", "score": 1}], [], (0.7, 0.3), (1, 0)),
])
def test_baseline_ties_and_complement_ordering(frozen_rrf, vector, bm25, old, new):
    rows, proof = capture(frozen_rrf, vector, bm25, *old)
    replay = replay_weights(proof, vector_weight=new[0], bm25_weight=new[1], weighted_rrf=frozen_rrf)
    expected = frozen_rrf(vector, bm25, *new)
    assert replay["baseline"]["ids"] == [row["id"] for row in rows]
    assert replay["counterfactual"] == {
        "ids": [row["id"] for row in expected],
        "rrf_scores": [row["rrf_score"] for row in expected],
        "scores": [row["score"] for row in expected]}
    if old == (0.5, 0.5):
        assert proof["fused_ids"].index("a") < proof["fused_ids"].index("z")


def test_original_exception_preserved_and_observer_not_called():
    failure = RuntimeError("original failure")
    def original(*args):
        raise failure
    def context():
        pytest.fail("exception path must not observe")
    with pytest.raises(RuntimeError) as caught:
        observe_weighted_rrf(original, context)([], [])
    assert caught.value is failure


def test_request_context_isolation_and_closed_scopes(frozen_rrf):
    current = ContextVar("fusion_test_scope", default=None)
    wrapped = observe_weighted_rrf(frozen_rrf, current.get)
    first, second, closed = {"_scope_open": True}, {"_scope_open": True}, {"_scope_open": False}
    for context, candidate_id in ((first, "a"), (second, "b"), (closed, "c"), (None, "d")):
        token = current.set(context)
        try:
            wrapped([{"id": candidate_id, "score": 1}], [])
        finally:
            current.reset(token)
    assert first["fusion_rank_proofs"][0]["fused_ids"] == ["a"]
    assert second["fusion_rank_proofs"][0]["fused_ids"] == ["b"]
    assert len(first["fusion_rank_proofs"]) == len(second["fusion_rank_proofs"]) == 1
    assert "fusion_rank_proofs" not in closed


@pytest.mark.parametrize("malformation", ["rank_gap", "duplicate_rank", "missing_tail", "empty", "nan"])
def test_malformed_capture_is_incomplete_and_keeps_exact_output(frozen_rrf, malformation):
    vector = [{"id": "a", "score": 2}, {"id": "b", "score": 1}]
    output = frozen_rrf(vector, [])
    if malformation == "rank_gap":
        output[1]["vector_rank"] = 3
    elif malformation == "duplicate_rank":
        output[1]["vector_rank"] = 1
    elif malformation == "missing_tail":
        output = output[:1]
    elif malformation == "empty":
        output = []
    else:
        output[0]["rrf_score"] = float("nan")
    result, proof = capture(lambda *args: output, vector, [])
    assert result is output
    assert proof["status"] == "INCOMPLETE"
    with pytest.raises(ValueError, match="INCOMPLETE"):
        replay_weights(proof, vector_weight=0.8, bm25_weight=0.2, weighted_rrf=frozen_rrf)


def test_observation_failure_has_no_answer_effect(frozen_rrf):
    output = frozen_rrf([{"id": "a", "score": 1}], [])
    def broken_context():
        raise RuntimeError("observer-only failure")
    assert observe_weighted_rrf(lambda *args: output, broken_context)([], []) is output


@pytest.mark.parametrize("mutation", ["duplicate_id", "hash", "scores", "weights", "union"])
def test_corrupt_proof_rejected_before_product_function(frozen_rrf, mutation):
    _, proof = capture(frozen_rrf, [{"id": "a", "score": 2}], [{"chunk_id": "b", "bm25_score": 1}])
    if mutation == "duplicate_id":
        proof["vector_ranked_ids"].append("a")
    elif mutation == "hash":
        proof["proof_hash"] = "0" * 64
    elif mutation == "scores":
        proof["rrf_scores"][0] += 0.1
    elif mutation == "weights":
        proof["original_weights"]["vector_weight"] = float("inf")
    else:
        proof["bm25_ranked_ids"] = []
    def forbidden(*args, **kwargs):
        pytest.fail("corrupt evidence must fail before calling product")
    with pytest.raises(ValueError):
        replay_weights(proof, vector_weight=0.8, bm25_weight=0.2, weighted_rrf=forbidden)


def test_baseline_mismatch_stops_before_counterfactual(frozen_rrf):
    _, proof = capture(frozen_rrf, [{"id": "a", "score": 2}], [{"chunk_id": "b", "bm25_score": 1}])
    calls = []
    def different_product(*args, **kwargs):
        calls.append(kwargs)
        rows = frozen_rrf(*args, **kwargs)
        rows[0]["rrf_score"] += 0.001
        return rows
    with pytest.raises(ValueError, match="BASELINE_MISMATCH"):
        replay_weights(proof, vector_weight=0.1, bm25_weight=0.9, weighted_rrf=different_product)
    assert calls == [proof["original_weights"]]


def test_rehashed_rank_corruption_cannot_bypass_baseline(frozen_rrf):
    _, proof = capture(frozen_rrf, [{"id": "a", "score": 2}, {"id": "b", "score": 1}], [])
    proof["vector_ranked_ids"].reverse()
    proof["routes_hash"] = digest({"vector": proof["vector_ranked_ids"], "bm25": proof["bm25_ranked_ids"]})
    proof["proof_hash"] = digest({key: value for key, value in proof.items() if key != "proof_hash"})
    with pytest.raises(ValueError, match="BASELINE_MISMATCH"):
        replay_weights(proof, vector_weight=0.1, bm25_weight=0.9, weighted_rrf=frozen_rrf)

"""Request-local, content-free fusion evidence and baseline-checked offline replay."""
from __future__ import annotations

from functools import wraps
import math

from .events import digest


SCHEMA = "rsi-f5-fusion-rank-proof/v1"


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("FUSION_NONFINITE_NUMBER")
    return value


def _ids(values):
    if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
        raise ValueError("FUSION_INVALID_IDS")
    if len(set(values)) != len(values):
        raise ValueError("FUSION_DUPLICATE_IDS")
    return values


def _ranking(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("FUSION_EMPTY_OR_INVALID_OUTPUT")
    result = {"ids": _ids([row["id"] for row in rows]),
              "rrf_scores": [_number(row["rrf_score"]) for row in rows],
              "scores": [_number(row["score"]) for row in rows]}
    return result


def _routes(rows):
    routes = {}
    for route in ("vector", "bm25"):
        ranked = []
        for row in rows:
            rank = row[f"{route}_rank"]
            if rank is not None:
                if type(rank) is not int or rank < 1:
                    raise ValueError("FUSION_INVALID_ROUTE_RANK")
                ranked.append((rank, row["id"]))
        ranked.sort()
        if [rank for rank, _ in ranked] != list(range(1, len(ranked) + 1)):
            raise ValueError("FUSION_NONCONTIGUOUS_ROUTE")
        routes[route] = _ids([candidate_id for _, candidate_id in ranked])
    if set(routes["vector"]) | set(routes["bm25"]) != {row["id"] for row in rows}:
        raise ValueError("FUSION_ROUTE_UNION_MISMATCH")
    return routes


def _pins(proof):
    return {"routes_hash": digest({route: proof[f"{route}_ranked_ids"] for route in ("vector", "bm25")}),
            "fused_hash": digest({key: proof[key] for key in ("fused_ids", "rrf_scores", "scores")}),
            "weights_hash": digest(proof["original_weights"])}


def _validate(proof):
    if not isinstance(proof, dict) or proof.get("schema") != SCHEMA or proof.get("status") != "COMPLETE":
        raise ValueError("FUSION_INCOMPLETE_PROOF")
    expected = {"schema", "status", "original_weights", "vector_ranked_ids", "bm25_ranked_ids",
                "fused_ids", "rrf_scores", "scores", "routes_hash", "fused_hash", "weights_hash", "proof_hash"}
    if set(proof) != expected:
        raise ValueError("FUSION_INVALID_PROOF_FIELDS")
    vector, bm25, fused = (_ids(proof[key]) for key in ("vector_ranked_ids", "bm25_ranked_ids", "fused_ids"))
    if not fused or set(vector) | set(bm25) != set(fused):
        raise ValueError("FUSION_ROUTE_UNION_MISMATCH")
    for key in ("rrf_scores", "scores"):
        if not isinstance(proof[key], list) or len(proof[key]) != len(fused):
            raise ValueError("FUSION_INVALID_SCORE_COUNT")
        for score in proof[key]:
            _number(score)
    weights = proof["original_weights"]
    if not isinstance(weights, dict) or set(weights) != {"vector_weight", "bm25_weight"}:
        raise ValueError("FUSION_INVALID_WEIGHTS")
    for weight in weights.values():
        _number(weight)
    if any(proof[key] != value for key, value in _pins(proof).items()):
        raise ValueError("FUSION_HASH_MISMATCH")
    if proof["proof_hash"] != digest({key: value for key, value in proof.items() if key != "proof_hash"}):
        raise ValueError("FUSION_HASH_MISMATCH")


def observe_weighted_rrf(original, current_context):
    """Call product fusion once; evidence failure must never change its output."""
    @wraps(original)
    def observed(vector_results, bm25_results, vector_weight=0.7, bm25_weight=0.3):
        output = original(vector_results, bm25_results, vector_weight, bm25_weight)
        try:
            context = current_context()
            if not isinstance(context, dict) or context.get("_scope_open") is not True:
                return output
            try:
                ranking = _ranking(output)
                routes = _routes(output)
                # Check coverage as well as contiguity: a missing tail is otherwise invisible.
                for route, inputs in (("vector", vector_results), ("bm25", bm25_results)):
                    source_ids = {row.get("id") or row.get("chunk_id") for row in inputs}
                    source_ids.discard(None)
                    source_ids.discard("")
                    if source_ids != set(routes[route]):
                        raise ValueError("FUSION_INCOMPLETE_ROUTE_COVERAGE")
                proof = {"schema": SCHEMA, "status": "COMPLETE",
                         "original_weights": {"vector_weight": _number(vector_weight), "bm25_weight": _number(bm25_weight)},
                         "vector_ranked_ids": routes["vector"], "bm25_ranked_ids": routes["bm25"],
                         "fused_ids": ranking["ids"], "rrf_scores": ranking["rrf_scores"], "scores": ranking["scores"]}
                proof.update(_pins(proof))
                proof["proof_hash"] = digest(proof)
                _validate(proof)
            except Exception:
                proof = {"schema": SCHEMA, "status": "INCOMPLETE", "reason": "INVALID_FUSION_EVIDENCE"}
            context.setdefault("fusion_rank_proofs", []).append(proof)
        except Exception:
            pass
        return output
    return observed


def replay_weights(proof, *, vector_weight, bm25_weight, weighted_rrf):
    """Verify original ordering/scores before returning full counterfactual rankings.

    Synthetic route scores encode only the observed distinct rank order. No raw
    content or original route score is required by frozen Product-E fusion.
    """
    _validate(proof)
    _number(vector_weight)
    _number(bm25_weight)
    vector = [{"id": candidate_id, "score": float(len(proof["vector_ranked_ids"]) - index)}
              for index, candidate_id in enumerate(proof["vector_ranked_ids"])]
    bm25 = [{"chunk_id": candidate_id, "bm25_score": float(len(proof["bm25_ranked_ids"]) - index)}
            for index, candidate_id in enumerate(proof["bm25_ranked_ids"])]

    def run(weights):
        rows = weighted_rrf([dict(row) for row in vector], [dict(row) for row in bm25], **weights)
        ranking = _ranking(rows)
        routes = _routes(rows)
        if any(routes[route] != proof[f"{route}_ranked_ids"] for route in ("vector", "bm25")):
            raise ValueError("FUSION_REPLAY_ROUTE_MISMATCH")
        return ranking

    baseline = run(proof["original_weights"])
    if baseline != {"ids": proof["fused_ids"], "rrf_scores": proof["rrf_scores"], "scores": proof["scores"]}:
        raise ValueError("FUSION_BASELINE_MISMATCH")
    weights = {"vector_weight": vector_weight, "bm25_weight": bm25_weight}
    return {"schema": "rsi-f5-fusion-replay/v1", "proof_hash": proof["proof_hash"],
            "baseline": baseline, "counterfactual": run(weights), "weights": weights}

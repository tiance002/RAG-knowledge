"""Pure candidate-order slots used at trusted RAG consumer boundaries."""
from math import isfinite

from app.services.observability import event

MAX_CANDIDATES = 4096


def order_query_processing(size, priorities):
    return list(range(size))


def order_vector_retrieval(size, priorities):
    return list(range(size))


def order_bm25(size, priorities):
    return list(range(size))


def order_hybrid_fusion(size, priorities):
    return list(range(size))


def order_rerank(size, priorities):
    return list(range(size))


def order_parent_neighbor(size, priorities):
    return list(range(size))


def order_context_builder(size, priorities):
    return list(range(size))


def order_grounded_generation(size, priorities):
    return list(range(size))


def order_candidates(policy, rows, priority=None):
    """Give candidate code numeric projections, and preserve each original object."""
    size = len(rows)
    if size < 2 or size > MAX_CANDIDATES:
        return rows
    component = policy.__name__.removeprefix("order_")
    try:
        supplied = (priority(row) for row in rows) if priority is not None else (0 for _ in rows)
        scores = tuple(value if type(value) in (int, float) and isfinite(value) else 0 for value in supplied)
        positions = policy(size, scores)
        if (type(positions) not in (list, tuple) or len(positions) != size
                or any(type(position) is not int or position < 0 or position >= size for position in positions)
                or len(set(positions)) != size):
            event("rsi.code_order", component=component, size=size, status="INVALID_ORDER_FALLBACK")
            return rows
        if all(position == index for index, position in enumerate(positions)):
            return rows
        event("rsi.code_order", component=component, size=size, status="APPLIED")
        return [rows[position] for position in positions]
    except Exception:
        event("rsi.code_order", component=component, size=size, status="ERROR_FALLBACK")
        return rows

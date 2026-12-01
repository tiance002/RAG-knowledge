"""Experiment-only soft evidence budget around an injected product packer."""


def with_soft_evidence_budget(pack, soft_limit_chars):
    """Try a smaller budget, retaining the original hard-limit fallback.

    The product packer and the caller's final hard guard retain responsibility
    for irreducible protected evidence. This adapter only chooses pack limits
    and adds observations to a copy of the returned summary.
    """
    if type(soft_limit_chars) is not int:
        raise TypeError("soft_limit_chars must be a positive strict int")
    if soft_limit_chars <= 0:
        raise ValueError("soft_limit_chars must be positive")

    def pack_with_soft_budget(messages, citations, build, *, limit, protected_indices=()):
        chosen_limit = min(soft_limit_chars, limit)
        result = pack(
            messages, citations, build,
            limit=chosen_limit, protected_indices=protected_indices,
        )
        if soft_limit_chars >= limit:
            status = "HARD_LIMIT_BINDING"
        elif result[3]["request_chars"] > soft_limit_chars:
            result = pack(
                messages, citations, build,
                limit=limit, protected_indices=protected_indices,
            )
            status = "FALLBACK_TO_HARD_LIMIT"
        else:
            status = "APPLIED"

        summary = dict(result[3])
        summary.update(
            soft_limit_chars=soft_limit_chars,
            hard_limit_chars=limit,
            soft_budget_status=status,
        )
        return (*result[:3], summary, *result[4:])

    return pack_with_soft_budget

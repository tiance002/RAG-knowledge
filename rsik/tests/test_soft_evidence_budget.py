"""Synthetic adapter contract tests; no providers or product configuration."""

import inspect

import pytest

from rsik.soft_evidence_budget import with_soft_evidence_budget


def test_soft_limit_preserves_arguments_protected_entries_and_result_fields():
    messages = [{"content": "original"}]
    citations = [{"id": "protected"}, {"id": "optional"}]
    build = object()
    protected_indices = {0}
    original_summary = {"request_chars": 40, "existing": "observation"}
    original_result = (messages, citations, build, original_summary, object())
    calls = []

    def pack(received_messages, received_citations, received_build, *, limit, protected_indices):
        calls.append((received_messages, received_citations, received_build, limit, protected_indices))
        return original_result

    result = with_soft_evidence_budget(pack, 50)(
        messages, citations, build, limit=100, protected_indices=protected_indices,
    )

    assert len(calls) == 1
    assert calls[0][0] is messages
    assert calls[0][1] is citations
    assert calls[0][2] is build
    assert calls[0][3] == 50
    assert calls[0][4] is protected_indices
    assert citations[0] == {"id": "protected"}
    for index in (0, 1, 2, 4):
        assert result[index] is original_result[index]
    assert result[3] is not original_summary
    assert original_summary == {"request_chars": 40, "existing": "observation"}
    assert result[3] == {
        **original_summary, "soft_limit_chars": 50, "hard_limit_chars": 100,
        "soft_budget_status": "APPLIED",
    }


@pytest.mark.parametrize("request_chars", [50, 49, 0])
def test_soft_limit_is_inclusive(request_chars):
    calls = []

    def pack(messages, citations, build, *, limit, protected_indices):
        calls.append(limit)
        return messages, citations, build, {"request_chars": request_chars}

    result = with_soft_evidence_budget(pack, 50)([], [], None, limit=100)
    assert calls == [50]
    assert result[3]["soft_budget_status"] == "APPLIED"


@pytest.mark.parametrize("hard_request_chars", [80, 120])
def test_fallback_returns_original_hard_result_even_when_irreducible(hard_request_chars):
    messages, citations, build = object(), object(), object()
    protected_indices = (0, 2)
    hard_summary = {"request_chars": hard_request_chars, "hard_observation": True}
    hard_result = (object(), object(), object(), hard_summary, object())
    calls = []

    def pack(received_messages, received_citations, received_build, *, limit, protected_indices):
        calls.append((received_messages, received_citations, received_build, limit, protected_indices))
        if limit == 50:
            return None, None, None, {"request_chars": 60, "soft_only": True}
        return hard_result

    result = with_soft_evidence_budget(pack, 50)(
        messages, citations, build, limit=100, protected_indices=protected_indices,
    )
    assert [call[3] for call in calls] == [50, 100]
    for call in calls:
        assert call[0] is messages
        assert call[1] is citations
        assert call[2] is build
        assert call[4] is protected_indices
    for index in (0, 1, 2, 4):
        assert result[index] is hard_result[index]
    assert result[3] == {
        **hard_summary, "soft_limit_chars": 50, "hard_limit_chars": 100,
        "soft_budget_status": "FALLBACK_TO_HARD_LIMIT",
    }
    assert hard_summary == {"request_chars": hard_request_chars, "hard_observation": True}


@pytest.mark.parametrize("soft_limit", [100, 150])
def test_actual_hard_limit_binds_without_retry(soft_limit):
    calls = []

    def pack(messages, citations, build, *, limit, protected_indices):
        calls.append((limit, protected_indices))
        return messages, citations, build, {"request_chars": 110}

    result = with_soft_evidence_budget(pack, soft_limit)([], [], None, limit=100)
    assert calls == [(100, ())]
    assert result[3] == {
        "request_chars": 110, "soft_limit_chars": soft_limit,
        "hard_limit_chars": 100, "soft_budget_status": "HARD_LIMIT_BINDING",
    }


@pytest.mark.parametrize("value", [True, False, 1.0, "50", None, [], {}])
def test_rejects_non_strict_integer_soft_limit(value):
    with pytest.raises(TypeError, match="positive strict int"):
        with_soft_evidence_budget(None, value)


@pytest.mark.parametrize("value", [0, -1, -100])
def test_rejects_nonpositive_soft_limit(value):
    with pytest.raises(ValueError, match="positive"):
        with_soft_evidence_budget(None, value)


def test_soft_limit_is_required_and_wrapper_has_product_signature():
    with pytest.raises(TypeError):
        with_soft_evidence_budget(None)
    wrapped = with_soft_evidence_budget(None, 50)
    assert str(inspect.signature(wrapped)) == "(messages, citations, build, *, limit, protected_indices=())"

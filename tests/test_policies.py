from __future__ import annotations

from app.services.policy_retrieval import policy_resolver, policy_retriever


def test_loads_ten_operational_policy_documents():
    docs = policy_retriever.list_documents()
    assert len(docs) == 10
    doc_ids = {d["doc_id"] for d in docs}
    assert doc_ids == {f"POL-{i:02d}" for i in range(1, 11)}


def test_tier_conflict_supersedes_baseline_policy():
    res = policy_resolver.resolve(
        "What is the Gold account tier refund window and restocking fee for opened electronics?"
    )
    assert res.answerable is True
    gov_ids = {c.citation for c in res.governing_chunks}
    sup_ids = {c.citation for c in res.superseded_chunks}
    assert "07_account_tier_rules.md#SEC-7.2" in gov_ids or "07_account_tier_rules.md#SEC-7.3" in gov_ids
    assert "01_refund_policy.md#SEC-1.5" in sup_ids
    assert res.conflicts_detected


def test_dated_addendum_overrides_old_restocking_fee():
    res = policy_resolver.resolve(
        "Under the 2026 addendum, what is the opened electronics restocking fee for Standard accounts?"
    )
    assert res.answerable is True
    gov_ids = {c.citation for c in res.governing_chunks}
    sup_ids = {c.citation for c in res.superseded_chunks}
    assert "10_refund_processing_rules.md#SEC-10.5" in gov_ids
    assert "01_refund_policy.md#SEC-1.2" in sup_ids or "06_return_eligibility.md#SEC-6.3" in sup_ids


def test_defective_waiver_overrides_opened_electronics_rule():
    res = policy_resolver.resolve(
        "Do defective or damaged opened electronics still incur a restocking fee?"
    )
    assert res.answerable is True
    gov_ids = {c.citation for c in res.governing_chunks}
    assert "05_damaged_defective.md#SEC-5.2" in gov_ids


def test_unanswerable_topics_abstain():
    questions = [
        "Can I receive my refund in Bitcoin cryptocurrency?",
        "Do you offer a Black Friday price match adjustment?",
        "Can I transfer my loyalty points cashout to a friend's bank account?",
    ]
    for q in questions:
        res = policy_resolver.resolve(q)
        assert res.answerable is False, f"Expected abstention for: {q}"
        assert res.governing_chunks == []

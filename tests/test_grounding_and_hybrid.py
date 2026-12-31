from __future__ import annotations

from app.services.grounding import verify_grounding
from app.services.policy_retrieval import (
    HybridRRFRetriever,
    KeywordPolicyRetriever,
    PolicyPrecedenceResolver,
    VectorPolicyRetriever,
)


def test_hybrid_rrf_fuses_keyword_and_vector_scores():
    kw = KeywordPolicyRetriever()
    vec = VectorPolicyRetriever()
    hybrid = HybridRRFRetriever(kw, vec)

    results = hybrid.search("Gold account tier restocking fee opened electronics", top_k=5)
    assert len(results) >= 3
    top = results[0]
    assert top.rrf_score > 0
    assert top.keyword_score > 0 or top.vector_score > 0
    assert top.keyword_rank is not None or top.vector_rank is not None

    resolver = PolicyPrecedenceResolver(hybrid)
    res = resolver.resolve("EU 14 day withdrawal restocking fee")
    assert res.answerable is True
    assert res.retrieval_mode == "hybrid_rrf"
    assert "09_regional_exceptions.md#SEC-9.1" in {c.citation for c in res.governing_chunks}


def test_grounding_check_allows_verified_claims():
    evidence = (
        "Order ORD-1002 eligible for $190.00 refund (subtotal 200.00, 5% fee = 10.00). "
        "Required citations: [07_account_tier_rules.md | SEC-7.3]"
    )
    reply = (
        "ORD-1002 is eligible for $190.00 after the 5% restocking fee ($10.00) "
        "[07_account_tier_rules.md | SEC-7.3]."
    )
    res = verify_grounding(reply, ["[07_account_tier_rules.md | SEC-7.3]"], evidence)
    assert res.passed is True
    assert res.blocked is False
    assert res.issues == []


def test_grounding_check_blocks_fabricated_citation_and_wrong_math():
    evidence = (
        "Order ORD-1002 eligible for $190.00 refund (subtotal 200.00, 5% fee = 10.00). "
        "Required citations: [07_account_tier_rules.md | SEC-7.3]"
    )
    bad_reply = (
        "ORD-1002 qualifies for $212.00 with a 0% fee [99_fake_policy.md | SEC-9.9]."
    )
    res = verify_grounding(bad_reply, ["[07_account_tier_rules.md | SEC-7.3]"], evidence)
    assert res.passed is False
    assert res.blocked is True
    assert len(res.issues) == 3
    assert any("99_fake_policy.md" in i for i in res.issues)
    assert any("$212.00" in i for i in res.issues)
    assert any("0%" in i for i in res.issues)


def test_trace_metadata_and_metrics_endpoint(api_client):
    turn = api_client.post("/api/chat", json={"message": "Evaluate ORD-1002."}).json()
    assert turn["total_latency_ms"] >= 0
    assert len(turn["trace_steps"]) >= 3
    assert turn["grounding_check"]["passed"] is True

    pol_turn = api_client.post(
        "/api/chat",
        json={"message": "Under the June 2026 addendum, what fee applies to Standard opened electronics?"},
    ).json()
    assert len(pol_turn["retrieved_chunks"]) >= 1
    assert "rrf_score" in pol_turn["retrieved_chunks"][0]

    metrics = api_client.get("/api/metrics").json()
    assert metrics["tickets_count"] == 2
    assert metrics["p50_latency_ms"] >= 0
    assert metrics["p95_latency_ms"] >= metrics["p50_latency_ms"]
    assert metrics["grounding_checks"] == 2
    assert metrics["grounding_blocks"] == 0
    assert "retrieval_mode" in metrics

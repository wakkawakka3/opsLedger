from __future__ import annotations

from app.agent.graph import run_agent_turn
from app.database.models import Escalation, Order, Refund, Shipment
from app.services.refund_service import issue_approval_token
from app.tools.refund_eligibility import RefundEligibilityInput, evaluate_refund_eligibility
from app.tools.refund_executor import RefundExecutorInput, execute_refund_tool


def test_chaos_503_recovers_on_attempt_3(db_session):
    elig = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-5030"))
    tok = issue_approval_token(db_session, elig)
    out = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-5030",
            idempotency_key="chaos-5030-recover",
            approval_token=tok.token,
        ),
        max_retries=3,
        base_backoff_seconds=0.01,
        chaos_override=True,
    )
    assert out.ok is True
    assert out.outcome == "succeeded_after_retry"
    assert out.recovered is True
    assert out.attempts == 3
    assert len(out.attempt_log) == 3
    assert out.attempt_log[0]["http_status"] == 503
    assert out.attempt_log[1]["http_status"] == 503
    assert out.attempt_log[2]["status"] == "ok"


def test_chaos_503_exhausts_retries_without_refund(db_session):
    elig = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-5030"))
    tok = issue_approval_token(db_session, elig)
    out = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-5030",
            idempotency_key="chaos-5030-exhaust",
            approval_token=tok.token,
        ),
        max_retries=2,
        base_backoff_seconds=0.01,
        chaos_override=True,
    )
    assert out.ok is False
    assert out.outcome == "gateway_exhausted_escalated"
    assert out.escalation_id is not None
    assert db_session.get(Order, "ORD-5030").status == "delivered"
    # Failed attempt does NOT lock future retries after outage clears
    elig_retry = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-5030"))
    assert elig_retry.eligible is True


def test_chaos_cancel_then_timeout_reports_partial_state_and_locks_duplicates(db_session):
    elig = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-5040"))
    tok = issue_approval_token(db_session, elig)
    out = execute_refund_tool(
        db_session,
        RefundExecutorInput(
            order_id="ORD-5040",
            idempotency_key="chaos-5040-partial",
            approval_token=tok.token,
        ),
        max_retries=3,
        base_backoff_seconds=0.01,
        chaos_override=True,
    )
    assert out.ok is False
    assert out.outcome == "partial_failure_escalated"
    assert out.order_status == "cancelled_refund_pending"
    assert out.shipment_status == "cancelled"
    assert db_session.get(Order, "ORD-5040").status == "cancelled_refund_pending"
    assert db_session.query(Shipment).filter(Shipment.order_id == "ORD-5040").first().status == "cancelled"
    assert (
        db_session.query(Refund)
        .filter(Refund.order_id == "ORD-5040", Refund.status == "timeout_pending_reconciliation")
        .count()
        == 1
    )
    assert (
        db_session.query(Escalation)
        .filter(Escalation.order_id == "ORD-5040", Escalation.category == "chaos_recovery")
        .count()
        == 1
    )

    # Re-evaluating ORD-5040 blocks duplicate refunds while reconciliation is pending
    after = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-5040"))
    assert after.eligible is False
    assert after.decision == "reconciliation_pending"


def test_agent_enforces_hard_max_steps_limit(db_session):
    res = run_agent_turn(db_session, "Evaluate refund for ORD-1002.", max_steps=1)
    assert res["status"] == "step_limit"
    assert res["escalations"]

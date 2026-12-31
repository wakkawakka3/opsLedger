from __future__ import annotations

from decimal import Decimal

from app.tools.refund_eligibility import RefundEligibilityInput, evaluate_refund_eligibility


def test_gold_tier_overrides_standard_window_and_fee(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1002"))
    assert out.eligible is True
    assert out.restocking_fee_rate == Decimal("0.05")
    assert out.restocking_fee == Decimal("10.00")
    assert out.shipping_refunded == Decimal("0.00")
    assert out.calculated_refund == Decimal("190.00")
    assert "07_account_tier_rules.md#SEC-7.3" in out.applied_policies
    assert "01_refund_policy.md#SEC-1.5" in out.superseded_policies


def test_2026_addendum_applies_10_percent_and_21_day_window(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1004"))
    assert out.eligible is True
    assert out.restocking_fee_rate == Decimal("0.10")
    assert out.restocking_fee == Decimal("15.00")
    assert out.calculated_refund == Decimal("135.00")
    assert "10_refund_processing_rules.md#SEC-10.5" in out.applied_policies


def test_standard_opened_electronics_past_21_days_denied(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1005"))
    assert out.eligible is False
    assert out.decision == "denied"


def test_eu_statutory_withdrawal_overrides_addendum_fee(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1006"))
    assert out.eligible is True
    assert out.restocking_fee == Decimal("0.00")
    assert out.calculated_refund == Decimal("140.00")
    assert "09_regional_exceptions.md#SEC-9.1" in out.applied_policies


def test_defective_electronics_waives_fee_and_refunds_shipping(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1007"))
    assert out.eligible is True
    assert out.restocking_fee == Decimal("0.00")
    assert out.shipping_refunded == Decimal("12.50")
    assert out.calculated_refund == Decimal("192.50")
    assert "05_damaged_defective.md#SEC-5.2" in out.applied_policies


def test_damaged_over_250_without_photo_escalates(db_session):
    out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1008"))
    assert out.eligible is False
    assert out.decision == "escalate"
    assert out.escalation_category == "verification"


def test_pre_ship_cancel_and_sla_shipping_refund(db_session):
    cancel_out = evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1011"))
    assert cancel_out.eligible is True
    assert cancel_out.action_type == "cancel_and_refund"
    assert cancel_out.calculated_refund == Decimal("72.00")

    sla_out = evaluate_refund_eligibility(
        db_session, RefundEligibilityInput(order_id="ORD-1013", request_type="shipping_refund")
    )
    assert sla_out.eligible is True
    assert sla_out.action_type == "shipping_refund"
    assert sla_out.calculated_refund == Decimal("22.00")


def test_warranty_high_value_fraud_chargeback_and_prior_refund_guards(db_session):
    assert evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1018")).decision == "warranty_repair_first"
    assert evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1019")).escalation_category == "high_value_approval"
    assert evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1020")).escalation_category == "fraud"
    assert evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1021")).escalation_category == "chargeback"
    assert evaluate_refund_eligibility(db_session, RefundEligibilityInput(order_id="ORD-1022")).decision == "already_refunded"

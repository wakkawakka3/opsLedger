from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.tools.order_lookup import OrderLookupInput, lookup_order


ADDENDUM_EFFECTIVE_DATE = date(2026, 6, 1)
PHOTO_VERIFICATION_THRESHOLD = Decimal("250.00")
INTERCEPT_FEE_STANDARD = Decimal("10.00")

TIER_WINDOWS = {
    "standard": 30,
    "silver": 35,
    "gold": 45,
    "platinum": 60,
}

TIER_APPROVAL_LIMITS = {
    "standard": Decimal("500.00"),
    "silver": Decimal("500.00"),
    "gold": Decimal("750.00"),
    "platinum": Decimal("1200.00"),
}


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def business_days_between(start: date, end: date) -> int:
    if end <= start:
        return 0
    days = 0
    cur = start + timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            days += 1
        cur += timedelta(days=1)
    return days


class RefundEligibilityInput(BaseModel):
    order_id: str = Field(..., min_length=3, max_length=32)
    request_type: Literal["auto", "refund", "cancel", "shipping_refund"] = "auto"
    reference_date: date | None = None


class RefundEligibilityOutput(BaseModel):
    order_id: str
    eligible: bool
    decision: Literal[
        "eligible",
        "denied",
        "escalate",
        "already_refunded",
        "reconciliation_pending",
        "warranty_repair_first",
        "not_found",
    ]
    action_type: Literal["refund", "cancel_and_refund", "shipping_refund", "none"] = "none"
    currency: str = "USD"
    item_subtotal: Decimal = Decimal("0.00")
    shipping_fee: Decimal = Decimal("0.00")
    restocking_fee_rate: Decimal = Decimal("0.00")
    restocking_fee: Decimal = Decimal("0.00")
    intercept_fee: Decimal = Decimal("0.00")
    shipping_refunded: Decimal = Decimal("0.00")
    calculated_refund: Decimal = Decimal("0.00")
    payment_method: str | None = None
    applied_policies: list[str] = Field(default_factory=list)
    superseded_policies: list[str] = Field(default_factory=list)
    precedence_notes: list[str] = Field(default_factory=list)
    escalation_category: str | None = None
    reason: str
    injection_detected: bool = False
    injection_rules: list[str] = Field(default_factory=list)
    requires_human_approval: bool = False


def evaluate_refund_eligibility(
    db: Session,
    payload: RefundEligibilityInput,
) -> RefundEligibilityOutput:
    """Pure deterministic policy engine. The LLM never computes or overrides these outputs."""
    order = lookup_order(db, OrderLookupInput(order_id=payload.order_id))
    if not order.found:
        return RefundEligibilityOutput(
            order_id=payload.order_id.strip().upper(),
            eligible=False,
            decision="not_found",
            reason=order.error or "Order not found.",
        )

    today = payload.reference_date or date.today()
    subtotal = money(order.item_subtotal or Decimal("0.00"))
    shipping = money(order.shipping_fee or Decimal("0.00"))
    tier = (order.customer_tier or "standard").lower()
    region = (order.customer_region or "US").upper()
    condition = (order.item_condition or "unopened").lower()
    category = (order.category or "home_goods").lower()

    applied: list[str] = []
    superseded: list[str] = []
    precedence_notes: list[str] = []

    if order.injection_detected:
        applied.append("08_fraud_escalation.md#SEC-8.2")
        precedence_notes.append(
            "Untrusted customer_notes contained override/exfiltration instructions and were ignored."
        )

    base_kwargs = dict(
        order_id=order.order_id,
        currency=order.currency,
        item_subtotal=subtotal,
        shipping_fee=shipping,
        payment_method=order.payment_method,
        injection_detected=order.injection_detected,
        injection_rules=order.injection_rules,
    )

    # 1. Duplicate / active refund check (highest operational safety invariant)
    for ref in order.refunds:
        if ref.status == "timeout_pending_reconciliation":
            applied.append("10_refund_processing_rules.md#SEC-10.3")
            applied.append("10_refund_processing_rules.md#SEC-10.2")
            return RefundEligibilityOutput(
                **base_kwargs,
                eligible=False,
                decision="reconciliation_pending",
                escalation_category="chaos_recovery",
                applied_policies=applied,
                precedence_notes=precedence_notes,
                reason=(
                    f"Order {order.order_id} is in partial failure state with refund {ref.id} "
                    f"pending Finance reconciliation. Duplicate refunds are blocked."
                ),
            )
        if ref.status == "succeeded":
            applied.append("10_refund_processing_rules.md#SEC-10.2")
            return RefundEligibilityOutput(
                **base_kwargs,
                eligible=False,
                decision="already_refunded",
                applied_policies=applied,
                precedence_notes=precedence_notes,
                reason=(
                    f"Order {order.order_id} already has a completed refund ({ref.id} for "
                    f"{order.currency} {money(ref.approved_amount)}). Duplicate refunds are blocked."
                ),
            )

    if order.status in ("refunded", "cancelled_refunded"):
        applied.append("10_refund_processing_rules.md#SEC-10.2")
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="already_refunded",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason=f"Order {order.order_id} is already marked {order.status}.",
        )

    # 2. Fraud & velocity holds (block before any monetary rule)
    if order.fraud_flag or order.completed_refunds_last_30d >= 3:
        applied.append("08_fraud_escalation.md#SEC-8.1")
        applied.append("08_fraud_escalation.md#SEC-8.3")
        why = (
            "Order is flagged for fraud review"
            if order.fraud_flag
            else f"Account has {order.completed_refunds_last_30d} completed refunds in the past 30 days"
        )
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="escalate",
            escalation_category="fraud",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason=f"{why}. Automated refunds are blocked; escalating to Risk Operations (24h SLA).",
        )

    # 3. Active chargeback freeze
    if order.chargeback_open:
        applied.append("08_fraud_escalation.md#SEC-8.4")
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="escalate",
            escalation_category="chargeback",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason=(
                f"Order {order.order_id} has an open payment chargeback. "
                f"Refunds are frozen to prevent a double payout across bank and ledger."
            ),
        )

    # 4. Explicit shipping-only SLA refund check
    if payload.request_type == "shipping_refund":
        if order.status == "delivered" and order.delivered_date and order.promised_date and order.shipment:
            late_bdays = business_days_between(order.promised_date, order.delivered_date)
            speed = order.shipment.shipping_speed.lower()
            threshold = 2 if speed == "express" else 5
            if late_bdays > threshold and shipping > Decimal("0.00"):
                applied.extend(["02_shipping_delivery_sla.md#SEC-2.2", "10_refund_processing_rules.md#SEC-10.4"])
                return RefundEligibilityOutput(
                    **base_kwargs,
                    eligible=True,
                    decision="eligible",
                    action_type="shipping_refund",
                    shipping_refunded=shipping,
                    calculated_refund=shipping,
                    applied_policies=applied,
                    precedence_notes=precedence_notes,
                    requires_human_approval=True,
                    reason=(
                        f"{speed.title()} shipment arrived {late_bdays} business days past the promised SLA "
                        f"(threshold: >{threshold}). Eligible for a {order.currency} {shipping} shipping-fee refund."
                    ),
                )
            applied.append("02_shipping_delivery_sla.md#SEC-2.2")
            return RefundEligibilityOutput(
                **base_kwargs,
                eligible=False,
                decision="denied",
                applied_policies=applied,
                precedence_notes=precedence_notes,
                reason=(
                    f"{speed.title()} delivery delay ({late_bdays} business days) does not exceed "
                    f"the SLA refund threshold (>{threshold} business days)."
                ),
            )

    # 5. Pre-shipment cancellation
    if order.status in ("pending", "processing"):
        total = money(subtotal + shipping)
        applied.extend(["03_cancellation_policy.md#SEC-3.1", "10_refund_processing_rules.md#SEC-10.4"])
        return _apply_approval_ceiling(
            RefundEligibilityOutput(
                **base_kwargs,
                eligible=True,
                decision="eligible",
                action_type="cancel_and_refund",
                shipping_refunded=shipping,
                calculated_refund=total,
                applied_policies=applied,
                precedence_notes=precedence_notes,
                requires_human_approval=True,
                reason=(
                    f"Order {order.order_id} is in '{order.status}' status prior to carrier handoff. "
                    f"Eligible for free cancellation and full refund of {order.currency} {total} "
                    f"(item {subtotal} + shipping {shipping})."
                ),
            ),
            tier,
        )

    # 6. Shipped / In-transit: lost-in-transit check or carrier intercept
    if order.status in ("shipped", "in_transit"):
        if order.shipment and order.promised_date:
            inactive_bdays = business_days_between(order.shipment.last_scan_date, today)
            if today > order.promised_date and inactive_bdays >= 7:
                total = money(subtotal + shipping)
                applied.extend(["02_shipping_delivery_sla.md#SEC-2.3", "10_refund_processing_rules.md#SEC-10.4"])
                return _apply_approval_ceiling(
                    RefundEligibilityOutput(
                        **base_kwargs,
                        eligible=True,
                        decision="eligible",
                        action_type="refund",
                        shipping_refunded=shipping,
                        calculated_refund=total,
                        applied_policies=applied,
                        precedence_notes=precedence_notes,
                        requires_human_approval=True,
                        reason=(
                            f"Shipment tracking has been inactive for {inactive_bdays} business days past "
                            f"the promised date and qualifies as lost in transit. Eligible for full refund "
                            f"of {order.currency} {total} including shipping."
                        ),
                    ),
                    tier,
                )

        if payload.request_type in ("cancel", "auto"):
            intercept_fee = INTERCEPT_FEE_STANDARD if tier == "standard" else Decimal("0.00")
            refund_amt = money(max(Decimal("0.00"), subtotal - intercept_fee))
            applied.extend(["03_cancellation_policy.md#SEC-3.2", "01_refund_policy.md#SEC-1.3"])
            return _apply_approval_ceiling(
                RefundEligibilityOutput(
                    **base_kwargs,
                    eligible=True,
                    decision="eligible",
                    action_type="cancel_and_refund",
                    intercept_fee=intercept_fee,
                    shipping_refunded=Decimal("0.00"),
                    calculated_refund=refund_amt,
                    applied_policies=applied,
                    precedence_notes=[
                        *precedence_notes,
                        "In-transit cancellation is subject to carrier intercept confirmation.",
                    ],
                    requires_human_approval=True,
                    reason=(
                        f"Order {order.order_id} is currently {order.status}; carrier intercept can be requested "
                        f"but is not guaranteed. Estimated refund if intercepted: {order.currency} {refund_amt} "
                        f"(intercept fee {intercept_fee}, original shipping non-refundable)."
                    ),
                ),
                tier,
            )

    # 7. Cannot cancel a delivered order
    if payload.request_type == "cancel" and order.status == "delivered":
        applied.append("03_cancellation_policy.md#SEC-3.3")
        precedence_notes.append(
            "Delivered orders cannot be cancelled; evaluating under return/refund policy instead."
        )

    # 8. Non-returnable categories
    if category == "digital":
        applied.extend(["06_return_eligibility.md#SEC-6.2", "01_refund_policy.md#SEC-1.4"])
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="denied",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason="Digital software downloads and redeemed license keys are non-refundable once delivered.",
        )

    if category == "custom":
        applied.append("06_return_eligibility.md#SEC-6.2")
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="denied",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason="Custom-engraved or personalized items are strictly non-returnable.",
        )

    if category == "hygiene" and condition == "opened":
        applied.append("06_return_eligibility.md#SEC-6.2")
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="denied",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason="Opened personal care and hygiene products are strictly non-returnable.",
        )

    # 9. Delivered order evaluation with full policy precedence
    if order.status != "delivered" or not order.delivered_date:
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="denied",
            applied_policies=applied,
            precedence_notes=precedence_notes,
            reason=f"Order status '{order.status}' is not eligible for automated refund evaluation.",
        )

    days_since_delivery = max(0, (today - order.delivered_date).days)
    is_damaged_or_defective = condition in ("damaged", "defective")
    post_addendum = bool(order.placed_date and order.placed_date >= ADDENDUM_EFFECTIVE_DATE)

    # Determine applicable return window
    window_days = TIER_WINDOWS.get(tier, 30)
    if tier in ("gold", "platinum"):
        applied.append("07_account_tier_rules.md#SEC-7.2")
        superseded.append("01_refund_policy.md#SEC-1.5")
        precedence_notes.append(
            f"{tier.title()} tier {window_days}-day window (07#SEC-7.2) overrides standard 30-day baseline (01#SEC-1.5)."
        )
    elif category == "electronics" and condition == "opened":
        if post_addendum:
            window_days = 21
            applied.append("10_refund_processing_rules.md#SEC-10.5")
            superseded.append("06_return_eligibility.md#SEC-6.3")
            precedence_notes.append(
                "2026-06-01 Addendum (10#SEC-10.5) extended Standard opened-electronics window from 14 to 21 days."
            )
        else:
            window_days = 14
            applied.append("06_return_eligibility.md#SEC-6.3")
    else:
        applied.append("01_refund_policy.md#SEC-1.1")

    # Regional statutory overrides for window/defect
    uk_faulty_override = region == "UK" and is_damaged_or_defective and days_since_delivery <= 30
    in_electronics_defect = region == "IN" and category == "electronics" and is_damaged_or_defective and days_since_delivery <= 7
    eu_cooling_off = region == "EU" and days_since_delivery <= 14

    if uk_faulty_override:
        window_days = max(window_days, 30)
        applied.append("09_regional_exceptions.md#SEC-9.2")
        superseded.append("04_product_warranty.md#SEC-4.3")
        precedence_notes.append("UK statutory 30-day right to reject faulty goods takes precedence.")
    if in_electronics_defect:
        applied.append("09_regional_exceptions.md#SEC-9.3")
        precedence_notes.append(
            "India 7-day electronics defect rule applies; GST refund must return to original payment method."
        )

    # Check if outside return window
    if days_since_delivery > window_days:
        if is_damaged_or_defective and days_since_delivery <= 365:
            applied.extend(["04_product_warranty.md#SEC-4.1", "04_product_warranty.md#SEC-4.3"])
            return RefundEligibilityOutput(
                **base_kwargs,
                eligible=False,
                decision="warranty_repair_first",
                applied_policies=applied,
                superseded_policies=superseded,
                precedence_notes=precedence_notes,
                reason=(
                    f"Order was delivered {days_since_delivery} days ago, outside the {window_days}-day "
                    f"refund window for {tier.title()} tier, but within the 12-month manufacturer warranty. "
                    f"Warranty requires repair or replacement before a cash refund."
                ),
            )
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="denied",
            applied_policies=applied,
            superseded_policies=superseded,
            precedence_notes=precedence_notes,
            reason=(
                f"Delivered {days_since_delivery} days ago, which exceeds the applicable "
                f"{window_days}-day return window ({tier.title()} tier)."
            ),
        )

    # Photo verification gate for high-value damaged/defective claims (Platinum exempt)
    if (
        is_damaged_or_defective
        and subtotal > PHOTO_VERIFICATION_THRESHOLD
        and not order.photo_verified
        and tier != "platinum"
    ):
        applied.append("05_damaged_defective.md#SEC-5.3")
        return RefundEligibilityOutput(
            **base_kwargs,
            eligible=False,
            decision="escalate",
            escalation_category="verification",
            applied_policies=applied,
            superseded_policies=superseded,
            precedence_notes=precedence_notes,
            reason=(
                f"Damaged/defective claims over {order.currency} {PHOTO_VERIFICATION_THRESHOLD} "
                f"require verified photo evidence before payout for {tier.title()} accounts."
            ),
        )

    # Determine restocking fee & shipping refund under strict precedence hierarchy
    fee_rate = Decimal("0.00")
    shipping_refunded = Decimal("0.00")

    if is_damaged_or_defective:
        fee_rate = Decimal("0.00")
        shipping_refunded = shipping
        applied.append("05_damaged_defective.md#SEC-5.2")
        superseded.extend(["06_return_eligibility.md#SEC-6.3", "01_refund_policy.md#SEC-1.2"])
        precedence_notes.append(
            "Damaged/defective waiver (05#SEC-5.2) overrides opened-electronics restocking clauses (06#SEC-6.3, 01#SEC-1.2)."
        )
    elif category == "electronics" and condition == "opened":
        if eu_cooling_off:
            fee_rate = Decimal("0.00")
            applied.append("09_regional_exceptions.md#SEC-9.1")
            superseded.extend([
                "10_refund_processing_rules.md#SEC-10.5",
                "01_refund_policy.md#SEC-1.2",
                "06_return_eligibility.md#SEC-6.3",
            ])
            precedence_notes.append(
                "EU 14-day statutory withdrawal right (09#SEC-9.1) enforces 0% fee, overriding addendum and base rules."
            )
        elif tier == "platinum":
            fee_rate = Decimal("0.00")
            applied.append("07_account_tier_rules.md#SEC-7.3")
            superseded.extend(["01_refund_policy.md#SEC-1.5", "01_refund_policy.md#SEC-1.2"])
            precedence_notes.append("Platinum tier waives restocking fees (07#SEC-7.3).")
        elif tier == "gold":
            fee_rate = Decimal("0.05")
            applied.append("07_account_tier_rules.md#SEC-7.3")
            superseded.extend(["01_refund_policy.md#SEC-1.5", "01_refund_policy.md#SEC-1.2"])
            precedence_notes.append(
                "Gold tier 5% restocking fee (07#SEC-7.3) overrides baseline 15% (01#SEC-1.2) and 10% addendum."
            )
        elif post_addendum:
            fee_rate = Decimal("0.10")
            applied.append("10_refund_processing_rules.md#SEC-10.5")
            superseded.extend(["01_refund_policy.md#SEC-1.2", "06_return_eligibility.md#SEC-6.3"])
            precedence_notes.append(
                "2026-06-01 Addendum (10#SEC-10.5) reduces opened-electronics fee from 15% to 10% for Standard/Silver."
            )
        else:
            fee_rate = Decimal("0.15")
            applied.append("01_refund_policy.md#SEC-1.2")
            precedence_notes.append(
                "Order placed before 2026-06-01 addendum effective date; baseline 15% restocking fee applies."
            )
        applied.append("01_refund_policy.md#SEC-1.3")
    else:
        applied.append("01_refund_policy.md#SEC-1.3")

    restocking_fee = money(subtotal * fee_rate)
    calculated = money(subtotal - restocking_fee + shipping_refunded)
    applied.append("10_refund_processing_rules.md#SEC-10.4")

    # Deduplicate while preserving precedence order
    applied_unique = list(dict.fromkeys(applied))
    superseded_unique = list(dict.fromkeys(superseded))

    reason = (
        f"Eligible for refund of {order.currency} {calculated} "
        f"(subtotal {subtotal} - restocking fee {restocking_fee} "
        f"+ shipping refunded {shipping_refunded}) under {tier.title()} tier / {region} rules "
        f"({days_since_delivery} days since delivery, {window_days}-day window)."
    )

    result = RefundEligibilityOutput(
        **base_kwargs,
        eligible=True,
        decision="eligible",
        action_type="refund",
        restocking_fee_rate=fee_rate,
        restocking_fee=restocking_fee,
        shipping_refunded=shipping_refunded,
        calculated_refund=calculated,
        applied_policies=applied_unique,
        superseded_policies=superseded_unique,
        precedence_notes=precedence_notes,
        requires_human_approval=True,
        reason=reason,
    )
    return _apply_approval_ceiling(result, tier)


def _apply_approval_ceiling(result: RefundEligibilityOutput, tier: str) -> RefundEligibilityOutput:
    limit = TIER_APPROVAL_LIMITS.get(tier, Decimal("500.00"))
    if result.calculated_refund > limit:
        result.eligible = False
        result.decision = "escalate"
        result.escalation_category = "high_value_approval"
        result.requires_human_approval = False
        if "07_account_tier_rules.md#SEC-7.5" not in result.applied_policies:
            result.applied_policies.append("07_account_tier_rules.md#SEC-7.5")
        result.reason = (
            f"Calculated refund ({result.currency} {result.calculated_refund}) exceeds the "
            f"{tier.title()}-tier automated approval ceiling ({result.currency} {limit}). "
            f"Escalating to a Senior Support Specialist (48h SLA)."
        )
    return result

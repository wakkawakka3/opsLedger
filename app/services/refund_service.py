from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database.models import (
    ApprovalToken,
    AuditLog,
    Escalation,
    Order,
    Refund,
    Shipment,
    utcnow,
)
from app.services.chaos_service import (
    execute_with_retry,
    get_chaos_mode,
    simulate_payment_refund,
)
from app.tools.refund_eligibility import (
    RefundEligibilityInput,
    RefundEligibilityOutput,
    evaluate_refund_eligibility,
    money,
)


logger = logging.getLogger(__name__)

# Serializes refund writes in-process so concurrent clicks/threads on SQLite
# observe committed state cleanly alongside BEGIN IMMEDIATE and DB unique indexes.
_REFUND_WRITE_LOCK = threading.RLock()


def _log_audit(
    db: Session,
    event_type: str,
    order_id: str | None,
    details: dict,
    idempotency_key: str | None = None,
) -> None:
    db.add(
        AuditLog(
            event_type=event_type,
            order_id=order_id,
            idempotency_key=idempotency_key,
            details_json=json.dumps(details, default=str),
        )
    )


def create_escalation(
    db: Session,
    category: str,
    summary: str,
    order_id: str | None = None,
    conversation_id: str | None = None,
    severity: str = "medium",
) -> Escalation:
    # Avoid spamming identical open escalations for the same order & category.
    if order_id:
        existing = (
            db.query(Escalation)
            .filter(
                Escalation.order_id == order_id,
                Escalation.category == category,
                Escalation.status == "open",
            )
            .first()
        )
        if existing:
            return existing

    esc = Escalation(
        id=f"ESC-{uuid.uuid4().hex[:8].upper()}",
        order_id=order_id,
        conversation_id=conversation_id,
        category=category,
        severity=severity,
        summary=summary,
        status="open",
    )
    db.add(esc)
    _log_audit(
        db,
        event_type="escalation_created",
        order_id=order_id,
        details={"escalation_id": esc.id, "category": category, "severity": severity, "summary": summary},
    )
    db.commit()
    db.refresh(esc)
    return esc


def issue_approval_token(
    db: Session,
    eligibility: RefundEligibilityOutput,
) -> ApprovalToken:
    """Create a short-lived single-use token bound to a deterministic calculation."""
    if not eligibility.eligible or not eligibility.requires_human_approval:
        raise ValueError(f"Order {eligibility.order_id} is not eligible for an approval token.")

    token_value = f"APR-{uuid.uuid4().hex[:16].upper()}"
    expires_at = utcnow() + timedelta(minutes=settings.approval_token_ttl_minutes)
    record = ApprovalToken(
        token=token_value,
        order_id=eligibility.order_id,
        action_type=eligibility.action_type,
        calculated_amount=money(eligibility.calculated_refund),
        restocking_fee=money(eligibility.restocking_fee),
        shipping_refunded=money(eligibility.shipping_refunded),
        reason=eligibility.reason,
        applied_policies_json=json.dumps(eligibility.applied_policies),
        expires_at=expires_at,
    )
    db.add(record)
    _log_audit(
        db,
        event_type="approval_token_issued",
        order_id=eligibility.order_id,
        details={
            "token": token_value,
            "amount": str(record.calculated_amount),
            "action_type": record.action_type,
            "expires_at": expires_at.isoformat(),
        },
    )
    db.commit()
    db.refresh(record)
    return record


def _begin_immediate_if_sqlite(db: Session) -> None:
    bind = db.get_bind()
    if bind and bind.dialect.name == "sqlite":
        if db.in_transaction():
            db.rollback()
        db.execute(text("BEGIN IMMEDIATE"))


def _normalize_dt(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _serialize_refund(refund: Refund) -> dict:
    return {
        "refund_id": refund.id,
        "order_id": refund.order_id,
        "idempotency_key": refund.idempotency_key,
        "approved_amount": str(money(Decimal(str(refund.approved_amount)))),
        "restocking_fee": str(money(Decimal(str(refund.restocking_fee)))),
        "shipping_refunded": str(money(Decimal(str(refund.shipping_refunded)))),
        "status": refund.status,
        "action_type": refund.action_type,
        "attempts": refund.attempts,
        "reason": refund.reason,
        "approved_by": refund.approved_by,
        "applied_policies": json.loads(refund.applied_policies_json or "[]"),
    }


def execute_refund_transaction(
    db: Session,
    order_id: str,
    idempotency_key: str,
    approval_token: str,
    approved_by: str = "human_operator",
    max_retries: int | None = None,
    base_backoff_seconds: float | None = None,
    chaos_override: bool | None = None,
) -> dict:
    """Execute a refund or cancel-and-refund safely with idempotency, locking, and retries."""
    clean_order_id = order_id.strip().upper()
    clean_key = idempotency_key.strip()
    clean_token = approval_token.strip()

    if not clean_key:
        return {
            "ok": False,
            "outcome": "validation_error",
            "order_id": clean_order_id,
            "message": "An idempotency_key is required for every refund execution.",
        }
    if not clean_token:
        return {
            "ok": False,
            "outcome": "approval_required",
            "order_id": clean_order_id,
            "message": "Explicit human approval token is required before executing any refund.",
        }

    with _REFUND_WRITE_LOCK:
        try:
            _begin_immediate_if_sqlite(db)

            # 1. Exact idempotency-key replay check
            existing_by_key = (
                db.query(Refund)
                .filter(Refund.idempotency_key == clean_key)
                .first()
            )
            if existing_by_key and existing_by_key.status in (
                "succeeded",
                "timeout_pending_reconciliation",
            ):
                db.rollback()
                return {
                    "ok": existing_by_key.status == "succeeded",
                    "outcome": "idempotent_replay",
                    "idempotent_replay": True,
                    "order_id": existing_by_key.order_id,
                    "refund": _serialize_refund(existing_by_key),
                    "message": (
                        f"Idempotent replay: request with key '{clean_key}' was already processed "
                        f"as {existing_by_key.id} ({existing_by_key.status}). No second refund issued."
                    ),
                }

            # 2. Order-level duplicate active refund check
            active_for_order = (
                db.query(Refund)
                .filter(
                    Refund.order_id == clean_order_id,
                    Refund.status.in_(["succeeded", "timeout_pending_reconciliation"]),
                )
                .first()
            )
            if active_for_order:
                db.rollback()
                return {
                    "ok": False,
                    "outcome": "duplicate_blocked",
                    "idempotent_replay": False,
                    "order_id": clean_order_id,
                    "refund": _serialize_refund(active_for_order),
                    "message": (
                        f"Duplicate refund blocked for {clean_order_id}: refund {active_for_order.id} "
                        f"is already '{active_for_order.status}'."
                    ),
                }

            # 3. Validate single-use human approval token bound to exact order
            token_row = db.get(ApprovalToken, clean_token)
            if token_row is None or token_row.order_id != clean_order_id:
                db.rollback()
                return {
                    "ok": False,
                    "outcome": "invalid_approval",
                    "order_id": clean_order_id,
                    "message": "Invalid approval token for this order.",
                }
            if token_row.used_at is not None:
                db.rollback()
                return {
                    "ok": False,
                    "outcome": "duplicate_blocked",
                    "order_id": clean_order_id,
                    "message": "Approval token has already been used.",
                }
            if _normalize_dt(token_row.expires_at) < utcnow():
                db.rollback()
                return {
                    "ok": False,
                    "outcome": "approval_expired",
                    "order_id": clean_order_id,
                    "message": "Approval token has expired. Re-evaluate eligibility to request a new approval.",
                }

            # 4. Independently re-run deterministic eligibility inside the write transaction
            req_type = (
                "shipping_refund"
                if token_row.action_type == "shipping_refund"
                else "cancel"
                if token_row.action_type == "cancel_and_refund"
                else "refund"
            )
            eligibility = evaluate_refund_eligibility(
                db,
                RefundEligibilityInput(order_id=clean_order_id, request_type=req_type),
            )
            if not eligibility.eligible:
                token_row.used_at = utcnow()
                _log_audit(
                    db,
                    event_type="refund_blocked_on_recheck",
                    order_id=clean_order_id,
                    idempotency_key=clean_key,
                    details={"decision": eligibility.decision, "reason": eligibility.reason},
                )
                db.commit()
                return {
                    "ok": False,
                    "outcome": "policy_blocked",
                    "order_id": clean_order_id,
                    "message": f"Blocked by backend policy re-check: {eligibility.reason}",
                }

            approved_policies = json.loads(token_row.applied_policies_json or "[]")
            approval_matches = (
                token_row.action_type == eligibility.action_type
                and money(Decimal(str(token_row.calculated_amount)))
                == money(eligibility.calculated_refund)
                and money(Decimal(str(token_row.restocking_fee)))
                == money(eligibility.restocking_fee)
                and money(Decimal(str(token_row.shipping_refunded)))
                == money(eligibility.shipping_refunded)
                and token_row.reason == eligibility.reason
                and approved_policies == eligibility.applied_policies
            )
            if not approval_matches:
                token_row.used_at = utcnow()
                _log_audit(
                    db,
                    event_type="refund_blocked_stale_approval",
                    order_id=clean_order_id,
                    idempotency_key=clean_key,
                    details={
                        "approved_amount": str(token_row.calculated_amount),
                        "current_amount": str(eligibility.calculated_refund),
                        "approved_action": token_row.action_type,
                        "current_action": eligibility.action_type,
                    },
                )
                db.commit()
                return {
                    "ok": False,
                    "outcome": "stale_approval",
                    "order_id": clean_order_id,
                    "message": (
                        "The order or governing calculation changed after approval. "
                        "No refund was issued; re-evaluate eligibility and approve the updated amount."
                    ),
                }

            order = db.get(Order, clean_order_id)
            shipment = db.query(Shipment).filter(Shipment.order_id == clean_order_id).first()
            if order is None:
                db.rollback()
                return {
                    "ok": False,
                    "outcome": "not_found",
                    "order_id": clean_order_id,
                    "message": f"Order {clean_order_id} no longer exists.",
                }

            approved_amount = money(eligibility.calculated_refund)
            restocking_fee = money(eligibility.restocking_fee)
            shipping_refunded = money(eligibility.shipping_refunded)
            action_type = eligibility.action_type
            chaos_enabled = (
                chaos_override if chaos_override is not None else get_chaos_mode(db)
            )

            # 5. For cancel_and_refund, cancel the shipment before calling the payment gateway
            shipment_cancelled = False
            if action_type == "cancel_and_refund" and shipment and shipment.status != "cancelled":
                shipment.status = "cancelled"
                shipment_cancelled = True

            # 6. Execute payment gateway call with bounded retries + exponential backoff
            retry_outcome = execute_with_retry(
                lambda attempt: simulate_payment_refund(
                    order=order,
                    amount_str=str(approved_amount),
                    chaos_enabled=chaos_enabled,
                    attempt=attempt,
                ),
                max_retries=max_retries,
                base_backoff_seconds=base_backoff_seconds,
            )

            refund_id = f"REF-{uuid.uuid4().hex[:8].upper()}"
            now = utcnow()

            if retry_outcome.succeeded:
                if existing_by_key and existing_by_key.status == "failed":
                    # Update failed retryable record only if reusing same key
                    refund_row = existing_by_key
                    refund_row.status = "succeeded"
                    refund_row.attempts += retry_outcome.attempts
                    refund_row.approved_amount = approved_amount
                    refund_row.restocking_fee = restocking_fee
                    refund_row.shipping_refunded = shipping_refunded
                    refund_row.approval_token = clean_token
                    refund_row.updated_at = now
                else:
                    refund_row = Refund(
                        id=refund_id,
                        order_id=order.id,
                        idempotency_key=clean_key,
                        requested_amount=approved_amount,
                        approved_amount=approved_amount,
                        restocking_fee=restocking_fee,
                        shipping_refunded=shipping_refunded,
                        status="succeeded",
                        action_type=action_type,
                        reason=eligibility.reason,
                        approved_by=approved_by,
                        approval_token=clean_token,
                        applied_policies_json=json.dumps(eligibility.applied_policies),
                        attempts=retry_outcome.attempts,
                    )
                    db.add(refund_row)

                if action_type == "cancel_and_refund":
                    order.status = "cancelled_refunded"
                elif action_type == "shipping_refund":
                    order.status = "partially_refunded"
                else:
                    order.status = "refunded"
                order.version += 1
                token_row.used_at = now

                _log_audit(
                    db,
                    event_type="refund_succeeded",
                    order_id=order.id,
                    idempotency_key=clean_key,
                    details={
                        "refund_id": refund_row.id,
                        "amount": str(approved_amount),
                        "attempts": retry_outcome.attempts,
                        "attempt_log": retry_outcome.attempt_log,
                        "chaos_mode": chaos_enabled,
                    },
                )
                db.commit()
                db.refresh(refund_row)

                recovered = retry_outcome.attempts > 1
                msg = (
                    f"Recovered after {retry_outcome.attempts} attempts with exponential backoff: "
                    f"refund {refund_row.id} for {order.currency} {approved_amount} succeeded."
                    if recovered
                    else f"Refund {refund_row.id} for {order.currency} {approved_amount} succeeded "
                    f"and order {order.id} is now '{order.status}'."
                )
                return {
                    "ok": True,
                    "outcome": "succeeded_after_retry" if recovered else "succeeded",
                    "idempotent_replay": False,
                    "recovered": recovered,
                    "attempts": retry_outcome.attempts,
                    "attempt_log": retry_outcome.attempt_log,
                    "order_id": order.id,
                    "order_status": order.status,
                    "refund": _serialize_refund(refund_row),
                    "message": msg,
                }

            # 7. Payment failed after bounded retries — handle partial state explicitly!
            if shipment_cancelled:
                # Shipment cancellation succeeded, payment timed out -> explicit reconciliation state!
                order.status = "cancelled_refund_pending"
                order.version += 1
                token_row.used_at = now

                refund_row = Refund(
                    id=refund_id,
                    order_id=order.id,
                    idempotency_key=clean_key,
                    requested_amount=approved_amount,
                    approved_amount=approved_amount,
                    restocking_fee=restocking_fee,
                    shipping_refunded=shipping_refunded,
                    status="timeout_pending_reconciliation",
                    action_type=action_type,
                    reason=(
                        f"Partial failure: shipment {shipment.id if shipment else ''} cancelled, "
                        f"payment refund timed out after {retry_outcome.attempts} attempts. "
                        f"Awaiting Finance reconciliation."
                    ),
                    approved_by=approved_by,
                    approval_token=clean_token,
                    applied_policies_json=json.dumps(
                        list(dict.fromkeys([*eligibility.applied_policies, "10_refund_processing_rules.md#SEC-10.3"]))
                    ),
                    attempts=retry_outcome.attempts,
                )
                db.add(refund_row)

                esc_summary = (
                    f"Partial completion on {order.id}: shipment cancelled successfully, "
                    f"but payment refund ({order.currency} {approved_amount}) timed out after "
                    f"{retry_outcome.attempts} attempts. Order locked in cancelled_refund_pending "
                    f"to prevent duplicate payouts. Finance Ops reconciliation required."
                )
                esc = Escalation(
                    id=f"ESC-{uuid.uuid4().hex[:8].upper()}",
                    order_id=order.id,
                    category="chaos_recovery",
                    severity="critical",
                    summary=esc_summary,
                    status="open",
                )
                db.add(esc)
                _log_audit(
                    db,
                    event_type="partial_failure_reconciliation_required",
                    order_id=order.id,
                    idempotency_key=clean_key,
                    details={
                        "refund_id": refund_id,
                        "escalation_id": esc.id,
                        "shipment_status": "cancelled",
                        "order_status": "cancelled_refund_pending",
                        "attempt_log": retry_outcome.attempt_log,
                    },
                )
                db.commit()
                db.refresh(refund_row)
                return {
                    "ok": False,
                    "outcome": "partial_failure_escalated",
                    "idempotent_replay": False,
                    "attempts": retry_outcome.attempts,
                    "attempt_log": retry_outcome.attempt_log,
                    "order_id": order.id,
                    "order_status": order.status,
                    "shipment_status": shipment.status if shipment else None,
                    "escalation_id": esc.id,
                    "refund": _serialize_refund(refund_row),
                    "message": (
                        f"Partial completion reported: shipment was cancelled, but the payment refund "
                        f"timed out after {retry_outcome.attempts} attempts. Order {order.id} is marked "
                        f"'cancelled_refund_pending' and escalated ({esc.id}) to Finance Ops. "
                        f"Duplicate refunds are locked [10_refund_processing_rules.md | SEC-10.3]."
                    ),
                }

            # Standard gateway exhaustion (no shipment cancelled yet) — safe failure, no phantom refund
            token_row.used_at = now
            if existing_by_key and existing_by_key.status == "failed":
                refund_row = existing_by_key
                refund_row.attempts += retry_outcome.attempts
                refund_row.updated_at = now
            else:
                refund_row = Refund(
                    id=refund_id,
                    order_id=order.id,
                    idempotency_key=clean_key,
                    requested_amount=approved_amount,
                    approved_amount=Decimal("0.00"),
                    restocking_fee=restocking_fee,
                    shipping_refunded=shipping_refunded,
                    status="failed",
                    action_type=action_type,
                    reason=f"Gateway failed after {retry_outcome.attempts} attempts: {retry_outcome.last_error}",
                    approved_by=approved_by,
                    approval_token=clean_token,
                    applied_policies_json=json.dumps(eligibility.applied_policies),
                    attempts=retry_outcome.attempts,
                )
                db.add(refund_row)

            esc = Escalation(
                id=f"ESC-{uuid.uuid4().hex[:8].upper()}",
                order_id=order.id,
                category="chaos_recovery",
                severity="high",
                summary=(
                    f"Payment gateway unavailable for {order.id} after {retry_outcome.attempts} "
                    f"attempts ({retry_outcome.last_error}). No refund was issued; order status unchanged."
                ),
                status="open",
            )
            db.add(esc)
            _log_audit(
                db,
                event_type="refund_gateway_exhausted",
                order_id=order.id,
                idempotency_key=clean_key,
                details={
                    "refund_id": refund_row.id,
                    "escalation_id": esc.id,
                    "attempt_log": retry_outcome.attempt_log,
                },
            )
            db.commit()
            db.refresh(refund_row)
            return {
                "ok": False,
                "outcome": "gateway_exhausted_escalated",
                "idempotent_replay": False,
                "attempts": retry_outcome.attempts,
                "attempt_log": retry_outcome.attempt_log,
                "order_id": order.id,
                "order_status": order.status,
                "escalation_id": esc.id,
                "refund": _serialize_refund(refund_row),
                "message": (
                    f"Refund failed after {retry_outcome.attempts} bounded attempts ({retry_outcome.last_error}). "
                    f"Order {order.id} remains '{order.status}', no money was refunded, and escalation {esc.id} was created."
                ),
            }

        except IntegrityError as exc:
            db.rollback()
            logger.warning("IntegrityError caught protecting against duplicate refund on %s: %s", clean_order_id, exc)
            existing = (
                db.query(Refund)
                .filter(
                    (Refund.idempotency_key == clean_key)
                    | (
                        (Refund.order_id == clean_order_id)
                        & Refund.status.in_(["succeeded", "timeout_pending_reconciliation"])
                    )
                )
                .first()
            )
            return {
                "ok": False,
                "outcome": "duplicate_blocked",
                "idempotent_replay": bool(existing and existing.idempotency_key == clean_key),
                "order_id": clean_order_id,
                "refund": _serialize_refund(existing) if existing else None,
                "message": (
                    f"Database constraint blocked a duplicate refund for {clean_order_id}."
                ),
            }

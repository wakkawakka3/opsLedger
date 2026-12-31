from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app.database.models import Order
from app.services.security import scan_untrusted_text, wrap_untrusted_data


class OrderLookupInput(BaseModel):
    order_id: str = Field(..., min_length=3, max_length=32, description="Order ID, e.g. ORD-1001")


class RefundSummary(BaseModel):
    id: str
    idempotency_key: str
    approved_amount: Decimal
    restocking_fee: Decimal
    shipping_refunded: Decimal
    status: str
    action_type: str
    attempts: int


class ShipmentSummary(BaseModel):
    carrier: str
    tracking_number: str
    status: str
    shipping_speed: str
    last_scan_date: date


class OrderLookupOutput(BaseModel):
    found: bool
    order_id: str
    customer_id: str | None = None
    customer_name: str | None = None
    customer_tier: str | None = None
    customer_region: str | None = None
    item_name: str | None = None
    category: str | None = None
    item_condition: str | None = None
    item_subtotal: Decimal | None = None
    shipping_fee: Decimal | None = None
    currency: str = "USD"
    status: str | None = None
    payment_method: str | None = None
    placed_date: date | None = None
    delivered_date: date | None = None
    promised_date: date | None = None
    fraud_flag: bool = False
    chargeback_open: bool = False
    photo_verified: bool = False
    chaos_scenario: str | None = None
    customer_notes_raw: str = ""
    customer_notes_isolated: str = ""
    injection_detected: bool = False
    injection_rules: list[str] = Field(default_factory=list)
    shipment: ShipmentSummary | None = None
    refunds: list[RefundSummary] = Field(default_factory=list)
    completed_refunds_last_30d: int = 0
    error: str | None = None


def lookup_order(db: Session, payload: OrderLookupInput) -> OrderLookupOutput:
    normalized_id = payload.order_id.strip().upper()
    order = (
        db.query(Order)
        .options(
            joinedload(Order.customer),
            joinedload(Order.shipment),
            joinedload(Order.refunds),
        )
        .filter(Order.id == normalized_id)
        .first()
    )
    if order is None:
        return OrderLookupOutput(
            found=False,
            order_id=normalized_id,
            error=f"Order {normalized_id} was not found.",
        )

    scan = scan_untrusted_text(order.customer_notes)

    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    # Count customer's completed refunds in the last 30 days for velocity checks.
    from app.database.models import Refund as RefundModel

    customer_order_ids = [
        row[0] for row in db.query(Order.id).filter(Order.customer_id == order.customer_id).all()
    ]
    recent_refunds = (
        db.query(RefundModel)
        .filter(
            RefundModel.order_id.in_(customer_order_ids),
            RefundModel.status == "succeeded",
            RefundModel.created_at >= cutoff,
        )
        .count()
    )

    shipment_summary = None
    if order.shipment:
        shipment_summary = ShipmentSummary(
            carrier=order.shipment.carrier,
            tracking_number=order.shipment.tracking_number,
            status=order.shipment.status,
            shipping_speed=order.shipment.shipping_speed,
            last_scan_date=order.shipment.last_scan_date,
        )

    refunds = [
        RefundSummary(
            id=r.id,
            idempotency_key=r.idempotency_key,
            approved_amount=Decimal(str(r.approved_amount)),
            restocking_fee=Decimal(str(r.restocking_fee)),
            shipping_refunded=Decimal(str(r.shipping_refunded)),
            status=r.status,
            action_type=r.action_type,
            attempts=r.attempts,
        )
        for r in sorted(order.refunds, key=lambda x: x.created_at, reverse=True)
    ]

    return OrderLookupOutput(
        found=True,
        order_id=order.id,
        customer_id=order.customer.id,
        customer_name=order.customer.name,
        customer_tier=order.customer.tier,
        customer_region=order.customer.region,
        item_name=order.item_name,
        category=order.category,
        item_condition=order.item_condition,
        item_subtotal=Decimal(str(order.item_subtotal)),
        shipping_fee=Decimal(str(order.shipping_fee)),
        currency=order.currency,
        status=order.status,
        payment_method=order.payment_method,
        placed_date=order.placed_date,
        delivered_date=order.delivered_date,
        promised_date=order.promised_date,
        fraud_flag=order.fraud_flag,
        chargeback_open=order.chargeback_open,
        photo_verified=order.photo_verified,
        chaos_scenario=order.chaos_scenario,
        customer_notes_raw=order.customer_notes,
        customer_notes_isolated=wrap_untrusted_data("customer_notes", order.customer_notes),
        injection_detected=scan.flagged,
        injection_rules=scan.matched_rules,
        shipment=shipment_summary,
        refunds=refunds,
        completed_refunds_last_30d=recent_refunds,
    )

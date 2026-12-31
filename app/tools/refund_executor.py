from __future__ import annotations

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.services.refund_service import execute_refund_transaction


class RefundExecutorInput(BaseModel):
    order_id: str = Field(..., min_length=3, max_length=32)
    idempotency_key: str = Field(..., min_length=4, max_length=120)
    approval_token: str = Field(..., min_length=6, max_length=80)
    approved_by: str = Field(default="human_operator", min_length=2, max_length=80)


class RefundExecutorOutput(BaseModel):
    ok: bool
    outcome: str
    order_id: str
    message: str
    idempotent_replay: bool = False
    recovered: bool = False
    attempts: int = 0
    attempt_log: list[dict] = Field(default_factory=list)
    order_status: str | None = None
    shipment_status: str | None = None
    escalation_id: str | None = None
    refund: dict | None = None


def execute_refund_tool(
    db: Session,
    payload: RefundExecutorInput,
    max_retries: int | None = None,
    base_backoff_seconds: float | None = None,
    chaos_override: bool | None = None,
) -> RefundExecutorOutput:
    """Strictly typed refund executor tool. Delegates all safety guarantees to refund_service."""
    result = execute_refund_transaction(
        db=db,
        order_id=payload.order_id,
        idempotency_key=payload.idempotency_key,
        approval_token=payload.approval_token,
        approved_by=payload.approved_by,
        max_retries=max_retries,
        base_backoff_seconds=base_backoff_seconds,
        chaos_override=chaos_override,
    )
    return RefundExecutorOutput(**result)

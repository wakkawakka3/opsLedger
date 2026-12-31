from __future__ import annotations

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=64)


class ExecuteRefundRequest(BaseModel):
    order_id: str = Field(..., min_length=3, max_length=32)
    idempotency_key: str = Field(..., min_length=4, max_length=120)
    approval_token: str = Field(..., min_length=6, max_length=80)
    approved_by: str = Field(default="human_operator", min_length=2, max_length=80)


class ChaosToggleRequest(BaseModel):
    enabled: bool


class EligibilityRequest(BaseModel):
    request_type: str = Field(default="auto", pattern="^(auto|refund|cancel|shipping_refund)$")

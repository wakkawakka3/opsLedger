from __future__ import annotations

import json
import logging
import math
from contextlib import asynccontextmanager
from decimal import Decimal

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, joinedload

from app.agent.graph import run_agent_turn
from app.config import settings
from app.database.connection import SessionLocal, get_db, init_db
from app.database.models import AuditLog, Conversation, Escalation, Message, Order, Refund
from app.database.seed import seed_database
from app.schemas import (
    ChaosToggleRequest,
    ChatRequest,
    EligibilityRequest,
    ExecuteRefundRequest,
)
from app.services.chaos_service import get_chaos_mode, set_chaos_mode
from app.services.policy_retrieval import policy_resolver, policy_retriever
from app.services.security import scan_untrusted_text
from app.tools.order_lookup import OrderLookupInput, lookup_order
from app.tools.refund_eligibility import RefundEligibilityInput, evaluate_refund_eligibility
from app.tools.refund_executor import RefundExecutorInput, execute_refund_tool


logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with SessionLocal() as db:
        seed_database(db)
    logger.info(
        "OpsLedger started (env=%s, gemini_configured=%s, policies=%d)",
        settings.app_env,
        settings.is_gemini_configured,
        len(policy_retriever.list_documents()),
    )
    yield


app = FastAPI(
    title="OpsLedger API",
    description="Reliable AI-powered e-commerce support agent with deterministic policies and refund safety.",
    version="1.0.0",
    lifespan=lifespan,
)

origins = [o.strip() for o in settings.allowed_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _money_str(value: Decimal | None) -> str:
    if value is None:
        return "0.00"
    return f"{Decimal(str(value)):.2f}"


@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    return {
        "status": "ok",
        "environment": settings.app_env,
        "gemini_configured": settings.is_gemini_configured,
        "gemini_model": settings.gemini_model if settings.is_gemini_configured else None,
        "gemini_use_vertexai": settings.gemini_use_vertexai,
        "retrieval_mode": policy_resolver.mode_label,
        "chaos_mode": get_chaos_mode(db),
        "policy_documents": len(policy_retriever.list_documents()),
        "orders_count": db.query(Order).count(),
        "refunds_count": db.query(Refund).count(),
        "open_escalations": db.query(Escalation).filter(Escalation.status == "open").count(),
    }


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


@app.get("/api/metrics")
def get_metrics(db: Session = Depends(get_db)):
    """Compute real p50/p95 latency, token usage, estimated USD cost, and grounding stats."""
    rows = db.query(Message).filter(Message.role == "assistant").all()
    latencies: list[float] = []
    total_input_tokens = 0
    total_output_tokens = 0
    total_tokens = 0
    total_cost_usd = 0.0
    grounding_checks = 0
    grounding_blocks = 0

    for row in rows:
        meta = json.loads(row.metadata_json or "{}")
        lat = meta.get("total_latency_ms")
        if isinstance(lat, (int, float)):
            latencies.append(float(lat))
        total_input_tokens += int(meta.get("input_tokens", 0) or 0)
        total_output_tokens += int(meta.get("output_tokens", 0) or 0)
        total_tokens += int(meta.get("total_tokens", 0) or 0)
        total_cost_usd += float(meta.get("estimated_cost_usd", 0.0) or 0.0)
        gc = meta.get("grounding_check")
        if isinstance(gc, dict):
            grounding_checks += 1
            if gc.get("blocked"):
                grounding_blocks += 1

    count = len(rows)
    return {
        "tickets_count": count,
        "retrieval_mode": policy_resolver.mode_label,
        "p50_latency_ms": _percentile(latencies, 50),
        "p95_latency_ms": _percentile(latencies, 95),
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "total_tokens": total_tokens,
        "avg_tokens_per_ticket": round(total_tokens / count, 1) if count else 0.0,
        "total_cost_usd": round(total_cost_usd, 6),
        "avg_cost_usd_per_ticket": round(total_cost_usd / count, 6) if count else 0.0,
        "grounding_checks": grounding_checks,
        "grounding_blocks": grounding_blocks,
    }


@app.post("/api/chat")
def chat(payload: ChatRequest, db: Session = Depends(get_db)):
    try:
        return run_agent_turn(
            db=db,
            message=payload.message,
            conversation_id=payload.conversation_id,
        )
    except Exception as exc:
        logger.exception("Error processing chat turn: %s", exc)
        raise HTTPException(status_code=500, detail="Unable to process support message right now.") from exc


@app.get("/api/conversations")
def list_conversations(db: Session = Depends(get_db)):
    rows = db.query(Conversation).order_by(Conversation.updated_at.desc()).limit(25).all()
    return [
        {
            "id": c.id,
            "title": c.title,
            "active_order_id": c.active_order_id,
            "turn_count": c.turn_count,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None,
        }
        for c in rows
    ]


@app.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: str, db: Session = Depends(get_db)):
    conv = (
        db.query(Conversation)
        .options(joinedload(Conversation.messages))
        .filter(Conversation.id == conversation_id)
        .first()
    )
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {
        "id": conv.id,
        "title": conv.title,
        "active_order_id": conv.active_order_id,
        "turn_count": conv.turn_count,
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "content": m.content,
                "metadata": json.loads(m.metadata_json or "{}"),
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in conv.messages
        ],
    }


@app.get("/api/orders")
def list_orders(db: Session = Depends(get_db)):
    orders = (
        db.query(Order)
        .options(joinedload(Order.customer), joinedload(Order.shipment), joinedload(Order.refunds))
        .order_by(Order.id.asc())
        .all()
    )
    result = []
    for o in orders:
        scan = scan_untrusted_text(o.customer_notes)
        active_refund = next(
            (r for r in o.refunds if r.status in ("succeeded", "timeout_pending_reconciliation")),
            None,
        )
        result.append(
            {
                "id": o.id,
                "customer_name": o.customer.name,
                "customer_tier": o.customer.tier,
                "customer_region": o.customer.region,
                "item_name": o.item_name,
                "category": o.category,
                "item_condition": o.item_condition,
                "item_subtotal": _money_str(o.item_subtotal),
                "shipping_fee": _money_str(o.shipping_fee),
                "currency": o.currency,
                "status": o.status,
                "payment_method": o.payment_method,
                "placed_date": o.placed_date.isoformat() if o.placed_date else None,
                "delivered_date": o.delivered_date.isoformat() if o.delivered_date else None,
                "shipment_status": o.shipment.status if o.shipment else None,
                "shipping_speed": o.shipment.shipping_speed if o.shipment else None,
                "fraud_flag": o.fraud_flag,
                "chargeback_open": o.chargeback_open,
                "photo_verified": o.photo_verified,
                "chaos_scenario": o.chaos_scenario,
                "injection_detected": scan.flagged,
                "customer_notes": o.customer_notes,
                "active_refund_status": active_refund.status if active_refund else None,
                "active_refund_amount": _money_str(active_refund.approved_amount) if active_refund else None,
            }
        )
    return result


@app.get("/api/orders/{order_id}")
def get_order(order_id: str, db: Session = Depends(get_db)):
    out = lookup_order(db, OrderLookupInput(order_id=order_id))
    if not out.found:
        raise HTTPException(status_code=404, detail=out.error)
    return out.model_dump(mode="json")


@app.post("/api/orders/{order_id}/eligibility")
def check_eligibility(
    order_id: str,
    payload: EligibilityRequest,
    db: Session = Depends(get_db),
):
    out = evaluate_refund_eligibility(
        db,
        RefundEligibilityInput(order_id=order_id, request_type=payload.request_type),
    )
    if out.decision == "not_found":
        raise HTTPException(status_code=404, detail=out.reason)
    return out.model_dump(mode="json")


@app.get("/api/refunds")
def list_refunds(db: Session = Depends(get_db)):
    refunds = db.query(Refund).order_by(Refund.created_at.desc()).all()
    return [
        {
            "id": r.id,
            "order_id": r.order_id,
            "idempotency_key": r.idempotency_key,
            "requested_amount": _money_str(r.requested_amount),
            "approved_amount": _money_str(r.approved_amount),
            "restocking_fee": _money_str(r.restocking_fee),
            "shipping_refunded": _money_str(r.shipping_refunded),
            "status": r.status,
            "action_type": r.action_type,
            "attempts": r.attempts,
            "approved_by": r.approved_by,
            "reason": r.reason,
            "applied_policies": json.loads(r.applied_policies_json or "[]"),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in refunds
    ]


@app.post("/api/refunds/execute")
def execute_refund(payload: ExecuteRefundRequest, db: Session = Depends(get_db)):
    out = execute_refund_tool(
        db=db,
        payload=RefundExecutorInput(
            order_id=payload.order_id,
            idempotency_key=payload.idempotency_key,
            approval_token=payload.approval_token,
            approved_by=payload.approved_by,
        ),
    )
    return out.model_dump(mode="json")


@app.get("/api/escalations")
def list_escalations(db: Session = Depends(get_db)):
    rows = db.query(Escalation).order_by(Escalation.created_at.desc()).limit(100).all()
    return [
        {
            "id": e.id,
            "order_id": e.order_id,
            "category": e.category,
            "severity": e.severity,
            "summary": e.summary,
            "status": e.status,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in rows
    ]


@app.get("/api/audit-logs")
def list_audit_logs(db: Session = Depends(get_db)):
    rows = db.query(AuditLog).order_by(AuditLog.id.desc()).limit(100).all()
    return [
        {
            "id": row.id,
            "event_type": row.event_type,
            "order_id": row.order_id,
            "idempotency_key": row.idempotency_key,
            "details": json.loads(row.details_json or "{}"),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@app.get("/api/chaos")
def read_chaos_mode(db: Session = Depends(get_db)):
    return {
        "enabled": get_chaos_mode(db),
        "test_orders": {
            "ORD-5030": "Returns HTTP 503 on attempts 1–2 and recovers on attempt 3 with exponential backoff.",
            "ORD-5040": "Shipment cancellation succeeds, then payment refund times out (marks cancelled_refund_pending and escalates).",
        },
    }


@app.post("/api/chaos")
def update_chaos_mode(payload: ChaosToggleRequest, db: Session = Depends(get_db)):
    enabled = set_chaos_mode(db, payload.enabled)
    return {"enabled": enabled}


@app.get("/api/policies")
def list_policies():
    return policy_retriever.list_documents()


@app.get("/api/policies/search")
def search_policies(q: str = Query(..., min_length=2, max_length=400)):
    return policy_resolver.resolve(q, top_k=6).to_dict()


if settings.frontend_dir.exists():
    app.mount("/static", StaticFiles(directory=str(settings.frontend_dir)), name="static")


@app.get("/")
def serve_frontend():
    index_path = settings.frontend_dir / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend assets not found.")
    return FileResponse(str(index_path))

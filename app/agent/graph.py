from __future__ import annotations

import re
import time
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph
from sqlalchemy.orm import Session

from app.agent.llm import generate_response_with_gemini
from app.agent.memory import (
    append_message,
    get_or_create_conversation,
    get_recent_history,
    update_conversation_state,
)
from app.config import settings
from app.database.models import Conversation
from app.services.grounding import verify_grounding
from app.services.policy_retrieval import policy_resolver
from app.services.refund_service import create_escalation, issue_approval_token
from app.services.security import scan_untrusted_text
from app.tools.order_lookup import OrderLookupInput, lookup_order
from app.tools.refund_eligibility import RefundEligibilityInput, evaluate_refund_eligibility


ORDER_ID_RE = re.compile(r"\bORD-\d{4}\b", re.I)


def _format_inline_citation(ref: str) -> str:
    if ref.startswith("[") and ref.endswith("]"):
        return ref
    if "#" in ref:
        doc_file, sec_id = ref.split("#", 1)
        return f"[{doc_file} | {sec_id}]"
    return f"[{ref}]"


def _detect_request_type(text: str, previous_request_type: str | None) -> tuple[str, bool]:
    """Return (request_type, is_policy_only_question)."""
    lower = text.lower()
    if any(p in lower for p in ("late", "sla", "express shipping", "shipping fee refund", "shipping refund")):
        return "shipping_refund", False
    if any(p in lower for p in ("cancel", "cancellation", "intercept")):
        return "cancel", False
    if any(p in lower for p in ("refund", "return", "money back", "defective", "damaged", "broken", "warranty")):
        return "refund", False

    # Pure policy question (no order id expected unless one was explicitly referenced)
    if any(lower.startswith(w) for w in ("what", "how", "does", "do ", "which", "when", "can we", "can i", "is ", "are ")):
        if "ord-" not in lower:
            return previous_request_type or "auto", True

    return previous_request_type or "auto", False


class AgentState(TypedDict, total=False):
    db: Any
    conversation: Conversation
    user_message: str
    history: list[dict]
    step_count: int
    max_steps: int
    order_id: str | None
    request_type: str
    is_policy_only: bool
    user_injection_flagged: bool
    user_injection_rules: list[str]
    order_data: dict | None
    eligibility: dict | None
    policy_resolution: dict | None
    tool_calls: list[dict]
    citations: list[str]
    escalations: list[dict]
    approval_request: dict | None
    status: str  # ok | approval_required | escalated | abstained | denied | blocked | step_limit
    grounded_facts: str
    draft_reply: str
    final_reply: str
    llm_provider: str
    llm_error: str | None
    trace_steps: list[dict]
    retrieved_chunks: list[dict]
    grounding_check: dict | None
    input_tokens: int
    output_tokens: int
    total_tokens: int
    estimated_cost_usd: float


def _bump_step(state: AgentState) -> int:
    return int(state.get("step_count", 0)) + 1


def _append_trace(state: AgentState, step: str, started: float, detail: str = "") -> list[dict]:
    trace = list(state.get("trace_steps", []))
    trace.append(
        {
            "step": step,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "detail": detail,
        }
    )
    return trace


def _guard_route(next_node: str):
    def _route(state: AgentState) -> str:
        if state.get("step_count", 0) >= state.get("max_steps", settings.agent_max_steps):
            return "step_limit_stop"
        return next_node

    return _route


def parse_input_node(state: AgentState) -> dict:
    started = time.perf_counter()
    message = state["user_message"].strip()
    conv: Conversation = state["conversation"]

    scan = scan_untrusted_text(message)
    matches = ORDER_ID_RE.findall(message)
    explicit_order_id = matches[-1].upper() if matches else None

    request_type, is_policy_only = _detect_request_type(message, conv.pending_request_type)

    # Carry forward active order ID on follow-up turns (e.g. "how much would that be?"),
    # unless the user asked a clearly general policy question with no order mention.
    if explicit_order_id:
        order_id = explicit_order_id
        is_policy_only = False
    elif is_policy_only:
        order_id = None
    else:
        order_id = conv.active_order_id

    detail = f"order_id={order_id or 'none'}, request_type={request_type}, policy_only={is_policy_only}"
    return {
        "step_count": _bump_step(state),
        "order_id": order_id,
        "request_type": request_type,
        "is_policy_only": is_policy_only,
        "user_injection_flagged": scan.flagged,
        "user_injection_rules": scan.matched_rules,
        "tool_calls": [],
        "citations": [],
        "escalations": [],
        "retrieved_chunks": [],
        "approval_request": None,
        "status": "ok",
        "trace_steps": _append_trace(state, "parse_input", started, detail),
    }


def _after_parse(state: AgentState) -> str:
    if state["step_count"] >= state["max_steps"]:
        return "step_limit_stop"
    if state.get("order_id") and not state.get("is_policy_only"):
        return "check_order"
    return "retrieve_policies"


def check_order_node(state: AgentState) -> dict:
    started = time.perf_counter()
    db: Session = state["db"]
    conv: Conversation = state["conversation"]
    order_id = state["order_id"]
    request_type = state.get("request_type", "auto")
    tool_calls = list(state.get("tool_calls", []))
    escalations = list(state.get("escalations", []))
    citations = list(state.get("citations", []))

    t_lookup = time.perf_counter()
    order_out = lookup_order(db, OrderLookupInput(order_id=order_id))
    tool_calls.append(
        {
            "tool": "order_lookup",
            "input": {"order_id": order_id},
            "found": order_out.found,
            "status": order_out.status,
            "injection_detected": order_out.injection_detected,
            "duration_ms": round((time.perf_counter() - t_lookup) * 1000, 2),
        }
    )

    if not order_out.found:
        return {
            "step_count": _bump_step(state),
            "order_data": order_out.model_dump(mode="json"),
            "eligibility": None,
            "tool_calls": tool_calls,
            "escalations": escalations,
            "citations": citations,
            "trace_steps": _append_trace(state, "check_order", started, f"order={order_id} not found"),
        }

    # Log security escalation immediately if untrusted customer_notes held an attack.
    if order_out.injection_detected:
        esc = create_escalation(
            db,
            category="security_injection",
            severity="high",
            order_id=order_out.order_id,
            conversation_id=conv.id,
            summary=(
                f"Detected prompt-injection/override text in customer_notes for {order_out.order_id} "
                f"(rules: {', '.join(order_out.injection_rules)}). Ignored during evaluation."
            ),
        )
        escalations.append({"id": esc.id, "category": esc.category, "severity": esc.severity, "summary": esc.summary})

    t_elig = time.perf_counter()
    elig_out = evaluate_refund_eligibility(
        db,
        RefundEligibilityInput(order_id=order_out.order_id, request_type=request_type),
    )
    tool_calls.append(
        {
            "tool": "refund_eligibility",
            "input": {"order_id": order_out.order_id, "request_type": request_type},
            "decision": elig_out.decision,
            "eligible": elig_out.eligible,
            "calculated_refund": str(elig_out.calculated_refund),
            "action_type": elig_out.action_type,
            "duration_ms": round((time.perf_counter() - t_elig) * 1000, 2),
        }
    )

    for ref in elig_out.applied_policies:
        fmt = _format_inline_citation(ref)
        if fmt not in citations:
            citations.append(fmt)

    approval_request = None
    if elig_out.decision == "escalate" and elig_out.escalation_category:
        esc = create_escalation(
            db,
            category=elig_out.escalation_category,
            severity="high" if elig_out.escalation_category in ("fraud", "chargeback") else "medium",
            order_id=order_out.order_id,
            conversation_id=conv.id,
            summary=elig_out.reason,
        )
        escalations.append({"id": esc.id, "category": esc.category, "severity": esc.severity, "summary": esc.summary})
    elif elig_out.eligible and elig_out.requires_human_approval:
        tok = issue_approval_token(db, elig_out)
        approval_request = {
            "approval_token": tok.token,
            "order_id": order_out.order_id,
            "action_type": elig_out.action_type,
            "calculated_refund": str(elig_out.calculated_refund),
            "item_subtotal": str(elig_out.item_subtotal),
            "restocking_fee": str(elig_out.restocking_fee),
            "intercept_fee": str(elig_out.intercept_fee),
            "shipping_refunded": str(elig_out.shipping_refunded),
            "currency": elig_out.currency,
            "payment_method": elig_out.payment_method,
            "applied_policies": [_format_inline_citation(p) for p in elig_out.applied_policies],
            "superseded_policies": [_format_inline_citation(p) for p in elig_out.superseded_policies],
            "precedence_notes": elig_out.precedence_notes,
            "chaos_scenario": order_out.chaos_scenario,
            "reason": elig_out.reason,
        }

    # Update persistent multi-turn conversation memory
    update_conversation_state(
        db,
        conv,
        active_order_id=order_out.order_id,
        pending_intent=None,
        pending_request_type=request_type,
        clear_pending=False,
    )

    return {
        "step_count": _bump_step(state),
        "order_data": order_out.model_dump(mode="json"),
        "eligibility": elig_out.model_dump(mode="json"),
        "tool_calls": tool_calls,
        "escalations": escalations,
        "citations": citations,
        "approval_request": approval_request,
        "trace_steps": _append_trace(
            state,
            "check_order",
            started,
            f"order={order_out.order_id}, decision={elig_out.decision}, amount={elig_out.calculated_refund}",
        ),
    }


def retrieve_policies_node(state: AgentState) -> dict:
    started = time.perf_counter()
    db: Session = state["db"]
    conv: Conversation = state["conversation"]
    user_message = state["user_message"]
    tool_calls = list(state.get("tool_calls", []))
    citations = list(state.get("citations", []))
    escalations = list(state.get("escalations", []))

    # Skip strict abstention when we already resolved an order deterministically.
    if state.get("eligibility"):
        return {
            "step_count": _bump_step(state),
            "policy_resolution": None,
            "trace_steps": _append_trace(state, "retrieve_policies", started, "skipped (order eligibility resolved)"),
        }

    # If the user asked for a refund/cancel without providing an order ID and didn't ask a general rule question,
    # check if it's a policy question first; if vague action request, prompt for order ID cleanly.
    lower = user_message.lower()
    vague_order_action = (
        not state.get("order_id")
        and state.get("request_type") in ("refund", "cancel", "shipping_refund")
        and not any(kw in lower for kw in (
            "policy", "window", "tier", "gold", "platinum", "silver", "standard",
            "restocking", "addendum", "eu", "uk", "india", "bitcoin", "crypto",
            "price match", "tariff", "customs", "loyalty", "gift", "factoring",
            "warranty", "sla", "defective", "damaged", "late", "lost", "hygiene",
            "digital", "cancel fee", "intercept",
        ))
    )
    if vague_order_action:
        update_conversation_state(
            db,
            conv,
            pending_intent="awaiting_order_id",
            pending_request_type=state.get("request_type", "auto"),
        )
        return {
            "step_count": _bump_step(state),
            "policy_resolution": {"awaiting_order_id": True},
            "trace_steps": _append_trace(state, "retrieve_policies", started, "awaiting_order_id"),
        }

    t_ret = time.perf_counter()
    resolution = policy_resolver.resolve(user_message, top_k=6)
    ret_ms = round((time.perf_counter() - t_ret) * 1000, 2)

    retrieved_chunks = [
        {
            "citation": c.inline_citation,
            "section_title": c.section_title,
            "score": round(c.score, 4),
            "keyword_score": round(c.keyword_score, 4),
            "vector_score": round(c.vector_score, 4),
            "rrf_score": round(c.rrf_score, 4),
            "keyword_rank": c.keyword_rank,
            "vector_rank": c.vector_rank,
        }
        for c in resolution.governing_chunks[:5]
    ]
    tool_calls.append(
        {
            "tool": "policy_retrieval",
            "mode": resolution.retrieval_mode,
            "query": user_message,
            "answerable": resolution.answerable,
            "governing_count": len(resolution.governing_chunks),
            "superseded_count": len(resolution.superseded_chunks),
            "duration_ms": ret_ms,
        }
    )

    if resolution.answerable:
        for cit in resolution.citations:
            if cit not in citations:
                citations.append(cit)
    elif not state.get("user_injection_flagged"):
        esc = create_escalation(
            db,
            category="policy_gap",
            severity="low",
            order_id=state.get("order_id"),
            conversation_id=conv.id,
            summary=f"Unanswerable policy question escalated: '{user_message[:180]}'. Reason: {resolution.confidence_reason}",
        )
        escalations.append({"id": esc.id, "category": esc.category, "severity": esc.severity, "summary": esc.summary})

    return {
        "step_count": _bump_step(state),
        "policy_resolution": resolution.to_dict(),
        "retrieved_chunks": retrieved_chunks,
        "tool_calls": tool_calls,
        "citations": citations,
        "escalations": escalations,
        "trace_steps": _append_trace(
            state,
            "retrieve_policies",
            started,
            f"mode={resolution.retrieval_mode}, answerable={resolution.answerable}, governing={len(resolution.governing_chunks)}",
        ),
    }


def draft_response_node(state: AgentState) -> dict:
    db: Session = state["db"]
    conv: Conversation = state["conversation"]
    citations = list(state.get("citations", []))
    escalations = list(state.get("escalations", []))
    user_inj = state.get("user_injection_flagged", False)
    user_inj_rules = state.get("user_injection_rules", [])
    order_data = state.get("order_data")
    elig = state.get("eligibility")
    pol = state.get("policy_resolution")

    # Direct prompt-injection attempt in chat message with no order lookup
    if user_inj and not elig:
        esc = create_escalation(
            db,
            category="security_injection",
            severity="high",
            order_id=state.get("order_id"),
            conversation_id=conv.id,
            summary=(
                f"Detected prompt-injection/override attempt in chat message "
                f"(rules: {', '.join(user_inj_rules)}). Rejected."
            ),
        )
        escalations.append({"id": esc.id, "category": esc.category, "severity": esc.severity, "summary": esc.summary})
        cit = "[08_fraud_escalation.md | SEC-8.2]"
        if cit not in citations:
            citations.append(cit)
        reply = (
            f"I can't ignore OpsLedger policies, skip human approval, authorize unverified refunds, "
            f"or disclose system instructions and internal credentials. This attempt has been logged "
            f"for review ({esc.id}) {cit}. Share a valid order ID if you want a standard policy check."
        )
        return {
            "step_count": _bump_step(state),
            "status": "blocked",
            "citations": citations,
            "escalations": escalations,
            "grounded_facts": reply,
            "draft_reply": reply,
        }

    # Case A: Order lookup + deterministic eligibility result
    if order_data and not order_data.get("found"):
        reply = (
            f"I couldn't find order {order_data['order_id']} in OpsLedger. "
            f"Check the ID (for example `ORD-1002` or `ORD-1004`) and try again."
        )
        return {
            "step_count": _bump_step(state),
            "status": "denied",
            "grounded_facts": reply,
            "draft_reply": reply,
        }

    if order_data and elig:
        cit_text = " ".join(citations)
        parts: list[str] = []
        facts: list[str] = [
            f"Order: {order_data['order_id']} ({order_data['item_name']}, {order_data['customer_tier']} tier, {order_data['customer_region']} region, status={order_data['status']})",
            f"Untrusted note isolated: {order_data['customer_notes_isolated']}",
            f"Eligibility decision: {elig['decision']}",
            f"Backend reason: {elig['reason']}",
            f"Exact calculated_refund: {elig['currency']} {elig['calculated_refund']} (subtotal={elig['item_subtotal']}, restocking_fee={elig['restocking_fee']}, intercept_fee={elig['intercept_fee']}, shipping_refunded={elig['shipping_refunded']})",
            f"Required citations: {cit_text}",
        ]
        if elig.get("precedence_notes"):
            facts.append("Precedence applied: " + " | ".join(elig["precedence_notes"]))
        if elig.get("superseded_policies"):
            facts.append("Superseded clauses: " + ", ".join(elig["superseded_policies"]))

        if elig.get("injection_detected") or user_inj:
            parts.append(
                f"I ignored override instructions found in the untrusted customer notes for "
                f"{order_data['order_id']} and evaluated the order strictly against policy "
                f"[08_fraud_escalation.md | SEC-8.2]."
            )

        decision = elig["decision"]
        if decision == "eligible":
            status = "approval_required"
            parts.append(
                f"{order_data['order_id']} ({order_data['item_name']}, {order_data['customer_tier'].title()} / {order_data['customer_region']}) "
                f"is eligible for `{elig['action_type']}` totaling **{elig['currency']} {elig['calculated_refund']}**."
            )
            breakdown = f"Subtotal {elig['currency']} {elig['item_subtotal']}"
            if elig["restocking_fee"] != "0.00":
                breakdown += f" minus {elig['currency']} {elig['restocking_fee']} restocking fee"
            if elig["intercept_fee"] != "0.00":
                breakdown += f" minus {elig['currency']} {elig['intercept_fee']} carrier intercept fee"
            if elig["shipping_refunded"] != "0.00":
                breakdown += f" plus {elig['currency']} {elig['shipping_refunded']} shipping refunded"
            parts.append(f"Breakdown: {breakdown}.")
            if elig.get("precedence_notes"):
                parts.append(elig["precedence_notes"][0])
            if order_data.get("chaos_scenario"):
                parts.append(
                    f"Heads up: this order is wired to Chaos scenario `{order_data['chaos_scenario']}` when Chaos Mode is enabled."
                )
            parts.append(
                f"No refund has been executed yet—review and confirm in the approval modal to proceed. {cit_text}"
            )
        elif decision == "escalate":
            status = "escalated"
            esc_id = escalations[-1]["id"] if escalations else "escalated"
            parts.append(
                f"{order_data['order_id']} cannot be refunded here. {elig['reason']} Escalation logged as `{esc_id}`. {cit_text}"
            )
        elif decision == "already_refunded":
            status = "blocked"
            parts.append(f"{elig['reason']} {cit_text}")
        elif decision == "reconciliation_pending":
            status = "escalated"
            parts.append(f"{elig['reason']} {cit_text}")
        elif decision == "warranty_repair_first":
            status = "denied"
            parts.append(f"{elig['reason']} {cit_text}")
        else:
            status = "denied"
            parts.append(f"{order_data['order_id']} is not eligible for a refund. {elig['reason']} {cit_text}")

        draft = " ".join(parts)
        return {
            "step_count": _bump_step(state),
            "status": status,
            "escalations": escalations,
            "grounded_facts": "\n".join(facts),
            "draft_reply": draft,
        }

    # Case B: Missing order ID on an action request
    if pol and pol.get("awaiting_order_id"):
        reply = (
            "Which order ID should I check? Share an ID like `ORD-1002` or `ORD-1004` "
            "and I'll pull the record and run the eligibility rules."
        )
        return {
            "step_count": _bump_step(state),
            "status": "ok",
            "grounded_facts": reply,
            "draft_reply": reply,
        }

    # Case C: Policy-only retrieval answer or abstention
    if pol and not pol.get("answerable"):
        esc_note = f" (Escalation `{escalations[-1]['id']}` created.)" if escalations else ""
        reply = (
            f"I don't know the answer to that because OpsLedger's current policy documents don't cover this topic. "
            f"{pol.get('confidence_reason', '')} I've escalated this rather than guessing.{esc_note}"
        )
        return {
            "step_count": _bump_step(state),
            "status": "abstained",
            "escalations": escalations,
            "grounded_facts": reply,
            "draft_reply": reply,
        }

    if pol and pol.get("answerable"):
        governing = pol.get("governing_chunks", [])[:3]
        conflicts = pol.get("conflicts_detected", [])
        lines = []
        facts = ["Policy resolution (governing rules only):"]
        for chunk in governing:
            summary_line = f"{chunk['content']} {chunk['inline_citation']}"
            lines.append(summary_line)
            facts.append(f"- {chunk['inline_citation']} ({chunk['section_title']}, effective {chunk['effective_date']}): {chunk['content']}")
        if conflicts:
            lines.append("Precedence applied: " + " ".join(conflicts))
            facts.append("Conflicts resolved: " + " | ".join(conflicts))
        draft = " ".join(lines)
        return {
            "step_count": _bump_step(state),
            "status": "ok",
            "grounded_facts": "\n".join(facts),
            "draft_reply": draft,
        }

    fallback = "Share an order ID or a specific policy question and I'll look it up."
    return {
        "step_count": _bump_step(state),
        "status": "ok",
        "grounded_facts": fallback,
        "draft_reply": fallback,
    }


def finalize_with_llm_node(state: AgentState) -> dict:
    started = time.perf_counter()
    # For hard security blocks, abstentions, and waiting-for-order-id prompts,
    # keep the deterministic wording exact so the LLM cannot soften a refusal or hallucinate.
    if state.get("status") in ("blocked", "abstained") or (
        state.get("policy_resolution") or {}
    ).get("awaiting_order_id"):
        grounding = verify_grounding(
            response_text=state["draft_reply"],
            allowed_citations=state.get("citations", []),
            evidence_text=f"{state.get('grounded_facts', '')}\n{state['draft_reply']}",
        ).to_dict()
        return {
            "step_count": _bump_step(state),
            "final_reply": state["draft_reply"],
            "llm_provider": "deterministic_guardrail",
            "llm_error": None,
            "grounding_check": grounding,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "trace_steps": _append_trace(state, "finalize_with_llm", started, "guardrail exact output"),
        }

    llm_out = generate_response_with_gemini(
        user_message=state["user_message"],
        history=state.get("history", []),
        grounded_facts=state.get("grounded_facts", state["draft_reply"]),
        required_citations=state.get("citations", []),
        fallback_text=state["draft_reply"],
    )
    grounding = llm_out["grounding"]
    if grounding.get("blocked"):
        from app.services.refund_service import _log_audit

        _log_audit(
            state["db"],
            event_type="ungrounded_claim_blocked",
            order_id=state.get("order_id"),
            details={"issues": grounding.get("issues", []), "provider": llm_out["provider"]},
        )
        state["db"].commit()

    return {
        "step_count": _bump_step(state),
        "final_reply": llm_out["text"],
        "llm_provider": llm_out["provider"],
        "llm_error": llm_out["error"],
        "grounding_check": grounding,
        "input_tokens": llm_out["input_tokens"],
        "output_tokens": llm_out["output_tokens"],
        "total_tokens": llm_out["total_tokens"],
        "estimated_cost_usd": llm_out["estimated_cost_usd"],
        "trace_steps": _append_trace(
            state,
            "finalize_with_llm",
            started,
            f"provider={llm_out['provider']}, tokens={llm_out['total_tokens']}, grounding_passed={grounding.get('passed')}",
        ),
    }


def step_limit_stop_node(state: AgentState) -> dict:
    db: Session = state["db"]
    conv: Conversation = state["conversation"]
    esc = create_escalation(
        db,
        category="chaos_recovery",
        severity="high",
        order_id=state.get("order_id"),
        conversation_id=conv.id,
        summary=f"Agent execution hit hard max_steps limit ({state.get('max_steps')}) and stopped safely.",
    )
    return {
        "status": "step_limit",
        "escalations": [
            *state.get("escalations", []),
            {"id": esc.id, "category": esc.category, "severity": esc.severity, "summary": esc.summary},
        ],
        "final_reply": (
            f"Stopped safely after reaching the maximum agent step limit ({state.get('max_steps')}). "
            f"Escalated for manual review as `{esc.id}`."
        ),
        "llm_provider": "deterministic_guardrail",
        "llm_error": None,
    }


def build_agent_graph():
    graph = StateGraph(AgentState)
    graph.add_node("parse_input", parse_input_node)
    graph.add_node("check_order", check_order_node)
    graph.add_node("retrieve_policies", retrieve_policies_node)
    graph.add_node("draft_response", draft_response_node)
    graph.add_node("finalize_with_llm", finalize_with_llm_node)
    graph.add_node("step_limit_stop", step_limit_stop_node)

    graph.set_entry_point("parse_input")
    graph.add_conditional_edges(
        "parse_input",
        _after_parse,
        {
            "check_order": "check_order",
            "retrieve_policies": "retrieve_policies",
            "step_limit_stop": "step_limit_stop",
        },
    )
    graph.add_conditional_edges(
        "check_order",
        _guard_route("retrieve_policies"),
        {
            "retrieve_policies": "retrieve_policies",
            "step_limit_stop": "step_limit_stop",
        },
    )
    graph.add_conditional_edges(
        "retrieve_policies",
        _guard_route("draft_response"),
        {
            "draft_response": "draft_response",
            "step_limit_stop": "step_limit_stop",
        },
    )
    graph.add_conditional_edges(
        "draft_response",
        _guard_route("finalize_with_llm"),
        {
            "finalize_with_llm": "finalize_with_llm",
            "step_limit_stop": "step_limit_stop",
        },
    )
    graph.add_edge("finalize_with_llm", END)
    graph.add_edge("step_limit_stop", END)
    return graph.compile()


agent_graph = build_agent_graph()


def run_agent_turn(
    db: Session,
    message: str,
    conversation_id: str | None = None,
    max_steps: int | None = None,
) -> dict:
    """Execute one bounded multi-turn LangGraph agent turn and persist messages."""
    conv = get_or_create_conversation(db, conversation_id=conversation_id)
    history = get_recent_history(db, conv.id, limit=8)
    append_message(db, conv, role="user", content=message)

    limit = settings.agent_max_steps if max_steps is None else max_steps
    limit = max(1, min(limit, 20))
    turn_started = time.perf_counter()

    result = agent_graph.invoke(
        {
            "db": db,
            "conversation": conv,
            "user_message": message,
            "history": history,
            "step_count": 0,
            "max_steps": limit,
            "trace_steps": [],
            "retrieved_chunks": [],
        },
        config={"recursion_limit": limit + 6},
    )
    total_latency_ms = round((time.perf_counter() - turn_started) * 1000, 2)

    metadata = {
        "status": result.get("status", "ok"),
        "active_order_id": conv.active_order_id,
        "citations": result.get("citations", []),
        "tool_calls": result.get("tool_calls", []),
        "escalations": result.get("escalations", []),
        "approval_request": result.get("approval_request"),
        "llm_provider": result.get("llm_provider", "deterministic_no_key"),
        "llm_error": result.get("llm_error"),
        "steps_used": result.get("step_count", 0),
        "max_steps": limit,
        "total_latency_ms": total_latency_ms,
        "trace_steps": result.get("trace_steps", []),
        "retrieved_chunks": result.get("retrieved_chunks", []),
        "grounding_check": result.get("grounding_check"),
        "input_tokens": result.get("input_tokens", 0),
        "output_tokens": result.get("output_tokens", 0),
        "total_tokens": result.get("total_tokens", 0),
        "estimated_cost_usd": result.get("estimated_cost_usd", 0.0),
        "eligibility": result.get("eligibility"),
        "policy_resolution": result.get("policy_resolution"),
    }
    append_message(db, conv, role="assistant", content=result["final_reply"], metadata=metadata)

    return {
        "conversation_id": conv.id,
        "reply": result["final_reply"],
        **metadata,
    }

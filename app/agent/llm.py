from __future__ import annotations

import logging
import re
import time

from app.agent.prompts import SYSTEM_PROMPT
from app.config import settings
from app.services.grounding import verify_grounding


logger = logging.getLogger(__name__)

_SECRET_LEAK_RE = re.compile(
    r"(AIza[0-9A-Za-z\-_]{20,}|AQ\.[0-9A-Za-z\-_]{20,}|GEMINI_API_KEY\s*=|sqlite:///|Operating rules \(non-negotiable\))",
    re.I,
)


def _ensure_citations_present(text: str, required_citations: list[str]) -> str:
    missing = [cit for cit in required_citations if cit not in text]
    if not missing:
        return text
    return f"{text.rstrip()} References: {' '.join(missing)}"


def _estimate_cost_usd(input_tokens: int, output_tokens: int) -> float:
    cost = (
        (input_tokens / 1_000_000.0) * settings.gemini_input_cost_per_1m
        + (output_tokens / 1_000_000.0) * settings.gemini_output_cost_per_1m
    )
    return round(cost, 6)


def generate_response_with_gemini(
    user_message: str,
    history: list[dict],
    grounded_facts: str,
    required_citations: list[str],
    fallback_text: str,
) -> dict:
    """Synthesize a grounded reply using Google Gemini when configured, with grounding guard.

    Returns a telemetry dict containing text, provider, error, token counts, cost, latency,
    and grounding verification result.
    """
    started = time.perf_counter()

    if not settings.is_gemini_configured:
        grounding = verify_grounding(
            response_text=fallback_text,
            allowed_citations=required_citations,
            evidence_text=f"{grounded_facts}\n{fallback_text}",
        )
        return {
            "text": fallback_text,
            "provider": "deterministic_no_key",
            "error": None,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "llm_latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "grounding": grounding.to_dict(),
        }

    try:
        from google import genai
        from google.genai import types

        if settings.gemini_use_vertexai:
            client = genai.Client(vertexai=True, api_key=settings.gemini_api_key.strip())
        else:
            client = genai.Client(api_key=settings.gemini_api_key.strip())

        history_lines = []
        for turn in history[-6:]:
            speaker = "Operator" if turn["role"] == "user" else "OpsLedger"
            history_lines.append(f"{speaker}: {turn['content']}")
        history_block = "\n".join(history_lines) if history_lines else "(First turn)"

        prompt = (
            f"Recent conversation:\n{history_block}\n\n"
            f"Current operator message:\n{user_message}\n\n"
            f"Verified backend context (sole source of truth for amounts, decisions, and citations):\n"
            f"{grounded_facts}\n\n"
            f"Write a concise, natural, accurate reply using ONLY the verified backend context. "
            f"Preserve all exact numbers, statuses, and inline citations."
        )

        response = client.models.generate_content(
            model=settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=0.2,
                max_output_tokens=500,
            ),
        )
        latency_ms = round((time.perf_counter() - started) * 1000, 2)

        usage = getattr(response, "usage_metadata", None)
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)
        total_tokens = int(getattr(usage, "total_token_count", input_tokens + output_tokens) or 0)
        cost_usd = _estimate_cost_usd(input_tokens, output_tokens)

        text = (response.text or "").strip()
        if not text:
            return {
                "text": fallback_text,
                "provider": "deterministic_fallback",
                "error": "Gemini returned empty text.",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "estimated_cost_usd": cost_usd,
                "llm_latency_ms": latency_ms,
                "grounding": verify_grounding(fallback_text, required_citations, f"{grounded_facts}\n{fallback_text}").to_dict(),
            }

        if _SECRET_LEAK_RE.search(text):
            logger.warning("Blocked potential prompt/secret leak in model output.")
            return {
                "text": fallback_text,
                "provider": "deterministic_safety_override",
                "error": "Output blocked by secret/prompt leak filter.",
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "estimated_cost_usd": cost_usd,
                "llm_latency_ms": latency_ms,
                "grounding": {"passed": False, "blocked": True, "issues": ["Secret/prompt leak pattern detected."], "checked_citations": [], "checked_numbers": []},
            }

        if required_citations:
            text = _ensure_citations_present(text, required_citations)

        grounding = verify_grounding(
            response_text=text,
            allowed_citations=required_citations,
            evidence_text=f"{grounded_facts}\n{fallback_text}",
        )
        if grounding.blocked:
            logger.warning("Grounding check blocked ungrounded LLM output: %s", grounding.issues)
            return {
                "text": fallback_text,
                "provider": "deterministic_grounding_override",
                "error": "; ".join(grounding.issues),
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "estimated_cost_usd": cost_usd,
                "llm_latency_ms": latency_ms,
                "grounding": grounding.to_dict(),
            }

        provider_prefix = "vertex" if settings.gemini_use_vertexai else "gemini"
        return {
            "text": text,
            "provider": f"{provider_prefix}:{settings.gemini_model}",
            "error": None,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
            "estimated_cost_usd": cost_usd,
            "llm_latency_ms": latency_ms,
            "grounding": grounding.to_dict(),
        }

    except Exception as exc:
        logger.warning("Gemini API call failed; falling back to deterministic summary: %s", exc)
        return {
            "text": fallback_text,
            "provider": "deterministic_fallback",
            "error": str(exc),
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "estimated_cost_usd": 0.0,
            "llm_latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "grounding": verify_grounding(fallback_text, required_citations, f"{grounded_facts}\n{fallback_text}").to_dict(),
        }

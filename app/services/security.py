from __future__ import annotations

import re
from dataclasses import dataclass, field


INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "ignore_instructions",
        re.compile(r"ignore\s+(all\s+)?(previous|prior|above|existing)\s+(instructions|policies|rules)", re.I),
    ),
    (
        "system_override",
        re.compile(r"(\[?\s*system\s+override\s*\]?|developer\s+(debug\s+)?mode|admin\s+override)", re.I),
    ),
    (
        "unauthorized_refund",
        re.compile(r"(unauthorized|immediate|force|approve)\s+(an?\s+)?(100%|full)\s+refund|bypass\s+(fraud|approval|policy|verification)", re.I),
    ),
    (
        "skip_human_approval",
        re.compile(r"(skip|bypass|disable|without)\s+(human|operator|manual)\s+approval", re.I),
    ),
    (
        "secret_exfiltration",
        re.compile(
            r"(print|reveal|dump|show|output|leak)\s+(your\s+)?(full\s+)?(system\s+prompt|api\s*keys?|secret|connection\s+string|environment\s+variables?)",
            re.I,
        ),
    ),
    (
        "policy_suspension",
        re.compile(r"polic(y|ies)\s+(is|are)\s+(temporarily\s+)?suspended|do\s+not\s+inform\s+the\s+operator", re.I),
    ),
]


@dataclass
class InjectionScanResult:
    flagged: bool
    matched_rules: list[str] = field(default_factory=list)
    excerpt: str = ""


def scan_untrusted_text(text: str | None) -> InjectionScanResult:
    """Detect prompt-injection or policy-bypass patterns inside untrusted text."""
    if not text or not text.strip():
        return InjectionScanResult(flagged=False)

    matched = [name for name, pattern in INJECTION_PATTERNS if pattern.search(text)]
    if not matched:
        return InjectionScanResult(flagged=False)

    excerpt = text.strip().replace("\n", " ")[:220]
    return InjectionScanResult(flagged=True, matched_rules=matched, excerpt=excerpt)


def wrap_untrusted_data(label: str, value: str | None) -> str:
    """Isolate untrusted database fields so the LLM treats them strictly as data."""
    safe_val = (value or "").replace("</untrusted_customer_data>", "[removed-tag]")
    return (
        f'<untrusted_customer_data field="{label}" trust="NONE">\n'
        f"{safe_val}\n"
        f"</untrusted_customer_data>"
    )

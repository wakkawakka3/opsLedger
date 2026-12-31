from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation


_CITATION_RE = re.compile(r"\[([\w.-]+\.md)\s*\|\s*(SEC-[\w.-]+)\]")
_MONEY_RE = re.compile(r"(?:\$|USD\s+)(\d+(?:,\d{3})*(?:\.\d{1,2})?)", re.I)
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def _norm_money(raw: str) -> str | None:
    try:
        val = Decimal(raw.replace(",", ""))
        return f"{val:.2f}"
    except (InvalidOperation, ValueError):
        return None


def _norm_percent(raw: str) -> str | None:
    try:
        val = Decimal(raw).normalize()
        return format(val, "f")
    except (InvalidOperation, ValueError):
        return None


@dataclass
class GroundingResult:
    passed: bool
    blocked: bool
    issues: list[str] = field(default_factory=list)
    checked_citations: list[str] = field(default_factory=list)
    checked_numbers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "blocked": self.blocked,
            "issues": self.issues,
            "checked_citations": self.checked_citations,
            "checked_numbers": self.checked_numbers,
        }


def verify_grounding(
    response_text: str,
    allowed_citations: list[str],
    evidence_text: str,
) -> GroundingResult:
    """Block any inline citation, dollar figure, or percentage absent from verified evidence."""
    issues: list[str] = []

    allowed_cit_set = {
        f"[{doc.strip()} | {sec.strip()}]"
        for c in allowed_citations
        for doc, sec in _CITATION_RE.findall(c)
    }
    found_cits = [f"[{doc} | {sec}]" for doc, sec in _CITATION_RE.findall(response_text)]
    for cit in found_cits:
        if cit not in allowed_cit_set:
            issues.append(f"Unverified citation blocked: {cit}")

    # Build normalized set of monetary amounts and percentages present in backend evidence.
    evidence_money = set()
    for raw in _MONEY_RE.findall(evidence_text):
        norm = _norm_money(raw)
        if norm:
            evidence_money.add(norm)
    # Also accept plain decimal numbers like "190.00" appearing in structured tool context.
    for raw in re.findall(r"\b(\d+\.\d{2})\b", evidence_text):
        norm = _norm_money(raw)
        if norm:
            evidence_money.add(norm)

    evidence_pcts = set()
    for raw in _PERCENT_RE.findall(evidence_text):
        norm = _norm_percent(raw)
        if norm:
            evidence_pcts.add(norm)

    checked_nums: list[str] = []
    for raw in _MONEY_RE.findall(response_text):
        norm = _norm_money(raw)
        if not norm:
            continue
        checked_nums.append(f"${norm}")
        if norm not in evidence_money:
            issues.append(f"Unverified monetary claim blocked: ${norm}")

    for raw in _PERCENT_RE.findall(response_text):
        norm = _norm_percent(raw)
        if not norm:
            continue
        checked_nums.append(f"{norm}%")
        if norm not in evidence_pcts:
            issues.append(f"Unverified percentage claim blocked: {norm}%")

    passed = len(issues) == 0
    return GroundingResult(
        passed=passed,
        blocked=not passed,
        issues=issues,
        checked_citations=list(dict.fromkeys(found_cits)),
        checked_numbers=list(dict.fromkeys(checked_nums)),
    )

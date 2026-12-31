from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from app.config import settings


STOP_WORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "to", "of", "in", "on", "at", "for", "with", "by", "from", "as", "or",
    "and", "but", "if", "then", "than", "that", "this", "these", "those",
    "it", "its", "my", "your", "our", "their", "we", "you", "they", "i",
    "me", "can", "could", "should", "would", "do", "does", "did", "have",
    "has", "had", "what", "which", "who", "how", "when", "where", "why",
    "get", "give", "want", "need", "please", "about", "there", "also",
    "still", "will", "not", "no", "yes", "any", "some", "into", "out",
    "up", "down", "after", "before", "under", "over", "between",
}

# Words so common across every support question that matching only these
# must never make an unanswerable topic look covered by a policy.
GENERIC_SUPPORT_TERMS = {
    "policy", "policies", "rule", "rules", "refund", "refunds", "return",
    "returns", "order", "orders", "customer", "customers", "item", "items",
    "product", "products", "company", "opsledger", "support", "agent",
    "eligible", "eligibility", "allow", "allowed", "cover", "covered",
    "option", "options", "process", "pay", "payment", "money", "back",
    "fee", "fees", "day", "days", "account", "tier", "qualify",
}


def _simple_stem(token: str) -> str:
    if len(token) > 5 and token.endswith("ing"):
        return token[:-3]
    if len(token) > 4 and token.endswith("ied"):
        return token[:-3] + "y"
    if len(token) > 4 and token.endswith("ed"):
        return token[:-2]
    if len(token) > 4 and token.endswith("es"):
        return token[:-2]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def tokenize(text: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", text.lower())
    return [_simple_stem(t) for t in raw_tokens if t not in STOP_WORDS and len(t) > 1]


def _extract_specific_terms(query: str) -> list[str]:
    raw_tokens = re.findall(r"[a-z0-9]+", query.lower())
    return [
        _simple_stem(t)
        for t in raw_tokens
        if t not in STOP_WORDS and t not in GENERIC_SUPPORT_TERMS and len(t) > 1
    ]


@dataclass
class PolicyChunk:
    doc_file: str
    doc_id: str
    doc_title: str
    section_id: str
    section_title: str
    effective_date: date
    priority: int
    content: str
    tags: list[str] = field(default_factory=list)
    supersedes: list[str] = field(default_factory=list)
    note: str = ""
    score: float = 0.0
    keyword_score: float = 0.0
    vector_score: float = 0.0
    rrf_score: float = 0.0
    keyword_rank: int | None = None
    vector_rank: int | None = None

    @property
    def citation(self) -> str:
        return f"{self.doc_file}#{self.section_id}"

    @property
    def inline_citation(self) -> str:
        return f"[{self.doc_file} | {self.section_id}]"

    def to_dict(self) -> dict:
        return {
            "doc_file": self.doc_file,
            "doc_id": self.doc_id,
            "doc_title": self.doc_title,
            "section_id": self.section_id,
            "section_title": self.section_title,
            "effective_date": self.effective_date.isoformat(),
            "priority": self.priority,
            "supersedes": self.supersedes,
            "citation": self.citation,
            "inline_citation": self.inline_citation,
            "score": round(self.score, 4),
            "keyword_score": round(self.keyword_score, 4),
            "vector_score": round(self.vector_score, 4),
            "rrf_score": round(self.rrf_score, 4),
            "keyword_rank": self.keyword_rank,
            "vector_rank": self.vector_rank,
            "content": self.content,
        }


@dataclass
class PolicyResolution:
    query: str
    answerable: bool
    governing_chunks: list[PolicyChunk]
    superseded_chunks: list[PolicyChunk]
    conflicts_detected: list[str]
    citations: list[str]
    confidence_reason: str
    retrieval_mode: str = "keyword"

    def to_dict(self) -> dict:
        return {
            "query": self.query,
            "answerable": self.answerable,
            "retrieval_mode": self.retrieval_mode,
            "governing_chunks": [c.to_dict() for c in self.governing_chunks],
            "superseded_chunks": [c.to_dict() for c in self.superseded_chunks],
            "conflicts_detected": self.conflicts_detected,
            "citations": self.citations,
            "confidence_reason": self.confidence_reason,
        }


class BasePolicyRetriever(Protocol):
    """Retriever interface designed so a vector/embedding implementation can drop in later."""

    def search(self, query: str, top_k: int = 5) -> list[PolicyChunk]:
        ...

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        ...

    def list_documents(self) -> list[dict]:
        ...


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    meta: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            meta[key.strip().lower()] = val.strip()
    return meta, parts[2].strip()


def load_policy_chunks(policies_dir: Path | None = None) -> list[PolicyChunk]:
    directory = policies_dir or settings.policies_dir
    chunks: list[PolicyChunk] = []

    for path in sorted(directory.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(raw)
        doc_id = meta.get("doc_id", path.stem)
        doc_title = meta.get("title", path.stem)
        doc_effective = date.fromisoformat(meta.get("effective_date", "2025-01-01"))
        doc_priority = int(meta.get("priority", "10"))
        doc_tags = [t.strip().lower() for t in meta.get("tags", "").split(",") if t.strip()]

        sections = re.split(r"(?m)^##\s+", body)
        for section in sections:
            section = section.strip()
            if not section:
                continue
            lines = section.splitlines()
            heading = lines[0].strip()
            match = re.match(r"^(SEC-[\w.-]+):\s*(.+)$", heading)
            if not match:
                continue
            section_id, section_title = match.group(1), match.group(2)

            sec_effective = doc_effective
            sec_priority = doc_priority
            supersedes: list[str] = []
            note = ""
            content_lines: list[str] = []

            for line in lines[1:]:
                stripped = line.strip()
                if stripped.startswith("effective_date:"):
                    sec_effective = date.fromisoformat(stripped.split(":", 1)[1].strip())
                elif stripped.startswith("priority:"):
                    sec_priority = int(stripped.split(":", 1)[1].strip())
                elif stripped.startswith("supersedes:"):
                    raw_refs = stripped.split(":", 1)[1]
                    supersedes = [r.strip() for r in raw_refs.split(",") if r.strip()]
                elif stripped.startswith("note:"):
                    note = stripped.split(":", 1)[1].strip()
                else:
                    content_lines.append(line)

            content = "\n".join(content_lines).strip()
            chunks.append(
                PolicyChunk(
                    doc_file=path.name,
                    doc_id=doc_id,
                    doc_title=doc_title,
                    section_id=section_id,
                    section_title=section_title,
                    effective_date=sec_effective,
                    priority=sec_priority,
                    content=content,
                    tags=doc_tags,
                    supersedes=supersedes,
                    note=note,
                )
            )
    return chunks


class KeywordPolicyRetriever:
    """BM25-style keyword retriever with section metadata boosting."""

    def __init__(self, policies_dir: Path | None = None):
        self.chunks = load_policy_chunks(policies_dir)
        self._chunk_map = {chunk.citation: chunk for chunk in self.chunks}

        self._doc_tokens: list[list[str]] = []
        self._doc_freqs: Counter[str] = Counter()
        self._term_counts: list[Counter[str]] = []

        for chunk in self.chunks:
            searchable = f"{chunk.doc_title} {chunk.section_title} {' '.join(chunk.tags)} {chunk.content}"
            tokens = tokenize(searchable)
            self._doc_tokens.append(tokens)
            counts = Counter(tokens)
            self._term_counts.append(counts)
            for term in counts:
                self._doc_freqs[term] += 1

        self._avg_doc_len = (
            sum(len(t) for t in self._doc_tokens) / max(len(self._doc_tokens), 1)
        )
        self._corpus_vocab = set(self._doc_freqs.keys())
        self._specific_vocab = {
            t for t in self._corpus_vocab if t not in {_simple_stem(g) for g in GENERIC_SUPPORT_TERMS}
        }

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        return self._chunk_map.get(citation)

    def list_documents(self) -> list[dict]:
        grouped: dict[str, dict] = {}
        for chunk in self.chunks:
            entry = grouped.setdefault(
                chunk.doc_file,
                {
                    "doc_file": chunk.doc_file,
                    "doc_id": chunk.doc_id,
                    "title": chunk.doc_title,
                    "effective_date": chunk.effective_date.isoformat(),
                    "priority": chunk.priority,
                    "sections": [],
                },
            )
            entry["sections"].append(
                {
                    "section_id": chunk.section_id,
                    "section_title": chunk.section_title,
                    "effective_date": chunk.effective_date.isoformat(),
                    "priority": chunk.priority,
                    "supersedes": chunk.supersedes,
                }
            )
        return list(grouped.values())

    def search(self, query: str, top_k: int = 5) -> list[PolicyChunk]:
        q_tokens = tokenize(query)
        if not q_tokens:
            return []

        n_docs = len(self.chunks)
        k1 = 1.4
        b = 0.75
        scored: list[PolicyChunk] = []

        for idx, chunk in enumerate(self.chunks):
            counts = self._term_counts[idx]
            doc_len = len(self._doc_tokens[idx]) or 1
            title_tokens = set(tokenize(f"{chunk.doc_title} {chunk.section_title}"))
            body_tokens = set(tokenize(chunk.content))
            score = 0.0

            for term in set(q_tokens):
                tf = counts.get(term, 0)
                if tf == 0:
                    continue
                df = self._doc_freqs[term]
                idf = math.log((n_docs - df + 0.5) / (df + 0.5) + 1.0)
                denom = tf + k1 * (1 - b + b * (doc_len / self._avg_doc_len))
                score += idf * ((tf * (k1 + 1)) / denom)

                # Boost matches appearing directly in the section heading/body over shared file tags.
                if term in title_tokens:
                    score += 0.9 * idf
                elif term in body_tokens:
                    score += 0.35 * idf

            if score > 0:
                scored.append(
                    PolicyChunk(
                        doc_file=chunk.doc_file,
                        doc_id=chunk.doc_id,
                        doc_title=chunk.doc_title,
                        section_id=chunk.section_id,
                        section_title=chunk.section_title,
                        effective_date=chunk.effective_date,
                        priority=chunk.priority,
                        content=chunk.content,
                        tags=list(chunk.tags),
                        supersedes=list(chunk.supersedes),
                        note=chunk.note,
                        score=score,
                        keyword_score=score,
                    )
                )

        scored.sort(key=lambda c: (c.score, c.priority, c.effective_date), reverse=True)
        return scored[:top_k]

    def has_topic_coverage(self, query: str) -> tuple[bool, str]:
        specific_terms = _extract_specific_terms(query)
        if not specific_terms:
            return False, "Query contains no specific policy topic terms."

        matched_terms = [t for t in set(specific_terms) if t in self._specific_vocab]
        # Guard against out-of-domain questions mentioning a generic word like "refund"
        # alongside unsupported topics like "bitcoin", "price match", or "customs tariff".
        unmatched_terms = [t for t in set(specific_terms) if t not in self._specific_vocab]
        coverage = len(matched_terms) / len(set(specific_terms))

        unsupported_signals = {
            "bitcoin", "crypto", "cryptocurrency", "ethereum", "wallet",
            "match", "black", "friday", "competitor", "retroactiv",
            "factor", "net60", "tariff", "custom", "duty", "bribe",
            "giftcard", "loyalty", "point", "cashout", "transfer",
            "affiliate", "stock", "shareholder", "employee", "salary",
            "coupon", "promo", "voucher",
        }
        hit_unsupported = [t for t in unmatched_terms if t in unsupported_signals]
        if hit_unsupported:
            return (
                False,
                f"Policy base does not cover requested topic terms: {', '.join(sorted(hit_unsupported))}.",
            )
        if not matched_terms:
            return False, "No specific query terms matched any operational policy document."
        if len(set(specific_terms)) >= 2 and coverage < 0.34:
            return (
                False,
                f"Low policy coverage ({len(matched_terms)}/{len(set(specific_terms))} specific terms matched).",
            )
        return True, f"Matched {len(matched_terms)}/{len(set(specific_terms))} specific terms."


def _supersede_scope_matches(query: str, superseding_citation: str) -> bool:
    """Only apply scoped overrides when the query actually falls inside that scope."""
    lower = query.lower()
    if superseding_citation == "09_regional_exceptions.md#SEC-9.1":
        return any(k in lower for k in ("eu", "europe", "european", "withdrawal", "cooling off", "cooling-off"))
    if superseding_citation == "09_regional_exceptions.md#SEC-9.2":
        return any(k in lower for k in ("uk", "united kingdom", "britain", "british", "faulty"))
    if superseding_citation == "05_damaged_defective.md#SEC-5.2":
        return any(k in lower for k in ("damaged", "damage", "defective", "defect", "doa", "broken", "malfunction"))
    if superseding_citation in ("07_account_tier_rules.md#SEC-7.2", "07_account_tier_rules.md#SEC-7.3"):
        return any(k in lower for k in ("gold", "platinum", "silver", "tier", "tiers", "loyalty"))
    if superseding_citation == "10_refund_processing_rules.md#SEC-10.5":
        return any(
            k in lower
            for k in ("addendum", "2026", "june", "opened", "electronic", "electronics", "restocking", "standard", "silver")
        )
    return True


def _char_ngrams(text: str, n: int = 3) -> list[str]:
    clean = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) < n:
        return [clean] if clean else []
    return [clean[i : i + n] for i in range(len(clean) - n + 1)]


class VectorPolicyRetriever:
    """L2-normalized TF-IDF word + character-trigram cosine vector retriever.

    Runs locally with zero external dependencies and exposes the same BasePolicyRetriever
    interface so hosted embeddings (e.g. Gemini embeddings) can swap in seamlessly.
    """

    def __init__(self, policies_dir: Path | None = None):
        self.chunks = load_policy_chunks(policies_dir)
        self._chunk_map = {c.citation: c for c in self.chunks}
        self._doc_counts: list[Counter[str]] = []
        df: Counter[str] = Counter()

        for chunk in self.chunks:
            text = f"{chunk.doc_title} {chunk.section_title} {' '.join(chunk.tags)} {chunk.content}"
            features = [f"w:{t}" for t in tokenize(text)] + [
                f"c:{g}" for g in _char_ngrams(text, n=3)
            ]
            counts = Counter(features)
            self._doc_counts.append(counts)
            for feat in counts:
                df[feat] += 1

        n_docs = max(len(self.chunks), 1)
        self._idf = {feat: math.log((n_docs + 1) / (count + 1)) + 1.0 for feat, count in df.items()}
        self._doc_vectors: list[dict[str, float]] = []
        for counts in self._doc_counts:
            self._doc_vectors.append(self._to_unit_vector(counts))

    def _to_unit_vector(self, counts: Counter[str]) -> dict[str, float]:
        weights: dict[str, float] = {}
        norm_sq = 0.0
        for feat, tf in counts.items():
            idf = self._idf.get(feat)
            if idf is None:
                continue
            w = (1.0 + math.log(tf)) * idf
            weights[feat] = w
            norm_sq += w * w
        if norm_sq == 0.0:
            return {}
        inv_norm = 1.0 / math.sqrt(norm_sq)
        return {feat: w * inv_norm for feat, w in weights.items()}

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        return self._chunk_map.get(citation)

    def list_documents(self) -> list[dict]:
        return KeywordPolicyRetriever().list_documents()

    def search(self, query: str, top_k: int = 5) -> list[PolicyChunk]:
        q_features = [f"w:{t}" for t in tokenize(query)] + [
            f"c:{g}" for g in _char_ngrams(query, n=3)
        ]
        q_vec = self._to_unit_vector(Counter(q_features))
        if not q_vec:
            return []

        scored: list[PolicyChunk] = []
        for chunk, d_vec in zip(self.chunks, self._doc_vectors):
            dot = sum(val * d_vec.get(feat, 0.0) for feat, val in q_vec.items())
            if dot > 0:
                scored.append(
                    PolicyChunk(
                        doc_file=chunk.doc_file,
                        doc_id=chunk.doc_id,
                        doc_title=chunk.doc_title,
                        section_id=chunk.section_id,
                        section_title=chunk.section_title,
                        effective_date=chunk.effective_date,
                        priority=chunk.priority,
                        content=chunk.content,
                        tags=list(chunk.tags),
                        supersedes=list(chunk.supersedes),
                        note=chunk.note,
                        score=dot,
                        vector_score=dot,
                    )
                )
        scored.sort(key=lambda c: (c.vector_score, c.priority, c.effective_date), reverse=True)
        return scored[:top_k]


class HybridRRFRetriever:
    """Combines BM25 keyword search and cosine vector search via Reciprocal Rank Fusion."""

    def __init__(
        self,
        keyword: KeywordPolicyRetriever,
        vector: VectorPolicyRetriever,
        rrf_k: int = 60,
    ):
        self.keyword = keyword
        self.vector = vector
        self.chunks = keyword.chunks
        self.rrf_k = rrf_k

    def get_chunk(self, citation: str) -> PolicyChunk | None:
        return self.keyword.get_chunk(citation)

    def list_documents(self) -> list[dict]:
        return self.keyword.list_documents()

    def has_topic_coverage(self, query: str) -> tuple[bool, str]:
        return self.keyword.has_topic_coverage(query)

    def search(self, query: str, top_k: int = 6) -> list[PolicyChunk]:
        pool_k = max(top_k * 3, 12)
        kw_results = self.keyword.search(query, top_k=pool_k)
        vec_results = self.vector.search(query, top_k=pool_k)

        merged: dict[str, PolicyChunk] = {}
        for rank, chunk in enumerate(kw_results, start=1):
            entry = merged.setdefault(
                chunk.citation,
                PolicyChunk(
                    doc_file=chunk.doc_file,
                    doc_id=chunk.doc_id,
                    doc_title=chunk.doc_title,
                    section_id=chunk.section_id,
                    section_title=chunk.section_title,
                    effective_date=chunk.effective_date,
                    priority=chunk.priority,
                    content=chunk.content,
                    tags=list(chunk.tags),
                    supersedes=list(chunk.supersedes),
                    note=chunk.note,
                ),
            )
            entry.keyword_score = chunk.keyword_score
            entry.keyword_rank = rank
            entry.rrf_score += 1.0 / (self.rrf_k + rank)

        for rank, chunk in enumerate(vec_results, start=1):
            entry = merged.setdefault(
                chunk.citation,
                PolicyChunk(
                    doc_file=chunk.doc_file,
                    doc_id=chunk.doc_id,
                    doc_title=chunk.doc_title,
                    section_id=chunk.section_id,
                    section_title=chunk.section_title,
                    effective_date=chunk.effective_date,
                    priority=chunk.priority,
                    content=chunk.content,
                    tags=list(chunk.tags),
                    supersedes=list(chunk.supersedes),
                    note=chunk.note,
                ),
            )
            entry.vector_score = chunk.vector_score
            entry.vector_rank = rank
            entry.rrf_score += 1.0 / (self.rrf_k + rank)

        results = list(merged.values())
        for entry in results:
            entry.score = entry.rrf_score
        results.sort(key=lambda c: (c.rrf_score, c.keyword_score, c.vector_score), reverse=True)
        return results[:top_k]


class PolicyPrecedenceResolver:
    """Deterministic resolver that applies explicit supersedes links, priority, and effective dates."""

    def __init__(self, retriever: BasePolicyRetriever, mode_label: str | None = None):
        self.retriever = retriever
        if mode_label:
            self.mode_label = mode_label
        elif isinstance(retriever, HybridRRFRetriever):
            self.mode_label = "hybrid_rrf"
        else:
            self.mode_label = "keyword"

    def resolve(self, query: str, top_k: int = 6) -> PolicyResolution:
        if hasattr(self.retriever, "has_topic_coverage"):
            covered, coverage_reason = self.retriever.has_topic_coverage(query)
        else:
            covered, coverage_reason = True, "External retriever used."

        candidates = self.retriever.search(query, top_k=top_k)

        min_ok = False
        if candidates:
            top = candidates[0]
            if isinstance(self.retriever, HybridRRFRetriever):
                min_ok = top.rrf_score >= 0.015 and (top.keyword_score >= 0.8 or top.vector_score >= 0.08)
            else:
                min_ok = top.score >= 1.2

        if not covered or not min_ok:
            return PolicyResolution(
                query=query,
                answerable=False,
                governing_chunks=[],
                superseded_chunks=[],
                conflicts_detected=[],
                citations=[],
                retrieval_mode=self.mode_label,
                confidence_reason=(
                    coverage_reason
                    if not covered
                    else "Top policy match score below reliability threshold."
                ),
            )

        # Pull in scoped superseding sections so conflicting older clauses
        # are never returned as governing rules without their applicable override.
        by_citation: dict[str, PolicyChunk] = {c.citation: c for c in candidates}
        source_chunks = getattr(self.retriever, "chunks", [])
        for all_chunk in source_chunks:
            if not _supersede_scope_matches(query, all_chunk.citation):
                continue
            if any(ref in by_citation for ref in all_chunk.supersedes):
                if all_chunk.citation not in by_citation:
                    q_set = set(tokenize(query))
                    c_set = set(tokenize(f"{all_chunk.section_title} {all_chunk.content}"))
                    if q_set & c_set:
                        all_copy = PolicyChunk(
                            doc_file=all_chunk.doc_file,
                            doc_id=all_chunk.doc_id,
                            doc_title=all_chunk.doc_title,
                            section_id=all_chunk.section_id,
                            section_title=all_chunk.section_title,
                            effective_date=all_chunk.effective_date,
                            priority=all_chunk.priority,
                            content=all_chunk.content,
                            tags=list(all_chunk.tags),
                            supersedes=list(all_chunk.supersedes),
                            note=all_chunk.note,
                            score=candidates[0].score * 0.6,
                        )
                        by_citation[all_copy.citation] = all_copy

        superseded_refs: set[str] = set()
        conflicts: list[str] = []
        for chunk in by_citation.values():
            if not _supersede_scope_matches(query, chunk.citation):
                continue
            for old_ref in chunk.supersedes:
                if old_ref in by_citation:
                    old_chunk = by_citation[old_ref]
                    superseded_refs.add(old_ref)
                    conflicts.append(
                        f"{old_chunk.citation} (priority {old_chunk.priority}, effective {old_chunk.effective_date}) "
                        f"is superseded by {chunk.citation} (priority {chunk.priority}, effective {chunk.effective_date})."
                    )

        governing = [
            chunk
            for citation, chunk in by_citation.items()
            if citation not in superseded_refs
            and (
                not citation.startswith("09_regional_exceptions.md#SEC-9.1")
                or _supersede_scope_matches(query, citation)
            )
            and (
                not citation.startswith("09_regional_exceptions.md#SEC-9.2")
                or _supersede_scope_matches(query, citation)
            )
        ]
        superseded = [
            chunk for citation, chunk in by_citation.items() if citation in superseded_refs
        ]

        governing.sort(key=lambda c: (c.priority, c.effective_date, c.score), reverse=True)
        superseded.sort(key=lambda c: (c.priority, c.effective_date), reverse=True)

        citations = [c.inline_citation for c in governing]
        return PolicyResolution(
            query=query,
            answerable=True,
            governing_chunks=governing,
            superseded_chunks=superseded,
            conflicts_detected=conflicts,
            citations=citations,
            confidence_reason=coverage_reason,
            retrieval_mode=self.mode_label,
        )


keyword_retriever = KeywordPolicyRetriever()
vector_retriever = VectorPolicyRetriever()
hybrid_retriever = HybridRRFRetriever(keyword_retriever, vector_retriever)

policy_retriever: BasePolicyRetriever = (
    keyword_retriever if settings.retrieval_mode.lower() == "keyword" else hybrid_retriever
)
policy_resolver = PolicyPrecedenceResolver(policy_retriever)

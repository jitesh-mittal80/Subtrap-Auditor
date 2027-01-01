"""Deterministic (no-LLM) quote verification, citation repair and Consumer Friction Score.

The verifier is the project's anti-hallucination guard: every ``verbatim_quote``
an LLM or rule produces must be found in the normalised source text, either as
an exact substring or via a ``rapidfuzz`` partial-ratio fallback (>= 92). Quotes
that only miss by an offset / whitespace shift are snapped to the true source
span; ``repair_quote`` performs the same snapping at a lower threshold for the
citation-repair step.
"""
import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional

from rapidfuzz import fuzz

FUZZY_THRESHOLD = 92.0
REPAIR_THRESHOLD = 80.0
MIN_QUOTE_CHARS = 12
SEVERITY_ORDER: dict[str, int] = {"High": 0, "Medium": 1, "Low": 2}

_TRANSLATE = str.maketrans(
    {
        "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
        "\u201c": '"', "\u201d": '"', "\u201e": '"',
        "\u2013": "-", "\u2014": "-", "\u2212": "-",
        "\u00a0": " ", "\u200b": "",
    }
)


def normalize_for_match(text: str) -> str:
    """Canonicalise text for comparison: NFKC, straight quotes/dashes, single spaces."""
    t = unicodedata.normalize("NFKC", text or "").translate(_TRANSLATE)
    return re.sub(r"\s+", " ", t).strip()


def canonical_text(text: str) -> str:
    """Stable canonical form used for content hashing: NFKC + casefold + single spaces."""
    t = unicodedata.normalize("NFKC", text or "").translate(_TRANSLATE)
    return re.sub(r"\s+", " ", t).strip().casefold()


def content_hash(text: str) -> str:
    """SHA-256 of the canonical text - the caching/dedup key for identical inputs."""
    return hashlib.sha256(canonical_text(text).encode("utf-8", "ignore")).hexdigest()


def _strip_wrapping_quotes(q: str) -> str:
    q = q.strip()
    pairs = [('"', '"'), ("'", "'")]
    for left, right in pairs:
        if len(q) >= 2 and q.startswith(left) and q.endswith(right):
            return q[1:-1].strip()
    return q


@dataclass
class QuoteCheck:
    """Result of verifying one quote."""

    ok: bool
    method: str  # "exact" | "fuzzy" | "none"
    score: float
    matched_text: Optional[str]
    reason: str = ""


def repair_quote(
    quote: str,
    source: str,
    *,
    threshold: float = REPAIR_THRESHOLD,
    source_is_normalized: bool = False,
) -> Optional[str]:
    """Deterministically relocate a shifted/whitespace-mangled quote in the source.

    Uses a lower fuzzy threshold than verification, so citations that failed the
    strict pass can still be snapped to the true contiguous source span. Returns
    the snapped span, or ``None`` when the quote is ungrounded (unrecoverable).
    """
    q = _strip_wrapping_quotes(normalize_for_match(quote))
    s = source if source_is_normalized else normalize_for_match(source)
    if len(q) < MIN_QUOTE_CHARS:
        return None
    idx = s.find(q)
    if idx >= 0:
        return s[idx : idx + len(q)]
    alignment = fuzz.partial_ratio_alignment(q.lower(), s.lower())
    if alignment is None or alignment.score < threshold:
        return None
    if len(s) != len(s.lower()):
        return None  # offsets are only trustworthy when lowercasing kept the length
    start, end = alignment.dest_start, alignment.dest_end
    while start > 0 and not s[start - 1].isspace():  # snap to whole words
        start -= 1
    while end < len(s) and not s[end].isspace():
        end += 1
    snapped = s[start:end].strip()
    return snapped if len(snapped) >= MIN_QUOTE_CHARS else None


def verify_quote(
    quote: str,
    source: str,
    *,
    threshold: float = FUZZY_THRESHOLD,
    min_len: int = MIN_QUOTE_CHARS,
    source_is_normalized: bool = False,
) -> QuoteCheck:
    """Verify that ``quote`` appears in ``source``.

    1. Exact substring match on normalised text -> score 100.
    2. Otherwise ``fuzz.partial_ratio`` >= ``threshold`` (case-insensitive).
    On success ``matched_text`` is the actual span from the source, so callers
    can snap a near-miss quote to the true verbatim text.
    """
    q = _strip_wrapping_quotes(normalize_for_match(quote))
    s = source if source_is_normalized else normalize_for_match(source)
    if not q:
        return QuoteCheck(False, "none", 0.0, None, "empty quote")
    if len(q) < min_len:
        return QuoteCheck(False, "none", 0.0, None, f"quote too short to verify reliably ({len(q)} < {min_len} chars)")

    idx = s.find(q)
    if idx >= 0:
        return QuoteCheck(True, "exact", 100.0, s[idx : idx + len(q)])

    q_low, s_low = q.lower(), s.lower()
    alignment = fuzz.partial_ratio_alignment(q_low, s_low)
    score = float(alignment.score) if alignment else 0.0
    if alignment and score >= threshold:
        matched = None
        if len(s_low) == len(s):  # offsets are only trustworthy when lowercasing kept the length
            start, end = alignment.dest_start, alignment.dest_end
            while start > 0 and not s[start - 1].isspace():  # snap to whole words
                start -= 1
            while end < len(s) and not s[end].isspace():
                end += 1
            matched = s[start:end].strip()
        return QuoteCheck(True, "fuzzy", round(score, 1), matched)
    return QuoteCheck(
        False, "none", round(score, 1), None,
        f"quote not found in source (best fuzzy match {score:.1f}% < {threshold:.0f}% threshold)",
    )


def verify_findings(
    findings: list[dict[str, Any]], source: str, *, threshold: float = FUZZY_THRESHOLD
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split findings into ``(verified, rejected)``.

    Verified findings gain ``verification`` ({"method"}) plus a deterministic
    ``start_offset`` into the normalised source; a fuzzy match snaps
    ``verbatim_quote`` to the true source span (the original wording is kept as
    ``original_quote``). Rejected entries look like ``{"finding": {...}, "reason": str}``
    and are handed to the citation-repair step.
    """
    norm_source = normalize_for_match(source)
    verified: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for f in findings:
        check = verify_quote(
            f.get("verbatim_quote", ""), norm_source, threshold=threshold, source_is_normalized=True
        )
        if check.ok:
            vf = dict(f)
            vf["original_quote"] = f.get("verbatim_quote", "")
            if check.matched_text:
                vf["verbatim_quote"] = check.matched_text
            vf["verification"] = {"method": check.method, "score": check.score}
            vf["start_offset"] = norm_source.find(normalize_for_match(vf["verbatim_quote"]))
            verified.append(vf)
        else:
            rejected.append({"finding": dict(f), "reason": check.reason})
    return verified, rejected


# --------------------------------------------------------------------------- #
# Consumer Friction Score
# --------------------------------------------------------------------------- #

SEVERITY_WEIGHTS: dict[str, float] = {"High": 25.0, "Medium": 12.0, "Low": 5.0}
SCORE_SATURATION = 60.0  # raw points at which the score reaches ~63/100
GRADE_BANDS: list[tuple[int, str]] = [(14, "A"), (29, "B"), (49, "C"), (69, "D")]


def grade_for_score(score: int) -> str:
    """Map a 0-100 friction score to a letter grade (A best, F worst)."""
    for upper, grade in GRADE_BANDS:
        if score <= upper:
            return grade
    return "F"


def compute_friction_score(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically compute the Consumer Friction Score from verified findings.

    ``raw = sum(severity_weight * clamp(confidence, 0.5, 1.0))`` then a
    saturating transform ``100 * (1 - exp(-raw / 60))`` keeps the score in
    [0, 100] with diminishing returns for piling on findings.
    """
    raw = 0.0
    severity = {"High": 0, "Medium": 0, "Low": 0}
    categories: dict[str, int] = {}
    for f in findings:
        sev = f.get("severity", "Low")
        sev = sev if sev in SEVERITY_WEIGHTS else "Low"
        try:
            conf = float(f.get("confidence", 0.8))
        except (TypeError, ValueError):
            conf = 0.8
        conf = min(1.0, max(0.5, conf))
        raw += SEVERITY_WEIGHTS[sev] * conf
        severity[sev] += 1
        cat = f.get("category", "Misdirection")
        categories[cat] = categories.get(cat, 0) + 1
    score = int(round(100 * (1 - math.exp(-raw / SCORE_SATURATION))))
    score = max(0, min(100, score))
    return {
        "score": score,
        "grade": grade_for_score(score),
        "raw_points": round(raw, 2),
        "severity_breakdown": severity,
        "category_breakdown": categories,
    }

"""LangGraph state machine for SubTrap Auditor.

Graph::

    START -> ingest_parser -> audit_planner -> clause_investigator -> quote_verifier
                 |                                                    |      ^
              (error)->END                  (rejected & retries<2)     v      |
                                                                 citation_repair
             quote_verifier --(otherwise)--> risk_scorer -> human_approval_gate
                                                   (interrupt)  |
                         (user approved) action_drafter -> END <-+ (declined / nothing to act on)

The LLM is injected through the tiny ``LLMClient`` protocol, so production uses
``GeminiClient`` (``langchain-google-genai``) while tests inject a scripted fake.
"""
import logging
import os
import random
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional, Protocol, Type, TypeVar

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from pydantic import BaseModel

from .parser import (
    chunk_sections,
    detect_html,
    empty_signals,
    normalize_text,
    parse_html,
    split_sections,
    summarize_signals,
)
from .state import (
    ACTION_TYPES,
    MAX_RETRIES,
    TAXONOMY,
    AuditPlan,
    AuditState,
    DraftedNotice,
    FindingsResult,
    RepairResult,
)
from .verifier import compute_friction_score, normalize_for_match, verify_findings

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.6-flash"
DEFAULT_FALLBACK_MODEL = "gemini-3.5-flash-lite"
AVAILABLE_MODELS = ("gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite")
MAX_INPUT_CHARS = 120_000
CHUNK_CHARS = 12_000
MAX_FINDINGS_PER_CHUNK = 12
RECURSION_LIMIT = 40

T = TypeVar("T", bound=BaseModel)

# --------------------------------------------------------------------------- #
# LLM abstraction
# --------------------------------------------------------------------------- #


class LLMError(RuntimeError):
    """Raised when the LLM call fails or returns unusable output."""


class LLMClient(Protocol):
    """Minimal interface the graph needs from an LLM."""

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        """Return an instance of ``schema`` generated from the prompts."""
        ...


class EmptyResponseError(LLMError):
    """The model returned no structured output (treated as transient)."""


_TRANSIENT_RE = re.compile(
    r"\b(?:503|429)\b|unavailable|resource[_ ]exhausted|too many requests|rate[ -]?limit|overloaded|quota",
    re.IGNORECASE,
)
_TRANSIENT_CLASS_NAMES = {"OutputParserException", "ValidationError", "ServiceUnavailable", "ResourceExhausted", "TooManyRequests"}


def is_transient_error(exc: BaseException) -> bool:
    """True for errors worth retrying: 503 UNAVAILABLE, 429 / RESOURCE_EXHAUSTED, timeouts,
    empty or unparseable structured output."""
    if isinstance(exc, (EmptyResponseError, TimeoutError, ConnectionError)):
        return True
    if type(exc).__name__ in _TRANSIENT_CLASS_NAMES:
        return True
    for attr in ("code", "status_code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and value in (429, 503):
            return True
    return bool(_TRANSIENT_RE.search(f"{exc} {exc.__cause__ or ''}"))


def backoff_delay(attempt: int, base: float = 1.0, cap: float = 8.0, rng: Callable[[], float] = random.random) -> float:
    """Exponential backoff (base * 2^(attempt-1), capped) with +/-25% jitter."""
    return min(cap, base * (2 ** (attempt - 1))) * (0.75 + 0.5 * rng())


def gemini_chat_kwargs(model: str, api_key: str, timeout: float = 90.0) -> dict[str, Any]:
    """Constructor kwargs for ``ChatGoogleGenerativeAI``.

    Deliberately NO ``temperature`` / ``top_p`` / ``top_k``: Gemini 3.x models
    manage sampling themselves and those parameters are deprecated. Retries are
    handled by ``GeminiClient`` (so the client-side retry count is kept at 1).
    """
    return {"model": model, "google_api_key": api_key, "max_retries": 1, "timeout": timeout}


class GeminiClient:
    """``LLMClient`` backed by ``ChatGoogleGenerativeAI.with_structured_output``.

    Resilience: each model gets ``max_attempts`` tries with short exponential
    backoff on transient errors (503 / 429 / timeouts / empty output). If the
    primary model stays unavailable, the call is repeated on ``fallback_model``
    (env ``GEMINI_FALLBACK_MODEL``, default ``gemini-3.5-flash-lite``; set it to an
    empty string to disable). Non-transient errors fail fast.
    """

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        *,
        fallback_model: Optional[str] = None,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        timeout: float = 90.0,
        sleep: Callable[[float], None] = time.sleep,
        chat_factory: Optional[Callable[[str], Any]] = None,
    ) -> None:
        if not api_key:
            raise LLMError("A Gemini API key is required.")
        if fallback_model is None:
            fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL)
        self.model = model
        self.fallback_model = fallback_model if fallback_model and fallback_model != model else None
        self.max_attempts = max(1, max_attempts)
        self.backoff_base = backoff_base
        self.timeout = timeout
        self.last_model_used: Optional[str] = None
        self._api_key = api_key
        self._sleep = sleep
        self._chat_factory = chat_factory or self._default_chat

    def _default_chat(self, model: str) -> Any:
        from langchain_google_genai import ChatGoogleGenerativeAI  # lazy: keeps tests offline

        return ChatGoogleGenerativeAI(**gemini_chat_kwargs(model, self._api_key, self.timeout))

    def _call(self, model: str, schema: Type[T], system: str, user: str) -> T:
        from langchain_core.messages import HumanMessage, SystemMessage

        chat = self._chat_factory(model)
        result = chat.with_structured_output(schema).invoke(
            [SystemMessage(content=system), HumanMessage(content=user)]
        )
        if isinstance(result, dict):
            result = schema.model_validate(result)
        if result is None:
            raise EmptyResponseError(f"Gemini returned no structured output ({model}).")
        return result

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        models = [self.model] + ([self.fallback_model] if self.fallback_model else [])
        last_exc: Optional[BaseException] = None
        for idx, model in enumerate(models):
            for attempt in range(1, self.max_attempts + 1):
                try:
                    result = self._call(model, schema, system, user)
                except Exception as exc:
                    last_exc = exc
                    if not is_transient_error(exc):
                        raise LLMError(f"Gemini call failed ({model}): {exc}") from exc
                    logger.warning("Transient Gemini error on %s (attempt %d/%d): %s", model, attempt, self.max_attempts, exc)
                    if attempt < self.max_attempts:
                        self._sleep(backoff_delay(attempt, self.backoff_base))
                    continue
                self.last_model_used = model
                if idx:
                    logger.warning("Primary model %s unavailable; answered by fallback %s", self.model, model)
                return result
        raise LLMError(
            f"Gemini is temporarily unavailable or rate-limited (tried {', '.join(models)}, "
            f"{self.max_attempts} attempts each). Last error: {last_exc}"
        ) from last_exc


# --------------------------------------------------------------------------- #
# Prompts
# --------------------------------------------------------------------------- #

_TAXONOMY_TEXT = "\n".join(f"- {name}: {desc}" for name, desc in TAXONOMY.items())

DEFAULT_CHECKS: list[dict[str, Any]] = [
    {"name": "Auto-Renewal & Forced Continuity", "focus": "Trials or terms that silently convert to paid, auto-renewing plans.", "priority": 1},
    {"name": "Cancellation Friction / Roach Motel", "focus": "Cancellation methods, notice periods and steps versus sign-up effort.", "priority": 2},
    {"name": "Hidden Fees & Post-Trial Price Hikes", "focus": "Fees, surcharges, non-refundable charges and price increases.", "priority": 3},
    {"name": "Confirmshaming & Pre-Selected Add-ons", "focus": "Guilt-tripping decline text and pre-checked paid extras or consents.", "priority": 4},
    {"name": "Arbitration & Data Resale", "focus": "Forced arbitration, class-action waivers and sale/sharing of personal data.", "priority": 5},
    {"name": "Misdirection & Obscured Disclosures", "focus": "Material terms hidden in tiny, low-contrast or hidden text.", "priority": 6},
]

PLANNER_SYSTEM = f"""You are the planning module of a consumer-protection auditor.
Given a summary of a Terms of Service / pricing / checkout document, propose 4 to 6
targeted audit checks tailored to what is actually in THIS document, ordered by
priority (1 = most important). Use this dark-pattern taxonomy as guidance:
{_TAXONOMY_TEXT}
Each check needs a short name and a one-sentence focus. Do not invent facts."""

INVESTIGATOR_SYSTEM = f"""You are a meticulous consumer-protection auditor detecting dark patterns and
subscription traps. Work ONLY from the supplied document and DOM signals.

Taxonomy (use these exact category names):
{_TAXONOMY_TEXT}

Rules:
1. Report only real, material issues grounded in the text. If the document is fair and
   transparent, return an EMPTY findings list. Do not manufacture problems.
2. `verbatim_quote` MUST be copied EXACTLY (character for character) from the document:
   one contiguous passage, at most ~300 characters, no paraphrasing, no ellipses, no
   merging separate sentences. Do not include the leading [x]/[ ] markers unless needed.
3. For findings backed by DOM signals (pre-checked boxes, hidden/tiny/low-contrast text,
   hidden inputs, confirmshaming buttons) quote the visible label/sentence text from the
   document and describe the signal in `dom_evidence`. Otherwise leave `dom_evidence` null.
4. severity: High = likely financial harm or rights waiver; Medium = significant friction;
   Low = minor/ambiguous. confidence is 0.0-1.0.
5. Give ids F1, F2, ... Return at most {MAX_FINDINGS_PER_CHUNK} findings, most important first."""

REPAIR_SYSTEM = """You repair citations for a consumer-protection auditor. Each finding below
was rejected because its `verbatim_quote` could not be found in the source document.
For each finding: if the document really contains supporting text, return action="repair"
and the EXACT contiguous passage copied character-for-character from the document. If the
document does not substantiate the finding, return action="drop". Never paraphrase and never
invent text. Return one decision per finding id."""

_LEGAL_GUIDE: dict[str, str] = {
    ACTION_TYPES[0]: (
        "Write a firm but polite cancellation-and-refund demand email to the company. Demand: "
        "(1) immediate cancellation, (2) refund of charges incurred through the problematic practices, "
        "(3) written confirmation within 14 days. Where relevant you may cite ONLY: FTC Act Section 5 "
        "(15 U.S.C. § 45); the Restore Online Shoppers' Confidence Act (ROSCA, 15 U.S.C. §§ 8401-8405); "
        "state automatic-renewal laws such as California Bus. & Prof. Code §§ 17600-17606; EU Consumer "
        "Rights Directive 2011/83/EU. Phrase applicability conditionally ('to the extent applicable'). "
        "Do NOT cite the FTC 'Click-to-Cancel' rule."
    ),
    ACTION_TYPES[1]: (
        "Write a data opt-out / deletion notice. Invoke, conditionally on the sender's jurisdiction, ONLY: "
        "GDPR Art. 7(3) (withdraw consent), Art. 15 (access), Art. 17 (erasure), Art. 21 (object), with the "
        "one-month response period under Art. 12(3); and CCPA/CPRA Cal. Civ. Code § 1798.105 (delete) and "
        "§ 1798.120 (opt out of sale/sharing), with the 45-day response period under § 1798.130. Demand "
        "that the company stop selling/sharing the data and confirm in writing."
    ),
    ACTION_TYPES[2]: (
        "Write a concise regulatory complaint summary suitable for a consumer protection regulator (e.g. a "
        "U.S. state attorney general, the FTC via ReportFraud.ftc.gov, or an EU consumer authority). Structure: "
        "who/what is complained about, numbered practices with exact quotes, why each is a dark pattern, "
        "requested action. You may cite ONLY: FTC Act Section 5, ROSCA (15 U.S.C. §§ 8401-8405), state "
        "unfair/deceptive practices statutes generally, EU Unfair Commercial Practices Directive 2005/29/EC, "
        "and Digital Services Act Art. 25 (for online platforms)."
    ),
}

DRAFTER_SYSTEM = """You draft ready-to-send consumer notices. Be crisp, factual and professional.
Hard rules:
- Quote each provided verified quote EXACTLY, inside quotation marks, and tie each to the complaint.
- Use ONLY the facts and quotes provided. Never invent account numbers, dates, amounts or events;
  use bracketed placeholders like [YOUR NAME], [ACCOUNT EMAIL], [DATE] for unknown details.
- Use hedged legal language ('appears to', 'to the extent applicable'); do not state legal conclusions as certain.
- Cite ONLY the statutes allowed in the task instructions. Do not invent citations.
- Return a short subject line and the full body."""

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _event(node: str, detail: str, **extra: Any) -> dict[str, Any]:
    """Build a trace event."""
    return {"node": node, "detail": detail, "ts": round(time.time(), 3), **extra}


def _finalize_checks(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dedupe, order, pad to >= 4 and clamp to <= 6 checks; renumber priorities."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for c in sorted(checks, key=lambda c: c.get("priority", 99)):
        key = str(c.get("name", "")).strip().lower()
        if key and key not in seen:
            seen.add(key)
            out.append({"name": c["name"].strip(), "focus": str(c.get("focus", "")).strip(), "priority": 0})
    for d in DEFAULT_CHECKS:
        if len(out) >= 4:
            break
        if d["name"].lower() not in seen:
            seen.add(d["name"].lower())
            out.append(dict(d))
    out = out[:6]
    for i, c in enumerate(out, start=1):
        c["priority"] = i
    return out


def _clamp_conf(value: Any) -> float:
    try:
        return min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        return 0.5


# --------------------------------------------------------------------------- #
# Nodes
# --------------------------------------------------------------------------- #


def ingest_parser(state: AuditState) -> dict[str, Any]:
    """Detect HTML vs text; extract clean text, sections and deterministic DOM signals."""
    raw = state.get("raw_input") or ""
    if not raw.strip():
        return {"error": "Input is empty.", "trace": [_event("ingest_parser", "Rejected: empty input", level="error")]}
    truncated = len(raw) > MAX_INPUT_CHARS
    raw = raw[:MAX_INPUT_CHARS]

    is_html = detect_html(raw)
    if is_html:
        clean, signals = parse_html(raw)
    else:
        clean, signals = normalize_text(raw), empty_signals()
    if not clean:
        return {"error": "No readable text could be extracted.", "trace": [_event("ingest_parser", "Rejected: no readable text", level="error")]}

    sections = split_sections(clean)
    detail = f"{'HTML' if is_html else 'Plain text'} detected · {len(clean):,} chars · {len(sections)} sections"
    if is_html:
        detail += f" · {signals.flag_count()} DOM red flags"
    if truncated:
        detail += f" · input truncated to {MAX_INPUT_CHARS:,} chars"
    return {
        "is_html": is_html,
        "clean_text": clean,
        "sections": sections,
        "dom_signals": signals.to_dict(),
        "retry_count": 0,
        "error": None,
        "trace": [_event("ingest_parser", detail)],
    }


def audit_planner(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """(Gemini) Produce 4-6 prioritised, document-specific audit checks."""
    clean = state["clean_text"]
    titles = [s["title"] for s in state.get("sections", [])][:40]
    user = (
        f"Document length: {len(clean):,} characters. Input type: {'HTML' if state.get('is_html') else 'plain text'}.\n"
        f"Section titles: {titles}\n\nDOM signals:\n{summarize_signals(state.get('dom_signals', {}))}\n\n"
        f"Document excerpt (first 3000 chars):\n{clean[:3000]}"
    )
    source = "gemini"
    try:
        plan = llm.structured(AuditPlan, PLANNER_SYSTEM, user)
        checks = [c.model_dump() for c in plan.checks]
    except LLMError as exc:  # degrade gracefully to the canonical checklist
        logger.warning("Planner failed, using default checks: %s", exc)
        checks, source = [], f"fallback defaults ({exc})"
    checks = _finalize_checks(checks)
    return {
        "audit_plan": checks,
        "trace": [_event("audit_planner", f"{len(checks)} checks planned [{source}]: " + "; ".join(c["name"] for c in checks))],
    }


def clause_investigator(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """(Gemini) Evaluate text + DOM signals against the dark-pattern taxonomy."""
    clean = state["clean_text"]
    chunks = chunk_sections(clean, state.get("sections", []), CHUNK_CHARS)
    plan_txt = "\n".join(f"{c['priority']}. {c['name']}: {c['focus']}" for c in state.get("audit_plan", []))
    signals_txt = summarize_signals(state.get("dom_signals", {}))

    collected: list[dict[str, Any]] = []
    seen_quotes: set[str] = set()
    for i, chunk in enumerate(chunks, start=1):
        user = (
            f"AUDIT PLAN:\n{plan_txt}\n\nDOM SIGNALS (whole document):\n{signals_txt}\n\n"
            f"DOCUMENT (part {i} of {len(chunks)}):\n<<<DOC\n{chunk}\nDOC>>>"
        )
        result = llm.structured(FindingsResult, INVESTIGATOR_SYSTEM, user)
        for f in result.findings:
            d = f.model_dump()
            key = normalize_for_match(d["verbatim_quote"]).lower()
            if key in seen_quotes:
                continue
            seen_quotes.add(key)
            d["confidence"] = _clamp_conf(d.get("confidence"))
            d["verbatim_quote"] = d["verbatim_quote"].strip()
            collected.append(d)
    for n, d in enumerate(collected, start=1):  # ids must be unique across chunks
        d["id"] = f"F{n}"
    return {
        "findings": collected,
        "trace": [_event("clause_investigator", f"{len(collected)} candidate findings from {len(chunks)} chunk(s)")],
    }


def quote_verifier(state: AuditState) -> dict[str, Any]:
    """(Deterministic) Verify every quote against the source; split verified / rejected.

    Also records which previously-rejected claims have now been *repaired*
    (``repaired_findings``) and flags them with ``repaired=True``.
    """
    pending = state.get("findings", [])
    verified, rejected = verify_findings(pending, state["clean_text"])
    attempt = state.get("retry_count", 0)

    last_rejection = {e["id"]: e for e in state.get("rejection_log", [])}  # chronological -> latest wins
    already_verified = {f["id"] for f in state.get("verified_findings", [])}
    repaired: list[dict[str, Any]] = []
    for vf in verified:
        prior = last_rejection.get(vf["id"])
        if prior and vf["id"] not in already_verified:
            vf["repaired"] = True
            repaired.append(
                {
                    "id": vf["id"],
                    "title": vf.get("title"),
                    "category": vf.get("category"),
                    "rejected_quote": prior.get("quote"),
                    "repaired_quote": vf["verbatim_quote"],
                    "attempt": attempt,
                }
            )

    log = [
        {
            "id": r["finding"].get("id"),
            "title": r["finding"].get("title"),
            "category": r["finding"].get("category"),
            "quote": r["finding"].get("verbatim_quote"),
            "reason": r["reason"],
            "score": r["score"],
            "attempt": attempt,
        }
        for r in rejected
    ]
    total_verified = len({*already_verified, *(f["id"] for f in verified)})
    detail = f"{len(verified)} verified / {len(rejected)} rejected (pass {attempt + 1}; {total_verified} verified in total)"
    if repaired:
        detail += f" · {len(repaired)} repaired"
    return {
        "verified_findings": verified,
        "rejected_findings": rejected,
        "rejection_log": log,
        "repaired_findings": repaired,
        "findings": [],
        "trace": [_event("quote_verifier", detail, verified=len(verified), rejected=len(rejected), repaired=len(repaired), attempt=attempt)],
    }


def should_retry_extraction(state: AuditState) -> str:
    """Conditional edge: repair citations if any failed and retries remain."""
    if state.get("rejected_findings") and state.get("retry_count", 0) < MAX_RETRIES:
        return "citation_repair"
    return "risk_scorer"


def _drop_entry(finding: dict[str, Any], attempt: int, reason: str) -> dict[str, Any]:
    return {"id": finding["id"], "title": finding.get("title"), "attempt": attempt, "reason": reason}


def citation_repair(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """(Gemini) Re-locate the true quote for rejected findings or drop them.

    Bounded by ``MAX_RETRIES``: the router never sends more than that many
    passes, and this node re-checks the cap defensively. A failing repair call
    degrades to "drop" rather than aborting the audit.
    """
    rejected = state.get("rejected_findings", [])
    attempt = state.get("retry_count", 0) + 1
    if attempt > MAX_RETRIES:  # defensive: should be unreachable via should_retry_extraction
        return {
            "findings": [],
            "dropped_findings": [_drop_entry(r["finding"], attempt, "Repair budget exhausted.") for r in rejected],
            "retry_count": MAX_RETRIES,
            "trace": [_event("citation_repair", f"Repair cap ({MAX_RETRIES}) reached; {len(rejected)} claim(s) dropped", level="retry", attempt=MAX_RETRIES)],
        }

    listing = "\n\n".join(
        f"id: {r['finding']['id']}\ncategory: {r['finding'].get('category')}\ntitle: {r['finding'].get('title')}\n"
        f"explanation: {r['finding'].get('explanation')}\nfailed quote: {r['finding'].get('verbatim_quote')!r}\n"
        f"failure reason: {r['reason']}"
        for r in rejected
    )
    user = f"REJECTED FINDINGS:\n{listing}\n\nSOURCE DOCUMENT:\n<<<DOC\n{state['clean_text']}\nDOC>>>"
    failure: Optional[str] = None
    decisions: dict[str, Any] = {}
    try:
        decisions = {d.id: d for d in llm.structured(RepairResult, REPAIR_SYSTEM, user).decisions}
    except LLMError as exc:
        failure = f"Repair call failed: {exc}"
        logger.warning("citation_repair LLM call failed: %s", exc)

    repaired: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for r in rejected:  # decisions for unknown ids are ignored
        f = r["finding"]
        d = decisions.get(f["id"])
        if d and d.action == "repair" and (d.verbatim_quote or "").strip():
            repaired.append({**f, "verbatim_quote": d.verbatim_quote.strip()})
        else:
            reason = failure or (d.reason if d and d.reason else "Model could not substantiate this finding from the source.")
            dropped.append(_drop_entry(f, attempt, reason))
    detail = f"Retry loop #{attempt}/{MAX_RETRIES}: {len(repaired)} citation(s) re-submitted, {len(dropped)} unsubstantiated finding(s) dropped"
    if failure:
        detail += " (repair call failed)"
    return {
        "findings": repaired,
        "dropped_findings": dropped,
        "retry_count": attempt,
        "trace": [_event("citation_repair", detail, level="retry", attempt=attempt)],
    }


def risk_scorer(state: AuditState) -> dict[str, Any]:
    """(Deterministic) Weighted Consumer Friction Score (0-100) and A-F grade."""
    report = compute_friction_score(state.get("verified_findings", []))
    return {
        "friction_score": report["score"],
        "risk_grade": report["grade"],
        "severity_breakdown": report["severity_breakdown"],
        "category_breakdown": report["category_breakdown"],
        "trace": [_event("risk_scorer", f"Friction Score {report['score']}/100 · Grade {report['grade']}")],
    }


def _normalize_decision(decision: Any, verified: list[dict[str, Any]]) -> dict[str, Any]:
    """Validate the human's resume payload against the verified findings."""
    valid_ids = [f["id"] for f in verified]
    if not isinstance(decision, dict):
        return {"cancelled": True, "reason": "Malformed approval payload.", "selected_ids": []}
    selected = [i for i in decision.get("selected_ids", []) if i in valid_ids]
    action = decision.get("action_type")
    if decision.get("cancelled") or not selected:
        return {"cancelled": True, "reason": "User declined or selected nothing.", "selected_ids": []}
    if action not in ACTION_TYPES:
        return {"cancelled": True, "reason": f"Unknown action type: {action!r}", "selected_ids": []}
    return {
        "cancelled": False,
        "selected_ids": selected,
        "action_type": action,
        "sender_name": str(decision.get("sender_name") or "")[:120],
        "company_name": str(decision.get("company_name") or "")[:120],
    }


def human_approval_gate(state: AuditState) -> dict[str, Any]:
    """Pause with ``interrupt()`` and wait for the user's selection + action type.

    Resume value (via ``Command(resume=...)``)::

        {"selected_ids": ["F1", ...], "action_type": "<one of ACTION_TYPES>",
         "sender_name": "...", "company_name": "...", "cancelled": False}
    """
    verified = state.get("verified_findings", [])
    if not verified:
        return {
            "approval": {"cancelled": True, "reason": "No verified findings to act on.", "selected_ids": []},
            "trace": [_event("human_approval_gate", "Skipped: no verified findings")],
        }
    decision = interrupt(
        {
            "type": "approval_request",
            "friction_score": state.get("friction_score", 0),
            "risk_grade": state.get("risk_grade", "A"),
            "verified_findings": verified,
            "action_types": list(ACTION_TYPES),
        }
    )
    approval = _normalize_decision(decision, verified)
    detail = (
        "Human declined / selected nothing"
        if approval["cancelled"]
        else f"Human approved {len(approval['selected_ids'])} finding(s) → {approval['action_type']}"
    )
    return {"approval": approval, "trace": [_event("human_approval_gate", detail)]}


def route_after_ingest(state: AuditState) -> str:
    """Stop early if ingestion failed."""
    return END if state.get("error") else "audit_planner"


def route_after_gate(state: AuditState) -> str:
    """Draft a notice only if the human approved something."""
    return END if state.get("approval", {}).get("cancelled", True) else "action_drafter"


def action_drafter(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """(Gemini) Draft the approved notice, citing exact verified quotes."""
    approval = state["approval"]
    by_id = {f["id"]: f for f in state.get("verified_findings", [])}
    selected = [by_id[i] for i in approval["selected_ids"] if i in by_id]
    action = approval["action_type"]

    evidence = "\n\n".join(
        f"[{f['id']}] {f['category']} ({f['severity']}): {f['title']}\nWhy it matters: {f['explanation']}\n"
        f"Exact quote: \"{f['verbatim_quote']}\"" + (f"\nDOM evidence: {f['dom_evidence']}" if f.get("dom_evidence") else "")
        for f in selected
    )
    sender = approval.get("sender_name") or "[YOUR NAME]"
    company = approval.get("company_name") or "[COMPANY NAME]"
    user = (
        f"TASK: {action}\n{_LEGAL_GUIDE[action]}\n\nSender: {sender}\nCompany: {company}\n\n"
        f"VERIFIED FINDINGS TO RAISE:\n{evidence}"
    )
    notice = llm.structured(DraftedNotice, DRAFTER_SYSTEM, user)

    body = notice.body.strip()
    norm_body = normalize_for_match(body)
    missing = [f for f in selected if normalize_for_match(f["verbatim_quote"]) not in norm_body]
    if missing:  # deterministic guarantee that every approved quote is cited
        body += "\n\nRelevant provisions quoted from the document:\n" + "\n".join(
            f'- "{f["verbatim_quote"]}"' for f in missing
        )
    return {
        "drafted_notice": {
            "action_type": action,
            "subject": notice.subject.strip(),
            "body": body,
            "cited_finding_ids": [f["id"] for f in selected],
            "disclaimer": "AI-generated draft for informational purposes; not legal advice. Review before sending.",
        },
        "trace": [_event("action_drafter", f"Drafted '{action}' citing {len(selected)} verified quote(s)")],
    }


# --------------------------------------------------------------------------- #
# Graph assembly
# --------------------------------------------------------------------------- #


def _bind(fn: Callable[[AuditState, LLMClient], dict[str, Any]], llm: LLMClient, name: str) -> Callable[[AuditState], dict[str, Any]]:
    """Bind an LLM client to a node function (keeps LangGraph's 1-arg signature)."""

    def node(state: AuditState) -> dict[str, Any]:
        return fn(state, llm)

    node.__name__ = name
    return node


def build_graph(llm: LLMClient, checkpointer: Optional[Any] = None) -> Any:
    """Compile the audit graph. Pass a checkpointer to enable HITL interrupts."""
    g = StateGraph(AuditState)
    g.add_node("ingest_parser", ingest_parser)
    g.add_node("audit_planner", _bind(audit_planner, llm, "audit_planner"))
    g.add_node("clause_investigator", _bind(clause_investigator, llm, "clause_investigator"))
    g.add_node("quote_verifier", quote_verifier)
    g.add_node("citation_repair", _bind(citation_repair, llm, "citation_repair"))
    g.add_node("risk_scorer", risk_scorer)
    g.add_node("human_approval_gate", human_approval_gate)
    g.add_node("action_drafter", _bind(action_drafter, llm, "action_drafter"))

    g.add_edge(START, "ingest_parser")
    g.add_conditional_edges("ingest_parser", route_after_ingest, {"audit_planner": "audit_planner", END: END})
    g.add_edge("audit_planner", "clause_investigator")
    g.add_edge("clause_investigator", "quote_verifier")
    g.add_conditional_edges(
        "quote_verifier", should_retry_extraction, {"citation_repair": "citation_repair", "risk_scorer": "risk_scorer"}
    )
    g.add_edge("citation_repair", "quote_verifier")
    g.add_edge("risk_scorer", "human_approval_gate")
    g.add_conditional_edges("human_approval_gate", route_after_gate, {"action_drafter": "action_drafter", END: END})
    g.add_edge("action_drafter", END)
    return g.compile(checkpointer=checkpointer)


def get_sqlite_checkpointer(db_path: str = "subtrap_checkpoints.sqlite") -> SqliteSaver:
    """Create a ``SqliteSaver`` on a persistent file (thread-safe connection for Streamlit)."""
    if db_path != ":memory:":
        Path(db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    return SqliteSaver(conn)


def make_config(thread_id: str) -> dict[str, Any]:
    """LangGraph run config for a thread."""
    # recursion_limit is a second line of defence: the whole graph needs ~12 super-steps even
    # with both repair loops, so a runaway cycle is aborted long before it can spin.
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": RECURSION_LIMIT}


def get_pending_interrupt(graph: Any, config: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return the payload of the pending ``interrupt()`` for a thread, if paused."""
    snapshot = graph.get_state(config)
    for task in snapshot.tasks:
        for itr in getattr(task, "interrupts", ()) or ():
            return itr.value
    return None

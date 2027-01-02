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
    ENGINE_PYTHON,
    MAX_RETRIES,
    TAXONOMY,
    AuditPlan,
    AuditState,
    DraftedNotice,
    FindingsResult,
    RepairResult,
)
from .verifier import (
    SEVERITY_ORDER,
    compute_friction_score,
    normalize_for_match,
    repair_quote,
    verify_findings,
)

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.6-flash"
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

    Resilience: the configured model gets ``max_attempts`` tries with short
    exponential backoff on transient errors (503 / 429 / timeouts / empty
    output). There is deliberately NO fallback model: if the configured model
    stays unavailable, the call fails with a retryable ``LLMError`` so the UI
    can surface it instead of silently switching models. Non-transient errors
    fail fast.
    """

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_MODEL,
        *,
        max_attempts: int = 3,
        backoff_base: float = 1.0,
        timeout: float = 90.0,
        sleep: Callable[[float], None] = time.sleep,
        chat_factory: Optional[Callable[[str], Any]] = None,
    ) -> None:
        if not api_key:
            raise LLMError("A Gemini API key is required.")
        self.model = model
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
        last_exc: Optional[BaseException] = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                result = self._call(self.model, schema, system, user)
            except Exception as exc:
                last_exc = exc
                if not is_transient_error(exc):
                    raise LLMError(f"Gemini call failed ({self.model}): {exc}") from exc
                logger.warning("Transient Gemini error on %s (attempt %d/%d): %s", self.model, attempt, self.max_attempts, exc)
                if attempt < self.max_attempts:
                    self._sleep(backoff_delay(attempt, self.backoff_base))
                continue
            self.last_model_used = self.model
            return result
        raise LLMError(
            f"Gemini is temporarily unavailable or rate-limited (tried {self.model}, "
            f"{self.max_attempts} attempts). Last error: {last_exc}"
        ) from last_exc


# --------------------------------------------------------------------------- #
# Deterministic (Python engine) rules
# --------------------------------------------------------------------------- #

_TEXT_RULES: list[dict[str, Any]] = [
    # Roach Motel: certified mail for cancellation, phone-only / in-person-only cancellation,
    # or a *required* written request with a long advance notice period imposed on *cancellation*.
    # Deliberately excludes consumer-friendly advance-notice-of-price-change clauses.
    {"re": re.compile(
        r"certified\s+mail"
        r"|(?:cancel|cancell?ation)[^.]{0,200}(?:written\s+request|certified\s+mail|by\s+mail)[^.]{0,80}(?:sixty|60)\s*days"
        r"|(?:cancel|cancell?ation)[^.]{0,120}(?:phone\s+call|in\s+person|front\s+desk)"
        r"|must\s+(?:be\s+)?(?:cancel|submit|send)\s+[^.]{0,60}written\s+[^.]{0,40}(?:sixty|60)\s*days",
        re.I | re.S),
     "category": "Roach Motel", "severity": "High", "title": "High-friction cancellation path",
     "explanation": "Cancellation is restricted to slow or inconvenient channels with long notice periods, making leaving harder than joining."},
    # Forced Continuity: the subscription auto-renews AND charges continue until cancelled.
    # We require both auto-renew intent AND a payment/billing consequence OR "successive" terms;
    # a bare "renews at the same price" with no automatic-charge language is excluded.
    {"re": re.compile(
        r"(?:automatic(?:ally)?\s+renew|auto[- ]renew|renews?\s+for\s+successive)"
        r"(?:[^.]{0,150}(?:charged?\s+automatically|billed\s+automatically|payment\s+will|until\s+you\s+cancel))?"
        r"|charged\s+automatically[^.]{0,60}(?:renew|subscri|each\s+month|every\s+(?:billing|month|year))",
        re.I | re.S),
     "category": "Forced Continuity", "severity": "High", "title": "Automatic renewal without easy exit",
     "explanation": "The subscription continues charging automatically until the customer cancels, with renewal terms stated in the same passage."},
    # Hidden Costs: fees explicitly described as non-refundable, surcharges, or price *increases*
    # (not transparent advance-notice-of-stable-prices clauses).
    {"re": re.compile(
        r"non[- ]refundable"
        r"|no\s+refunds?\s+(?:will\s+be\s+)?(?:be\s+)?issued"
        r"|surcharge"
        r"|price\s+increase[^.]{0,40}(?:notice|posting|portal)"
        r"|(?:fee|charge|price|rate)\s+increases?\s+to\s+\$?\d",
        re.I),
     "category": "Hidden Costs", "severity": "Medium", "title": "Buried fees or non-refundable charges",
     "explanation": "Fees, surcharges or price increases are disclosed as non-refundable or only via distant notice language."},
    # Misdirection: arbitration / class-action waivers, or selling/sharing personal data.
    # Requires explicit waiver language or explicit sale/sharing context.
    # A separate negation-check (see _is_negated_context) excludes consumer-friendly
    # "we do not sell…" statements.
    {"re": re.compile(
        r"binding\s+(?:individual\s+)?arbitration"
        r"|waive[^.]{0,60}(?:class\s+action|jury\s+trial)"
        r"|\bsell(?:ing|s)?\b[^.]{0,80}(?:personal\s+(?:data|information))"
        r"|(?:personal\s+(?:data|information))[^.]{0,80}(?:sold|shared)\s+(?:with|to)\s+[^.]{0,40}(?:marketing\s+partner|third\s+part)",
        re.I | re.S),
     "category": "Misdirection", "severity": "High", "title": "Rights waiver or data resale in boilerplate",
     "explanation": "Material rights (court access, class actions) or personal data resale are tucked into dense boilerplate.",
     "negation_check": True},
    # Pre-selected Add-ons: only fire when "selected by default" is an affirmative statement,
    # not when preceded by "never" or "not" (consumer-friendly disclosure).
    {"re": re.compile(
        r"pre[- ](?:checked|selected)"
        r"|automatically\s+included|added\s+to\s+your\s+order\s+by\s+default"
        r"|\bselected\s+by\s+default\b",
        re.I),
     "category": "Pre-selected Add-ons", "severity": "Medium", "title": "Add-on selected by default",
     "explanation": "A paid extra or consent is opted in by default rather than by an explicit customer choice.",
     "negation_check": True},
    {"re": re.compile(r"no\s*[,]?\s*thanks?,?\s*i\s+(?:don'?t|do\s+not)\s+(?:want|like|need)|i\s+(?:hate|don'?t\s+like)\s+(?:saving|discount)", re.I),
     "category": "Confirmshaming", "severity": "Low", "title": "Guilt-tripping decline wording",
     "explanation": "The decline option is worded to shame the customer for refusing the offer."},
]

# Bump the rule-version so any cached result computed with the old rules is invalidated.
# This constant is imported by src/state.py; update it there to invalidate the DB cache.
RULES_VERSION = "rules-2025-06-precision-v2"

_DOM_RULES: list[tuple[str, list[str], str, str, str, str]] = [
    # (signal list key, name keywords filter (empty = all), category, severity, title, explanation)
    ("prechecked_checkboxes", [], "Pre-selected Add-ons", "High", "Pre-checked paid option",
     "A checkbox or option carrying a charge/consent is pre-selected at sign-up."),
    ("hidden_text", [], "Misdirection", "High", "Material terms hidden from view",
     "Terms that affect price or rights are hidden in the page via hidden/zero-size styling."),
    ("tiny_text", [], "Hidden Costs", "Medium", "Fine-print disclosure",
     "Material pricing terms are rendered in a tiny font that most customers will not read."),
    ("low_contrast_text", [], "Hidden Costs", "Medium", "Low-contrast disclosure",
     "Material terms are rendered with contrast below WCAG minimums, obscuring them."),
    ("confirmshaming_candidates", [], "Confirmshaming", "Medium", "Confirmshaming control",
     "A decline control uses guilt-tripping wording to push the customer into accepting."),
]

_SENT_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n{2,}")

# Words that negate a finding when they appear within 30 chars before the match start.
_NEGATION_RE = re.compile(
    r"\b(?:not|never|no\b|n't|don't|doesn't|do\s+not|does\s+not|will\s+never|will\s+not|cannot|won't)\b",
    re.I,
)


def _is_negated_context(text: str, match_start: int, lookback: int = 60) -> bool:
    """Return True when the match at ``match_start`` appears to be negated.

    Checks the ``lookback`` chars immediately preceding the match position for
    common English negation words/contractions. This prevents "We do not sell
    your personal data" from firing a data-resale finding.
    """
    window_start = max(0, match_start - lookback)
    window = text[window_start:match_start]
    return bool(_NEGATION_RE.search(window))


def _sentence_span(text: str, pos: int, limit: int = 300) -> Optional[str]:
    """Return the sentence containing ``pos`` (exact contiguous substring of ``text``)."""
    start = max(text.rfind("\n", 0, pos), text.rfind(". ", 0, pos), text.rfind("! ", 0, pos), text.rfind("? ", 0, pos), 0)
    end = len(text)
    for m in _SENT_BOUNDARY.finditer(text, pos):
        end = m.start()
        break
    span = text[start:end].strip(" \t;-•")
    return span[:limit] if len(span) >= MIN_QUOTE_CHARS_GRAPH else None


MIN_QUOTE_CHARS_GRAPH = 12


def _dom_evidence_text(entry: dict[str, Any]) -> str:
    return entry.get("label") or entry.get("text") or ""


def deterministic_investigator(state: AuditState) -> dict[str, Any]:
    """(Deterministic) Rule + DOM-signal findings with exact source spans.

    Produces the ``python`` engine's candidate findings: every quote is sliced
    directly from the cleaned source text (or from DOM-block text retained by
    the parser), so the verifier can ground each citation. No LLM is called.
    """
    clean = state["clean_text"]
    signals = state.get("dom_signals", {}) or {}
    collected: list[dict[str, Any]] = []

    for rule in _TEXT_RULES:
        for m in rule["re"].finditer(clean):
            if rule.get("negation_check") and _is_negated_context(clean, m.start()):
                continue
            span = _sentence_span(clean, m.start())
            if not span:
                continue
            collected.append({
                "category": rule["category"], "severity": rule["severity"], "title": rule["title"],
                "explanation": rule["explanation"], "verbatim_quote": span,
                "dom_evidence": None, "confidence": 0.9,
            })

    if signals.get("is_html"):
        for key, keywords, category, severity, title, explanation in _DOM_RULES:
            for entry in signals.get(key, []) or []:
                text = _dom_evidence_text(entry)
                if keywords and not any(k in (entry.get("name", "") + text).lower() for k in keywords):
                    continue
                needle = normalize_for_match(text)
                idx = normalize_for_match(clean).find(needle[:120]) if needle else -1
                quote = None
                if idx >= 0:
                    quote = _sentence_span(clean, min(idx + 1, len(clean) - 1))
                if not quote:
                    pos = clean.find(text[:60])
                    if pos >= 0:
                        quote = _sentence_span(clean, pos)
                if not quote:
                    continue
                collected.append({
                    "category": category, "severity": severity, "title": title,
                    "explanation": explanation, "verbatim_quote": quote,
                    "dom_evidence": f"{key}:{entry.get('name') or entry.get('reason') or entry.get('font_size') or ''}".strip(),
                    "confidence": 0.85,
                })

    checks = [{"name": c["name"], "focus": c["focus"], "priority": i} for i, c in enumerate(DEFAULT_CHECKS[:4], start=1)]
    detail = f"{len(collected)} rule/DOM-based candidate findings (python engine)"
    return {
        "audit_plan": checks,
        "findings": finalize_findings(collected, clean),
        "trace": [_event("deterministic_investigator", detail)],
    }


_VALID_CATEGORIES = set(TAXONOMY)


def finalize_findings(findings: list[dict[str, Any]], clean_text: str) -> list[dict[str, Any]]:
    """Strict enums + dedupe + deterministic ordering for candidate findings.

    Drops findings whose ``category``/``severity`` are outside the strict enums,
    deduplicates on ``(category, severity, start_offset, normalized_quote)`` and
    sorts by that same key, then reassigns stable ids F1..Fn.
    """
    norm_source = normalize_for_match(clean_text)
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    dropped = 0
    for f in findings or []:
        category = f.get("category")
        severity = f.get("severity")
        if category not in _VALID_CATEGORIES or severity not in SEVERITY_ORDER:
            dropped += 1
            continue
        quote = (f.get("verbatim_quote") or "").strip()
        if not quote:
            dropped += 1
            continue
        quote_norm = normalize_for_match(quote)
        offset = norm_source.find(quote_norm)
        key = (category, severity, offset, quote_norm[:200])
        if key in seen:
            continue
        seen.add(key)
        item = dict(f)
        item.update(category=category, severity=severity, verbatim_quote=quote, start_offset=offset)
        out.append(item)
    # Stable ids follow the candidate collection order (F1, F2, ...) so downstream
    # citation-repair decisions and human approvals reference predictable ids; the
    # returned list is then sorted deterministically for presentation.
    for n, item in enumerate(out, start=1):
        item["id"] = f"F{n}"
    out.sort(key=lambda f: (
        f["category"], SEVERITY_ORDER[f["severity"]], f.get("start_offset", -1), normalize_for_match(f["verbatim_quote"])
    ))
    if dropped:
        logger.info("finalize_findings dropped %d candidate(s) with invalid enum values", dropped)
    return out


# --------------------------------------------------------------------------- #
# Deterministic notice drafting (python engine)
# --------------------------------------------------------------------------- #

_DETERMINISTIC_LEGAL_NOTES: dict[str, list[str]] = {
    ACTION_TYPES[0]: [
        "FTC Act Section 5 (15 U.S.C. § 45) - unfair or deceptive practices",
        "Restore Online Shoppers' Confidence Act (15 U.S.C. §§ 8401-8405) - negative-option sales",
        "Applicable state automatic-renewal laws (e.g. California Bus. & Prof. Code §§ 17600-17606)",
        "EU Consumer Rights Directive 2011/83/EU, where applicable",
    ],
    ACTION_TYPES[1]: [
        "GDPR Art. 7(3) (withdraw consent), Art. 17 (erasure), Art. 21 (objection)",
        "CCPA/CPRA Cal. Civ. Code § 1798.105 (deletion) and § 1798.120 (opt-out of sale/sharing)",
    ],
    ACTION_TYPES[2]: [
        "FTC Act Section 5; ROSCA (15 U.S.C. §§ 8401-8405)",
        "EU Unfair Commercial Practices Directive 2005/29/EC; Digital Services Act Art. 25 (platforms)",
    ],
}


def draft_notice(approval: dict[str, Any], verified_findings: list[dict[str, Any]], llm: Optional[LLMClient] = None) -> dict[str, Any]:
    """Draft the human-approved notice.

    ``llm=None`` (or a python-engine run) produces the fully deterministic
    template below; otherwise the Gemini-assisted drafter is used. Both paths
    guarantee every selected verified quote appears verbatim in the body.
    """
    by_id = {f["id"]: f for f in verified_findings or []}
    selected = [by_id[i] for i in approval.get("selected_ids", []) if i in by_id]
    action = approval["action_type"]
    sender = approval.get("sender_name") or "[YOUR NAME]"
    company = approval.get("company_name") or "[COMPANY NAME]"

    evidence = "\n\n".join(
        f"[{f['id']}] {f['category']} ({f['severity']}): {f['title']}\n"
        f"Why it matters: {f['explanation']}\n"
        f"Exact quote from your terms: \"{f['verbatim_quote']}\""
        + (f"\nTechnical evidence: {f['dom_evidence']}" if f.get("dom_evidence") else "")
        for f in selected
    )

    if llm is not None:
        user = (
            f"TASK: {action}\n{_LEGAL_GUIDE[action]}\n\nSender: {sender}\nCompany: {company}\n\n"
            f"VERIFIED FINDINGS TO RAISE:\n{evidence}"
        )
        notice = llm.structured(DraftedNotice, DRAFTER_SYSTEM, user)
        subject, body = notice.subject.strip(), notice.body.strip()
    else:
        subject = {
            ACTION_TYPES[0]: "Immediate cancellation and refund demand",
            ACTION_TYPES[1]: "Data opt-out and deletion notice",
            ACTION_TYPES[2]: "Regulatory complaint summary",
        }[action]
        asks = {
            ACTION_TYPES[0]: ["Cancel the subscription effective immediately.",
                              "Refund charges incurred under the practices quoted below.",
                              "Confirm cancellation and refund in writing within 14 days."],
            ACTION_TYPES[1]: ["Stop selling or sharing my personal data.",
                              "Delete all personal data you hold about me.",
                              "Confirm completion of these requests in writing within the statutory period."],
            ACTION_TYPES[2]: ["Investigate the practices quoted below.",
                              "Require the company to cease the identified practices.",
                              "Notify me of any enforcement action taken."],
        }[action]
        body = (
            f"To: {company}\nFrom: {sender}\nSubject: {subject}\n\n"
            f"I am writing regarding the subscription terms quoted verbatim below, which I identified as "
            f"potentially problematic for consumers.\n\nIDENTIFIED TERMS\n{evidence}\n\nREQUESTED ACTIONS\n"
            + "\n".join(f"{i}. {a}" for i, a in enumerate(asks, start=1))
            + "\n\nLEGAL REFERENCES (informational, applicability depends on jurisdiction)\n"
            + "\n".join(f"- {r}" for r in _DETERMINISTIC_LEGAL_NOTES[action])
            + "\n\nPlease respond in writing. Account reference: [ACCOUNT EMAIL].\n\n"
            + "This notice was assembled deterministically from verified document quotes. "
            + "It is informational and is not legal advice."
        )

    norm_body = normalize_for_match(body)
    missing = [f for f in selected if normalize_for_match(f["verbatim_quote"]) not in norm_body]
    if missing:  # deterministic guarantee that every approved quote is cited
        body += "\n\nRelevant provisions quoted from the document:\n" + "\n".join(
            f'- "{f["verbatim_quote"]}"' for f in missing
        )
    return {
        "action_type": action,
        "subject": subject,
        "body": body,
        "cited_finding_ids": [f["id"] for f in selected],
        "disclaimer": "AI-generated or deterministically assembled draft for informational purposes; not legal advice. Review before sending.",
    }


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
        "full_input_text": raw,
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
    return {
        "findings": finalize_findings(collected, clean),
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
    return {"id": finding.get("id"), "title": finding.get("title"), "attempt": attempt, "reason": reason}


def citation_repair(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """Repair citations for rejected findings, or drop them as ungrounded.

    Wired unconditionally after ``quote_verifier`` for BOTH engines:
    - ``python`` engine: deterministic snapping against the normalised source
      (``repair_quote``); anything unrecoverable is flagged ungrounded and dropped.
    - ``llm`` engine: the model relocates the true contiguous quote (or drops the
      claim); its replacement is re-verified by ``quote_verifier`` on the next pass.

    Bounded by ``MAX_RETRIES``: the router never sends more than that many
    passes, and this node re-checks the cap defensively. A failing repair call
    degrades to "drop" rather than aborting the audit.
    """
    rejected = state.get("rejected_findings", [])
    attempt = state.get("retry_count", 0) + 1
    engine = state.get("engine")
    if attempt > MAX_RETRIES:  # defensive: should be unreachable via should_retry_extraction
        return {
            "findings": [],
            "dropped_findings": [_drop_entry(r["finding"], attempt, "Repair budget exhausted.") for r in rejected],
            "retry_count": MAX_RETRIES,
            "trace": [_event("citation_repair", f"Repair cap ({MAX_RETRIES}) reached; {len(rejected)} claim(s) dropped", level="retry", attempt=MAX_RETRIES)],
        }

    repaired: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    if engine == ENGINE_PYTHON:
        norm_source = normalize_for_match(state["clean_text"])
        for r in rejected:
            f = r["finding"]
            snapped = repair_quote(f.get("verbatim_quote") or "", norm_source, source_is_normalized=True)
            if snapped:
                repaired.append({**f, "verbatim_quote": snapped})
            else:
                dropped.append(_drop_entry(f, attempt, "Ungrounded citation: deterministic repair could not locate it in the source."))
        detail = (
            f"Normalized/verified {len(rejected)} shifted citation(s): {len(repaired)} snapped to the true source span, "
            f"{len(dropped)} flagged ungrounded"
        )
        return {
            "findings": repaired,
            "dropped_findings": dropped,
            "retry_count": attempt,
            "trace": [_event("citation_repair", detail, repaired=len(repaired), dropped=len(dropped), attempt=attempt)],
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

    norm_source = normalize_for_match(state["clean_text"])
    for r in rejected:  # decisions for unknown ids are ignored
        f = r["finding"]
        d = decisions.get(f["id"])
        quote = (d.verbatim_quote or "").strip() if d and d.action == "repair" else ""
        if quote:
            # Re-submit for verification: the deterministic quote_verifier decides on the next
            # pass whether this replacement is grounded, keeps looping until the cap, and only
            # then records the claim as repaired / dropped.
            repaired.append({**f, "verbatim_quote": quote})
        else:
            reason = failure or (d.reason if d and d.reason else "Model could not substantiate this finding from the source.")
            dropped.append(_drop_entry(f, attempt, reason))
    detail = f"Repair pass {attempt}/{MAX_RETRIES}: {len(repaired)} citation(s) re-submitted, {len(dropped)} unsubstantiated finding(s) dropped"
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
    """Stop early on ingestion failure; otherwise route by the selected engine."""
    if state.get("error"):
        return END
    return "deterministic_investigator" if state.get("engine") == ENGINE_PYTHON else "audit_planner"


def route_after_gate(state: AuditState) -> str:
    """Draft a notice only if the human approved something."""
    return END if state.get("approval", {}).get("cancelled", True) else "action_drafter"


def action_drafter(state: AuditState, llm: LLMClient) -> dict[str, Any]:
    """Draft the approved notice (deterministic template for the python engine)."""
    approval = state["approval"]
    use_llm = state.get("engine") != ENGINE_PYTHON and llm is not None
    notice = draft_notice(approval, state.get("verified_findings", []), llm if use_llm else None)
    return {
        "drafted_notice": notice,
        "trace": [_event("action_drafter", f"Drafted '{approval['action_type']}' citing {len(notice['cited_finding_ids'])} verified quote(s)")],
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
    g.add_node("deterministic_investigator", deterministic_investigator)
    g.add_node("clause_investigator", _bind(clause_investigator, llm, "clause_investigator"))
    g.add_node("quote_verifier", quote_verifier)
    g.add_node("citation_repair", _bind(citation_repair, llm, "citation_repair"))
    g.add_node("risk_scorer", risk_scorer)
    g.add_node("human_approval_gate", human_approval_gate)
    g.add_node("action_drafter", _bind(action_drafter, llm, "action_drafter"))

    g.add_edge(START, "ingest_parser")
    g.add_conditional_edges(
        "ingest_parser",
        route_after_ingest,
        {"audit_planner": "audit_planner", "deterministic_investigator": "deterministic_investigator", END: END},
    )
    g.add_edge("audit_planner", "clause_investigator")
    g.add_edge("deterministic_investigator", "quote_verifier")
    g.add_edge("clause_investigator", "quote_verifier")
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
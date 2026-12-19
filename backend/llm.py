"""Resilient Gemini wrapper for the API layer.

* Transient failures (503 UNAVAILABLE, 504 DEADLINE_EXCEEDED, 429 RESOURCE_EXHAUSTED,
  connection / timeout errors) are retried up to ``max_retries`` times (default 2) with
  short exponential backoff + jitter (~1s, ~2s).
* If the primary model exhausts its retries, the same logic runs on the fallback model.
* Non-transient errors (400 API_KEY_INVALID, 401, 403, malformed requests, ...) fail fast
  with a clear message and are never retried.
* Every call has an explicit request timeout (default 30s) plus a hard wall-clock guard,
  so a stalled call becomes a retryable timeout instead of a hang.
* Which model answered, whether the fallback was used and how many retries happened are
  recorded in a per-request ``LLMUsage`` (a ContextVar), NEVER in graph state or checkpoints.
  API keys live only in the client closure.
* ``budget_document_in_prompt`` keeps single prompts small (long documents are excerpted).

Sampling parameters (temperature / top_p / top_k) are never sent to Gemini 3.x.
"""
import ast
import concurrent.futures
import logging
import os
import random
import re
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Optional, Type, TypeVar

from pydantic import BaseModel

from src.graph import (
    CHUNK_CHARS,
    DEFAULT_FALLBACK_MODEL,
    MAX_INPUT_CHARS,
    EmptyResponseError,
    LLMError,
    gemini_chat_kwargs,
)

logger = logging.getLogger("subtrap.llm")
T = TypeVar("T", bound=BaseModel)

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class GeminiError(LLMError):
    """Base class: carries a machine-readable ``kind`` and whether retrying later makes sense."""

    kind = "request"
    retryable = False


class GeminiUnavailableError(GeminiError):
    """All models / retries exhausted on transient errors (503 / 504 / 429 / timeouts)."""

    kind = "unavailable"
    retryable = True


class GeminiAuthError(GeminiError):
    """Invalid / missing / unauthorised API key (400 API_KEY_INVALID, 401, 403)."""

    kind = "auth"


class GeminiRequestError(GeminiError):
    """The request itself was rejected (400 INVALID_ARGUMENT, 404 model not found, ...)."""

    kind = "request"


_TRANSIENT_CLASS_NAMES = {
    "ServiceUnavailable", "DeadlineExceeded", "ResourceExhausted", "TooManyRequests",
    "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException",
    "ServerDisconnectedError", "ClientConnectorError", "RemoteProtocolError",
    "OutputParserException", "ValidationError",  # malformed model output: one more try usually fixes it
}
_AUTH_RE = re.compile(r"API_KEY_INVALID|API key (?:not valid|expired)|\b40[13]\b|UNAUTHENTICATED|PERMISSION_DENIED|forbidden", re.I)
_TRANSIENT_RE = re.compile(
    r"\b(?:503|504|429)\b|unavailable|deadline[_ ]exceeded|resource[_ ]exhausted|too many requests|rate[ -]?limit|"
    r"overloaded|timed?[ -]?out|connection (?:reset|aborted|refused|error)|temporarily",
    re.I,
)


def classify_error(exc: BaseException) -> str:
    """Return ``"transient"`` (retry), ``"auth"`` or ``"request"`` (both fail fast)."""
    if isinstance(exc, (EmptyResponseError, TimeoutError, ConnectionError, concurrent.futures.TimeoutError)):
        return "transient"
    if type(exc).__name__ in _TRANSIENT_CLASS_NAMES:
        return "transient"
    for attr in ("code", "status_code", "http_status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            if value in (429, 503, 504):
                return "transient"
            if value in (401, 403):
                return "auth"
    text = f"{exc} {exc.__cause__ or ''}"
    if _AUTH_RE.search(text):
        return "auth"
    if _TRANSIENT_RE.search(text):
        return "transient"
    return "request"


def _first_line(exc: BaseException, limit: int = 300) -> str:
    lines = str(exc).strip().splitlines()
    return (lines[0] if lines else type(exc).__name__)[:limit]


def fallback_rescue_message(primary: str, fallback: str) -> str:
    """Backend-only notice emitted (logged + ``llm.fallback_message`` metadata) when the fallback model rescues a call.
    The frontend deliberately does not render it."""
    return f"Rescued via fallback model: {fallback} ({primary} was overloaded or timed out)"


def backoff_delay(retry_index: int, base: float = 1.0, rng: Callable[[], float] = random.random) -> float:
    """Delay before retry ``retry_index`` (0-based): ~1s, ~2s, ... plus up to +25% jitter."""
    return base * (2 ** retry_index) * (1 + 0.25 * rng())


# --------------------------------------------------------------------------- #
# Per-request usage tracking (never persisted to graph state)
# --------------------------------------------------------------------------- #


class LLMUsage:
    """Thread-safe record of the Gemini calls made while serving ONE request."""

    def __init__(self, primary_model: str, fallback_model: Optional[str]) -> None:
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self.failure: Optional[GeminiError] = None  # circuit breaker: set once a call has definitively failed
        self._calls: list[dict[str, Any]] = []
        self._notes: list[str] = []
        self._fallback_logged = False
        self._lock = threading.Lock()

    def claim_fallback_log(self) -> bool:
        """True exactly once per request, so the rescue message is logged once, not once per call."""
        with self._lock:
            first = not self._fallback_logged
            self._fallback_logged = True
            return first

    def record(self, call: dict[str, Any]) -> None:
        with self._lock:
            self._calls.append(call)

    def add_note(self, note: str) -> None:
        with self._lock:
            if note not in self._notes:
                self._notes.append(note)

    def calls_since(self, index: int) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._calls[index:])

    def summary(self) -> dict[str, Any]:
        with self._lock:
            calls, notes = list(self._calls), list(self._notes)
        return {
            "primary_model": self.primary_model,
            "fallback_model": self.fallback_model,
            "model_used": calls[-1]["model_used"] if calls else None,
            "fallback_used": any(c["fallback_used"] for c in calls),
            "fallback_message": next((c["fallback_message"] for c in reversed(calls) if c.get("fallback_message")), None),
            "models_used": list(dict.fromkeys(c["model_used"] for c in calls)),
            "calls": len(calls),
            "retries": sum(c["retries"] for c in calls),
            "notes": notes,
        }


def merge_summaries(old: Optional[dict[str, Any]], new: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Combine usage summaries of several requests that belong to one audit thread."""
    if not old or not new:
        return new or old
    return {
        "primary_model": old.get("primary_model") or new.get("primary_model"),
        "fallback_model": old.get("fallback_model") or new.get("fallback_model"),
        "model_used": new.get("model_used") or old.get("model_used"),
        "fallback_used": bool(old.get("fallback_used") or new.get("fallback_used")),
        "fallback_message": new.get("fallback_message") or old.get("fallback_message"),
        "models_used": list(dict.fromkeys([*old.get("models_used", []), *new.get("models_used", [])])),
        "calls": old.get("calls", 0) + new.get("calls", 0),
        "retries": old.get("retries", 0) + new.get("retries", 0),
        "notes": list(dict.fromkeys([*old.get("notes", []), *new.get("notes", [])])),
    }


llm_usage_var: ContextVar[Optional[LLMUsage]] = ContextVar("subtrap_llm_usage", default=None)

# --------------------------------------------------------------------------- #
# Runtime settings
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LLMRuntime:
    timeout: float
    max_retries: int
    budget_seconds: float
    doc_budget_chars: int
    fallback_model: Optional[str]


def llm_runtime_from_env() -> LLMRuntime:
    """Read tunables from the environment (defaults match the documented behaviour)."""
    return LLMRuntime(
        timeout=float(os.getenv("GEMINI_REQUEST_TIMEOUT_SECONDS", "30")),
        max_retries=max(0, int(os.getenv("GEMINI_MAX_RETRIES", "2"))),
        budget_seconds=float(os.getenv("GEMINI_CALL_BUDGET_SECONDS", "200")),
        doc_budget_chars=int(os.getenv("LLM_DOC_BUDGET_CHARS", str(CHUNK_CHARS))),
        fallback_model=os.getenv("GEMINI_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL) or None,
    )


# --------------------------------------------------------------------------- #
# Input budgeting
# --------------------------------------------------------------------------- #

_DOC_RE = re.compile(r"<<<DOC\n(.*)\nDOC>>>", re.DOTALL)
_FAILED_QUOTE_RE = re.compile(r"^failed quote: (.+)$", re.MULTILINE)
_MAX_WINDOW_QUOTES = 8


def input_notices(text: str, budget: int = CHUNK_CHARS) -> list[dict[str, str]]:
    """User-facing notices about long input. Deterministic DOM/text checks always run in
    Python on the full text; only Gemini sees the (sectioned) text."""
    notices: list[dict[str, str]] = []
    n = len(text)
    analysed = min(n, MAX_INPUT_CHARS)
    if n > MAX_INPUT_CHARS:
        notices.append({"level": "warning", "message": (
            f"Input is {n:,} characters; only the first {MAX_INPUT_CHARS:,} are analysed.")})
    if analysed > budget:
        sections = -(-analysed // budget)
        notices.append({"level": "info", "message": (
            f"Long input ({analysed:,} characters): deterministic HTML/text checks run on the full text in Python, "
            f"and Gemini reads it in sections of up to {budget:,} characters (~{sections} calls) to keep each call fast.")})
    return notices


def _failed_quotes(prefix: str) -> list[str]:
    quotes: list[str] = []
    for raw in _FAILED_QUOTE_RE.findall(prefix):
        try:
            value = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, str) and value.strip():
            quotes.append(value)
    return quotes[:_MAX_WINDOW_QUOTES]


def _excerpt_around(doc: str, quotes: list[str], max_chars: int) -> Optional[str]:
    from rapidfuzz import fuzz

    per_window = max(1500, max_chars // max(1, len(quotes)))
    lowered = doc.lower()
    spans: list[list[int]] = []
    for q in quotes:
        al = fuzz.partial_ratio_alignment(q.lower(), lowered)
        if al is None or al.score < 50:
            continue
        mid = (al.dest_start + al.dest_end) // 2
        spans.append([max(0, mid - per_window // 2), min(len(doc), mid + per_window // 2)])
    if not spans:
        return None
    spans.sort()
    merged = [spans[0]]
    for start, end in spans[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return "\n[…]\n".join(doc[s:e] for s, e in merged)[:max_chars]


def budget_document_in_prompt(user: str, max_chars: int) -> tuple[str, Optional[str]]:
    """Shrink an oversized ``<<<DOC ... DOC>>>`` block so one Gemini call stays fast.

    Investigator chunks are already <= ``max_chars`` (the graph pre-chunks them) and pass through
    untouched. The citation-repair prompt carries the WHOLE document, so it is reduced to
    excerpts around the failed quotes (falling back to the document head). Returns the new
    prompt and a human-readable note when something was shortened.
    """
    m = _DOC_RE.search(user)
    if not m or len(m.group(1)) <= max_chars:
        return user, None
    doc = m.group(1)
    quotes = _failed_quotes(user[: m.start()])
    excerpt = _excerpt_around(doc, quotes, max_chars) if quotes else None
    if excerpt:
        note = (f"Long document: the citation-repair prompt was reduced from {len(doc):,} to {len(excerpt):,} characters "
                f"(excerpts around the failed quotes) to keep the Gemini call fast.")
    else:
        excerpt = doc[:max_chars]
        note = f"Long document: the Gemini prompt was truncated from {len(doc):,} to its first {max_chars:,} characters."
    return user[: m.start()] + "<<<DOC\n" + excerpt + "\nDOC>>>" + user[m.end():], note


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=int(os.getenv("GEMINI_MAX_CONCURRENT_CALLS", "16")), thread_name_prefix="gemini-call"
)


class ResilientGeminiClient:
    """``LLMClient`` with capped retries, backoff, model fallback and hard timeouts."""

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        fallback_model: Optional[str] = None,
        timeout: float = 30.0,
        max_retries: int = 2,
        budget_seconds: float = 200.0,
        doc_budget_chars: int = CHUNK_CHARS,
        hard_grace: float = 5.0,
        usage: Optional[LLMUsage] = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.monotonic,
        chat_factory: Optional[Callable[[str, float], Any]] = None,
    ) -> None:
        self.model = model
        self.fallback_model = fallback_model if fallback_model and fallback_model != model else None
        self.timeout = timeout
        self.max_retries = max_retries
        self.budget_seconds = budget_seconds
        self.doc_budget_chars = doc_budget_chars
        self.hard_grace = hard_grace
        self.usage = usage
        self._api_key = api_key
        self._sleep, self._rng, self._clock = sleep, rng, clock
        self._chat_factory = chat_factory or self._default_chat

    def _default_chat(self, model: str, timeout: float) -> Any:
        from langchain_google_genai import ChatGoogleGenerativeAI  # lazy: keeps tests offline

        return ChatGoogleGenerativeAI(**gemini_chat_kwargs(model, self._api_key, timeout))  # no sampling params

    def _invoke(self, model: str, schema: Type[T], system: str, user: str, timeout: float) -> T:
        from langchain_core.messages import HumanMessage, SystemMessage

        def call() -> T:
            chat = self._chat_factory(model, timeout)
            result = chat.with_structured_output(schema).invoke(
                [SystemMessage(content=system), HumanMessage(content=user)]
            )
            if isinstance(result, dict):
                result = schema.model_validate(result)
            if result is None:
                raise EmptyResponseError(f"Gemini returned no structured output ({model}).")
            return result

        future = _EXECUTOR.submit(call)
        try:
            return future.result(timeout=timeout + self.hard_grace)
        except concurrent.futures.TimeoutError as exc:  # stalled call: surface as a retryable timeout
            future.cancel()
            raise TimeoutError(f"Gemini call to {model} exceeded the {timeout:.0f}s request timeout") from exc

    @staticmethod
    def _fatal(kind: str, exc: BaseException, model: str) -> GeminiError:
        detail = _first_line(exc)
        if kind == "auth":
            return GeminiAuthError(
                f"Gemini rejected the credentials (invalid, expired or unauthorised API key) for {model}. "
                f"Check the key and its access, then retry. Details: {detail}")
        return GeminiRequestError(f"Gemini rejected the request to {model} (not retried): {detail}")

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        usage = self.usage
        if usage is not None and usage.failure is not None:
            raise usage.failure  # circuit breaker: don't re-spend the retry budget in the same request

        prompt, note = budget_document_in_prompt(user, self.doc_budget_chars)
        if note and usage is not None:
            usage.add_note(note)

        models = [self.model] + ([self.fallback_model] if self.fallback_model else [])
        started = self._clock()
        attempts = retries = 0
        last_exc: Optional[BaseException] = None
        out_of_budget = False

        for idx, model in enumerate(models):
            for attempt in range(self.max_retries + 1):
                remaining = self.budget_seconds - (self._clock() - started)
                if remaining <= 0.5:
                    out_of_budget = True
                    break
                attempts += 1
                try:
                    result = self._invoke(model, schema, system, prompt, min(self.timeout, remaining))
                except Exception as exc:
                    kind = classify_error(exc)
                    if kind != "transient":  # fail fast, no retry, no fallback
                        err = self._fatal(kind, exc, model)
                        if usage is not None:
                            usage.failure = err
                        raise err from exc
                    last_exc = exc
                    logger.warning("Transient Gemini error on %s (attempt %d/%d): %s",
                                   model, attempt + 1, self.max_retries + 1, _first_line(exc))
                    if attempt < self.max_retries:
                        retries += 1
                        self._sleep(min(backoff_delay(attempt, rng=self._rng), max(0.0, remaining - 1)))
                    continue
                rescue = fallback_rescue_message(self.model, model) if idx else None
                if rescue and (usage is None or usage.claim_fallback_log()):
                    logger.warning(rescue)
                if usage is not None:
                    usage.record({
                        "model_used": model, "fallback_used": idx > 0, "attempts": attempts,
                        "retries": retries, "fallback_message": rescue,
                    })
                return result
            if out_of_budget:
                break

        err = GeminiUnavailableError(
            f"Gemini is temporarily overloaded or unreachable (tried {', '.join(models)}; "
            f"up to {self.max_retries + 1} attempts each"
            f"{', call time budget reached' if out_of_budget else ''}). Last error: "
            f"{_first_line(last_exc) if last_exc else 'unknown'}"
        )
        if usage is not None:
            usage.failure = err
        raise err from last_exc

"""Backend LLM resilience: error classification, capped retries + backoff on the primary
model, fail-fast on auth/request errors, hard timeouts, input budgeting, SSE metadata, and the
guarantee that no fallback model is ever used."""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import helpers  # noqa: E402
from backend.llm import (  # noqa: E402
    GeminiAuthError,
    GeminiRequestError,
    GeminiUnavailableError,
    LLMUsage,
    ResilientGeminiClient,
    backoff_delay,
    budget_document_in_prompt,
    classify_error,
    input_notices,
    merge_summaries,
)
from src.graph import LLMError, gemini_chat_kwargs  # noqa: E402
from src.state import AuditPlan  # noqa: E402

PRIMARY = "gemini-3.6-flash"
OK = AuditPlan(checks=[])


class CodedError(Exception):
    def __init__(self, msg, code=None):
        super().__init__(msg)
        self.code = code


def unavailable():
    return RuntimeError("503 UNAVAILABLE. The model is overloaded.")


class FakeChat:
    def __init__(self, model, behaviors, log, timeouts, timeout):
        self.model, self.behaviors, self.log = model, behaviors, log
        timeouts.append(timeout)

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages):
        self.log.append(self.model)
        item = self.behaviors[self.model].pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item


def make_client(behaviors, **kw):
    log, sleeps, timeouts = [], [], []
    kw.setdefault("rng", lambda: 0.0)  # exact backoff values
    usage = LLMUsage(PRIMARY)
    client = ResilientGeminiClient(
        "secret-key", PRIMARY, usage=usage, sleep=sleeps.append,
        chat_factory=lambda m, t: FakeChat(m, behaviors, log, timeouts, t), **kw,
    )
    return client, usage, log, sleeps, timeouts


# ------------------------------------------------------------------ classification


@pytest.mark.parametrize("exc,expected", [
    (RuntimeError("503 UNAVAILABLE"), "transient"),
    (RuntimeError("504 DEADLINE_EXCEEDED: Deadline expired"), "transient"),
    (RuntimeError("429 RESOURCE_EXHAUSTED: quota"), "transient"),
    (CodedError("boom", 503), "transient"),
    (CodedError("boom", 504), "transient"),
    (CodedError("boom", 429), "transient"),
    (TimeoutError("read timed out"), "transient"),
    (ConnectionError("connection reset"), "transient"),
    (RuntimeError("400 API_KEY_INVALID. API key not valid. Please pass a valid API key."), "auth"),
    (CodedError("denied", 401), "auth"),
    (CodedError("denied", 403), "auth"),
    (RuntimeError("403 PERMISSION_DENIED"), "auth"),
    (RuntimeError("400 INVALID_ARGUMENT: bad schema"), "request"),
    (RuntimeError("404 NOT_FOUND: model not found"), "request"),
    (ValueError("boom"), "request"),
])
def test_classify_error(exc, expected):
    assert classify_error(exc) == expected


def test_backoff_is_about_1s_then_2s_with_small_jitter():
    assert [backoff_delay(i, rng=lambda: 0.0) for i in (0, 1)] == [1.0, 2.0]
    assert 1.0 <= backoff_delay(0, rng=lambda: 1.0) <= 1.25 and 2.0 <= backoff_delay(1, rng=lambda: 1.0) <= 2.5


# ------------------------------------------------------------------ retries (primary model only)


def test_two_retries_then_success_on_primary():
    client, usage, log, sleeps, timeouts = make_client({PRIMARY: [unavailable, unavailable, OK]})
    assert client.structured(AuditPlan, "s", "u") is OK
    assert log == [PRIMARY] * 3 and sleeps == [1.0, 2.0] and set(timeouts) == {30.0}
    s = usage.summary()
    assert s["model_used"] == PRIMARY and s["retries"] == 2 and s["models_used"] == [PRIMARY]


def test_504_and_429_are_retried_too():
    client, _, log, _, _ = make_client({PRIMARY: [RuntimeError("504 DEADLINE_EXCEEDED"), RuntimeError("429 RESOURCE_EXHAUSTED"), OK]})
    assert client.structured(AuditPlan, "s", "u") is OK and len(log) == 3


def test_exhausted_retries_raise_unavailable_and_trip_circuit_without_fallback():
    client, usage, log, _, _ = make_client({PRIMARY: [unavailable] * 3})
    with pytest.raises(GeminiUnavailableError) as ei:
        client.structured(AuditPlan, "s", "u")
    assert log == [PRIMARY] * 3  # only the primary model is ever called
    assert ei.value.kind == "unavailable" and ei.value.retryable
    assert PRIMARY in str(ei.value) and "No fallback model" in str(ei.value)
    with pytest.raises(GeminiUnavailableError):  # circuit breaker: no new calls in the same request
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 3 and usage.summary()["model_used"] is None


@pytest.mark.parametrize("exc,err_cls,fragment", [
    (RuntimeError("400 API_KEY_INVALID. API key not valid."), GeminiAuthError, "API key"),
    (CodedError("Unauthenticated", 401), GeminiAuthError, "credentials"),
    (CodedError("Forbidden", 403), GeminiAuthError, "credentials"),
    (RuntimeError("400 INVALID_ARGUMENT: malformed request"), GeminiRequestError, "INVALID_ARGUMENT"),
])
def test_non_transient_errors_fail_fast_without_retry(exc, err_cls, fragment):
    client, usage, log, sleeps, _ = make_client({PRIMARY: [exc]})
    with pytest.raises(err_cls, match=fragment) as ei:
        client.structured(AuditPlan, "s", "u")
    assert log == [PRIMARY] and sleeps == [] and not ei.value.retryable
    assert "secret-key" not in str(ei.value)
    assert isinstance(ei.value, LLMError)  # graph code that catches LLMError keeps working


def test_stalled_call_hits_hard_deadline_and_is_retried():
    def stall():
        time.sleep(0.5)
        return OK

    client, _, log, _, _ = make_client({PRIMARY: [stall, OK]}, timeout=0.05, hard_grace=0.05)
    assert client.structured(AuditPlan, "s", "u") is OK and len(log) == 2


def test_call_time_budget_stops_retrying():
    ticks = iter([0.0, 0.0, 999.0, 999.0, 999.0])
    client, _, log, _, _ = make_client({PRIMARY: [unavailable] * 3}, budget_seconds=10.0, clock=lambda: next(ticks))
    with pytest.raises(GeminiUnavailableError, match="budget"):
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 1


def test_no_sampling_params_in_default_chat_kwargs():
    assert not {"temperature", "top_p", "top_k"} & set(gemini_chat_kwargs(PRIMARY, "k", 30.0))
    assert gemini_chat_kwargs(PRIMARY, "k", 30.0)["timeout"] == 30.0


def test_merge_summaries():
    a = {"primary_model": PRIMARY, "model_used": PRIMARY, "models_used": [PRIMARY], "calls": 2, "retries": 1, "notes": []}
    b = {"primary_model": PRIMARY, "model_used": PRIMARY, "models_used": [PRIMARY], "calls": 1, "retries": 2, "notes": ["n"]}
    m = merge_summaries(a, b)
    assert m["model_used"] == PRIMARY and m["calls"] == 3 and m["retries"] == 3
    assert m["models_used"] == [PRIMARY] and merge_summaries(None, b) == b
    assert "fallback_used" not in m and "fallback_model" not in m


# ------------------------------------------------------------------ input budgeting


def test_input_notices_thresholds():
    assert input_notices("short") == []
    long = input_notices("x" * 30_000)
    assert len(long) == 1 and "12,000" in long[0]["message"] and "full text" in long[0]["message"]
    huge = input_notices("x" * 130_000)
    assert huge[0]["level"] == "warning" and "120,000" in huge[0]["message"]


def _repair_prompt(doc, quote):
    return f"REJECTED FINDINGS:\nid: F1\nfailed quote: {quote!r}\nfailure reason: nope\n\nSOURCE DOCUMENT:\n<<<DOC\n{doc}\nDOC>>>"


def test_short_documents_pass_through_unchanged():
    prompt = _repair_prompt("tiny doc", "tiny")
    assert budget_document_in_prompt(prompt, 12_000) == (prompt, None)


def test_long_document_is_excerpted_around_failed_quote():
    needle = "Members must cancel by certified mail sixty days in advance."
    doc = ("Filler sentence about nothing in particular. " * 600) + needle + (" More filler text here. " * 600)
    prompt = _repair_prompt(doc, "Members must cancel by certified mail 60 days in advance.")
    new, note = budget_document_in_prompt(prompt, 12_000)
    assert len(doc) > 40_000 and needle in new and len(new) < 16_000
    assert note and "reduced" in note and new.startswith("REJECTED FINDINGS")


def test_long_document_without_parsable_quote_is_truncated_with_note():
    new, note = budget_document_in_prompt("msg\n<<<DOC\n" + "a" * 20_000 + "\nDOC>>>", 12_000)
    assert note and "truncated" in note and new.count("a") == 12_000


# ------------------------------------------------------------------ SSE metadata end-to-end


class SchemaQueueChat:
    def __init__(self, model, plan, queues, log):
        self.model, self.plan, self.queues, self.log, self.schema = model, plan, queues, log, None

    def with_structured_output(self, schema):
        self.schema = schema
        return self

    def invoke(self, messages):
        self.log.append(self.model)
        behavior = self.plan(self.model)
        if behavior is not None:
            raise behavior
        return self.queues[self.schema].pop(0)


def scripted_queues():
    return helpers.good_script()  # schema-keyed queues (AuditPlan / FindingsResult / DraftedNotice)


def api_client(tmp_path, plan, monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")  # server-side key only
    from backend.main import create_app

    log, queues = [], scripted_queues()
    app = create_app(
        db_path=str(tmp_path / "ckpt2.sqlite"),
        db_url=helpers.sqlite_url(tmp_path / "rel2.sqlite"),
        jwt_secret=helpers.JWT_SECRET,
        sleep=lambda s: None,
        chat_factory=lambda m, t: SchemaQueueChat(m, plan, queues, log),
    )
    client = TestClient(app)
    return client, log


def stream(client, text=helpers.TEXT):
    return helpers.read_sse(client, text=text)


def test_healthy_primary_reports_model_used_only(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: None, monkeypatch)
    with client as c:
        c.headers.update(helpers.auth_headers(c))
        events = stream(c)
    result = next(e for n, e in events if n == "result")
    assert result["engine"] == "llm" and result["model_used"] == PRIMARY  # clean provenance
    assert set(log) == {PRIMARY}
    assert events[-1][0] == "status"
    status = events[-1][1]
    assert status["engine"] == "llm" and status["model_used"] == PRIMARY
    assert "fallback_used" not in status and "retries" not in status
    for name, payload in events:  # runtime diagnostics stay out of every UI-facing payload
        assert "fallback_used" not in payload and "retries" not in payload and "notes" not in payload and "llm" not in payload


def test_overloaded_primary_surfaces_retryable_error_without_fallback(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: unavailable(), monkeypatch)
    with client as c:
        c.headers.update(helpers.auth_headers(c))
        events = stream(c)
        assert events[-1][0] == "error"
        err = events[-1][1]
        assert err["kind"] == "unavailable" and err["retryable"] is True
        assert "No fallback model" in err["message"] and PRIMARY in err["message"]
        assert "llm" not in err and "retries" not in err
        assert len(log) == 3  # 3 attempts on the primary; the circuit breaker stops further calls
        snap = c.get(f"/api/audit/{err['thread_id']}").json()
        assert [e["node"] for e in snap["trace"]][0] == "ingest_parser"
        hist = c.get("/api/audits").json()
        assert hist["items"][0]["status"] == "error"


def test_invalid_key_fails_fast_with_non_retryable_auth_error(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: RuntimeError("400 API_KEY_INVALID. API key not valid."), monkeypatch)
    with client as c:
        c.headers.update(helpers.auth_headers(c))
        events = stream(c)
    err = events[-1][1]
    assert events[-1][0] == "error" and err["kind"] == "auth" and err["retryable"] is False
    assert len(log) == 1
    assert "secret" not in json.dumps(events).lower()


def test_long_input_emits_notice_event(tmp_path, monkeypatch):
    client, _ = api_client(tmp_path, lambda model: None, monkeypatch)
    big = helpers.TEXT + "\n\n" + "2. Filler\n" + ("Some more policy words go here. " * 600)
    with client as c:
        c.headers.update(helpers.auth_headers(c))
        with c.stream("POST", "/api/audit/stream", json={"text": big}) as r:
            assert r.status_code == 200
            body = "".join(r.iter_lines())
    assert "event:notice" in body.replace(" ", "") and "12,000" in body

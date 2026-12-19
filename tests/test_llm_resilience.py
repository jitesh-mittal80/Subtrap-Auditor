"""Backend LLM resilience: error classification, capped retries + backoff, model fallback,
fail-fast on auth/request errors, hard timeouts, input budgeting, and SSE model metadata."""
import json
import logging
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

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
from backend.main import create_app  # noqa: E402
from src.graph import LLMError  # noqa: E402
from src.state import AuditCheck, AuditPlan, DraftedNotice, Finding, FindingsResult  # noqa: E402

PRIMARY, FALLBACK = "gemini-3.6-flash", "gemini-3.5-flash-lite"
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
    kw.setdefault("fallback_model", FALLBACK)
    kw.setdefault("rng", lambda: 0.0)  # exact backoff values
    usage = LLMUsage(PRIMARY, kw["fallback_model"])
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


# ------------------------------------------------------------------ retries & fallback


def test_two_retries_then_success_on_primary():
    client, usage, log, sleeps, timeouts = make_client({PRIMARY: [unavailable, unavailable, OK]})
    assert client.structured(AuditPlan, "s", "u") is OK
    assert log == [PRIMARY] * 3 and sleeps == [1.0, 2.0] and set(timeouts) == {30.0}
    s = usage.summary()
    assert s["model_used"] == PRIMARY and s["fallback_used"] is False and s["retries"] == 2


def test_504_and_429_are_retried_too():
    client, _, log, _, _ = make_client({PRIMARY: [RuntimeError("504 DEADLINE_EXCEEDED"), RuntimeError("429 RESOURCE_EXHAUSTED"), OK]})
    assert client.structured(AuditPlan, "s", "u") is OK and len(log) == 3


def test_falls_back_after_primary_exhausts_retries_with_same_retry_logic():
    client, usage, log, sleeps, _ = make_client({PRIMARY: [unavailable] * 3, FALLBACK: [unavailable, OK]})
    assert client.structured(AuditPlan, "s", "u") is OK
    assert log == [PRIMARY] * 3 + [FALLBACK] * 2 and sleeps == [1.0, 2.0, 1.0]
    s = usage.summary()
    assert s["model_used"] == FALLBACK and s["fallback_used"] is True and s["models_used"] == [FALLBACK] and s["retries"] == 3


def test_everything_exhausted_raises_unavailable_with_bounded_attempts_and_trips_circuit():
    client, usage, log, _, _ = make_client({PRIMARY: [unavailable] * 3, FALLBACK: [unavailable] * 3})
    with pytest.raises(GeminiUnavailableError) as ei:
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 6 and ei.value.kind == "unavailable" and ei.value.retryable
    assert PRIMARY in str(ei.value) and FALLBACK in str(ei.value)
    with pytest.raises(GeminiUnavailableError):  # circuit breaker: no new calls in the same request
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 6


@pytest.mark.parametrize("exc,err_cls,fragment", [
    (RuntimeError("400 API_KEY_INVALID. API key not valid."), GeminiAuthError, "API key"),
    (CodedError("Unauthenticated", 401), GeminiAuthError, "credentials"),
    (CodedError("Forbidden", 403), GeminiAuthError, "credentials"),
    (RuntimeError("400 INVALID_ARGUMENT: malformed request"), GeminiRequestError, "INVALID_ARGUMENT"),
])
def test_non_transient_errors_fail_fast_without_retry_or_fallback(exc, err_cls, fragment):
    client, usage, log, sleeps, _ = make_client({PRIMARY: [exc], FALLBACK: [OK]})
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
    client, _, log, _, _ = make_client({PRIMARY: [unavailable] * 3, FALLBACK: [OK]}, budget_seconds=10.0, clock=lambda: next(ticks))
    with pytest.raises(GeminiUnavailableError, match="budget"):
        client.structured(AuditPlan, "s", "u")
    assert len(log) == 1


def test_no_sampling_params_in_default_chat_kwargs():
    from src.graph import gemini_chat_kwargs
    assert not {"temperature", "top_p", "top_k"} & set(gemini_chat_kwargs(PRIMARY, "k", 30.0))
    assert gemini_chat_kwargs(PRIMARY, "k", 30.0)["timeout"] == 30.0


def test_merge_summaries():
    a = {"primary_model": PRIMARY, "model_used": PRIMARY, "fallback_used": False, "models_used": [PRIMARY], "calls": 2, "retries": 1, "notes": []}
    b = {"primary_model": PRIMARY, "model_used": FALLBACK, "fallback_used": True, "models_used": [FALLBACK], "calls": 1, "retries": 2, "notes": ["n"]}
    m = merge_summaries(a, b)
    assert m["fallback_used"] and m["model_used"] == FALLBACK and m["calls"] == 3 and m["retries"] == 3
    assert m["models_used"] == [PRIMARY, FALLBACK] and merge_summaries(None, b) == b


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

TEXT = "1. Cancellation\nYou must send a written request by certified mail at least 60 days before renewal."
QUOTE = "You must send a written request by certified mail at least 60 days before renewal."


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
    return {
        AuditPlan: [AuditPlan(checks=[AuditCheck(name=f"c{i}", focus="f", priority=i) for i in range(1, 5)])],
        FindingsResult: [FindingsResult(findings=[Finding(
            id="F1", category="Roach Motel", severity="High", title="Certified mail only",
            explanation="Hard to cancel.", verbatim_quote=QUOTE, confidence=0.9)])],
        DraftedNotice: [DraftedNotice(subject="Cancel", body="Please cancel.")],
    }


def api_client(tmp_path, plan, monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_FALLBACK_MODEL", raising=False)
    log, queues = [], scripted_queues()
    app = create_app(
        db_path=str(tmp_path / "api.sqlite"), sleep=lambda s: None,
        chat_factory=lambda m, t: SchemaQueueChat(m, plan, queues, log),
    )
    return TestClient(app), log


def stream(client, key="test-key"):
    events, name = [], None
    with client.stream("POST", "/api/audit/stream", json={"text": TEXT}, headers={"X-Gemini-Api-Key": key}) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                events.append((name, json.loads(line.split(":", 1)[1])))
    return events


def test_primary_healthy_reports_no_fallback(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: None, monkeypatch)
    with client as c:
        events = stream(c)
    gem = [e for n, e in events if n == "node" and e["engine"] == "gemini"]
    assert gem and all(e["model_used"] == PRIMARY and e["fallback_used"] is False for e in gem)
    assert set(log) == {PRIMARY}
    result = next(e for n, e in events if n == "result")
    assert result["llm"]["fallback_used"] is False and result["llm"]["model_used"] == PRIMARY
    assert events[-1][0] == "status" and events[-1][1]["fallback_used"] is False


def test_overloaded_primary_is_rescued_by_fallback_and_reported(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: unavailable() if model == PRIMARY else None, monkeypatch)
    with client as c:
        events = stream(c)
        status = events[-1]
        assert status[0] == "status" and status[1]["status"] == "paused_for_approval" and status[1]["fallback_used"] is True
        gem = [e for n, e in events if n == "node" and e["engine"] == "gemini"]
        assert gem and all(e["model_used"] == FALLBACK and e["fallback_used"] for e in gem)
        assert not any(e.get("model_used") for n, e in events if n == "node" and e["engine"] == "deterministic")
        result = next(e for n, e in events if n == "result")
        assert result["llm"]["fallback_used"] and result["llm"]["model_used"] == FALLBACK and result["llm"]["retries"] >= 2

        snap = c.get(f"/api/audit/{status[1]['thread_id']}").json()  # metadata survives a page refresh
        assert snap["llm"]["fallback_used"] is True
        # credentials / metadata are not in the checkpointed values
        assert "secret" not in json.dumps(snap).lower() and "test-key" not in json.dumps(snap)


def test_total_outage_emits_retryable_error_with_partial_state(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: unavailable(), monkeypatch)
    with client as c:
        events = stream(c)
        assert events[-1][0] == "error"
        err = events[-1][1]
        assert err["kind"] == "unavailable" and err["retryable"] is True and "temporarily overloaded" in err["message"]
        assert len(log) == 6  # one run: 3 attempts x 2 models, then the circuit breaker stops further calls
        snap = c.get(f"/api/audit/{err['thread_id']}").json()
        assert [e["node"] for e in snap["trace"]][0] == "ingest_parser"


def test_invalid_key_fails_fast_with_non_retryable_auth_error(tmp_path, monkeypatch):
    client, log = api_client(tmp_path, lambda model: RuntimeError("400 API_KEY_INVALID. API key not valid."), monkeypatch)
    with client as c:
        events = stream(c)
    err = events[-1][1]
    assert events[-1][0] == "error" and err["kind"] == "auth" and err["retryable"] is False
    assert len(log) == 1 and "test-key" not in json.dumps(events)


def test_long_input_emits_notice_event(tmp_path, monkeypatch):
    client, _ = api_client(tmp_path, lambda model: None, monkeypatch)
    big = TEXT + "\n\n" + "2. Filler\n" + ("Some more policy words go here. " * 600)
    with client as c:
        with c.stream("POST", "/api/audit/stream", json={"text": big}, headers={"X-Gemini-Api-Key": "k"}) as r:
            body = "".join(r.iter_lines())
    assert "event:notice" in body.replace(" ", "") and "12,000" in body


# ------------------------------------------------------------------ backend-only fallback notice

EXACT_NOTICE = "Rescued via fallback model: gemini-3.5-flash-lite (gemini-3.6-flash was overloaded or timed out)"


def test_fallback_rescue_message_is_logged_once_and_kept_in_metadata(caplog):
    caplog.set_level(logging.WARNING, logger="subtrap.llm")
    client, usage, _, _, _ = make_client({PRIMARY: [unavailable] * 6, FALLBACK: [OK, OK]})
    client.structured(AuditPlan, "s", "u")
    client.structured(AuditPlan, "s", "u")  # second rescued call: same request, not logged again
    assert caplog.text.count(EXACT_NOTICE) == 1
    s = usage.summary()
    assert s["fallback_used"] and s["fallback_message"] == EXACT_NOTICE
    assert s["notes"] == []  # never leaks into the user-visible notes


def test_no_rescue_message_when_primary_answers(caplog):
    caplog.set_level(logging.WARNING, logger="subtrap.llm")
    client, usage, _, _, _ = make_client({PRIMARY: [OK]})
    client.structured(AuditPlan, "s", "u")
    assert "Rescued via fallback model" not in caplog.text and usage.summary()["fallback_message"] is None


def test_sse_exposes_fallback_message_as_backend_metadata_only(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger="subtrap.llm")
    client, _ = api_client(tmp_path, lambda model: unavailable() if model == PRIMARY else None, monkeypatch)
    with client as c:
        events = stream(c)
    assert next(e for n, e in events if n == "result")["llm"]["fallback_message"] == EXACT_NOTICE
    assert events[-1][1]["fallback_message"] == EXACT_NOTICE
    assert caplog.text.count(EXACT_NOTICE) == 1

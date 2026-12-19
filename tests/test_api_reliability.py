"""API-level reliability: SSE error events, partial-state recovery, retrying a failed draft."""
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import create_app  # noqa: E402
from src.graph import LLMError  # noqa: E402
from src.state import AuditCheck, AuditPlan, DraftedNotice, Finding, FindingsResult  # noqa: E402

TEXT = "1. Cancellation\nYou must send a written request by certified mail at least 60 days before renewal."
QUOTE = "You must send a written request by certified mail at least 60 days before renewal."


class ScriptedLLM:
    """Scripted responses; Exception instances in the script are raised. Optional per-call delay."""

    def __init__(self, script, delay=0.0):
        self.script, self.delay = {k: list(v) for k, v in script.items()}, delay

    def structured(self, schema, system, user):
        if self.delay:
            time.sleep(self.delay)
        queue = self.script.get(schema)
        if not queue:
            raise LLMError(f"unscripted {schema.__name__}")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def good_script(**extra):
    script = {
        AuditPlan: [AuditPlan(checks=[AuditCheck(name=f"c{i}", focus="f", priority=i) for i in range(1, 5)])],
        FindingsResult: [FindingsResult(findings=[Finding(
            id="F1", category="Roach Motel", severity="High", title="Certified mail only",
            explanation="Hard to cancel.", verbatim_quote=QUOTE, confidence=0.9)])],
        DraftedNotice: [DraftedNotice(subject="Cancel", body="Please cancel.")],
    }
    script.update(extra)
    return script


def make_client(tmp_path, script, delay=0.0):
    return TestClient(create_app(llm=ScriptedLLM(script, delay), db_path=str(tmp_path / "api.sqlite")))


def read_sse(client, text=TEXT):
    events, name = [], None
    with client.stream("POST", "/api/audit/stream", json={"text": text}) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                events.append((name, json.loads(line.split(":", 1)[1])))
    return events


def test_config_reports_gemini_3_6_default_and_repair_cap(tmp_path):
    with make_client(tmp_path, good_script()) as c:
        cfg = c.get("/api/config").json()
    assert cfg["default_model"] == "gemini-3.6-flash" and cfg["max_repair_attempts"] == 2
    assert cfg["models"][0] == "gemini-3.6-flash" and cfg["fallback_model"]


def test_llm_failure_emits_error_event_and_partial_state_is_recoverable(tmp_path):
    script = good_script()
    script[FindingsResult] = [LLMError("Gemini is temporarily unavailable (tried a, b)")]
    with make_client(tmp_path, script) as c:
        events = read_sse(c)
        names = [n for n, _ in events]
        assert names[0] == "thread" and names[-1] == "error" and "status" not in names
        err = events[-1][1]
        assert "LLM error" in err["message"] and "temporarily unavailable" in err["message"]

        snap = c.get(f"/api/audit/{err['thread_id']}").json()  # what the UI recovers after an error
        assert snap["status"] == "running" and snap["next_nodes"] == ["clause_investigator"]
        assert [e["node"] for e in snap["trace"]] == ["ingest_parser", "audit_planner"]


def test_unexpected_exception_still_terminates_stream_with_error(tmp_path):
    script = good_script()
    script[FindingsResult] = [RuntimeError("kaboom")]
    with make_client(tmp_path, script) as c:
        events = read_sse(c)
    assert events[-1][0] == "error" and events[-1][1]["message"] == "Internal error while running the audit."
    assert "kaboom" not in json.dumps(events)  # internals are not leaked to the browser


def test_stream_timeout_emits_error_event(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_TIMEOUT_SECONDS", "0.3")
    with make_client(tmp_path, good_script(), delay=1.0) as c:
        events = read_sse(c)
    assert events[-1][0] == "error" and "timed out" in events[-1][1]["message"]


def test_blank_audit_text_is_rejected_up_front(tmp_path):
    with make_client(tmp_path, good_script()) as c:
        r = c.post("/api/audit/stream", json={"text": "   "})
    assert r.status_code == 422


def test_failed_draft_can_be_retried_with_saved_approval(tmp_path):
    script = good_script()
    script[DraftedNotice] = [LLMError("Gemini overloaded"), DraftedNotice(subject="Cancel", body="Please cancel.")]
    with make_client(tmp_path, script) as c:
        tid = read_sse(c)[-1][1]["thread_id"]
        payload = {"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"}

        first = c.post(f"/api/audit/{tid}/approve", json=payload)
        assert first.status_code == 502 and "Gemini overloaded" in first.json()["detail"]

        stranded = c.get(f"/api/audit/{tid}").json()
        assert stranded["status"] == "running" and stranded["next_nodes"] == ["action_drafter"]
        assert stranded["approval"]["selected_ids"] == ["F1"]

        retry = c.post(f"/api/audit/{tid}/approve", json=payload)
        assert retry.status_code == 200 and retry.json()["status"] == "completed"
        assert QUOTE in retry.json()["notice"]["body"]
        assert c.post(f"/api/audit/{tid}/approve", json=payload).status_code == 409  # done: no more approvals


def test_snapshot_exposes_repaired_and_rejected_claims(tmp_path):
    bad = Finding(id="F2", category="Hidden Costs", severity="Medium", title="Invented fee",
                  explanation="x", verbatim_quote="An invented junk fee clause of fifty dollars.", confidence=0.7)
    good = good_script()
    good[FindingsResult][0].findings.append(bad)
    from src.state import RepairDecision, RepairResult
    good[RepairResult] = [RepairResult(decisions=[RepairDecision(id="F2", action="drop", reason="not present")])]
    with make_client(tmp_path, good) as c:
        status = read_sse(c)[-1]
        assert status[0] == "status" and status[1]["rejected"] == 1 and status[1]["repaired"] == 0
        snap = c.get(f"/api/audit/{status[1]['thread_id']}").json()
    assert snap["retry_count"] == 1 and snap["dropped_findings"][0]["id"] == "F2" and snap["repaired_findings"] == []
    assert [f["id"] for f in snap["verified_findings"]] == ["F1"]

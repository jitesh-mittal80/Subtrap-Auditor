"""API-level reliability: SSE error events, partial-state recovery, retrying a failed draft."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import helpers  # noqa: E402
from helpers import TEXT, read_sse  # noqa: E402
from src.graph import LLMError  # noqa: E402
from src.state import DraftedNotice, Finding, FindingsResult, RepairDecision, RepairResult  # noqa: E402


def test_llm_failure_emits_error_event_and_partial_state_is_recoverable(tmp_path):
    script = helpers.good_script()
    script[FindingsResult] = [LLMError("Gemini is temporarily unavailable (tried gemini-3.6-flash)")]
    with TestClient(helpers.build_app(tmp_path, script)) as c:
        c.headers.update(helpers.auth_headers(c))
        events = read_sse(c)
        names = [n for n, _ in events]
        assert names[0] == "thread" and names[-1] == "error" and "status" not in names
        err = events[-1][1]
        assert "LLM error" in err["message"] and "temporarily unavailable" in err["message"]

        snap = c.get(f"/api/audit/{err['thread_id']}").json()  # what the UI recovers after an error
        assert snap["status"] == "running" and snap["next_nodes"] == ["clause_investigator"]
        assert [e["node"] for e in snap["trace"]] == ["ingest_parser", "audit_planner"]
        hist = c.get("/api/audits").json()
        assert hist["items"][0]["status"] == "error"  # the history row records the failure


def test_unexpected_exception_still_terminates_stream_with_error(tmp_path):
    script = helpers.good_script()
    script[FindingsResult] = [RuntimeError("kaboom")]
    with TestClient(helpers.build_app(tmp_path, script)) as c:
        c.headers.update(helpers.auth_headers(c))
        events = read_sse(c)
    assert events[-1][0] == "error" and events[-1][1]["message"] == "Internal error while running the audit."
    assert "kaboom" not in json.dumps(events)  # internals are not leaked to the browser


def test_stream_timeout_emits_error_event(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDIT_TIMEOUT_SECONDS", "0.3")
    with TestClient(helpers.build_app(tmp_path, delay=1.0)) as c:
        c.headers.update(helpers.auth_headers(c))
        events = read_sse(c)
    assert events[-1][0] == "error" and "timed out" in events[-1][1]["message"]


def test_failed_draft_can_be_retried_with_saved_approval(tmp_path):
    script = helpers.good_script()
    script[DraftedNotice] = [LLMError("Gemini overloaded"), DraftedNotice(subject="Cancel", body="Please cancel.")]
    with TestClient(helpers.build_app(tmp_path, script)) as c:
        c.headers.update(helpers.auth_headers(c))
        tid = read_sse(c)[-1][1]["thread_id"]
        payload = {"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"}

        first = c.post(f"/api/audit/{tid}/approve", json=payload)
        assert first.status_code == 502 and "Gemini overloaded" in first.json()["detail"]

        stranded = c.get(f"/api/audit/{tid}").json()
        assert stranded["status"] == "running" and stranded["next_nodes"] == ["action_drafter"]
        assert stranded["approval"]["selected_ids"] == ["F1"]

        retry = c.post(f"/api/audit/{tid}/approve", json=payload)
        assert retry.status_code == 200 and retry.json()["status"] == "completed"
        assert helpers.QUOTE in retry.json()["notice"]["body"]
        assert c.post(f"/api/audit/{tid}/approve", json=payload).status_code == 409  # done

        hist = c.get("/api/audits/{0}".format(tid)).json()  # persisted report after drafting
        assert hist["item"]["status"] == "completed" and hist["snapshot"]["drafted_notice"]["subject"] == "Cancel"


def test_snapshot_exposes_repaired_and_rejected_claims(tmp_path):
    bad = Finding(id="F2", category="Hidden Costs", severity="Medium", title="Invented fee",
                  explanation="x", verbatim_quote="An invented junk fee clause of fifty dollars.", confidence=0.7)
    good = helpers.good_script()
    good[FindingsResult][0].findings.append(bad)
    good[RepairResult] = [RepairResult(decisions=[RepairDecision(id="F2", action="drop", reason="not present")])]
    with TestClient(helpers.build_app(tmp_path, good)) as c:
        c.headers.update(helpers.auth_headers(c))
        status = read_sse(c)[-1]
        assert status[0] == "status" and status[1]["rejected"] == 1 and status[1]["repaired"] == 0
        snap = c.get(f"/api/audit/{status[1]['thread_id']}").json()
    assert snap["retry_count"] == 1 and snap["dropped_findings"][0]["id"] == "F2" and snap["repaired_findings"] == []
    assert [f["id"] for f in snap["verified_findings"]] == ["F1"]

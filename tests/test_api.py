"""API tests with an injected scripted LLM (offline). Run: ``pytest -q``"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import create_app  # noqa: E402
from src.graph import LLMError  # noqa: E402
from src.state import AuditCheck, AuditPlan, DraftedNotice, Finding, FindingsResult  # noqa: E402

TEXT = "1. Cancellation\nYou must send a written request by certified mail at least 60 days before renewal."
QUOTE = "You must send a written request by certified mail at least 60 days before renewal."


class FakeLLM:
    def __init__(self):
        self.script = {
            AuditPlan: [AuditPlan(checks=[AuditCheck(name=f"c{i}", focus="f", priority=i) for i in range(1, 5)])],
            FindingsResult: [FindingsResult(findings=[Finding(
                id="F1", category="Roach Motel", severity="High", title="Certified mail only",
                explanation="Hard to cancel.", verbatim_quote=QUOTE, confidence=0.9)])],
            DraftedNotice: [DraftedNotice(subject="Cancel", body="Please cancel.")],
        }

    def structured(self, schema, system, user):
        if not self.script.get(schema):
            raise LLMError("unscripted")
        return self.script[schema].pop(0)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(llm=FakeLLM(), db_path=str(tmp_path / "api.sqlite"))) as c:
        yield c


def read_sse(client, text):
    events = []
    with client.stream("POST", "/api/audit/stream", json={"text": text}) as r:
        assert r.status_code == 200
        name = None
        for line in r.iter_lines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                events.append((name, json.loads(line.split(":", 1)[1])))
    return events


def test_samples_and_config(client):
    samples = client.get("/api/samples").json()
    assert [s["name"] for s in samples][0] == "Sneaky SaaS Free Trial HTML"
    assert {s["kind"] for s in samples} == {"html", "text"}
    assert client.get("/api/config").json()["action_types"]


def test_stream_pause_get_and_approve(client):
    events = read_sse(client, TEXT)
    names = [n for n, _ in events]
    assert names[0] == "thread" and names[-1] == "status"
    assert [e["node"] for n, e in events if n == "node"][-1] == "risk_scorer"
    status = events[-1][1]
    assert status["status"] == "paused_for_approval" and status["verified"] == 1
    tid = status["thread_id"]

    snap = client.get(f"/api/audit/{tid}").json()  # page-refresh path
    assert snap["status"] == "paused_for_approval" and snap["pending_approval"]["verified_findings"]

    bad = client.post(f"/api/audit/{tid}/approve", json={"selected_ids": ["F9"], "action_type": "Cancellation & Refund Demand Email"})
    assert bad.status_code == 422
    assert client.post(f"/api/audit/{tid}/approve", json={"selected_ids": []}).status_code == 422

    ok = client.post(f"/api/audit/{tid}/approve", json={"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"})
    assert ok.status_code == 200 and ok.json()["status"] == "completed"
    assert QUOTE in ok.json()["notice"]["body"]
    assert client.post(f"/api/audit/{tid}/approve", json={"cancelled": True}).status_code == 409


def test_unknown_and_malformed_thread(client):
    assert client.get("/api/audit/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/api/audit/not-a-uuid").status_code == 422


def test_blank_text_rejected(client):
    assert client.post("/api/audit/stream", json={"text": "   "}).status_code == 422

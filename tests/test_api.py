"""API tests with an injected scripted LLM (offline). Run: ``pytest -q``"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import helpers  # noqa: E402
from helpers import TEXT, auth_headers, read_sse  # noqa: E402


def test_config_reports_models_and_caps(client):
    cfg = client.get("/api/config").json()
    assert cfg["default_model"] == "gemini-3.6-flash" and cfg["max_repair_attempts"] == 2
    assert cfg["models"] and cfg["action_types"]
    assert cfg["gemini_enabled"] is True
    assert "fallback_model" not in cfg and "fallback_used" not in cfg
    assert client.get("/api/health").json() == {"status": "ok"}


def test_audit_endpoints_require_auth(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        assert c.post("/api/audit/stream", json={"text": TEXT}).status_code == 401
        assert c.get("/api/audits").status_code == 401
        assert c.get("/api/audit/00000000-0000-0000-0000-000000000000").status_code == 401
        bad = {"Authorization": "Bearer not-a-token"}
        assert c.post("/api/audit/stream", json={"text": TEXT}, headers=bad).status_code == 401


def test_stream_pause_get_and_approve(client):
    events = read_sse(client)
    names = [n for n, _ in events]
    assert names[0] == "thread" and names[-1] == "status"
    assert [e["node"] for n, e in events if n == "node"][-1] == "risk_scorer"
    status = events[-1][1]
    assert status["status"] == "paused_for_approval" and status["verified"] == 1
    assert "fallback_used" not in status
    tid = status["thread_id"]

    snap = client.get(f"/api/audit/{tid}").json()  # page-refresh path
    assert snap["status"] == "paused_for_approval" and snap["pending_approval"]["verified_findings"]

    bad = client.post(f"/api/audit/{tid}/approve", json={"selected_ids": ["F9"], "action_type": "Cancellation & Refund Demand Email"})
    assert bad.status_code == 422
    assert client.post(f"/api/audit/{tid}/approve", json={"selected_ids": []}).status_code == 422

    ok = client.post(f"/api/audit/{tid}/approve", json={"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"})
    assert ok.status_code == 200 and ok.json()["status"] == "completed"
    assert TEXT.splitlines()[1] in ok.json()["notice"]["body"]
    assert client.post(f"/api/audit/{tid}/approve", json={"cancelled": True}).status_code == 409


def test_unknown_and_malformed_thread(client):
    assert client.get("/api/audit/00000000-0000-0000-0000-000000000000").status_code == 404
    assert client.get("/api/audit/not-a-uuid").status_code == 422
    assert client.get("/api/audits/00000000-0000-0000-0000-000000000000").status_code == 404


def test_blank_text_rejected(client):
    assert client.post("/api/audit/stream", json={"text": "   "}).status_code == 422


def test_history_lists_the_paused_audit(client):
    events = read_sse(client)
    tid = events[-1][1]["thread_id"]
    hist = client.get("/api/audits").json()
    assert hist["total"] == 1 and hist["items"][0]["thread_id"] == tid
    assert hist["items"][0]["status"] == "paused_for_approval"
    assert hist["items"][0]["title"]  # derived from the input's first line

    detail = client.get(f"/api/audits/{tid}").json()
    assert detail["item"]["thread_id"] == tid
    assert detail["snapshot"]["pending_approval"]["verified_findings"]

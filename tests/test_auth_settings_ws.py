"""Auth, ownership isolation, PostgreSQL-backed history persistence, the Gemini runtime
toggle, and authenticated WebSocket progress events."""
import json
import sys
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

import helpers  # noqa: E402
from backend.auth import verify_password  # noqa: E402
from backend.db import User  # noqa: E402
from helpers import TEXT, auth_headers, read_sse  # noqa: E402


def make_user(client, username):
    return auth_headers(client, username=username)


# ------------------------------------------------------------------ authentication


def test_signup_login_me_and_bcrypt_hash_storage(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        r = c.post("/api/auth/signup", json={
            "username": "dana", "email": "Dana@Example.com", "password": "hunter2hunter2"})
        assert r.status_code == 201 and r.json()["token_type"] == "bearer" and r.json()["expires_at"]
        token = r.json()["access_token"]

        assert c.post("/api/auth/signup", json={
            "username": "dana", "email": "other@example.com", "password": "hunter2hunter2"}).status_code == 409
        assert c.post("/api/auth/signup", json={
            "username": "dan2", "email": "dana@example.com", "password": "hunter2hunter2"}).status_code == 409
        assert c.post("/api/auth/signup", json={
            "username": "x", "email": "x@example.com", "password": "hunter2hunter2"}).status_code == 422
        assert c.post("/api/auth/signup", json={
            "username": "valid2", "email": "x@example.com", "password": "short"}).status_code == 422

        me = c.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 200 and me.json()["username"] == "dana" and me.json()["email"] == "dana@example.com"
        assert "password_hash" not in me.json()

        ok = c.post("/api/auth/login", json={"username": "dana", "password": "hunter2hunter2"})
        assert ok.status_code == 200 and ok.json()["access_token"]
        by_email = c.post("/api/auth/login", json={"username": "Dana@Example.com", "password": "hunter2hunter2"})
        assert by_email.status_code == 200
        assert c.post("/api/auth/login", json={"username": "dana", "password": "wrong-password"}).status_code == 401
        assert c.post("/api/auth/login", json={"username": "ghost", "password": "wrong-password"}).status_code == 401
        assert c.get("/api/auth/me").status_code == 401
        assert c.get("/api/auth/me", headers={"Authorization": "Bearer bogus"}).status_code == 401

        with c.app.state.session_factory() as session:
            row = session.execute(select(User).where(User.username == "dana")).scalar_one()
            assert row.password_hash.startswith("$2")  # bcrypt
            assert verify_password("hunter2hunter2", row.password_hash)
            assert not verify_password("hunter2hunter1", row.password_hash)
            assert "hunter2hunter2" not in row.password_hash

        logout = c.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
        assert logout.status_code == 200


# ------------------------------------------------------------------ ownership & history


def test_history_is_scoped_to_the_authenticated_user(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers_a = make_user(c, "alice")
        headers_b = make_user(c, "bob")

        tid = read_sse(c, headers=headers_a)[-1][1]["thread_id"]

        assert c.get("/api/audits", headers=headers_a).json()["total"] == 1
        bob_list = c.get("/api/audits", headers=headers_b).json()
        assert bob_list["total"] == 0 and bob_list["items"] == []

        for path, method in ((f"/api/audit/{tid}", "get"), (f"/api/audits/{tid}", "get")):
            assert getattr(c, method)(path, headers=headers_b).status_code == 404
        assert c.post(f"/api/audit/{tid}/approve", headers=headers_b,
                      json={"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"}).status_code == 404
        assert c.get(f"/api/audits/{tid}", headers=headers_a).status_code == 200


def test_history_persists_across_restart_and_pagination(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as first:
        headers = make_user(first, "carol")
        tids = [read_sse(first, headers=headers)[-1][1]["thread_id"] for _ in range(3)]

        page1 = first.get("/api/audits", headers=headers, params={"limit": 2, "offset": 0}).json()
        page2 = first.get("/api/audits", headers=headers, params={"limit": 2, "offset": 2}).json()
        assert page1["total"] == 3 and len(page1["items"]) == 2 and len(page2["items"]) == 1
        assert page2["items"][0]["thread_id"] == tids[0]  # newest first
        assert {i["status"] for i in page1["items"]} == {"paused_for_approval"}

    with TestClient(helpers.build_app(tmp_path)) as second:  # fresh process, same database files
        # re-authenticate: password hashing + users survive the restart
        login = second.post("/api/auth/login", json={"username": "carol", "password": "correct horse battery"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        hist = second.get("/api/audits", headers=headers).json()
        assert hist["total"] == 3 and {i["thread_id"] for i in hist["items"]} == set(tids)

        detail = second.get(f"/api/audits/{tids[-1]}", headers=headers).json()
        snap = detail["snapshot"]
        assert snap["status"] == "paused_for_approval" and snap["pending_approval"]["verified_findings"]

        approved = second.post(f"/api/audit/{tids[-1]}/approve", headers=headers,
                               json={"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"})
        assert approved.status_code == 200 and approved.json()["status"] == "completed"
        after = second.get(f"/api/audits/{tids[-1]}", headers=headers).json()
        assert after["item"]["status"] == "completed" and after["snapshot"]["drafted_notice"]["body"]


# ------------------------------------------------------------------ Gemini toggle


def test_gemini_toggle_reflects_backend_state_and_blocks_audits(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers = make_user(c, "erin")
        assert c.get("/api/config").json()["gemini_enabled"] is True
        assert c.post("/api/settings/gemini", json={"enabled": False}).status_code == 401  # auth required

        tid = read_sse(c, headers=headers)[-1][1]["thread_id"]  # enabled: audits run

        off = c.post("/api/settings/gemini", headers=headers, json={"enabled": False})
        assert off.status_code == 200 and off.json()["gemini_enabled"] is False
        assert c.get("/api/config").json()["gemini_enabled"] is False

        blocked = c.post("/api/audit/stream", headers=headers, json={"text": TEXT})
        assert blocked.status_code == 409 and "disabled" in blocked.json()["detail"]
        # drafting (an LLM step) is blocked too; cancelling stays allowed
        approve_blocked = c.post(f"/api/audit/{tid}/approve", headers=headers,
                                 json={"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"})
        assert approve_blocked.status_code == 409
        cancelled = c.post(f"/api/audit/{tid}/approve", headers=headers, json={"cancelled": True})
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "completed"

        on = c.post("/api/settings/gemini", headers=headers, json={"enabled": True})
        assert on.json()["gemini_enabled"] is True
        assert read_sse(c, headers=headers)[-1][0] == "status"  # audits run again

        assert c.post("/api/settings/gemini", headers=headers, json={"enabled": False}).json()["gemini_enabled"] is False
        # the persisted setting (not the env default) survives a restart
        with TestClient(helpers.build_app(tmp_path)) as again:
            login = again.post("/api/auth/login", json={"username": "erin", "password": "correct horse battery"})
            h = {"Authorization": f"Bearer {login.json()['access_token']}"}
            assert again.get("/api/config").json()["gemini_enabled"] is False


def test_missing_server_gemini_key_is_rejected(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    from backend.main import create_app

    app = create_app(
        db_path=str(tmp_path / "nokey.sqlite"),
        db_url=helpers.sqlite_url(tmp_path / "nokey-rel.sqlite"),
        jwt_secret=helpers.JWT_SECRET,
    )
    with TestClient(app) as c:
        headers = make_user(c, "farah")
        r = c.post("/api/audit/stream", headers=headers, json={"text": TEXT})
        assert r.status_code == 400 and "GEMINI_API_KEY" in r.json()["detail"]
        assert c.get("/api/config").json()["has_server_key"] is False


# ------------------------------------------------------------------ WebSocket progress


def _ws_messages(client, thread_id, token):
    url = f"/api/ws/audits?token={token}&thread_id={thread_id}"
    with client.websocket_connect(url) as ws:
        messages = []
        while True:
            msg = ws.receive_json()
            messages.append(msg)
            if msg.get("type") in ("closed", "error"):
                return messages
            if len(messages) > 64:
                raise AssertionError("websocket never closed")


def test_websocket_replays_real_audit_progress(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers = make_user(c, "gina")
        token = headers["Authorization"].split(" ", 1)[1]
        tid = read_sse(c, headers=headers)[-1][1]["thread_id"]

        msgs = _ws_messages(c, tid, token)
        types = [m["type"] for m in msgs]
        assert types[0] == "thread" and "node" in types and "result" in types and types[-1] == "closed"
        node_msgs = [m for m in msgs if m["type"] == "node"]
        assert {m["data"]["node"] for m in node_msgs} >= {
            "ingest_parser", "audit_planner", "clause_investigator", "quote_verifier", "risk_scorer"}
        assert all(m.get("message") for m in node_msgs)  # human-readable stage labels
        assert all(m["thread_id"] == tid for m in msgs)
        assert not any("fallback_used" in json.dumps(m) for m in msgs)


def test_websocket_requires_valid_token_and_ownership(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers_owner = make_user(c, "hugo")
        headers_other = make_user(c, "ivan")
        token = headers_owner["Authorization"].split(" ", 1)[1]
        other_token = headers_other["Authorization"].split(" ", 1)[1]
        tid = read_sse(c, headers=headers_owner)[-1][1]["thread_id"]

        with pytest.raises(WebSocketDisconnect) as bad_token:
            with c.websocket_connect(f"/api/ws/audits?token=not-a-jwt&thread_id={tid}") as ws:
                ws.receive_json()
        assert bad_token.value.code == 4401

        with pytest.raises(WebSocketDisconnect) as foreign:
            with c.websocket_connect(f"/api/ws/audits?token={other_token}&thread_id={tid}") as ws:
                ws.receive_json()
        assert foreign.value.code == 4404

        with pytest.raises(WebSocketDisconnect) as malformed:
            with c.websocket_connect(f"/api/ws/audits?token={token}&thread_id=not-a-uuid") as ws:
                ws.receive_json()
        assert malformed.value.code == 4400

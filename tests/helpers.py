"""Shared helpers for the API tests: scripted LLM, app/client factory, auth plumbing."""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from backend.main import create_app  # noqa: E402
from src.graph import LLMError  # noqa: E402
from sqlalchemy.engine import URL  # noqa: E402
from src.state import (  # noqa: E402
    AuditCheck,
    AuditPlan,
    DraftedNotice,
    Finding,
    FindingsResult,
)

TEXT = "1. Cancellation\nYou must send a written request by certified mail at least 60 days before renewal."
QUOTE = "You must send a written request by certified mail at least 60 days before renewal."
JWT_SECRET = "test-secret-for-pytest-only-32chars"


class ScriptedLLM:
    """Scripted responses; Exception instances in the script are raised. Queues are refilled
    from the original script when exhausted, so one client can serve several audits."""

    def __init__(self, script, delay=0.0):
        self.script = {k: list(v) for k, v in script.items()} if script else {}
        self._queues = {k: list(v) for k, v in self.script.items()}
        self.delay = delay

    def structured(self, schema, system, user):
        if self.delay:
            time.sleep(self.delay)
        if schema not in self._queues:
            raise LLMError(f"unscripted {getattr(schema, '__name__', schema)}")
        queue = self._queues[schema]
        if not queue:
            queue = list(self.script[schema])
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


def sqlite_url(path) -> str:
    """Quote the path properly (pytest temp dirs contain spaces on Windows)."""
    return URL.create("sqlite+pysqlite", database=str(path))


def build_app(tmp_path, script=None, delay=0.0, db_file="api.sqlite"):
    """Create the FastAPI app bound to a throwaway SQLite relational store."""
    if script is None:
        script = good_script()
    return create_app(
        llm=ScriptedLLM(script, delay),
        db_path=str(tmp_path / "ckpt.sqlite"),
        db_url=sqlite_url(tmp_path / db_file),
        jwt_secret=JWT_SECRET,
    )


def auth_headers(client, username="alice", password="correct horse battery"):
    r = client.post("/api/auth/signup", json={
        "username": username, "email": f"{username}@example.com", "password": password})
    assert r.status_code == 201, r.text
    token = r.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def read_sse(client, text=TEXT, headers=None, engine=None, force_rerun=False):
    events, name = [], None
    payload = {"text": text, "force_rerun": force_rerun}
    if engine:
        payload["engine"] = engine
    with client.stream("POST", "/api/audit/stream", json=payload, headers=headers) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("event:"):
                name = line.split(":", 1)[1].strip()
            elif line.startswith("data:") and name:
                events.append((name, json.loads(line.split(":", 1)[1])))
    return events

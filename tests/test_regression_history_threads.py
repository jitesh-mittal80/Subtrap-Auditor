"""Regression tests: thread_id-keyed friction/risk persistence (identical titles never
swap scores), full input-text persistence + history-detail restoration, and legacy-row
backwards compatibility for audits stored before ``input_text`` existed."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

import helpers  # noqa: E402
from backend.db import AuditRun, User  # noqa: E402
from backend.store import update_audit  # noqa: E402
from fixtures import NORTHSTAR_NOTES_TEXT  # noqa: E402

TITLE_LINE = "SHARED CAMPAIGN TITLE"
TEXT_A = f"{TITLE_LINE}\n\n1. Cancellation\n{helpers.QUOTE}\n\n2. Extra section unique to run A with distinct wording."
TEXT_B = f"{TITLE_LINE}\n\n1. Cancellation\n{helpers.QUOTE}\n\n2. A completely different second section for run B."
ACTION = {"selected_ids": ["F1"], "action_type": "Cancellation & Refund Demand Email"}


def test_same_title_runs_keep_scores_keyed_by_thread_id(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers = helpers.auth_headers(c, username="twin")

        tid_a = helpers.read_sse(c, text=TEXT_A, headers=headers)[-1][1]["thread_id"]
        tid_b = helpers.read_sse(c, text=TEXT_B, headers=headers)[-1][1]["thread_id"]
        assert tid_a != tid_b

        hist = c.get("/api/audits", headers=headers).json()
        assert hist["total"] == 2
        by_thread = {i["thread_id"]: i for i in hist["items"]}
        assert {i["title"] for i in hist["items"]} == {TITLE_LINE[:120]}  # identical titles...
        assert set(by_thread) == {tid_a, tid_b}                            # ...but thread-keyed rows

        detail_a = c.get(f"/api/audits/{tid_a}", headers=headers).json()
        detail_b = c.get(f"/api/audits/{tid_b}", headers=headers).json()
        score_a, grade_a = detail_a["item"]["friction_score"], detail_a["item"]["risk_grade"]
        assert detail_a["snapshot"]["thread_id"] == tid_a and detail_b["snapshot"]["thread_id"] == tid_b
        assert detail_a["input_text"] == TEXT_A and detail_b["input_text"] == TEXT_B

        approved = c.post(f"/api/audit/{tid_a}/approve", headers=headers, json=ACTION)
        assert approved.status_code == 200 and approved.json()["status"] == "completed"
        assert approved.json()["snapshot"]["thread_id"] == tid_a

        after_a = c.get(f"/api/audits/{tid_a}", headers=headers).json()
        after_b = c.get(f"/api/audits/{tid_b}", headers=headers).json()
        assert after_a["item"]["status"] == "completed" and after_a["snapshot"]["drafted_notice"]
        assert after_b["item"]["status"] == "paused_for_approval" and not after_b["snapshot"].get("drafted_notice")
        assert after_b["item"]["friction_score"] == score_a and after_b["item"]["risk_grade"] == grade_a
        assert after_a["input_text"] == TEXT_A and after_b["input_text"] == TEXT_B


def test_store_updates_only_the_target_thread_row(tmp_path):
    app = helpers.build_app(tmp_path)
    with TestClient(app) as c:
        helpers.auth_headers(c, username="store-unit")  # ensures a real owning user row exists
        factory = c.app.state.session_factory
        with factory() as session:
            owner = session.execute(select(User)).scalar_one()
            session.add_all([
                AuditRun(thread_id="11111111-1111-1111-1111-111111111111", user_id=owner.id,
                         title="same title", engine="python", status="paused_for_approval"),
                AuditRun(thread_id="22222222-2222-2222-2222-222222222222", user_id=owner.id,
                         title="same title", engine="python", status="paused_for_approval"),
            ])
            session.commit()
            assert len(session.execute(select(AuditRun)).scalars().all()) == 2

        update_audit(factory, "11111111-1111-1111-1111-111111111111", {
            "thread_id": "11111111-1111-1111-1111-111111111111", "status": "completed",
            "engine": "python", "friction_score": 99, "risk_grade": "F",
            "severity_breakdown": {}, "category_breakdown": {},
        })
        with factory() as session:
            rows = {r.thread_id: r for r in session.execute(select(AuditRun)).scalars()}
        assert rows["11111111-1111-1111-1111-111111111111"].friction_score == 99
        assert rows["11111111-1111-1111-1111-111111111111"].risk_grade == "F"
        assert rows["22222222-2222-2222-2222-222222222222"].friction_score is None
        assert rows["22222222-2222-2222-2222-222222222222"].risk_grade is None
        assert rows["22222222-2222-2222-2222-222222222222"].status == "paused_for_approval"


def test_full_input_text_persists_and_restores_per_thread(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers = helpers.auth_headers(c, username="input-keeper")

        tid_a = helpers.read_sse(c, text=NORTHSTAR_NOTES_TEXT, headers=headers, engine="python")[-1][1]["thread_id"]
        tid_b = helpers.read_sse(c, text=TEXT_A, headers=headers)[-1][1]["thread_id"]  # llm scripted run

        detail_a = c.get(f"/api/audits/{tid_a}", headers=headers).json()
        detail_b = c.get(f"/api/audits/{tid_b}", headers=headers).json()
        assert detail_a["input_text"] == NORTHSTAR_NOTES_TEXT and detail_a["item"]["engine"] == "python"
        assert detail_b["input_text"] == TEXT_A and detail_b["item"]["engine"] == "llm"

        # cached replay of the same python input still stores the full text on its own thread row
        tid_c = helpers.read_sse(c, text=NORTHSTAR_NOTES_TEXT, headers=headers, engine="python")[-1][1]["thread_id"]
        assert tid_c != tid_a
        detail_c = c.get(f"/api/audits/{tid_c}", headers=headers).json()
        assert detail_c["input_text"] == NORTHSTAR_NOTES_TEXT and detail_c["snapshot"]["cached"] is True

        # history items stay thread-keyed and expose per-run scores
        hist = c.get("/api/audits", headers=headers).json()
        assert hist["total"] == 3 and {i["thread_id"] for i in hist["items"]} == {tid_a, tid_b, tid_c}


def test_legacy_rows_without_input_text_still_return_details(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        headers = helpers.auth_headers(c, username="legacy")
        tid = helpers.read_sse(c, text=TEXT_B, headers=headers)[-1][1]["thread_id"]

        with c.app.state.session_factory() as session:  # simulate a pre-003 row
            row = session.execute(select(AuditRun).where(AuditRun.thread_id == tid)).scalar_one()
            row.input_text = None
            session.commit()

        detail = c.get(f"/api/audits/{tid}", headers=headers)
        assert detail.status_code == 200
        body = detail.json()
        assert body["input_text"] is None            # explicit null instead of an error
        assert body["snapshot"] and body["item"]["thread_id"] == tid

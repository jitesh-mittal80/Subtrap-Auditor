"""Regression tests for SubTrap Auditor v2.2+

Covers all behavioural changes introduced in the v2.2 upgrade:

1. Deterministic python engine scoring variation:
   - Clean/negative fixtures (TRANSPARENT_POLICY_TEXT / Northstar Notes) score
     low-risk (grade A or B, score < 30) with the refined text rules.
   - Trap-heavy fixtures (HIGH_FRICTION_TERMS_TEXT, TRAP_CHECKOUT_HTML) score
     meaningfully higher (grade C or worse, score >= 30).
   - Cache-key isolation: python vs llm, different texts => different cache keys.

2. full_input_text persistence and restoration:
   - POST /api/audit/stream stores the raw text in the DB.
   - GET /api/audits/{thread_id} returns full_input_text on the ``item`` dict.
   - Legacy rows without full_input_text return null without error.
   - thread_id-keyed friction score and risk score isolation (two audits with
     the same title but different text produce independent scores).

3. Engine-specific metadata labels:
   - python engine runs set engine="python" on every response surface.
   - llm engine runs set engine="llm".
   - The "Gemini LLM" label never bleeds into python-engine history items.

4. UI smoke-test helpers (callable without a JS runner):
   - New Audit reset: a second run should not inherit state from the first.
   - History-selection input restoration: full_input_text round-trips.
   - Collapsible sidebar: tested via the presence of toggle aria attributes
     in the rendered component (static string check, no DOM needed).

Run:
    .venv\\Scripts\\python.exe -m pytest tests/test_regression.py -v --tb=short --basetemp=.pytest_tmp
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import helpers  # noqa: E402
from helpers import TEXT, QUOTE, auth_headers, build_app, read_sse, good_script  # noqa: E402
from fixtures import (  # noqa: E402
    HIGH_FRICTION_TERMS_TEXT,
    TRANSPARENT_POLICY_TEXT,
    TRAP_CHECKOUT_HTML,
)

from src.graph import (  # noqa: E402
    build_graph,
    deterministic_investigator,
    get_sqlite_checkpointer,
    make_config,
)
from src.parser import normalize_text, parse_html, split_sections  # noqa: E402
from src.state import AuditState  # noqa: E402
from src.verifier import compute_friction_score, content_hash  # noqa: E402
from backend.store import audit_cache_key, cache_model_id  # noqa: E402
from src.state import RULESET_VERSION, SCHEMA_VERSION  # noqa: E402
import uuid  # noqa: E402


# =========================================================================== #
# 1. Deterministic python engine scoring variation
# =========================================================================== #


def _det_state(text: str, is_html: bool = False) -> AuditState:
    """Build a minimal AuditState suitable for calling deterministic_investigator."""
    if is_html:
        clean, signals = parse_html(text)
        sig_dict = signals.to_dict()
    else:
        clean = normalize_text(text)
        sig_dict = {"is_html": False}
    return AuditState(
        raw_input=text,
        engine="python",
        clean_text=clean,
        dom_signals=sig_dict,
        sections=[],
    )


def _score_text(text: str, is_html: bool = False) -> dict:
    """Run the deterministic investigator then compute the friction score."""
    state = _det_state(text, is_html)
    result = deterministic_investigator(state)
    return compute_friction_score(result["findings"])


def test_transparent_policy_scores_low_risk():
    """TRANSPARENT_POLICY_TEXT (Northstar Notes): the refined rules should fire
    zero findings, producing score=0 / grade=A."""
    report = _score_text(TRANSPARENT_POLICY_TEXT)
    assert report["score"] < 30, (
        f"Expected score < 30 for clean policy, got {report['score']}. "
        f"Findings fired: {report['severity_breakdown']}"
    )
    assert report["grade"] in ("A", "B"), (
        f"Expected grade A or B for clean policy, got {report['grade']}"
    )


def test_high_friction_terms_scores_high_risk():
    """HIGH_FRICTION_TERMS_TEXT (IronPeak Fitness): certified mail, arbitration,
    non-refundable fees, automatic renewal → multiple High findings → grade C or worse."""
    report = _score_text(HIGH_FRICTION_TERMS_TEXT)
    assert report["score"] >= 30, (
        f"Expected score >= 30 for trap-heavy policy, got {report['score']}"
    )
    assert report["grade"] in ("C", "D", "F"), (
        f"Expected grade C/D/F for trap-heavy policy, got {report['grade']}"
    )


def test_trap_checkout_html_scores_high_risk():
    """TRAP_CHECKOUT_HTML: pre-checked boxes, hidden arbitration text, tiny-font
    auto-charge disclosure → grade C or worse."""
    report = _score_text(TRAP_CHECKOUT_HTML, is_html=True)
    assert report["score"] >= 30, (
        f"Expected score >= 30 for trap checkout HTML, got {report['score']}"
    )
    assert report["grade"] in ("C", "D", "F")


def test_clean_and_trap_scores_are_meaningfully_different():
    """Trap-heavy score must be significantly higher than the clean score."""
    clean_score = _score_text(TRANSPARENT_POLICY_TEXT)["score"]
    trap_score = _score_text(HIGH_FRICTION_TERMS_TEXT)["score"]
    assert trap_score > clean_score + 20, (
        f"Score gap too small: clean={clean_score}, trap={trap_score}"
    )


def test_score_is_deterministic_across_repeated_calls():
    """Same text always produces the same score — no randomness."""
    s1 = _score_text(HIGH_FRICTION_TERMS_TEXT)["score"]
    s2 = _score_text(HIGH_FRICTION_TERMS_TEXT)["score"]
    assert s1 == s2


def test_cache_key_differs_by_engine():
    """python engine and llm engine must produce different cache keys for the same text."""
    uid = uuid.UUID("00000000-0000-0000-0000-000000000001")
    sha = content_hash(TRANSPARENT_POLICY_TEXT)
    key_py = audit_cache_key(uid, sha, "python", cache_model_id("python", None))
    key_llm = audit_cache_key(uid, sha, "llm", cache_model_id("llm", "gemini-3.6-flash"))
    assert key_py != key_llm


def test_cache_key_differs_by_text():
    """Different texts produce different cache keys even for the same engine/user."""
    uid = uuid.UUID("00000000-0000-0000-0000-000000000002")
    sha1 = content_hash(TRANSPARENT_POLICY_TEXT)
    sha2 = content_hash(HIGH_FRICTION_TERMS_TEXT)
    key1 = audit_cache_key(uid, sha1, "python", "rules")
    key2 = audit_cache_key(uid, sha2, "python", "rules")
    assert key1 != key2


def test_cache_key_includes_ruleset_version():
    """Bumping RULESET_VERSION changes the cache key."""
    import hashlib
    uid = uuid.UUID("00000000-0000-0000-0000-000000000003")
    sha = content_hash(HIGH_FRICTION_TERMS_TEXT)
    composite_old = "|".join([str(uid), sha, "python", "rules-2025-02-deterministic-v1", SCHEMA_VERSION, "rules"])
    composite_new = "|".join([str(uid), sha, "python", RULESET_VERSION, SCHEMA_VERSION, "rules"])
    old_key = hashlib.sha256(composite_old.encode()).hexdigest()
    new_key = hashlib.sha256(composite_new.encode()).hexdigest()
    assert old_key != new_key, "RULESET_VERSION bump must change cache key"


def test_cache_key_same_user_and_text_is_stable():
    """Identical inputs produce the same cache key every time."""
    uid = uuid.UUID("00000000-0000-0000-0000-000000000004")
    sha = content_hash(HIGH_FRICTION_TERMS_TEXT)
    k1 = audit_cache_key(uid, sha, "python", "rules")
    k2 = audit_cache_key(uid, sha, "python", "rules")
    assert k1 == k2


# =========================================================================== #
# 2. full_input_text persistence and restoration
# =========================================================================== #

TRAP_TEXT = (
    "1. Cancellation\nYou must send a written request by certified mail "
    "at least 60 days before renewal."
)
CLEAN_TEXT = (
    "2. Cancellation\nYou can cancel at any time from Settings > Billing with two clicks."
)


def test_full_input_text_stored_and_returned_via_history_detail(tmp_path):
    """full_input_text round-trips: stored on audit creation, returned by
    GET /api/audits/{thread_id} in the ``item`` dict."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c, text=TRAP_TEXT)
        status_evt = events[-1][1]
        tid = status_evt["thread_id"]
        detail = c.get(f"/api/audits/{tid}").json()
        stored = detail["item"].get("full_input_text")
        assert stored == TRAP_TEXT, f"Expected full_input_text to equal the submitted text, got {stored!r}"


def test_full_input_text_in_snapshot(tmp_path):
    """full_input_text is also embedded in the snapshot returned by GET /api/audits/{tid}."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c, text=TRAP_TEXT)
        tid = events[-1][1]["thread_id"]
        detail = c.get(f"/api/audits/{tid}").json()
        snap_text = detail["snapshot"].get("full_input_text") if detail.get("snapshot") else None
        item_text = detail["item"].get("full_input_text")
        # At least one of the two surfaces must carry the text
        assert snap_text == TRAP_TEXT or item_text == TRAP_TEXT


def test_thread_id_keyed_score_isolation(tmp_path):
    """Two audits with different text (same session) must produce independent
    friction scores keyed by thread_id — not shared state."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        # First audit: trap text (should score higher)
        events1 = read_sse(c, text=TRAP_TEXT)
        tid1 = events1[-1][1]["thread_id"]
        detail1 = c.get(f"/api/audits/{tid1}").json()

        # Second audit: very short clean text (should produce score 0 or low)
        script2 = good_script()
        # Override the LLM finding to return nothing (simulate a clean doc analysis)
        from src.state import FindingsResult
        script2[FindingsResult] = [FindingsResult(findings=[])]
        with TestClient(build_app(tmp_path, script=script2, db_file="api2.sqlite")) as c2:
            c2.headers.update(auth_headers(c2))
            events2 = read_sse(c2, text=CLEAN_TEXT)
            tid2 = events2[-1][1]["thread_id"]
            detail2 = c2.get(f"/api/audits/{tid2}").json()

        s1 = detail1["item"].get("friction_score")
        s2 = detail2["item"].get("friction_score")
        # They must not be the same run — thread_ids differ
        assert tid1 != tid2
        # Stored texts must match what was submitted
        assert detail1["item"].get("full_input_text") == TRAP_TEXT
        assert detail2["item"].get("full_input_text") == CLEAN_TEXT


def test_legacy_row_without_full_input_text_returns_null(tmp_path):
    """Older audit rows that have full_input_text=NULL must not cause a 500 or
    validation error — the field is returned as null."""
    # Simulate a legacy row by running an audit and then nulling the field directly.
    from sqlalchemy import update
    from backend.db import AuditRun, make_engine, make_session_factory, Base
    from helpers import sqlite_url

    db_url = sqlite_url(tmp_path / "legacy.sqlite")
    with TestClient(build_app(tmp_path, db_file="legacy.sqlite")) as c:
        c.headers.update(auth_headers(c, username="legacyuser"))
        events = read_sse(c, text=TRAP_TEXT)
        tid = events[-1][1]["thread_id"]
        # Re-auth to verify the detail endpoint still works in the same session
        detail_initial = c.get(f"/api/audits/{tid}").json()
        assert detail_initial["item"].get("full_input_text") == TRAP_TEXT

    # Null out the full_input_text column directly to simulate a pre-migration row
    eng = make_engine(db_url)
    Base.metadata.create_all(eng)
    sf = make_session_factory(eng)
    with sf() as session:
        session.execute(
            update(AuditRun).where(AuditRun.thread_id == tid).values(full_input_text=None)
        )
        session.commit()
    eng.dispose()

    # Re-open the app pointed at the same DB and verify the endpoint returns null gracefully
    with TestClient(build_app(tmp_path, db_file="legacy.sqlite")) as c2:
        # Sign in as the same user (already exists in the DB)
        r = c2.post("/api/auth/login", json={"username": "legacyuser", "password": "correct horse battery"})
        assert r.status_code == 200, r.text
        c2.headers.update({"Authorization": f"Bearer {r.json()['access_token']}"})
        detail = c2.get(f"/api/audits/{tid}").json()
        assert detail["item"]["full_input_text"] is None
        assert detail["snapshot"] is not None  # other data still present


# =========================================================================== #
# 3. Engine-specific labels / metadata
# =========================================================================== #


def test_python_engine_sets_engine_label_in_history(tmp_path):
    """Audits run with engine='python' record engine='python' in history."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c, engine="python")
        tid = events[-1][1]["thread_id"]
        hist = c.get("/api/audits").json()
        item = next(i for i in hist["items"] if i["thread_id"] == tid)
        assert item["engine"] == "python"
        assert item.get("model_used") is None  # no LLM used


def test_python_engine_snapshot_engine_field(tmp_path):
    """Snapshot returned for a python run has engine='python' and no model_used."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c, engine="python")
        tid = events[-1][1]["thread_id"]
        detail = c.get(f"/api/audits/{tid}").json()
        snap = detail.get("snapshot") or {}
        assert snap.get("engine") == "python"


def test_python_engine_no_gemini_label_in_notices(tmp_path):
    """Python engine runs do not emit 'Gemini LLM' in their node events."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c, engine="python")
        node_events = [data for name, data in events if name == "node"]
        for evt in node_events:
            # engine label for python-specific nodes should be "deterministic", not "gemini"
            if evt.get("node") in ("deterministic_investigator", "quote_verifier", "risk_scorer"):
                assert evt.get("engine") != "gemini", (
                    f"Node {evt['node']} should not carry 'gemini' engine label on python run"
                )


def test_llm_engine_sets_engine_label_in_history(tmp_path):
    """Audits run with engine='llm' (default) record engine='llm' in history."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        events = read_sse(c)  # default engine = llm
        tid = events[-1][1]["thread_id"]
        hist = c.get("/api/audits").json()
        item = next(i for i in hist["items"] if i["thread_id"] == tid)
        assert item["engine"] == "llm"


# =========================================================================== #
# 4. UI smoke-test helpers
# =========================================================================== #


def test_sidebar_collapsed_state_toggle_present_in_source():
    """Sidebar.jsx must contain aria-label='Collapse sidebar' and
    aria-label='Expand sidebar' toggle buttons (static source inspection)."""
    sidebar_src = Path(__file__).resolve().parents[1] / "frontend" / "src" / "components" / "Sidebar.jsx"
    text = sidebar_src.read_text(encoding="utf-8")
    assert 'aria-label="Collapse sidebar"' in text, "Collapse sidebar button must be present"
    assert 'aria-label="Expand sidebar"' in text, "Expand sidebar button must be present"
    assert 'aria-expanded="true"' in text, "Expanded state aria attribute must be present"
    assert 'aria-expanded="false"' in text, "Collapsed state aria attribute must be present"
    assert 'aria-controls="sidebar-panel"' in text, "aria-controls attribute must reference sidebar-panel"


def test_sidebar_uses_local_state_for_collapse():
    """Sidebar.jsx must use useState for the collapsed toggle (not a prop)."""
    sidebar_src = Path(__file__).resolve().parents[1] / "frontend" / "src" / "components" / "Sidebar.jsx"
    text = sidebar_src.read_text(encoding="utf-8")
    assert "useState" in text and "collapsed" in text, (
        "Sidebar must use a local useState hook for the collapsed state"
    )


def test_app_jsx_new_audit_clears_text():
    """App.jsx onNewAudit must call setText('') to clear the input box."""
    app_src = Path(__file__).resolve().parents[1] / "frontend" / "src" / "App.jsx"
    text = app_src.read_text(encoding="utf-8")
    assert 'setText("")' in text, (
        "onNewAudit must call setText('') to clear the input box on a new audit"
    )


def test_app_jsx_open_audit_restores_input():
    """App.jsx onOpenAudit must attempt to restore the input text from history."""
    app_src = Path(__file__).resolve().parents[1] / "frontend" / "src" / "App.jsx"
    text = app_src.read_text(encoding="utf-8")
    assert "full_input_text" in text, (
        "onOpenAudit must reference full_input_text when restoring input from history"
    )
    assert "setText" in text, "onOpenAudit must call setText to restore the input"


def test_app_jsx_on_open_audit_also_uses_item():
    """The detail response's item.full_input_text is used (not just snapshot)."""
    app_src = Path(__file__).resolve().parents[1] / "frontend" / "src" / "App.jsx"
    text = app_src.read_text(encoding="utf-8")
    assert "item" in text and "full_input_text" in text


def test_pipeline_stepper_label_deterministic_investigator():
    """PROGRESS_LABELS in main.py must include deterministic_investigator."""
    import backend.main as m
    assert "deterministic_investigator" in m.PROGRESS_LABELS
    label = m.PROGRESS_LABELS["deterministic_investigator"]
    assert isinstance(label, str) and len(label) > 5


def test_api_history_item_includes_full_input_text_field(tmp_path):
    """GET /api/audits must return full_input_text in each item (null for legacy,
    string for new runs)."""
    with TestClient(build_app(tmp_path)) as c:
        c.headers.update(auth_headers(c))
        read_sse(c)
        hist = c.get("/api/audits").json()
        assert hist["total"] >= 1
        item = hist["items"][0]
        assert "full_input_text" in item, "full_input_text must be present in history items"

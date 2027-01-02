"""Regression tests: deterministic python-engine scoring variation, cache-key isolation,
engine-accurate pipeline labels (rule-based investigator only on python runs; Gemini
investigator + Gemini LLM citation repair on llm runs), and citation-repair execution."""
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

import helpers  # noqa: E402
from backend.main import node_engine_for, node_event  # noqa: E402
from backend.store import audit_cache_key, cache_model_id  # noqa: E402
from fixtures import (  # noqa: E402
    AMAZON_PRIVACY_NOTICE_TEXT,
    HIGH_FRICTION_TERMS_TEXT,
    MODERATE_TERMS_TEXT,
    NORTHSTAR_NOTES_TEXT,
    TRANSPARENT_POLICY_TEXT,
)
from src.graph import citation_repair  # noqa: E402
from src.graph import LLMError  # noqa: E402
from src.verifier import normalize_for_match, verify_quote  # noqa: E402

TRAP = HIGH_FRICTION_TERMS_TEXT
CLEAN_FIXTURES = [TRANSPARENT_POLICY_TEXT, NORTHSTAR_NOTES_TEXT, AMAZON_PRIVACY_NOTICE_TEXT]

SOURCE = (
    "1. Billing\nYour subscription renews automatically each month until cancelled.\n\n"
    "2. Cancellation\nTo cancel you must send a written request by certified mail to our headquarters."
)
SHIFTED_QUOTE = "Your subscription renews automatically each month until  cancelled"  # whitespace-mangled
UNRECOVERABLE = "An entirely fabricated clause about lifetime deposits and fee waivers."


class NoopLLM:
    def structured(self, schema, system, user):
        raise LLMError("python engine must not call the LLM")


def python_snapshot(client, text, force_rerun=False):
    events = helpers.read_sse(client, text=text, engine="python", force_rerun=force_rerun)
    assert events[-1][0] == "status"
    status = events[-1][1]
    assert status["engine"] == "python"
    result = next(e for n, e in events if n == "result")
    return status, result, [e for n, e in events if n == "node"]


# ------------------------------------------------------------------ scoring variation


@pytest.mark.parametrize("clean", CLEAN_FIXTURES)
def test_clean_negative_fixtures_score_low(tmp_path, clean):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))
        status, result, nodes = python_snapshot(c, clean)
        assert result["friction_score"] == 0 and result["risk_grade"] == "A"
        assert result["verified_findings"] == [] and result["severity_breakdown"]["High"] == 0
        assert {n["node"] for n in nodes} >= {"ingest_parser", "deterministic_investigator", "quote_verifier", "risk_scorer"}
        hist = c.get("/api/audits").json()
        assert hist["items"][0]["friction_score"] == 0 and hist["items"][0]["risk_grade"] == "A"


def test_trap_heavy_policy_scores_high_across_categories(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))
        status, result, nodes = python_snapshot(c, TRAP)
        findings = result["verified_findings"]
        assert len(findings) >= 3
        assert result["friction_score"] >= 60 and result["risk_grade"] in {"D", "F"}
        categories = {f["category"] for f in findings}
        assert {"Roach Motel", "Forced Continuity", "Hidden Costs", "Misdirection"} <= categories
        assert all(f.get("start_offset", -1) >= 0 for f in findings)  # thread-stable grounded spans


def test_mixed_policy_scores_between_clean_and_trap(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))
        _, clean, _ = python_snapshot(c, NORTHSTAR_NOTES_TEXT)
        _, mixed, _ = python_snapshot(c, MODERATE_TERMS_TEXT)
        _, trap, _ = python_snapshot(c, TRAP)
        assert clean["friction_score"] < mixed["friction_score"] < trap["friction_score"]
        assert 0 < mixed["friction_score"] < trap["friction_score"]
        assert mixed["verified_findings"] and any(f["severity"] == "Medium" for f in mixed["verified_findings"])


# ------------------------------------------------------------------ cache-key isolation


def test_cache_key_isolates_text_engine_model_and_user():
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    sha1, sha2 = "a" * 64, "b" * 64
    base = audit_cache_key(user_a, sha1, "python", cache_model_id("python", None))
    assert base == audit_cache_key(user_a, sha1, "python", "rules")
    assert base != audit_cache_key(user_a, sha2, "python", "rules")            # different normalized text
    assert base != audit_cache_key(user_a, sha1, "llm", cache_model_id("llm", "gemini-3.6-flash"))
    assert base != audit_cache_key(user_a, sha1, "llm", cache_model_id("llm", "gemini-3.8-flash"))
    assert base != audit_cache_key(user_b, sha1, "python", "rules")            # user-scoped, never shared


def test_result_cache_replays_only_matching_text_and_engine(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))

        _, first, _ = python_snapshot(c, TRAP)                                  # fresh python run (populates cache)
        assert first["cached"] is False
        _, replay, _ = python_snapshot(c, TRAP)                                 # identical input+engine -> replay
        assert replay["cached"] is True and replay["engine"] == "python"
        assert replay["friction_score"] == first["friction_score"]
        assert [(f["category"], f["severity"], f["start_offset"]) for f in replay["verified_findings"]] == [
            (f["category"], f["severity"], f["start_offset"]) for f in first["verified_findings"]]

        _, forced, _ = python_snapshot(c, TRAP, force_rerun=True)               # bypass flag re-executes
        assert forced["cached"] is False and forced["friction_score"] == first["friction_score"]

        _, clean, _ = python_snapshot(c, NORTHSTAR_NOTES_TEXT)                  # different text: no stale replay
        assert clean["cached"] is False and clean["friction_score"] == 0

        llm_events = helpers.read_sse(c, text=helpers.TEXT, engine="llm")             # same text, other engine: executes
        llm_result = next(e for n, e in llm_events if n == "result")
        assert llm_result["engine"] == "llm" and llm_result["cached"] is False
        assert llm_result["verified_findings"] and llm_result["verified_findings"][0]["id"] == "F1"


# ------------------------------------------------------------------ engine-accurate labels


def test_pipeline_node_badges_are_engine_accurate(tmp_path):
    with TestClient(helpers.build_app(tmp_path)) as c:
        c.headers.update(helpers.auth_headers(c))
        _, _, python_nodes = python_snapshot(c, TRAP)
        names = {n["node"] for n in python_nodes}
        assert "deterministic_investigator" in names and "audit_planner" not in names and "clause_investigator" not in names

        llm_events = helpers.read_sse(c)  # scripted LLM path
        llm_nodes = [e for n, e in llm_events if n == "node"]
        llm_names = {n["node"] for n in llm_nodes}
        assert "clause_investigator" in llm_names and "deterministic_investigator" not in llm_names
        assert "audit_planner" in llm_names
        clause = next(n for n in llm_nodes if n["node"] == "clause_investigator")
        assert clause["engine"] == "gemini"


def test_node_engine_label_mapping():
    assert node_engine_for("deterministic_investigator", "python") == "deterministic"
    assert node_engine_for("clause_investigator", "llm") == "gemini"
    assert node_engine_for("citation_repair", "llm") == "gemini"      # Gemini LLM relocation on llm runs
    assert node_engine_for("citation_repair", "python") == "deterministic"
    assert node_engine_for("action_drafter", "llm") == "gemini"
    assert node_engine_for("action_drafter", "python") == "deterministic"
    assert node_engine_for("quote_verifier", "llm") == "deterministic"


def test_node_event_carries_engine_accurate_badge():
    evt_llm = node_event("citation_repair", {"trace": []}, "llm")
    evt_py = node_event("citation_repair", {"trace": []}, "python")
    assert evt_llm["engine"] == "gemini" and evt_py["engine"] == "deterministic"
    assert evt_llm["node"] == evt_py["node"] == "citation_repair"
    for evt in (evt_llm, evt_py):
        assert set(evt) <= {"node", "engine", "detail", "level", "verified", "rejected", "repaired"}  # no runtime debug fields


# ------------------------------------------------------------------ citation repair executes (python engine)


def test_python_citation_repair_snaps_shifted_quotes_and_flags_unrecoverable():
    norm = normalize_for_match(SOURCE)
    state = {
        "engine": "python",
        "clean_text": SOURCE,
        "retry_count": 0,
        "rejected_findings": [
            {"finding": {"id": "F1", "title": "Shifted renewal quote", "category": "Forced Continuity",
                         "severity": "High", "explanation": "x", "verbatim_quote": SHIFTED_QUOTE}, "reason": "not found"},
            {"finding": {"id": "F2", "title": "Invented clause", "category": "Hidden Costs",
                         "severity": "Medium", "explanation": "y", "verbatim_quote": UNRECOVERABLE}, "reason": "not found"},
        ],
    }
    out = citation_repair(state, NoopLLM())
    assert out["retry_count"] == 1
    assert [f["id"] for f in out["findings"]] == ["F1"]
    snapped = out["findings"][0]["verbatim_quote"]
    assert snapped != SHIFTED_QUOTE and verify_quote(snapped, SOURCE).ok  # mutation repaired + grounded
    dropped = out["dropped_findings"]
    assert [d["id"] for d in dropped] == ["F2"] and "ungrounded" in dropped[0]["reason"].lower()
    assert dropped[0]["attempt"] == 1

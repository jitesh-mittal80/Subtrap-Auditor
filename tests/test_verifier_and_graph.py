"""Offline tests: deterministic verifier, HTML pre-extraction, and graph transitions.

The LLM is replaced by ``FakeLLM`` which returns scripted Pydantic objects, so no
API key or network access is needed:  ``pytest -q``
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fixtures import (  # noqa: E402
    HIGH_FRICTION_TERMS_TEXT,
    TRANSPARENT_POLICY_TEXT,
    TRAP_CHECKOUT_HTML,
)

from langgraph.types import Command  # noqa: E402

from src.graph import (  # noqa: E402
    LLMError,
    build_graph,
    get_pending_interrupt,
    get_sqlite_checkpointer,
    make_config,
    should_retry_extraction,
)
from src.parser import (  # noqa: E402
    chunk_sections,
    detect_html,
    normalize_text,
    parse_html,
    split_sections,
)
from src.state import (  # noqa: E402
    AuditCheck,
    AuditPlan,
    DraftedNotice,
    Finding,
    FindingsResult,
    RepairDecision,
    RepairResult,
)
from src.verifier import (  # noqa: E402
    compute_friction_score,
    grade_for_score,
    normalize_for_match,
    verify_findings,
    verify_quote,
)

SOURCE = (
    "TERMS OF SERVICE\n\n"
    "1. Billing\nYour subscription renews automatically each month until cancelled. "
    "The price increases to $39.99 per month after the 30-day trial ends.\n\n"
    "2. Cancellation\nTo cancel you must send a written request by certified mail to our headquarters "
    "at least 60 days before the renewal date.\n\n"
    "3. Disputes\nAll disputes must be resolved by binding arbitration and you waive your right to a class action."
)
Q_RENEW = "Your subscription renews automatically each month until cancelled."
Q_MAIL = "you must send a written request by certified mail to our headquarters"
Q_ARB = "All disputes must be resolved by binding arbitration"


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class FakeLLM:
    """Returns scripted responses per schema, in order; records every call."""

    def __init__(self, script):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []

    def structured(self, schema, system, user):
        self.calls.append(schema)
        queue = self.script.get(schema)
        if not queue:
            raise LLMError(f"No scripted response left for {schema.__name__}")
        return queue.pop(0)

    def count(self, schema):
        return sum(1 for c in self.calls if c is schema)


def finding(fid, quote, category="Forced Continuity", severity="High", confidence=0.9):
    return Finding(
        id=fid, category=category, severity=severity, title=f"Issue {fid}",
        explanation="Because reasons.", verbatim_quote=quote, dom_evidence=None, confidence=confidence,
    )


def plan():
    names = ["Auto-Renewal", "Cancellation Friction", "Hidden Fees", "Arbitration"]
    return AuditPlan(checks=[AuditCheck(name=n, focus=f"Check {n}", priority=i) for i, n in enumerate(names, 1)])


def run_until_pause(graph, text, thread="t1"):
    config = make_config(thread)
    updates = list(graph.stream({"raw_input": text}, config, stream_mode="updates"))
    nodes = [n for u in updates for n in u if n != "__interrupt__"]
    return config, nodes


@pytest.fixture
def checkpointer(tmp_path):
    return get_sqlite_checkpointer(str(tmp_path / "ckpt.sqlite"))


# --------------------------------------------------------------------------- #
# Quote verification (deterministic)
# --------------------------------------------------------------------------- #


def test_exact_quote_passes():
    r = verify_quote(Q_RENEW, SOURCE)
    assert r.ok and r.method == "exact" and r.score == 100.0


def test_whitespace_and_curly_quotes_are_normalised():
    src = "You agree that we\u2019ll charge\n  your card   monthly until you cancel."
    r = verify_quote("You agree that we'll charge your card monthly until you cancel.", src)
    assert r.ok and r.method == "exact"


def test_fuzzy_match_snaps_to_true_source_span():
    typo = "Your subscription renews automaticly each month until cancelled."
    r = verify_quote(typo, SOURCE)
    assert r.ok and r.method == "fuzzy" and r.score >= 92
    assert r.matched_text and r.matched_text.lower() in normalize_for_match(SOURCE).lower()


def test_fabricated_quote_is_rejected():
    r = verify_quote("We will automatically refund any charge within twenty four hours.", SOURCE)
    assert not r.ok and "not found" in r.reason


def test_short_and_empty_quotes_are_rejected():
    assert not verify_quote("", SOURCE).ok
    assert "too short" in verify_quote("renews", SOURCE).reason


def test_wrapping_quote_marks_are_ignored():
    assert verify_quote(f'"{Q_RENEW}"', SOURCE).ok


def test_verify_findings_splits_and_snaps():
    good = finding("F1", Q_MAIL).model_dump()
    near = finding("F2", "All disputes must be resolved by binding arbitraton").model_dump()
    bad = finding("F3", "Refunds are always granted on request, no questions asked.").model_dump()
    verified, rejected = verify_findings([good, near, bad], SOURCE)
    assert [f["id"] for f in verified] == ["F1", "F2"]
    assert verified[1]["verbatim_quote"] == "All disputes must be resolved by binding arbitration"
    assert verified[1]["original_quote"].endswith("arbitraton")
    assert [r["finding"]["id"] for r in rejected] == ["F3"] and rejected[0]["reason"]


# --------------------------------------------------------------------------- #
# Friction score
# --------------------------------------------------------------------------- #


def test_score_empty_is_zero_grade_a():
    r = compute_friction_score([])
    assert r["score"] == 0 and r["grade"] == "A"


def test_score_is_monotonic_bounded_and_severity_weighted():
    low = compute_friction_score([finding("a", "x" * 20, severity="Low").model_dump()])["score"]
    med = compute_friction_score([finding("a", "x" * 20, severity="Medium").model_dump()])["score"]
    high = compute_friction_score([finding("a", "x" * 20, severity="High").model_dump()])["score"]
    assert 0 < low < med < high <= 100
    many = compute_friction_score([finding(str(i), "x" * 20).model_dump() for i in range(40)])
    assert many["score"] <= 100 and many["grade"] == "F"


def test_grade_bands():
    assert [grade_for_score(s) for s in (0, 14, 15, 29, 30, 49, 50, 69, 70, 100)] == list("AABBCCDDFF")


# --------------------------------------------------------------------------- #
# Parser / HTML pre-extraction
# --------------------------------------------------------------------------- #


def test_detect_html_vs_text():
    assert detect_html(TRAP_CHECKOUT_HTML)
    assert detect_html("<div><p>Hello</p></div>")
    assert not detect_html(HIGH_FRICTION_TERMS_TEXT)
    assert not detect_html("if a < b and c > d then pay")


def test_html_signals_on_sneaky_sample():
    text, sig = parse_html(TRAP_CHECKOUT_HTML)
    assert {c["name"] for c in sig.prechecked_checkboxes} == {"premium_support", "identity_shield"}
    assert any(h["name"] == "auto_upgrade_to_annual" and h["suspicious"] for h in sig.hidden_inputs)
    assert any("marketing partners" in h["text"] for h in sig.hidden_text)
    assert any("authorize StreamBoost" in t["text"] for t in sig.tiny_text)
    assert any("authorize StreamBoost" in t["text"] for t in sig.low_contrast_text)
    assert any("don't want to save money" in c["text"] for c in sig.confirmshaming_candidates)
    assert "[x] Add Priority Support Plus" in text and "[ ] Send me occasional product tips" in text
    assert "csrf" not in text.lower()  # hidden inputs are signals, not text


def test_inline_style_tiny_and_invisible_text():
    html = (
        '<p style="font-size:8px;color:#ccc">Fees are non-refundable and may change without notice.</p>'
        '<span style="visibility:hidden">Secret surcharge applies to every order placed.</span>'
    )
    _, sig = parse_html(html)
    assert len(sig.tiny_text) == 1 and len(sig.low_contrast_text) == 1
    assert sig.hidden_text and sig.hidden_text[0]["reason"] == "visibility:hidden"


def test_clean_html_has_no_flags():
    html = "<div><h1>Plans</h1><p>Pro costs $8 per month. Cancel anytime in settings.</p><button>Subscribe</button></div>"
    _, sig = parse_html(html)
    assert sig.flag_count() == 0 and sig.buttons[0]["text"] == "Subscribe"


def test_normalize_and_sections_preserve_headers():
    text = normalize_text("  A   b \t c \r\n\r\n\r\n\r\nd  ")
    assert text == "A b c\n\nd"
    secs = split_sections(normalize_text(HIGH_FRICTION_TERMS_TEXT))
    titles = [s["title"] for s in secs]
    assert "3. Cancellation" in titles and "6. Dispute Resolution" in titles


def test_chunking_respects_budget_and_keeps_content():
    text = normalize_text(TRANSPARENT_POLICY_TEXT)
    secs = split_sections(text)
    chunks = chunk_sections(text, secs, max_chars=400)
    assert len(chunks) > 1 and all(len(c) <= 460 for c in chunks)
    assert "We do not sell your personal data" in "\n".join(chunks)


# --------------------------------------------------------------------------- #
# Graph state transitions
# --------------------------------------------------------------------------- #


def test_conditional_edge_logic():
    assert should_retry_extraction({"rejected_findings": [{}], "retry_count": 0}) == "citation_repair"
    assert should_retry_extraction({"rejected_findings": [{}], "retry_count": 1}) == "citation_repair"
    assert should_retry_extraction({"rejected_findings": [{}], "retry_count": 2}) == "risk_scorer"
    assert should_retry_extraction({"rejected_findings": [], "retry_count": 0}) == "risk_scorer"


def test_happy_path_pauses_then_drafts_after_resume(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[
            finding("F1", Q_RENEW, "Forced Continuity"),
            finding("F2", Q_MAIL, "Roach Motel"),
        ])],
        DraftedNotice: [DraftedNotice(subject="Cancel my account", body="Please cancel my subscription immediately.")],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)

    assert nodes == ["ingest_parser", "audit_planner", "clause_investigator", "quote_verifier", "risk_scorer"]
    payload = get_pending_interrupt(graph, config)
    assert payload and payload["type"] == "approval_request"
    assert {f["id"] for f in payload["verified_findings"]} == {"F1", "F2"}
    assert payload["friction_score"] > 0
    assert graph.get_state(config).next == ("human_approval_gate",)

    resume = {"selected_ids": ["F2"], "action_type": "Cancellation & Refund Demand Email", "sender_name": "Ana"}
    updates = list(graph.stream(Command(resume=resume), config, stream_mode="updates"))
    assert [n for u in updates for n in u] == ["human_approval_gate", "action_drafter"]

    final = graph.get_state(config).values
    assert get_pending_interrupt(graph, config) is None
    assert final["approval"]["selected_ids"] == ["F2"]
    notice = final["drafted_notice"]
    assert Q_MAIL in notice["body"]  # missing quote auto-appended deterministically
    assert Q_RENEW not in notice["body"]  # unselected finding not cited
    assert llm.count(DraftedNotice) == 1


def test_hallucinated_quote_triggers_repair_loop_and_is_logged(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[
            finding("F1", Q_RENEW),
            finding("F2", "Members forfeit all deposits if they ever miss a payment by one day."),
        ])],
        RepairResult: [RepairResult(decisions=[RepairDecision(id="F2", action="repair", verbatim_quote=Q_ARB, reason="found")])],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)

    assert nodes == [
        "ingest_parser", "audit_planner", "clause_investigator",
        "quote_verifier", "citation_repair", "quote_verifier", "risk_scorer",
    ]
    values = graph.get_state(config).values
    assert values["retry_count"] == 1
    assert {f["id"] for f in values["verified_findings"]} == {"F1", "F2"}
    assert len(values["rejection_log"]) == 1 and values["rejection_log"][0]["id"] == "F2"
    assert values["rejected_findings"] == []


def test_unsubstantiated_finding_is_dropped(checkpointer):
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", "Entirely invented clause about lifetime fees.")])],
        RepairResult: [RepairResult(decisions=[RepairDecision(id="F1", action="drop", reason="not in source")])],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)
    values = graph.get_state(config).values
    assert nodes.count("citation_repair") == 1
    assert values["verified_findings"] == [] and values["friction_score"] == 0 and values["risk_grade"] == "A"
    assert values["dropped_findings"][0]["id"] == "F1"
    assert nodes[-1] == "human_approval_gate" and get_pending_interrupt(graph, config) is None  # nothing to approve


def test_retry_budget_is_capped_at_two(checkpointer):
    bad = "Fabricated sentence number one that is not in the document at all."
    llm = FakeLLM({
        AuditPlan: [plan()],
        FindingsResult: [FindingsResult(findings=[finding("F1", bad)])],
        RepairResult: [
            RepairResult(decisions=[RepairDecision(id="F1", action="repair", verbatim_quote="Still not in the document, sorry.")]),
            RepairResult(decisions=[RepairDecision(id="F1", action="repair", verbatim_quote="Also made up by the model again.")]),
        ],
    })
    graph = build_graph(llm, checkpointer)
    config, nodes = run_until_pause(graph, SOURCE)
    values = graph.get_state(config).values
    assert nodes.count("citation_repair") == 2 and nodes.count("quote_verifier") == 3
    assert values["retry_count"] == 2
    assert values["verified_findings"] == [] and len(values["rejected_findings"]) == 1
    assert len(values["rejection_log"]) == 3


def test_planner_failure_falls_back_to_default_checks(checkpointer):
    llm = FakeLLM({FindingsResult: [FindingsResult(findings=[])]})  # no AuditPlan scripted -> LLMError
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, SOURCE)
    checks = graph.get_state(config).values["audit_plan"]
    assert 4 <= len(checks) <= 6 and [c["priority"] for c in checks] == list(range(1, len(checks) + 1))


def test_empty_input_stops_at_ingest(checkpointer):
    graph = build_graph(FakeLLM({}), checkpointer)
    config, nodes = run_until_pause(graph, "   \n ")
    assert nodes == ["ingest_parser"] and graph.get_state(config).values["error"]


def test_decline_skips_drafter(checkpointer):
    llm = FakeLLM({AuditPlan: [plan()], FindingsResult: [FindingsResult(findings=[finding("F1", Q_RENEW)])]})
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, SOURCE)
    updates = list(graph.stream(Command(resume={"cancelled": True, "selected_ids": []}), config, stream_mode="updates"))
    assert [n for u in updates for n in u] == ["human_approval_gate"]
    assert "drafted_notice" not in graph.get_state(config).values


def test_invalid_resume_payload_is_treated_as_cancel(checkpointer):
    llm = FakeLLM({AuditPlan: [plan()], FindingsResult: [FindingsResult(findings=[finding("F1", Q_RENEW)])]})
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, SOURCE)
    list(graph.stream(Command(resume={"selected_ids": ["F1"], "action_type": "Do something weird"}), config, stream_mode="updates"))
    assert graph.get_state(config).values["approval"]["cancelled"] is True


def test_html_input_flows_through_graph_with_dom_evidence(checkpointer):
    quote = "Add Priority Support Plus for $14.99/month"
    f = Finding(id="F1", category="Pre-selected Add-ons", severity="High", title="Pre-checked paid add-on",
                explanation="Paid add-on is selected by default.", verbatim_quote=quote,
                dom_evidence="pre-checked checkbox premium_support", confidence=0.95)
    llm = FakeLLM({AuditPlan: [plan()], FindingsResult: [FindingsResult(findings=[f])]})
    graph = build_graph(llm, checkpointer)
    config, _ = run_until_pause(graph, TRAP_CHECKOUT_HTML)
    values = graph.get_state(config).values
    assert values["is_html"] is True and values["dom_signals"]["prechecked_checkboxes"]
    assert values["verified_findings"][0]["dom_evidence"].startswith("pre-checked")

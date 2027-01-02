"""Frontend/UI contract smoke checks.

No JS test runner is configured in this repo, so these tests pin the UI behaviours to
their source contracts: New Audit clears the textarea, history selection restores the
stored input text, the sidebar exposes a collapsible toggle with ARIA wiring, and pipeline
labels are engine-accurate (rule-based investigator only for python; Gemini investigator
plus Gemini-LLM citation repair for llm). If a React/Vitest runner is added later, these
checks translate 1:1 into component tests.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "frontend" / "src" / "App.jsx").read_text(encoding="utf-8")
SIDEBAR = (ROOT / "frontend" / "src" / "components" / "Sidebar.jsx").read_text(encoding="utf-8")
STEPPER = (ROOT / "frontend" / "src" / "components" / "PipelineStepper.jsx").read_text(encoding="utf-8")
DASHBOARD = (ROOT / "frontend" / "src" / "components" / "FindingsDashboard.jsx").read_text(encoding="utf-8")


def test_new_audit_clears_the_input_textarea():
    assert 'setText(""); // fresh audit starts empty' in APP
    assert "onNewAudit" in APP and 'setThreadParam(null)' in APP


def test_history_selection_repopulates_the_input_from_stored_input_text():
    assert "detail.input_text" in APP                       # consumed from the history detail payload
    assert 'setText(detail.input_text)' in APP or "setText(detail.input_text)" in APP
    assert 'typeof detail.input_text === "string"' in APP   # legacy null rows leave the box untouched


def test_sidebar_is_collapsible_with_aria_wiring():
    for needle in (
        'id="app-sidebar"',
        'aria-expanded',
        'aria-controls="app-sidebar"',
        'aria-label="Collapse sidebar"',
        'aria-label="Expand sidebar"',
        "collapsed = false",
        "onToggleCollapsed",
    ):
        assert needle in SIDEBAR, needle
    assert "sidebarCollapsed" in APP and 'localStorage.getItem("subtrap-sidebar")' in APP  # persisted state


def test_pipeline_labels_are_engine_accurate():
    assert '"llm"' in STEPPER and '"python"' in STEPPER
    assert "visibleNodes(engine)" in STEPPER                     # per-engine node filtering
    assert 'engines: ["python"]' in STEPPER                      # rule-based investigator: python only
    assert 'engines: ["llm"]' in STEPPER                        # Gemini planner/investigator: llm only
    assert "Rule-based investigator" in STEPPER
    assert "Clause investigator (Gemini)" in STEPPER
    assert "Citation repair (Gemini LLM)" in STEPPER            # llm citation repair label
    assert "Citation repair (Python)" in STEPPER                # python citation repair label
    assert "node_engine_for" not in STEPPER                      # badges come from backend events + local mapping


def test_findings_ui_names_the_gemini_citation_repair_for_llm_runs():
    assert "Gemini LLM citation-repair step" in DASHBOARD
    assert "Deterministic snapping repairs shifted citations" in DASHBOARD

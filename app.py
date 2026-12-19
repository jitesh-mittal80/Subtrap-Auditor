"""SubTrap Auditor - Streamlit dashboard for the LangGraph dark-pattern audit agent.

Run with:  streamlit run app.py
"""
import html
import os
import re
import uuid
from typing import Any, Optional, Type, TypeVar

import streamlit as st
from dotenv import load_dotenv
from langgraph.types import Command
from pydantic import BaseModel

from src.graph import (
    AVAILABLE_MODELS,
    DEFAULT_MODEL,
    GeminiClient,
    LLMError,
    build_graph,
    get_pending_interrupt,
    get_sqlite_checkpointer,
    make_config,
)
from src.samples import SAMPLES
from src.state import ACTION_TYPES

load_dotenv()

DB_PATH = os.getenv("SUBTRAP_DB_PATH", "subtrap_checkpoints.sqlite")
SEV_ICON = {"High": "🔴", "Medium": "🟠", "Low": "🟡"}
SEV_ORDER = {"High": 0, "Medium": 1, "Low": 2}
CAT_COLOR = {
    "Roach Motel": "#8e24aa", "Forced Continuity": "#d81b60", "Hidden Costs": "#ef6c00",
    "Confirmshaming": "#3949ab", "Pre-selected Add-ons": "#00897b", "Misdirection": "#6d4c41",
}
NODE_META = {  # node -> (icon, engine)
    "ingest_parser": ("📥", "⚙️ deterministic"),
    "audit_planner": ("🗺️", "🤖 Gemini"),
    "clause_investigator": ("🔎", "🤖 Gemini"),
    "quote_verifier": ("🧪", "⚙️ deterministic"),
    "citation_repair": ("🔁", "🤖 Gemini"),
    "risk_scorer": ("📊", "⚙️ deterministic"),
    "human_approval_gate": ("🧑‍⚖️", "👤 human-in-the-loop"),
    "action_drafter": ("✉️", "🤖 Gemini"),
}
T = TypeVar("T", bound=BaseModel)


class ReadOnlyLLM:
    """Placeholder client used only to read checkpointed state (never invoked)."""

    def structured(self, schema: Type[T], system: str, user: str) -> T:
        raise LLMError("Read-only graph: no LLM available.")


def esc(text: Any) -> str:
    """Escape Markdown specials ($ would otherwise trigger LaTeX rendering)."""
    return re.sub(r"([\\`*_{}\[\]<>()#+!$~|])", r"\\\1", str(text or ""))


@st.cache_resource(show_spinner=False)
def get_checkpointer(path: str):
    """One shared SqliteSaver per process (persists thread state across reruns)."""
    return get_sqlite_checkpointer(path)


# --------------------------------------------------------------------------- #
# Session state
# --------------------------------------------------------------------------- #


def init_state() -> None:
    for key, default in {
        "thread_id": None, "trace": [], "error": None, "model_used": DEFAULT_MODEL, "input_text": "",
    }.items():
        st.session_state.setdefault(key, default)


def reset_thread() -> None:
    """Drop the current thread (and its persisted checkpoints) and clear the UI."""
    tid = st.session_state.get("thread_id")
    if tid:
        try:
            get_checkpointer(DB_PATH).delete_thread(tid)
        except Exception:  # older savers may lack delete_thread; the thread is orphaned harmlessly
            pass
    st.session_state.update(thread_id=None, trace=[], error=None)


def _load_sample() -> None:
    choice = st.session_state.get("sample_choice")
    st.session_state["input_text"] = SAMPLES.get(choice, st.session_state.get("input_text", ""))


def view_state(thread_id: str) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """Read the checkpointed values and pending interrupt for a thread."""
    graph = build_graph(ReadOnlyLLM(), get_checkpointer(DB_PATH))
    config = make_config(thread_id)
    return dict(graph.get_state(config).values or {}), get_pending_interrupt(graph, config)


# --------------------------------------------------------------------------- #
# Execution trace
# --------------------------------------------------------------------------- #


def trace_entry(node: str, update: Optional[dict[str, Any]]) -> dict[str, Any]:
    events = (update or {}).get("trace") or []
    last = events[-1] if events else {}
    return {"node": node, "detail": last.get("detail", "completed"), "level": last.get("level", "info")}


def render_trace(entries: list[dict[str, Any]]) -> None:
    if not entries:
        st.caption("No execution yet.")
        return
    for e in entries:
        icon, engine = NODE_META.get(e["node"], ("▫️", ""))
        prefix = "🔁 " if e.get("level") == "retry" else ""
        if e.get("level") == "pause":
            st.markdown(f"⏸️ **Paused** — {esc(e['detail'])}")
        else:
            st.markdown(f"{prefix}{icon} **`{e['node']}`** · _{engine}_  \n&nbsp;&nbsp;&nbsp;↳ {esc(e['detail'])}", unsafe_allow_html=True)


def run_stream(graph: Any, graph_input: Any, config: dict[str, Any], label: str) -> bool:
    """Stream graph updates into the live trace panel. Returns True on success."""
    status = st.status(label, expanded=True)
    placeholder = status.empty()
    try:
        for chunk in graph.stream(graph_input, config, stream_mode="updates"):
            for node, update in chunk.items():
                if node == "__interrupt__":
                    st.session_state.trace.append(
                        {"node": "human_approval_gate", "level": "pause", "detail": "waiting for your approval below"}
                    )
                else:
                    st.session_state.trace.append(trace_entry(node, update))
            with placeholder.container():
                render_trace(st.session_state.trace)
        status.update(label="Graph step complete", state="complete", expanded=False)
        return True
    except Exception as exc:
        st.session_state.error = f"{type(exc).__name__}: {exc}"
        status.update(label="Run failed", state="error")
        return False


# --------------------------------------------------------------------------- #
# Result widgets
# --------------------------------------------------------------------------- #


def badge(text: str, color: str) -> str:
    return (
        f'<span style="background:{color};color:#fff;padding:2px 10px;border-radius:12px;'
        f'font-size:0.8rem;font-weight:600">{html.escape(text)}</span>'
    )


def render_dashboard(values: dict[str, Any]) -> None:
    score = values.get("friction_score")
    if score is None:
        return
    verified = sorted(values.get("verified_findings", []), key=lambda f: (SEV_ORDER.get(f.get("severity"), 3), f.get("id", "")))
    log = values.get("rejection_log", [])
    sev = values.get("severity_breakdown", {})

    st.subheader("📊 Results dashboard")
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Consumer Friction Score", f"{score} / 100")
    c2.metric("Risk grade", values.get("risk_grade", "-"))
    c3.metric("Verified findings", len(verified))
    c4.metric("Claims rejected by verifier", len(log))

    color = "#2e7d32" if score < 30 else "#f9a825" if score < 50 else "#ef6c00" if score < 70 else "#c62828"
    st.markdown(
        f'<div style="background:#9e9e9e55;border-radius:9px;height:18px;margin:4px 0 10px">'
        f'<div style="width:{max(2, score)}%;background:{color};height:18px;border-radius:9px"></div></div>',
        unsafe_allow_html=True,
    )
    s1, s2, s3 = st.columns(3)
    s1.metric("🔴 High", sev.get("High", 0))
    s2.metric("🟠 Medium", sev.get("Medium", 0))
    s3.metric("🟡 Low", sev.get("Low", 0))
    if values.get("category_breakdown"):
        st.bar_chart(values["category_breakdown"], height=180)

    st.markdown("#### ✅ Verified findings")
    if not verified:
        st.success("No verified dark patterns found. This document looks transparent.")
    for f in verified:
        title = f"{SEV_ICON.get(f['severity'], '▫️')} {f['title']}  ·  {f['category']}"
        with st.expander(title, expanded=f["severity"] == "High"):
            st.markdown(
                badge(f["category"], CAT_COLOR.get(f["category"], "#546e7a")) + "&nbsp;" + badge(f"{f['severity']} severity", "#455a64"),
                unsafe_allow_html=True,
            )
            st.markdown(esc(f["explanation"]))
            st.markdown("**Verbatim quote from the document**")
            st.markdown("> " + esc(f["verbatim_quote"]))
            if f.get("dom_evidence"):
                st.markdown("**HTML / DOM evidence**")
                st.code(f["dom_evidence"], language="text")
            v = f.get("verification", {})
            st.caption(f"ID {f['id']} · model confidence {f.get('confidence', 0):.0%} · quote check: {v.get('method', '?')} match ({v.get('score', 0)}%)")

    with st.expander(f"🚫 Rejected / hallucinated claims caught by the deterministic verifier ({len(log)})"):
        if not log:
            st.caption("None - every quote the LLM produced was found in the source text on the first pass.")
        verified_ids = {f["id"] for f in values.get("verified_findings", [])}
        for r in log:
            outcome = "✅ later repaired and verified" if r["id"] in verified_ids else "❌ discarded"
            st.markdown(f"**[{r['id']}] {esc(r.get('title'))}** · {esc(r.get('category'))} · pass {r['attempt'] + 1} · {outcome}")
            st.code(r.get("quote") or "", language="text")
            st.caption(f"Reason: {r['reason']}")
        for d in values.get("dropped_findings", []):
            st.caption(f"Dropped by citation_repair [{d['id']}] (retry #{d['attempt']}): {d['reason']}")


def render_approval_panel(payload: dict[str, Any], thread_id: str, api_key: str) -> None:
    st.subheader("🧑‍⚖️ Human-in-the-loop action panel")
    st.caption("The graph is paused at `human_approval_gate`. Choose which verified findings to act on.")
    with st.form(f"approval_{thread_id}"):
        for f in sorted(payload["verified_findings"], key=lambda f: SEV_ORDER.get(f.get("severity"), 3)):
            st.checkbox(
                f"{SEV_ICON.get(f['severity'], '▫️')} [{f['id']}] {f['title']} ({f['category']})",
                value=f["severity"] == "High",
                key=f"sel_{thread_id}_{f['id']}",
            )
        action = st.selectbox("Notice type", payload.get("action_types", list(ACTION_TYPES)))
        col_a, col_b = st.columns(2)
        sender = col_a.text_input("Your name (optional)")
        company = col_b.text_input("Company name (optional)")
        b1, b2 = st.columns(2)
        approve = b1.form_submit_button("✅ Approve & Generate Notice", type="primary")
        decline = b2.form_submit_button("Skip drafting")

    if not (approve or decline):
        return
    if approve:
        ids = [f["id"] for f in payload["verified_findings"] if st.session_state.get(f"sel_{thread_id}_{f['id']}")]
        if not ids:
            st.warning("Select at least one finding, or choose 'Skip drafting'.")
            return
        resume = {"selected_ids": ids, "action_type": action, "sender_name": sender, "company_name": company, "cancelled": False}
        label = "Drafting notice with Gemini…"
    else:
        resume = {"cancelled": True, "selected_ids": []}
        label = "Closing out…"
    if not api_key:
        st.error("A Gemini API key is required to draft the notice.")
        return
    try:
        graph = build_graph(GeminiClient(api_key, st.session_state.model_used), get_checkpointer(DB_PATH))
    except LLMError as exc:
        st.session_state.error = str(exc)
        st.rerun()
        return
    run_stream(graph, Command(resume=resume), make_config(thread_id), label)
    st.rerun()


def render_notice(values: dict[str, Any]) -> None:
    notice = values.get("drafted_notice")
    if notice:
        st.subheader("✉️ Drafted notice")
        st.markdown(f"**Type:** {esc(notice['action_type'])}  \n**Subject:** {esc(notice['subject'])}")
        st.code(notice["body"], language="text")  # st.code has a built-in copy button
        st.download_button("⬇️ Download as .txt", f"Subject: {notice['subject']}\n\n{notice['body']}", file_name="subtrap_notice.txt")
        st.caption(notice.get("disclaimer", ""))
    elif values.get("approval", {}).get("cancelled"):
        st.info(f"No notice drafted: {values['approval'].get('reason', 'declined')}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #


def sidebar() -> tuple[str, str]:
    st.sidebar.title("🪤 SubTrap Auditor")
    st.sidebar.caption("Autonomous dark-pattern & subscription-trap detector")
    env_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    pasted = st.sidebar.text_input("GEMINI_API_KEY", type="password", placeholder="Paste key (overrides .env)")
    api_key = pasted.strip() or env_key
    if pasted.strip():
        st.sidebar.success("Using key pasted in the UI")
    elif env_key:
        st.sidebar.success("Key loaded from environment / .env")
    else:
        st.sidebar.error("No API key found - paste one above")

    models = list(AVAILABLE_MODELS)
    default_model = os.getenv("GEMINI_MODEL", DEFAULT_MODEL)
    if default_model not in models:
        models.insert(0, default_model)
    model = st.sidebar.selectbox("Gemini model", models, index=models.index(default_model))

    st.sidebar.selectbox("Sample payload", ["— paste your own —", *SAMPLES], key="sample_choice", on_change=_load_sample)
    if st.sidebar.button("🔄 Reset thread state"):
        reset_thread()
        st.rerun()
    if st.session_state.thread_id:
        st.sidebar.caption(f"thread_id: `{st.session_state.thread_id[:8]}…`")
    return api_key, model


def main() -> None:
    st.set_page_config(page_title="SubTrap Auditor", page_icon="🪤", layout="wide")
    init_state()
    api_key, model = sidebar()

    st.title("🪤 SubTrap Auditor")
    st.markdown(
        "Paste Terms of Service, a pricing/checkout page, or raw HTML. A **LangGraph** agent plans an audit, "
        "investigates with **Gemini**, then a **deterministic verifier** rejects any quote that isn't really in your document."
    )
    st.text_area("Policy text or HTML", key="input_text", height=260, placeholder="Paste text/HTML here, or pick a sample in the sidebar…")

    if st.button("🔍 Run Dark-Pattern Audit", type="primary"):
        text = st.session_state.input_text
        if not text.strip():
            st.warning("Paste some text or pick a sample first.")
        elif not api_key:
            st.error("Add a Gemini API key in the sidebar (or .env).")
        else:
            try:
                graph = build_graph(GeminiClient(api_key, model), get_checkpointer(DB_PATH))
            except LLMError as exc:
                st.session_state.error = str(exc)
            else:
                st.session_state.update(thread_id=str(uuid.uuid4()), trace=[], error=None, model_used=model)
                run_stream(graph, {"raw_input": text}, make_config(st.session_state.thread_id), f"Running audit with {model}…")
            st.rerun()

    if st.session_state.error:
        st.error(st.session_state.error)

    thread_id = st.session_state.thread_id
    if not thread_id:
        return
    values, pending = view_state(thread_id)

    with st.expander("🛰️ Live execution trace (LangGraph nodes)", expanded=True):
        render_trace(st.session_state.trace)
        log = values.get("rejection_log", [])
        if values.get("verified_findings") is not None and ("friction_score" in values):
            st.caption(
                f"Verification stats: **{len(values.get('verified_findings', []))} verified / {len(log)} rejected** "
                f"across {values.get('retry_count', 0)} retry loop(s)."
            )
    if values.get("error"):
        st.error(values["error"])
    render_dashboard(values)
    if pending:
        render_approval_panel(pending, thread_id, api_key)
    else:
        render_notice(values)


main()

import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getAudit, getConfig, streamAudit } from "./api.js";
import { clearHistory, deriveMeta, loadHistory, loadSnapshot, removeEntry, upsertEntry } from "./history.js";
import AuditInput from "./components/AuditInput.jsx";
import PipelineStepper from "./components/PipelineStepper.jsx";
import FindingsDashboard from "./components/FindingsDashboard.jsx";
import ApprovalPanel from "./components/ApprovalPanel.jsx";
import RunNotices from "./components/RunNotices.jsx";
import Sidebar from "./components/Sidebar.jsx";

const FALLBACK_MODELS = ["gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"];

function setThreadParam(threadId) {
  const url = new URL(window.location.href);
  if (threadId) url.searchParams.set("thread", threadId);
  else url.searchParams.delete("thread");
  window.history.replaceState(null, "", url);
}

function readCollapsed() {
  try {
    return localStorage.getItem("subtrap:sidebar-collapsed") === "1";
  } catch {
    return false;
  }
}

const ERROR_TITLES = {
  auth: "Gemini rejected the API key",
  request: "Gemini rejected the request",
  unavailable: "Gemini is overloaded right now",
  timeout: "The audit timed out",
};

export default function App() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  const [config, setConfig] = useState({
    has_server_key: false, default_model: FALLBACK_MODELS[0], models: FALLBACK_MODELS,
    action_types: [], max_repair_attempts: 2, input_budget_chars: 12000,
  });
  const [text, setText] = useState("");
  const [model, setModel] = useState(FALLBACK_MODELS[0]);
  const [useCustomKey, setUseCustomKey] = useState(false); // Off by default: the server's key is used
  const [apiKey, setApiKey] = useState(""); // memory only — never stored or persisted

  const [threadId, setThreadId] = useState(null);
  const [events, setEvents] = useState([]);
  const [snapshot, setSnapshot] = useState(null);
  const [llm, setLlm] = useState(null); // usage metadata from the backend (retries, notes, ...)
  const [notices, setNotices] = useState([]);
  // idle | running | paused_for_approval | completed | error | interrupted
  const [status, setStatus] = useState("idle");
  const [error, setError] = useState(null);
  const [errorMeta, setErrorMeta] = useState(null); // {kind, retryable}
  const abortRef = useRef(null);

  const [history, setHistory] = useState(() => loadHistory());
  const metaRef = useRef({}); // thread_id -> {title, snippet} captured when the run starts
  const [collapsed, setCollapsed] = useState(readCollapsed);
  const [mobileOpen, setMobileOpen] = useState(false);

  // The key is only ever sent while the switch is On.
  const effectiveKey = useCustomKey ? apiKey.trim() : "";

  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    try {
      localStorage.setItem("subtrap-theme", dark ? "dark" : "light");
    } catch {
      /* storage unavailable */
    }
  }, [dark]);

  const toggleCollapsed = () =>
    setCollapsed((c) => {
      try {
        localStorage.setItem("subtrap:sidebar-collapsed", c ? "0" : "1");
      } catch {
        /* storage unavailable */
      }
      return !c;
    });

  const onUseCustomKeyChange = (on) => {
    setUseCustomKey(on);
    if (!on) setApiKey(""); // switching Off discards the key from memory
  };

  /** Load a server snapshot into the UI. A "running" snapshot with no live stream is a stranded run. */
  const applySnapshot = useCallback((snap) => {
    setSnapshot(snap);
    setEvents(snap.trace || []);
    setThreadId(snap.thread_id);
    if (snap.llm) setLlm(snap.llm);
    if (snap.status === "running") {
      setStatus("interrupted");
      const retryDraft = snap.next_nodes?.includes("action_drafter");
      setErrorMeta({ kind: "interrupted", retryable: !retryDraft });
      setError(
        retryDraft
          ? "Drafting the notice didn't finish. You can retry it below."
          : "This audit was interrupted before it finished (for example by a page refresh or lost connection). Start a new audit to re-run it."
      );
    } else {
      setStatus(snap.status);
      setError(snap.error || null);
      setErrorMeta(null);
    }
  }, []);

  useEffect(() => {
    getConfig()
      .then((c) => {
        setConfig(c);
        setModel(c.default_model);
      })
      .catch(() => setError("Cannot reach the API. Is `uvicorn backend.main:app` running on port 8000?"));

    const existing = new URLSearchParams(window.location.search).get("thread");
    if (existing) {
      getAudit(existing)
        .then(applySnapshot)
        .catch(() => {
          setThreadParam(null);
          setError("The saved audit thread could not be loaded (it may have been deleted).");
        });
    }
  }, [applySnapshot]);

  // Keep the sidebar history in sync with the active audit.
  useEffect(() => {
    if (!threadId || status === "idle") return;
    setHistory(
      upsertEntry(
        {
          thread_id: threadId,
          ...(metaRef.current[threadId] || {}),
          status,
          friction_score: snapshot?.friction_score ?? undefined,
          risk_grade: snapshot?.risk_grade ?? undefined,
          verified_count: snapshot ? snapshot.verified_findings.length : undefined,
          fallback_used: llm?.fallback_used ? true : undefined,
        },
        snapshot || undefined
      )
    );
  }, [threadId, status, snapshot, llm]);

  /** Stop listening to any in-flight stream without touching UI state (used when switching views). */
  const supersede = () => {
    abortRef.current?.abort();
    abortRef.current = null;
  };

  /** After a stream error/drop, pull whatever the checkpointer holds so partial progress isn't lost. */
  const recover = async (tid, message, meta) => {
    try {
      const snap = await getAudit(tid);
      setSnapshot(snap);
      setEvents(snap.trace || []);
      setThreadId(snap.thread_id);
      if (snap.llm) setLlm(snap.llm);
      if (snap.status === "paused_for_approval" || snap.status === "completed") {
        setStatus(snap.status); // the run actually finished before the connection dropped
        setError(null);
        setErrorMeta(null);
      } else {
        setStatus("error");
        setErrorMeta(meta);
        setError(`${message} Partial progress was recovered from the server (thread ${tid.slice(0, 8)}…).`);
      }
    } catch {
      setStatus("error");
      setErrorMeta(meta);
      setError(message);
    }
  };

  const run = async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const current = () => abortRef.current === controller;
    const meta0 = deriveMeta(text);
    let tid = null;
    let terminal = false;
    let failure = null;
    let meta = { kind: "connection", retryable: true };

    setError(null);
    setErrorMeta(null);
    setSnapshot(null);
    setEvents([]);
    setLlm(null);
    setNotices([]);
    setThreadId(null);
    setThreadParam(null);
    setStatus("running");

    try {
      await streamAudit({
        text,
        model,
        apiKey: effectiveKey,
        signal: controller.signal,
        onEvent: ({ event, data }) => {
          if (!current()) return;
          switch (event) {
            case "thread":
              tid = data.thread_id;
              metaRef.current[tid] = meta0;
              setThreadId(tid);
              setThreadParam(tid);
              break;
            case "notice":
              setNotices((prev) => [...prev, data]);
              break;
            case "node":
              setEvents((prev) => [...prev, data]);
              if (data.model_used) {
                setLlm((prev) => ({
                  ...(prev || {}),
                  model_used: data.model_used,
                  fallback_used: Boolean(prev?.fallback_used || data.fallback_used),
                  retries: (prev?.retries || 0) + (data.retries || 0),
                }));
              }
              break;
            case "result":
              setSnapshot(data);
              setEvents(data.trace || []);
              if (data.llm) setLlm(data.llm);
              break;
            case "status":
              terminal = true;
              setStatus(data.status);
              break;
            case "error":
              terminal = true;
              failure = data.message || "The audit failed.";
              meta = { kind: data.kind, retryable: data.retryable !== false };
              if (data.llm) setLlm(data.llm);
              break;
            default:
              break;
          }
        },
      });
      if (!terminal) failure = "The stream closed before the audit finished.";
    } catch (e) {
      if (!current()) return; // superseded by a new run / opening history / reset
      if (e.name === "AbortError" && !(e instanceof ApiError)) {
        setStatus("idle");
        return;
      }
      failure = e.message || "The connection to the server was interrupted.";
      meta = { kind: e.kind || "connection", retryable: e.retryable !== false };
    }

    if (failure && current()) {
      setStatus("error");
      setErrorMeta(meta);
      setError(failure);
      if (tid) await recover(tid, failure, meta);
    }
  };

  const cancel = () => abortRef.current?.abort();

  const reset = () => {
    supersede();
    setSnapshot(null);
    setEvents([]);
    setLlm(null);
    setNotices([]);
    setThreadId(null);
    setThreadParam(null);
    setStatus("idle");
    setError(null);
    setErrorMeta(null);
  };

  /** Open a past audit: live state from the server, or the copy saved in this browser. */
  const openHistory = async (entry) => {
    supersede();
    setMobileOpen(false);
    setError(null);
    setErrorMeta(null);
    setNotices([]);
    setLlm(null);
    setThreadParam(entry.thread_id);
    try {
      applySnapshot(await getAudit(entry.thread_id));
    } catch {
      const saved = loadSnapshot(entry.thread_id);
      if (saved) {
        applySnapshot({ ...saved, status: saved.status === "paused_for_approval" ? "completed" : saved.status, pending_approval: null, next_nodes: [] });
        setNotices([{ level: "info", message: "Showing a copy saved in this browser — the server no longer has this audit, so approval actions are unavailable." }]);
      } else {
        setSnapshot(null);
        setEvents([]);
        setThreadId(entry.thread_id);
        setStatus("error");
        setErrorMeta({ kind: "history", retryable: false });
        setError("This audit could not be loaded: the server no longer has it and no local copy was saved.");
      }
    }
  };

  const running = status === "running";
  const canRetry =
    (status === "error" || status === "interrupted") && text.trim() && errorMeta?.retryable !== false && errorMeta?.kind !== "auth";
  const bannerTitle = status === "interrupted" ? "Run interrupted" : ERROR_TITLES[errorMeta?.kind] || "The audit couldn't finish";

  const sidebarCtx = {
    history,
    activeThreadId: threadId,
    runningThreadId: running ? threadId : null,
    onOpenHistory: openHistory,
    onDeleteHistory: (id) => setHistory(removeEntry(id)),
    onClearHistory: () => setHistory(clearHistory()),
  };

  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-40 border-b border-slate-200 bg-white/80 backdrop-blur dark:border-slate-800 dark:bg-slate-950/80">
        <div className="flex h-14 items-center justify-between gap-3 px-4">
          <div className="flex items-center gap-3">
            <button type="button" className="btn btn-ghost !px-2.5 md:hidden" onClick={() => setMobileOpen(true)} aria-label="Open sidebar">☰</button>
            <span className="text-2xl" aria-hidden>🪤</span>
            <div>
              <h1 className="text-lg font-extrabold leading-tight">SubTrap Auditor</h1>
              <p className="hidden text-xs text-slate-500 sm:block">Autonomous dark-pattern &amp; subscription trap detector</p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            {threadId && <code className="hidden text-xs text-slate-400 lg:inline">thread {threadId.slice(0, 8)}…</code>}
            {(snapshot || events.length > 0 || status === "error") && !running && (
              <button type="button" className="btn btn-ghost" onClick={reset}>＋ New audit</button>
            )}
            <button type="button" className="btn btn-ghost" onClick={() => setDark(!dark)} aria-label="Toggle dark mode" title="Toggle theme">
              {dark ? "☀️" : "🌙"}
            </button>
          </div>
        </div>
      </header>

      <div className="flex">
        <Sidebar
          collapsed={collapsed}
          onToggleCollapsed={toggleCollapsed}
          mobileOpen={mobileOpen}
          onCloseMobile={() => setMobileOpen(false)}
          ctx={sidebarCtx}
        />

        <div className="min-w-0 flex-1">
          <main className="mx-auto max-w-5xl space-y-6 px-4 py-6">
            {error && (
              <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="font-semibold">{bannerTitle}</div>
                    <div className="mt-0.5 break-words">{error}</div>
                    {errorMeta?.kind === "unavailable" && (
                      <div className="mt-1 text-xs opacity-80">Automatic retries and the fallback model were exhausted. Your input is preserved.</div>
                    )}
                    {errorMeta?.kind === "auth" && (
                      <div className="mt-1 text-xs opacity-80">Check your key (switch “Custom Gemini API key” on to enter one), then run the audit again.</div>
                    )}
                  </div>
                  <button type="button" onClick={() => setError(null)} aria-label="Dismiss" className="font-bold">✕</button>
                </div>
                {canRetry && (
                  <div className="mt-3 flex flex-wrap items-center gap-3">
                    <button type="button" className="btn btn-primary" onClick={run} disabled={running}>↻ Retry audit</button>
                    <span className="text-xs opacity-80">Keeps your pasted text{snapshot ? "; progress so far is shown below" : ""}.</span>
                  </div>
                )}
              </div>
            )}

            <AuditInput
              text={text}
              onTextChange={setText}
              models={config.models.includes(model) ? config.models : [model, ...config.models]}
              model={model}
              onModelChange={setModel}
              useCustomKey={useCustomKey}
              onUseCustomKeyChange={onUseCustomKeyChange}
              apiKey={apiKey}
              onApiKeyChange={setApiKey}
              hasServerKey={config.has_server_key}
              running={running}
              onRun={run}
              onCancel={cancel}
              inputBudget={config.input_budget_chars}
            />

            <RunNotices llm={llm} notices={notices} />

            {(status !== "idle" || events.length > 0) && (
              <PipelineStepper events={events} status={status} maxRetries={config.max_repair_attempts} />
            )}

            <FindingsDashboard snapshot={snapshot} maxRetries={config.max_repair_attempts} />

            {snapshot && (
              <ApprovalPanel
                key={snapshot.thread_id}
                snapshot={snapshot}
                apiKey={effectiveKey}
                model={model}
                actionTypes={config.action_types}
                onResult={(resp) => applySnapshot(resp.snapshot)}
                onRefresh={applySnapshot}
              />
            )}
          </main>

          <footer className="mx-auto max-w-5xl px-4 pb-10 text-center text-xs text-slate-400">
            LangGraph · Gemini · FastAPI · React. Drafts are AI-generated and are not legal advice.
          </footer>
        </div>
      </div>
    </div>
  );
}

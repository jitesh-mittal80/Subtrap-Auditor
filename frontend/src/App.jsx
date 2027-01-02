import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError, getAuditDetail, getConfig, getMe, listAudits, logout, openAuditSocket, setGeminiEnabled,
  setToken, streamAudit,
} from "./api.js";
import AuthPage from "./components/AuthPage.jsx";
import AuditInput from "./components/AuditInput.jsx";
import AuditProgress from "./components/AuditProgress.jsx";
import PipelineStepper from "./components/PipelineStepper.jsx";
import FindingsDashboard from "./components/FindingsDashboard.jsx";
import ApprovalPanel from "./components/ApprovalPanel.jsx";
import RunNotices from "./components/RunNotices.jsx";
import SettingsPanel from "./components/SettingsPanel.jsx";
import Sidebar from "./components/Sidebar.jsx";

const MODELS = ["gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"];
const HISTORY_PAGE = 10;

function setThreadParam(threadId) {
  const url = new URL(window.location.href);
  if (threadId) url.searchParams.set("thread", threadId);
  else url.searchParams.delete("thread");
  window.history.replaceState(null, "", url);
}

const ERROR_TITLES = {
  auth: "Gemini rejected the API key",
  request: "Gemini rejected the request",
  unavailable: "Gemini is overloaded right now",
  timeout: "The audit timed out",
};

export default function App() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  const [me, setMe] = useState(null);
  const [authReady, setAuthReady] = useState(false);

  const [config, setConfig] = useState({
    has_server_key: false, default_model: MODELS[0], models: MODELS, action_types: [],
    gemini_enabled: true, engines: ["python", "llm"],
  });
  const [text, setText] = useState("");
  const [engine, setEngine] = useState("llm"); // explicit engine choice: "python" | "llm"
  const [model, setModel] = useState(MODELS[0]);
  const [forceRerun, setForceRerun] = useState(false);

  const [threadId, setThreadId] = useState(null);
  const [events, setEvents] = useState([]);
  const [snapshot, setSnapshot] = useState(null);
  const [notices, setNotices] = useState([]);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => {
    try {
      return localStorage.getItem("subtrap-sidebar") === "collapsed";
    } catch {
      return false;
    }
  });
  // idle | running | paused_for_approval | completed | error | interrupted
  const [status, setStatus] = useState("idle");
  const [error, setError] = useState(null);
  const [errorMeta, setErrorMeta] = useState(null); // {kind, retryable}
  const [wsFeed, setWsFeed] = useState([]);
  const [view, setView] = useState("audit"); // audit | settings

  const [history, setHistory] = useState({ items: [], total: 0, loading: false, error: null });
  const abortRef = useRef(null);
  const wsRef = useRef(null);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    try {
      localStorage.setItem("subtrap-theme", dark ? "dark" : "light");
      localStorage.setItem("subtrap-sidebar", sidebarCollapsed ? "collapsed" : "expanded");
    } catch {
      /* storage unavailable */
    }
  }, [dark, sidebarCollapsed]);

  const refreshConfig = useCallback(() => {
    getConfig()
      .then((c) => {
        setConfig(c);
        setModel((m) => (c.models?.includes(m) ? m : c.default_model || MODELS[0]));
      })
      .catch(() => setError("Cannot reach the API. Is `uvicorn backend.main:app` running on port 8000?"));
  }, []);

  /** Load a report snapshot into the UI. A "running" snapshot with no live stream is a stranded run. */
  const applySnapshot = useCallback((snap) => {
    setSnapshot(snap);
    setEvents(snap.trace || []);
    if (snap.engine) setEngine(snap.engine);
    setThreadId(snap.thread_id);
    if (snap.status === "running") {
      setStatus("interrupted");
      const retryDraft = snap.next_nodes?.includes("action_drafter");
      setErrorMeta({ kind: "interrupted", retryable: !retryDraft });
      setError(
        retryDraft
          ? "Drafting the notice didn't finish. You can retry it below."
          : "This audit was interrupted before it finished. Start a new audit to re-run it."
      );
    } else {
      setStatus(snap.status);
      setError(snap.error || null);
      setErrorMeta(null);
    }
  }, []);

  // ---- session bootstrap ------------------------------------------------- //
  useEffect(() => {
    getMe()
      .then((u) => setMe(u))
      .catch(() => { setToken(""); setMe(null); })
      .finally(() => setAuthReady(true));
  }, []);

  useEffect(() => {
    if (me) refreshConfig();
  }, [me, refreshConfig]);

  // ---- audit history ------------------------------------------------------ //
  const loadHistory = useCallback(async (offset = 0, append = false) => {
    setHistory((h) => ({ ...h, loading: true, error: append ? h.error : null }));
    try {
      const page = await listAudits(HISTORY_PAGE, offset);
      setHistory((h) => ({
        items: append ? [...h.items, ...page.items] : page.items,
        total: page.total,
        loading: false,
        error: null,
        onLoadMore: () => loadHistory(h.items.length + page.items.length, true),
      }));
    } catch (e) {
      setHistory((h) => ({ ...h, loading: false, error: e.message || "Request failed" }));
    }
  }, []);

  useEffect(() => {
    if (me) loadHistory(0, false);
  }, [me, loadHistory]);

  // ---- deep link (?thread=) once authenticated ---------------------------- //
  useEffect(() => {
    if (!me) return;
    const existing = new URLSearchParams(window.location.search).get("thread");
    if (!existing) return;
    getAuditDetail(existing)
      .then((detail) => {
        const snap = detail.snapshot;
        if (snap) {
          applySnapshot(snap);
          if (typeof detail.input_text === "string") setText(detail.input_text);
        } else {
          throw new Error("missing");
        }
      })
      .catch(() => {
        setThreadParam(null);
        setError("The saved audit could not be loaded (it may belong to another account or was deleted).");
      });
  }, [me, applySnapshot]);

  // ---- websocket progress feed -------------------------------------------- //
  useEffect(() => {
    wsRef.current?.close();
    setWsFeed([]);
    if (!threadId || status !== "running") return undefined;
    const socket = openAuditSocket({
      threadId,
      onMessage: (msg) => setWsFeed((prev) => [...prev, {
        type: msg.type,
        ts: msg.data?.ts,
        message: msg.message,
        data: msg.data,
      }].slice(-64)),
      shouldRetry: () => true,
    });
    wsRef.current = socket;
    return () => socket.close();
  }, [threadId, status]);

  // ---- audit execution ---------------------------------------------------- //
  const run = async () => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    let tid = null;
    let terminal = false;
    let failure = null;
    let meta = { kind: "connection", retryable: true };

    setError(null);
    setErrorMeta(null);
    setSnapshot(null);
    setEvents([]);
    setNotices([]);
    setThreadId(null);
    setThreadParam(null);
    setWsFeed([]);
    setStatus("running");

    try {
      await streamAudit({
        text,
        engine,
        model: engine === "llm" ? model : null,
        forceRerun,
        signal: controller.signal,
        onEvent: ({ event, data }) => {
          switch (event) {
            case "thread":
              tid = data.thread_id;
              setThreadId(tid);
              setThreadParam(tid);
              break;
            case "notice":
              setNotices((prev) => [...prev, data]);
              break;
            case "node":
              setEvents((prev) => [...prev, data]);
              break;
            case "result":
              setSnapshot(data);
              setEvents(data.trace || []);
              break;
            case "status":
              terminal = true;
              setStatus(data.status);
              break;
            case "error":
              terminal = true;
              failure = data.message || "The audit failed.";
              meta = { kind: data.kind, retryable: data.retryable !== false };
              break;
            default:
              break;
          }
        },
      });
      if (!terminal) failure = "The stream closed before the audit finished.";
    } catch (e) {
      if (e.name === "AbortError" && !(e instanceof ApiError)) {
        setStatus("idle");
        return;
      }
      failure = e.message || "The connection to the server was interrupted.";
      meta = { kind: e.kind || (e.status === 401 ? "auth" : "connection"), retryable: e.retryable !== false };
      if (e.status === 401) {
        setMe(null);
        return;
      }
    }

    loadHistory(0, false);
    if (failure) {
      setStatus("error");
      setErrorMeta(meta);
      setError(failure);
    }
  };

  const cancel = () => abortRef.current?.abort();

  const reset = () => {
    abortRef.current?.abort();
    setSnapshot(null);
    setEvents([]);
    setNotices([]);
    setThreadId(null);
    setThreadParam(null);
    setWsFeed([]);
    setStatus("idle");
    setError(null);
    setErrorMeta(null);
  };

  const onNewAudit = () => {
    setView("audit");
    setText(""); // fresh audit starts empty: no leftover draft or history-loaded input
    reset();
    window.scrollTo({ top: 0 });
  };

  const onOpenAudit = async (tid) => {
    setView("audit");
    setStatus("idle");
    setError(null);
    try {
      const detail = await getAuditDetail(tid);
      const snap = detail.snapshot;
      if (snap) {
        applySnapshot(snap);
        setThreadParam(tid);
        // Restore this exact run's full stored input (thread-keyed). Legacy rows
        // without stored input leave the current textarea untouched.
        if (typeof detail.input_text === "string") setText(detail.input_text);
        window.scrollTo({ top: 0 });
      }
    } catch (e) {
      setError(e.message || "Could not open that audit.");
    }
  };

  const onLogout = async () => {
    try {
      await logout();
    } catch {
      /* stateless token: clearing it locally is enough */
    }
    setToken("");
    setMe(null);
    setHistory({ items: [], total: 0, loading: false, error: null });
    reset();
  };

  const onToggleGemini = async (enabled) => {
    const r = await setGeminiEnabled(enabled);
    refreshConfig();
    return r;
  };

  if (!authReady) {
    return (
      <div className="min-h-screen bg-slate-50 dark:bg-slate-950" role="status" aria-label="Loading">
        <div className="mx-auto max-w-md space-y-3 p-10">
          <div className="h-8 w-40 animate-pulse rounded bg-slate-200 dark:bg-slate-800" />
          <div className="h-40 animate-pulse rounded-2xl bg-slate-100 dark:bg-slate-900" />
        </div>
      </div>
    );
  }

  if (!me) return <AuthPage onAuthed={() => getMe().then(setMe).catch(() => setMe(null))} />;

  const running = status === "running";
  const canRetry =
    (status === "error" || status === "interrupted") && text.trim() && errorMeta?.retryable !== false
    && errorMeta?.kind !== "auth";
  const bannerTitle = status === "interrupted" ? "Run interrupted" : ERROR_TITLES[errorMeta?.kind] || "The audit couldn’t finish";

  return (
    <div className="flex min-h-screen flex-col lg:flex-row">
      <Sidebar
        user={me}
        view={view}
        onView={setView}
        onNewAudit={onNewAudit}
        history={history}
        onRefreshHistory={() => loadHistory(0, false)}
        onOpenAudit={onOpenAudit}
        onLogout={onLogout}
        activeThread={threadId}
        geminiEnabled={config.gemini_enabled}
        dark={dark}
        onToggleDark={() => setDark(!dark)}
        collapsed={sidebarCollapsed}
        onToggleCollapsed={() => setSidebarCollapsed((c) => !c)}
      />

      <main className="min-w-0 flex-1 space-y-6 px-4 py-6 lg:px-8">
        {view === "settings" ? (
          <SettingsPanel config={config} user={me} onToggleGemini={onToggleGemini} />
        ) : (
          <>
            {error && (
              <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="font-semibold">{bannerTitle}</div>
                    <div className="mt-0.5 break-words">{error}</div>
                    {errorMeta?.kind === "unavailable" && (
                      <div className="mt-1 text-xs opacity-80">
                        Automatic retries on {model} were exhausted — no fallback model is used. Re-run, or switch to the Python rules engine for a deterministic result.
                      </div>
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
              engine={engine}
              onEngineChange={setEngine}
              models={config.models?.includes(model) ? config.models : [model, ...(config.models || [])]}
              model={model}
              onModelChange={setModel}
              running={running}
              onRun={run}
              onCancel={cancel}
              inputBudget={config.input_budget_chars}
              geminiEnabled={config.gemini_enabled}
              hasServerKey={config.has_server_key}
              forceRerun={forceRerun}
              onForceRerun={setForceRerun}
            />

            <RunNotices notices={notices} />

            {(status !== "idle" || events.length > 0) && (
              <PipelineStepper events={events} status={status} engine={snapshot?.engine || engine} cached={Boolean(snapshot?.cached)} />
            )}

            {wsFeed.length > 0 && <AuditProgress messages={wsFeed} status={status} />}

            <FindingsDashboard snapshot={snapshot} />

            {snapshot && (
              <ApprovalPanel
                key={snapshot.thread_id}
                snapshot={snapshot}
                model={model}
                actionTypes={config.action_types}
                onResult={(resp) => { applySnapshot(resp.snapshot); loadHistory(0, false); }}
                onRefresh={applySnapshot}
              />
            )}
          </>
        )}

        <footer className="pb-8 text-center text-xs text-slate-400">
          LangGraph · Gemini · FastAPI · React · PostgreSQL history. Drafts are AI-generated or deterministically assembled and are not legal advice.
        </footer>
      </main>
    </div>
  );
}

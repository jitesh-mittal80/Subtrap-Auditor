import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  ApiError, approveAudit, getAudit, getAuditDetail, getConfig, getMe, listAudits, logout,
  openAuditSocket, setGeminiEnabled, setToken, streamAudit,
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
const MODEL_FIELDS = ["model_used", "retries"];
const HISTORY_PAGE = 10;

function setThreadParam(threadId) {
  const url = new URL(window.location.href);
  if (threadId) url.searchParams.set("thread", threadId);
  else url.searchParams.delete("thread");
  window.history.replaceState(null, "", url);
}

/** Server trace (from the checkpoint) lacks per-node model info; keep what the live events carried. */
function mergeTrace(prev, trace) {
  return (trace || []).map((e, i) => {
    const old = prev[i];
    if (!old || old.node !== e.node) return e;
    const extra = {};
    MODEL_FIELDS.forEach((k) => old[k] !== undefined && (extra[k] = old[k]));
    return { ...e, ...extra };
  });
}

const ERROR_TITLES = {
  auth: "Gemini rejected the API key",
  request: "Gemini rejected the request",
  unavailable: "Gemini is overloaded right now",
  timeout: "The audit timed out",
  disabled: "Gemini AI is disabled",
};

export default function App() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  const [me, setMe] = useState(null);
  const [authReady, setAuthReady] = useState(false);

  const [config, setConfig] = useState({
    has_server_key: false, default_model: MODELS[0], models: MODELS, action_types: [],
    max_repair_attempts: 2, input_budget_chars: 12000, gemini_enabled: true,
  });
  const [text, setText] = useState("");
  const [model, setModel] = useState(MODELS[0]);

  const [threadId, setThreadId] = useState(null);
  const [events, setEvents] = useState([]);
  const [snapshot, setSnapshot] = useState(null);
  const [llm, setLlm] = useState(null); // {model_used, retries, primary_model, notes}
  const [notices, setNotices] = useState([]);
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
    } catch {
      /* storage unavailable */
    }
  }, [dark]);

  const refreshConfig = useCallback(() => {
    getConfig()
      .then((c) => {
        setConfig(c);
        setModel((m) => (c.models?.includes(m) ? m : c.default_model || MODELS[0]));
      })
      .catch(() => setError("Cannot reach the API. Is `uvicorn backend.main:app` running on port 8000?"));
  }, []);

  /** Load a server snapshot into the UI. A "running" snapshot with no live stream is a stranded run. */
  const applySnapshot = useCallback((snap) => {
    setSnapshot(snap);
    setEvents((prev) => mergeTrace(prev, snap.trace));
    setThreadId(snap.thread_id);
    if (snap.llm) setLlm(snap.llm);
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
      .then(({ snapshot: snap }) => {
        if (snap) applySnapshot(snap);
        else throw new Error("missing");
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
  const recover = async (tid, message, meta) => {
    try {
      const { snapshot: snap } = await getAuditDetail(tid);
      if (snap) applySnapshot(snap);
      else throw new Error("missing");
      loadHistory(0, false);
      if (snap?.status === "paused_for_approval" || snap?.status === "completed") {
        setStatus(snap.status);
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
    setWsFeed([]);
    setStatus("running");

    try {
      await streamAudit({
        text,
        model,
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
              if (data.model_used) {
                setLlm((prev) => ({
                  ...(prev || {}),
                  primary_model: prev?.primary_model ?? model,
                  model_used: data.model_used,
                  retries: (prev?.retries || 0) + (data.retries || 0),
                }));
              }
              break;
            case "result":
              setSnapshot(data);
              setEvents((prev) => mergeTrace(prev, data.trace));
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
      if (tid) await recover(tid, failure, meta);
    }
  };

  const cancel = () => abortRef.current?.abort();

  const reset = () => {
    abortRef.current?.abort();
    setSnapshot(null);
    setEvents([]);
    setLlm(null);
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
    reset();
    window.scrollTo({ top: 0 });
  };

  const onOpenAudit = async (tid) => {
    setView("audit");
    setStatus("idle");
    setError(null);
    try {
      const { snapshot: snap } = await getAuditDetail(tid);
      if (snap) {
        setEvents([]);
        applySnapshot(snap);
        setThreadParam(tid);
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
  const aiDisabled = !config.gemini_enabled;
  const canRetry =
    (status === "error" || status === "interrupted") && text.trim() && errorMeta?.retryable !== false
    && errorMeta?.kind !== "auth" && errorMeta?.kind !== "disabled";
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
                        Automatic retries on {model} were exhausted — no fallback model is used. Your input is preserved.
                      </div>
                    )}
                    {errorMeta?.kind === "disabled" && (
                      <div className="mt-1 text-xs opacity-80">Enable the Gemini toggle in Settings to run AI-powered audits.</div>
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
              onTextChange={(t) => setText(t)}
              models={config.models?.includes(model) ? config.models : [model, ...(config.models || [])]}
              model={model}
              onModelChange={setModel}
              running={running}
              onRun={run}
              onCancel={cancel}
              inputBudget={config.input_budget_chars}
              geminiEnabled={config.gemini_enabled}
            />

            <RunNotices llm={llm} notices={notices} status={status} />

            {(status !== "idle" || events.length > 0) && (
              <PipelineStepper events={events} status={status} maxRetries={config.max_repair_attempts} />
            )}

            {wsFeed.length > 0 && <AuditProgress messages={wsFeed} status={status} />}

            <FindingsDashboard snapshot={snapshot} maxRetries={config.max_repair_attempts} />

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
          LangGraph · Gemini · FastAPI · React · PostgreSQL history. Drafts are AI-generated and are not legal advice.
        </footer>
      </main>
    </div>
  );
}

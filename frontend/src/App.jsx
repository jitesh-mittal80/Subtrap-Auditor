import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, getAudit, getConfig, getSamples, streamAudit } from "./api.js";
import AuditInput from "./components/AuditInput.jsx";
import PipelineStepper from "./components/PipelineStepper.jsx";
import FindingsDashboard from "./components/FindingsDashboard.jsx";
import ApprovalPanel from "./components/ApprovalPanel.jsx";
import RunNotices from "./components/RunNotices.jsx";

const FALLBACK_MODELS = ["gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"];
const MODEL_FIELDS = ["model_used", "fallback_used", "retries"];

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
};

export default function App() {
  const [dark, setDark] = useState(() => document.documentElement.classList.contains("dark"));
  const [config, setConfig] = useState({
    has_server_key: false, default_model: FALLBACK_MODELS[0], fallback_model: null, models: FALLBACK_MODELS,
    action_types: [], max_repair_attempts: 2, input_budget_chars: 12000,
  });
  const [samples, setSamples] = useState([]);
  const [selectedSample, setSelectedSample] = useState(null);
  const [text, setText] = useState("");
  const [model, setModel] = useState(FALLBACK_MODELS[0]);
  const [apiKey, setApiKey] = useState(""); // memory only — never stored

  const [threadId, setThreadId] = useState(null);
  const [events, setEvents] = useState([]);
  const [snapshot, setSnapshot] = useState(null);
  const [llm, setLlm] = useState(null); // {model_used, fallback_used, retries, primary_model, notes}
  const [notices, setNotices] = useState([]);
  // idle | running | paused_for_approval | completed | error | interrupted
  const [status, setStatus] = useState("idle");
  const [error, setError] = useState(null);
  const [errorMeta, setErrorMeta] = useState(null); // {kind, retryable}
  const abortRef = useRef(null);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark);
    try {
      localStorage.setItem("subtrap-theme", dark ? "dark" : "light");
    } catch {
      /* storage unavailable */
    }
  }, [dark]);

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
    getSamples().then(setSamples).catch(() => {});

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

  const onSelectSample = (s) => {
    setText(s.text);
    setSelectedSample(s.name);
  };

  /** After a stream error/drop, pull whatever the checkpointer holds so partial progress isn't lost. */
  const recover = async (tid, message, meta) => {
    try {
      const snap = await getAudit(tid);
      setSnapshot(snap);
      setEvents((prev) => mergeTrace(prev, snap.trace));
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
        apiKey: apiKey.trim(),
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
                  fallback_used: Boolean(prev?.fallback_used || data.fallback_used),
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
      meta = { kind: e.kind || "connection", retryable: e.retryable !== false };
    }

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
    setStatus("idle");
    setError(null);
    setErrorMeta(null);
  };

  const running = status === "running";
  const canRetry =
    (status === "error" || status === "interrupted") && text.trim() && errorMeta?.retryable !== false && errorMeta?.kind !== "auth";
  const bannerTitle = status === "interrupted" ? "Run interrupted" : ERROR_TITLES[errorMeta?.kind] || "The audit couldn't finish";

  return (
    <div className="min-h-screen">
      <header className="sticky top-0 z-40 border-b border-slate-200 bg-white/80 backdrop-blur dark:border-slate-800 dark:bg-slate-950/80">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-3 px-4 py-3">
          <div className="flex items-center gap-3">
            <span className="text-2xl" aria-hidden>🪤</span>
            <div>
              <h1 className="text-lg font-extrabold leading-tight">SubTrap Auditor</h1>
              <p className="hidden text-xs text-slate-500 sm:block">Autonomous dark-pattern &amp; subscription trap detector</p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            {threadId && <code className="hidden text-xs text-slate-400 md:inline">thread {threadId.slice(0, 8)}…</code>}
            {(snapshot || events.length > 0 || status === "error") && !running && (
              <button type="button" className="btn btn-ghost" onClick={reset}>＋ New audit</button>
            )}
            <button type="button" className="btn btn-ghost" onClick={() => setDark(!dark)} aria-label="Toggle dark mode" title="Toggle theme">
              {dark ? "☀️" : "🌙"}
            </button>
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-5xl space-y-6 px-4 py-6">
        {error && (
          <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700 dark:border-red-900 dark:bg-red-950/40 dark:text-red-300">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <div className="font-semibold">{bannerTitle}</div>
                <div className="mt-0.5 break-words">{error}</div>
                {errorMeta?.kind === "unavailable" && (
                  <div className="mt-1 text-xs opacity-80">
                    Automatic retries{config.fallback_model ? ` and the ${config.fallback_model} fallback` : ""} were exhausted. Your input is preserved.
                  </div>
                )}
                {errorMeta?.kind === "auth" && <div className="mt-1 text-xs opacity-80">Fix the key in the field above, then run the audit again.</div>}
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
          onTextChange={(t) => { setText(t); setSelectedSample(null); }}
          samples={samples}
          selectedSample={selectedSample}
          onSelectSample={onSelectSample}
          models={config.models.includes(model) ? config.models : [model, ...config.models]}
          model={model}
          onModelChange={setModel}
          apiKey={apiKey}
          onApiKeyChange={setApiKey}
          hasServerKey={config.has_server_key}
          running={running}
          onRun={run}
          onCancel={cancel}
          inputBudget={config.input_budget_chars}
        />

        <RunNotices llm={llm} notices={notices} status={status} />

        {(status !== "idle" || events.length > 0) && (
          <PipelineStepper events={events} status={status} maxRetries={config.max_repair_attempts} />
        )}

        <FindingsDashboard snapshot={snapshot} maxRetries={config.max_repair_attempts} />

        {snapshot && (
          <ApprovalPanel
            key={snapshot.thread_id}
            snapshot={snapshot}
            apiKey={apiKey.trim()}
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
  );
}

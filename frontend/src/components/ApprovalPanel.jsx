import React, { useState } from "react";
import { approveAudit, getAudit } from "../api.js";
const SEV_DOT = { High: "bg-red-500", Medium: "bg-amber-500", Low: "bg-yellow-400" };

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea"); // fallback for non-secure contexts
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return ok;
  }
}

function NoticeCard({ notice }) {
  const [copied, setCopied] = useState(false);
  const full = `Subject: ${notice.subject}\n\n${notice.body}`;

  const onCopy = async () => {
    if (await copyText(full)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    }
  };
  const onDownload = () => {
    const url = URL.createObjectURL(new Blob([full], { type: "text/plain;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `subtrap-notice-${notice.action_type.toLowerCase().replace(/[^a-z0-9]+/g, "-")}.txt`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="label">{notice.action_type}</div>
          <div className="font-semibold">{notice.subject}</div>
        </div>
        <div className="flex gap-2">
          <button type="button" className="btn btn-ghost" onClick={onCopy}>{copied ? "✓ Copied" : "📋 Copy"}</button>
          <button type="button" className="btn btn-primary" onClick={onDownload}>⬇ Download .txt</button>
        </div>
      </div>
      <pre className="max-h-[28rem] overflow-auto whitespace-pre-wrap break-words rounded-xl border border-slate-200 bg-slate-50 p-4 font-mono text-xs leading-relaxed dark:border-slate-800 dark:bg-slate-950">{notice.body}</pre>
      <p className="text-xs text-slate-400">Cites: {notice.cited_finding_ids.join(", ")} · {notice.disclaimer}</p>
    </div>
  );
}

/** Human-in-the-loop form (while paused) and the final drafted notice (once done). */
export default function ApprovalPanel({ snapshot, model, actionTypes, onResult, onRefresh }) {
  const pending = snapshot?.pending_approval;
  const verified = pending?.verified_findings || [];
  const [selected, setSelected] = useState(() => new Set(verified.filter((f) => f.severity === "High").map((f) => f.id)));
  const [action, setAction] = useState(actionTypes[0] || "Cancellation & Refund Demand Email");
  const [sender, setSender] = useState("");
  const [company, setCompany] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  if (!snapshot) return null;

  const toggle = (id) =>
    setSelected((prev) => {
      const next = new Set(prev);
      next.has(id) ? next.delete(id) : next.add(id);
      return next;
    });

  const submit = async (cancelled) => {
    setBusy(true);
    setError(null);
    try {
      const body = cancelled
        ? { cancelled: true, selected_ids: [], model }
        : { cancelled: false, selected_ids: [...selected], action_type: action, sender_name: sender, company_name: company, model };
      onResult(await approveAudit(snapshot.thread_id, body));
    } catch (e) {
      setError(e.message || "Request failed");
      // The server may have saved the approval even though drafting failed: re-sync so a retry is offered.
      try {
        onRefresh?.(await getAudit(snapshot.thread_id));
      } catch {
        /* keep the local error */
      }
    } finally {
      setBusy(false);
    }
  };

  const retryDrafting = async () => {
    setBusy(true);
    setError(null);
    try {
      const a = snapshot.approval || {};
      onResult(
        await approveAudit(snapshot.thread_id, {
          cancelled: false,
          selected_ids: a.selected_ids || [],
          action_type: a.action_type,
          sender_name: a.sender_name || "",
          company_name: a.company_name || "",
          model,
        })
      );
    } catch (e) {
      setError(e.message || "Retry failed");
    } finally {
      setBusy(false);
    }
  };

  if (snapshot.status === "paused_for_approval" && pending) {
    return (
      <section className="card space-y-4 ring-2 ring-amber-400/60" aria-labelledby="approve-title">
        <div>
          <h2 id="approve-title" className="text-lg font-semibold">4 · 🧑‍⚖️ Human approval required</h2>
          <p className="text-sm text-slate-500">The graph is paused at <code>human_approval_gate</code>. Pick the verified findings to act on and the notice to draft.</p>
        </div>

        <fieldset className="space-y-2">
          <legend className="label">Verified findings</legend>
          {verified.map((f) => (
            <label key={f.id} className="flex cursor-pointer items-start gap-3 rounded-lg border border-slate-200 p-3 text-sm hover:bg-slate-50 dark:border-slate-800 dark:hover:bg-slate-800/50">
              <input type="checkbox" className="mt-1 h-4 w-4 accent-indigo-600" checked={selected.has(f.id)} onChange={() => toggle(f.id)} />
              <span className="min-w-0 flex-1">
                <span className="flex items-center gap-2 font-medium">
                  <span className={`h-2 w-2 rounded-full ${SEV_DOT[f.severity]}`} />{f.title}
                  <span className="text-xs font-normal text-slate-400">{f.category}</span>
                </span>
                <span className="mt-1 line-clamp-2 block break-words font-mono text-xs text-slate-500">“{f.verbatim_quote}”</span>
              </span>
            </label>
          ))}
        </fieldset>

        <div className="grid gap-3 sm:grid-cols-3">
          <div>
            <label className="label" htmlFor="action">Notice type</label>
            <select id="action" className="input" value={action} onChange={(e) => setAction(e.target.value)}>
              {(pending.action_types || actionTypes).map((a) => <option key={a}>{a}</option>)}
            </select>
          </div>
          <div>
            <label className="label" htmlFor="sender">Your name (optional)</label>
            <input id="sender" className="input" value={sender} onChange={(e) => setSender(e.target.value)} maxLength={120} />
          </div>
          <div>
            <label className="label" htmlFor="company">Company (optional)</label>
            <input id="company" className="input" value={company} onChange={(e) => setCompany(e.target.value)} maxLength={120} />
          </div>
        </div>

        {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>}

        <div className="flex flex-wrap gap-3">
          <button type="button" className="btn btn-primary" disabled={busy || selected.size === 0} onClick={() => submit(false)}>
            {busy ? "Drafting with Gemini…" : "✅ Approve & Generate Notice"}
          </button>
          <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => submit(true)}>Skip drafting</button>
          <span className="self-center text-xs text-slate-400">{selected.size} of {verified.length} selected</span>
        </div>
      </section>
    );
  }

  if (snapshot.status === "running" && snapshot.next_nodes?.includes("action_drafter") && snapshot.approval && !snapshot.approval.cancelled) {
    return (
      <section className="card space-y-3 ring-2 ring-amber-400/60" aria-labelledby="retry-title">
        <h2 id="retry-title" className="text-lg font-semibold">4 · ⚠️ Drafting didn’t finish</h2>
        <p className="text-sm text-slate-500">
          Your approval ({(snapshot.approval.selected_ids || []).length} finding{(snapshot.approval.selected_ids || []).length === 1 ? "" : "s"} →
          {" "}{snapshot.approval.action_type}) is saved. Gemini may have been overloaded — retry drafting.
        </p>
        {error && <p role="alert" className="rounded-lg bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950/40 dark:text-red-300">{error}</p>}
        <button type="button" className="btn btn-primary" disabled={busy} onClick={retryDrafting}>{busy ? "Retrying…" : "↻ Retry drafting"}</button>
      </section>
    );
  }

  if (snapshot.drafted_notice) {
    return (
      <section className="card" aria-labelledby="notice-title">
        <h2 id="notice-title" className="mb-3 text-lg font-semibold">4 · ✉️ Drafted notice</h2>
        <NoticeCard notice={snapshot.drafted_notice} />
      </section>
    );
  }

  if (snapshot.status === "completed" && snapshot.approval?.cancelled) {
    return (
      <section className="card text-sm text-slate-500">
        No notice drafted — {snapshot.approval.reason || "declined"}.
      </section>
    );
  }
  return null;
}

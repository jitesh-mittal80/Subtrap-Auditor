// Thin API client. The Gemini key is sent per request via a header and is never persisted.
const BASE = import.meta.env.VITE_API_BASE || "";

export class ApiError extends Error {
  constructor(message, status, extra = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.kind = extra.kind; // e.g. "unavailable" | "auth" | "request" | "timeout"
    this.retryable = extra.retryable;
  }
}

function authHeaders(apiKey) {
  return apiKey ? { "X-Gemini-Api-Key": apiKey } : {};
}

async function request(path, options = {}) {
  const res = await fetch(BASE + path, options);
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    let extra = {};
    try {
      const body = await res.json();
      if (typeof body.detail === "string") detail = body.detail;
      else if (Array.isArray(body.detail)) detail = body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      extra = { kind: body.kind, retryable: body.retryable };
    } catch {
      /* non-JSON error body */
    }
    throw new ApiError(detail, res.status, extra);
  }
  return res.json();
}

export const getConfig = () => request("/api/config");
export const getSamples = () => request("/api/samples");
export const getAudit = (threadId) => request(`/api/audit/${threadId}`);

export const approveAudit = (threadId, body, apiKey) =>
  request(`/api/audit/${threadId}/approve`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders(apiKey) },
    body: JSON.stringify(body),
  });

/** Parse one SSE frame ("event: x\ndata: {...}") into {event, data}. */
function parseFrame(frame) {
  let event = "message";
  const data = [];
  for (const line of frame.split("\n")) {
    if (!line || line.startsWith(":")) continue; // keep-alive comment
    const idx = line.indexOf(":");
    const field = idx === -1 ? line : line.slice(0, idx);
    const value = idx === -1 ? "" : line.slice(idx + 1).replace(/^ /, "");
    if (field === "event") event = value;
    else if (field === "data") data.push(value);
  }
  if (!data.length) return null;
  try {
    return { event, data: JSON.parse(data.join("\n")) };
  } catch {
    return null;
  }
}

/**
 * POST /api/audit/stream and consume Server-Sent Events with fetch + ReadableStream
 * (EventSource cannot POST or send custom headers).
 *
 * A watchdog aborts the request if no bytes (events OR server keep-alive pings)
 * arrive for `idleTimeoutMs`, so a stalled connection can never hang the UI silently.
 */
export async function streamAudit({ text, model, apiKey, signal, onEvent, idleTimeoutMs = 45000 }) {
  const controller = new AbortController();
  let idleTimedOut = false;
  let timer;
  const arm = () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      idleTimedOut = true;
      controller.abort();
    }, idleTimeoutMs);
  };
  const forwardAbort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", forwardAbort, { once: true });
  }

  try {
    arm();
    const res = await fetch(`${BASE}/api/audit/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream", ...authHeaders(apiKey) },
      body: JSON.stringify({ text, model: model || null }),
      signal: controller.signal,
    });
    if (!res.ok || !res.body) {
      let detail = res.statusText;
      try {
        const body = await res.json();
        if (typeof body.detail === "string") detail = body.detail;
        else if (Array.isArray(body.detail)) detail = body.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
      } catch {
        /* ignore */
      }
      throw new ApiError(detail || "Failed to start audit", res.status);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      arm();
      buffer = (buffer + decoder.decode(value, { stream: true })).replace(/\r\n/g, "\n");
      let sep;
      while ((sep = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        const evt = parseFrame(frame);
        if (evt) onEvent(evt);
      }
    }
  } catch (e) {
    if (idleTimedOut) {
      throw new ApiError(`No data received from the server for ${Math.round(idleTimeoutMs / 1000)}s - the connection stalled.`, 0);
    }
    throw e;
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", forwardAbort);
  }
}

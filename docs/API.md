# SubTrap Auditor — API & WebSocket reference

Base URL (dev): `http://127.0.0.1:8000`. All audit endpoints require a Bearer JWT issued by
`/api/auth/login` or `/api/auth/signup`:

```
Authorization: Bearer <access_token>
```

Identity is always resolved from the verified token; a `user_id` supplied by a client is never
trusted, and every audit row is scoped to the token's user (other users' threads are `404`).

## Authentication

| Method & path | Body | Response |
|---|---|---|
| `POST /api/auth/signup` | `{"username", "email", "password"}` (password ≥ 8 chars, ≤ 72 bytes) | `201` `{access_token, token_type, expires_at}`; `409` username/email taken; `422` validation |
| `POST /api/auth/login` | `{"username" (username or email), "password"}` | `200` token; `401` invalid credentials |
| `POST /api/auth/logout` | – | `200 {detail}` (stateless JWT: the client discards the token) |
| `GET /api/auth/me` | – | `200 {id, username, email, created_at, updated_at}` (never the hash); `401` |

## Public

| Method & path | Purpose |
|---|---|
| `GET /api/health` | Liveness |
| `GET /api/config` | `{has_server_key, default_model, models, action_types, max_repair_attempts, llm_request_timeout_seconds, llm_max_retries, input_budget_chars, gemini_enabled}` — no secrets, no key material |

## Settings (authenticated)

| Method & path | Body | Response |
|---|---|---|
| `POST /api/settings/gemini` | `{"enabled": bool}` | `200 {gemini_enabled}`; `401` unauthenticated |

`gemini_enabled=false` is persisted in `app_settings` (surviving restarts) and blocks every
Gemini-dependent call with `409 {"detail": "... disabled ..."}`. Deterministic behaviour such as
cancelling an approval stays allowed. No fallback model exists.

## Audits (authenticated)

| Method & path | Purpose |
|---|---|
| `POST /api/audit/stream` | Body `{text, model?}`. Starts a background LangGraph run and streams SSE (below). `400` when no server key is configured; `409` when Gemini is disabled; `401` unauthenticated; `422` blank text |
| `GET /api/audits?limit=10&offset=0` | The caller's audit history: `{items: [{thread_id, title, status, friction_score, risk_grade, model_used, created_at, updated_at, severity_breakdown, category_breakdown}], total, limit, offset}` |
| `GET /api/audits/{thread_id}` | `{item: <history row>, snapshot: <full AuditSnapshot | null>}` — persisted report for revisiting results |
| `GET /api/audit/{thread_id}` | Live/checkpointed `AuditSnapshot` (page-refresh recovery path) |
| `POST /api/audit/{thread_id}/approve` | Body `{selected_ids, action_type, sender_name?, company_name?, cancelled?}` or `{cancelled: true}`. Resumes the graph (`Command(resume=…)`); retries a previously failed drafting step with the saved approval. `404` unknown/foreign thread, `409` not awaiting approval, `422` bad ids, `502` LLM failure, `504` timeout |

`AuditSnapshot` fields: `thread_id`, `status` (`running | paused_for_approval | completed | error`),
`is_html`, `error`, `retry_count`, `friction_score`, `risk_grade`, `severity_breakdown`,
`category_breakdown`, `audit_plan`, `dom_signals`, `verified_findings`, `rejected_findings`,
`rejection_log`, `repaired_findings`, `dropped_findings`, `approval`, `drafted_notice`,
`pending_approval`, `next_nodes`, `trace`, and `llm` usage metadata
(`{primary_model, model_used, models_used, calls, retries, notes}`). There is **no**
`fallback_model` / `fallback_used` anywhere.

### SSE event stream (`POST /api/audit/stream`)

Frames are `event: <name>` + `data: <json>`:

1. `thread` → `{thread_id}`
2. `notice` → `{level, message}` (long-input budgeting; repeatable)
3. `node` → `{node, engine, detail, level, ts, verified?, rejected?, repaired?, attempt?, retry_count?, model_used?, retries?}` — one per completed LangGraph node
4. `result` → full `AuditSnapshot` (includes `llm`)
5. exactly one terminal event: `status` → `{thread_id, status, retry_count, verified, rejected, repaired, model_used}` **or** `error` → `{message, kind (unavailable|auth|request|timeout|llm|internal), retryable, thread_id, llm}`

The audit keeps running if the HTTP stream disconnects; reconnect via `GET /api/audit/{thread_id}`
or the WebSocket replay.

## WebSocket progress

```
GET ws://<host>/api/ws/audits?token=<JWT>&thread_id=<uuid>
```

- Authentication: the JWT travels in the `token` query parameter because browsers cannot set
  WebSocket headers. Invalid/expired tokens close the socket with code **4401**; a malformed
  thread id closes with **4400**; a thread that is missing or owned by another user closes with
  **4404** (indistinguishable from "unknown" on purpose).
- Subscribing is only possible to an audit owned by the authenticated user.

Server → client JSON messages:

```json
{"type": "thread",  "thread_id": "<uuid>", "data": {"thread_id": "<uuid>"}}
{"type": "notice",  "thread_id": "<uuid>", "data": {"level": "info", "message": "..."}}
{"type": "node",    "thread_id": "<uuid>", "message": "Verifying quoted evidence against the source",
                   "data": {"node": "quote_verifier", "engine": "deterministic", "detail": "...", "ts": 1712345678.9}}
{"type": "result",  "thread_id": "<uuid>", "data": { ...full AuditSnapshot... }}
{"type": "status",  "thread_id": "<uuid>", "data": {"status": "paused_for_approval", "verified": 3}}
{"type": "error",   "thread_id": "<uuid>", "data": {"message": "...", "kind": "unavailable", "retryable": true}}
{"type": "ping",    "thread_id": "<uuid>"}        // 15s keep-alive
{"type": "closed",  "thread_id": "<uuid>"}        // terminal message; the server then closes
```

`node.message` is a human-readable stage label backed by the node that actually completed
(parse → plan → investigate → verify → repair → score → approval → draft). Events are replayed for
late subscribers, so a socket opened mid-run still shows the full stage history. Percentages are
never fabricated.

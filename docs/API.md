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
| `GET /api/config` | `{has_server_key, default_model, models, action_types, max_repair_attempts, input_budget_chars, gemini_enabled, engines, ruleset_version, schema_version}` — no secrets, no key material |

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
| `POST /api/audit/stream` | Body `{text, engine, model?, force_rerun?}`. `engine` is `"python"` (deterministic rules/DOM pipeline — no Gemini calls, runs while Gemini AI is disabled) or `"llm"` (Gemini-assisted pipeline). Identical `(text, engine, model)` inputs replay the stored report from the content-hash cache unless `force_rerun: true`; the served snapshot then carries `"cached": true`. Stores the full raw input text in the `audits.full_input_text` column. Streams SSE (below). `400` when an `llm` run has no server key; `409` when an `llm` run is attempted while Gemini is disabled; `401` unauthenticated; `422` blank text |
| `GET /api/audits?limit=10&offset=0` | The caller's audit history: `{items: [{thread_id, title, engine, status, friction_score, risk_grade, model_used, from_cache, created_at, updated_at, severity_breakdown, category_breakdown, full_input_text}], total, limit, offset}`. `full_input_text` is `null` for runs created before the v2.2 schema migration. |
| `GET /api/audits/{thread_id}` | `{item: <history row>, snapshot: <full AuditSnapshot | null>}` — persisted report for revisiting results. Both `item.full_input_text` and `snapshot.full_input_text` carry the stored text; the `item` field is the authoritative source. |
| `GET /api/audit/{thread_id}` | Live/checkpointed `AuditSnapshot` (page-refresh recovery path) |
| `POST /api/audit/{thread_id}/approve` | Body `{selected_ids, action_type, sender_name?, company_name?, cancelled?}` or `{cancelled: true}`. Resumes the graph (`Command(resume=…)`); retries a previously failed drafting step with the saved approval. `404` unknown/foreign thread, `409` not awaiting approval, `422` bad ids, `502` LLM failure, `504` timeout |

### `AuditSnapshot` fields

`thread_id`, `status` (`running | paused_for_approval | completed | error`),
`engine` (`python | llm`), `is_html`, `error`, `retry_count` (citation-repair passes consumed),
`friction_score`, `risk_grade`, `severity_breakdown`, `category_breakdown`, `audit_plan`,
`dom_signals`, `verified_findings` (each carries `start_offset`, `verification.method`),
`rejected_findings`, `rejection_log`, `repaired_findings`, `dropped_findings`, `approval`,
`drafted_notice`, `pending_approval`, `next_nodes`, `trace`, plus clean provenance:
`model_used` (LLM runs), `cached`, and **`full_input_text`** (the raw input text submitted
for this run — `null` for runs created before the v2.2 migration).

Runtime diagnostics (LLM call metadata, retry counters beyond the repair passes, worker
internals) are **not** serialized for UI-facing views; there is no `fallback_model` /
`fallback_used` anywhere. Cache-served threads have no live LangGraph checkpoint; approving them
drafts directly from the persisted report (deterministically for the `python` engine, via the
configured Gemini model for `llm`).

### `AuditHistoryItem` fields (v2.2+)

Each item in the `GET /api/audits` list now carries `full_input_text`. This field is
returned from the `audits.full_input_text` column and is `null` for pre-migration rows. The
frontend uses this value to restore the input textarea when a user reopens a past audit from the
sidebar.

### SSE event stream (`POST /api/audit/stream`)

Frames are `event: <name>` + `data: <json>`:

1. `thread` → `{thread_id, engine}`
2. `notice` → `{level, message}` (long-input budgeting; repeatable)
3. `node` → `{node, engine, detail, level, verified?, rejected?, repaired?}` — one per completed audit stage; a `deterministic_investigator` node replaces the planner/investigator pair on `python` runs
4. `result` → full `AuditSnapshot` (includes `engine`, `model_used`, `cached`, `full_input_text`)
5. exactly one terminal event: `status` → `{thread_id, status, engine, verified, rejected, repaired, model_used, cached?}` **or** `error` → `{message, kind (unavailable|auth|request|timeout|llm|internal), retryable, thread_id}`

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

## Schema migrations

| File | Applies to | Contents |
|---|---|---|
| `scripts/migrations/001_init.sql` | Fresh databases | `users`, `audits`, `app_settings` tables |
| `scripts/migrations/002_engine_and_cache.sql` | v2.0 → v2.1 | `engine` + `from_cache` columns on `audits`; `audit_cache` table |
| `scripts/migrations/003_full_input_text.sql` | v2.1 → v2.2 | `full_input_text TEXT` column on `audits` (nullable; backwards-compatible) |

Apply against a running PostgreSQL instance:

```bash
psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/003_full_input_text.sql
```

`Base.metadata.create_all` on fresh databases applies the column automatically; no manual
migration is needed for new installs.

## Deterministic scoring precision (v2.2)

The six `_TEXT_RULES` in `src/graph.py` were tightened to avoid false positives on
consumer-friendly policies:

- **Roach Motel**: requires a cancellation-specific context around "certified mail" / "60 days"
  notice (excludes price-change notice clauses).
- **Forced Continuity**: requires auto-renewal intent AND a payment/billing consequence; a bare
  "renews at the same price" with no automatic-charge language is excluded.
- **Hidden Costs**: `price increase` only fires when tied to a posting/portal notice, not a
  consumer-friendly advance-notice statement.
- **Misdirection / data resale**: negation-aware — "We do not sell your personal data" no longer
  fires a High-severity finding.
- **Pre-selected Add-ons**: "never selected by default" no longer fires; only affirmative
  opt-in language triggers the finding.

`RULESET_VERSION` was bumped to `rules-2025-06-precision-v2` and `SCHEMA_VERSION` to
`audit-snapshot-v3`; this automatically invalidates all prior cache entries — no manual cache
flush is needed.

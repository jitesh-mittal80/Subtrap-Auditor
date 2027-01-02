# SubTrap Auditor — Testing guide

All tests run offline with scripted LLM clients and throwaway SQLite databases.
No Gemini API key or PostgreSQL server is needed.

## Running the full test suite

```bash
# from the project root (activate the virtual env first)
.venv\Scripts\python.exe -m pytest --tb=line --basetemp=.pytest_tmp   # Windows
python          -m pytest --tb=line --basetemp=.pytest_tmp             # macOS / Linux
```

`--basetemp=.pytest_tmp` keeps temp directories inside the repo so Windows systems
with restricted default temp paths can write SQLite files. The directory is git-ignored.

## Running targeted regression tests

```bash
# All v2.2 regression tests
python -m pytest tests/test_regression.py -v --tb=short --basetemp=.pytest_tmp

# Just the scoring-variation tests (deterministic engine precision)
python -m pytest tests/test_regression.py -v -k "score" --basetemp=.pytest_tmp

# Just the full_input_text persistence tests
python -m pytest tests/test_regression.py -v -k "input_text or legacy" --basetemp=.pytest_tmp

# Just the cache-key isolation tests
python -m pytest tests/test_regression.py -v -k "cache" --basetemp=.pytest_tmp

# Just the UI smoke-test helpers
python -m pytest tests/test_regression.py -v -k "jsx or sidebar" --basetemp=.pytest_tmp
```

## Test files

| File | What it covers |
|---|---|
| `tests/test_regression.py` | **v2.2 regression suite** (see below) |
| `tests/test_verifier_and_graph.py` | Quote grounding/repair snapping, friction score, HTML signal extraction, engine routing, graph transitions, HITL pause/resume |
| `tests/test_reliability.py` | Repair cap, repaired/dropped/unresolved bookkeeping, single-model retry/backoff, no sampling params |
| `tests/test_llm_resilience.py` | 503/504/429 retry + backoff, fail-fast on 400/401/403, hard timeouts, circuit breaker, input budgeting, provenance-only SSE payloads |
| `tests/test_api.py` | SSE flow incl. pause → approve → notice, config contract, auth-required routes, history listing |
| `tests/test_api_reliability.py` | SSE error events, partial-state recovery, retrying a failed draft, repaired/rejected claim snapshots |
| `tests/test_auth_settings_ws.py` | Signup/login/me, bcrypt hash storage, duplicate/weak-input rejection, ownership isolation, history persistence, pagination, Gemini toggle, WebSocket replay/auth/ownership |

## v2.2 regression tests (`tests/test_regression.py`)

### 1 — Deterministic python engine scoring variation

| Test | What it asserts |
|---|---|
| `test_transparent_policy_scores_low_risk` | `TRANSPARENT_POLICY_TEXT` (Northstar Notes) → score < 30, grade A or B |
| `test_high_friction_terms_scores_high_risk` | `HIGH_FRICTION_TERMS_TEXT` (IronPeak Fitness) → score >= 30, grade C/D/F |
| `test_trap_checkout_html_scores_high_risk` | `TRAP_CHECKOUT_HTML` (StreamBoost) → score >= 30, grade C/D/F |
| `test_clean_and_trap_scores_are_meaningfully_different` | Trap score > clean score + 20 |
| `test_score_is_deterministic_across_repeated_calls` | Same text always produces the same score |

### 2 — Cache-key isolation

| Test | What it asserts |
|---|---|
| `test_cache_key_differs_by_engine` | `python` vs `llm` engine → different keys for the same text |
| `test_cache_key_differs_by_text` | Different texts → different keys |
| `test_cache_key_includes_ruleset_version` | Old RULESET_VERSION → different key than current |
| `test_cache_key_same_user_and_text_is_stable` | Identical inputs always hash to the same key |

### 3 — `full_input_text` persistence and restoration

| Test | What it asserts |
|---|---|
| `test_full_input_text_stored_and_returned_via_history_detail` | Text submitted at `POST /api/audit/stream` is returned by `GET /api/audits/{tid}` on `item.full_input_text` |
| `test_full_input_text_in_snapshot` | Text also appears in `snapshot.full_input_text` |
| `test_thread_id_keyed_score_isolation` | Two audits with different text produce independent scores keyed by `thread_id`; stored texts match submission |
| `test_legacy_row_without_full_input_text_returns_null` | Pre-migration rows with `NULL` `full_input_text` return `null` without a 500 error |

### 4 — Engine-specific metadata labels

| Test | What it asserts |
|---|---|
| `test_python_engine_sets_engine_label_in_history` | `python` runs → `engine="python"` in history, no `model_used` |
| `test_python_engine_snapshot_engine_field` | Snapshot for a `python` run has `engine="python"` |
| `test_python_engine_no_gemini_label_in_notices` | Node events for `python`-engine nodes don't carry `engine="gemini"` |
| `test_llm_engine_sets_engine_label_in_history` | `llm` runs → `engine="llm"` in history |

### 5 — UI smoke-test helpers (static source inspection)

| Test | What it asserts |
|---|---|
| `test_sidebar_collapsed_state_toggle_present_in_source` | `Sidebar.jsx` contains `aria-label="Collapse sidebar"`, `aria-label="Expand sidebar"`, `aria-expanded`, `aria-controls="sidebar-panel"` |
| `test_sidebar_uses_local_state_for_collapse` | `Sidebar.jsx` uses `useState` for the `collapsed` toggle |
| `test_app_jsx_new_audit_clears_text` | `App.jsx` `onNewAudit` calls `setText("")` |
| `test_app_jsx_open_audit_restores_input` | `App.jsx` `onOpenAudit` references `full_input_text` and calls `setText` |
| `test_app_jsx_on_open_audit_also_uses_item` | `onOpenAudit` reads `item.full_input_text` (not just snapshot) |
| `test_pipeline_stepper_label_deterministic_investigator` | `PROGRESS_LABELS` in `main.py` has an entry for `deterministic_investigator` |
| `test_api_history_item_includes_full_input_text_field` | `GET /api/audits` list items include `full_input_text` |

## Manual UI smoke-test checklist

Run the backend and frontend (see README.md Setup), then check these in the browser:

1. **New Audit clears input**
   - Paste a policy text, run an audit, wait for the result.
   - Click **＋ New audit** in the sidebar.
   - ✅ The textarea is empty — no leftover text from the previous run.

2. **History selection restores input**
   - Run two audits with different texts (A and B).
   - Click audit A in the sidebar → ✅ the textarea shows text A.
   - Click audit B → ✅ the textarea switches to text B.
   - Reload the page, open History, click audit A → ✅ text A still appears.
   - For audits created before the v2.2 migration: textarea stays empty (legacy graceful fallback).

3. **Deterministic scores vary with content**
   - Paste `TRANSPARENT_POLICY_TEXT` from `tests/fixtures.py`, run Python engine → ✅ grade A or B, score < 30.
   - Paste `HIGH_FRICTION_TERMS_TEXT`, run Python engine → ✅ grade C/D/F, score ≥ 30.

4. **Collapsible sidebar**
   - Click the left-pointing **‹** button in the top-right of the sidebar.
   - ✅ The sidebar collapses to a slim rail (~48 px wide).
   - Click the right-pointing **›** button.
   - ✅ The sidebar expands back to full width.
   - While collapsed, start or open an audit — ✅ the main content area still shows correctly.
   - Tab to the toggle button and press Enter → ✅ keyboard accessible.

5. **Correct step labels**
   - Run a `python` engine audit.
   - ✅ The pipeline stepper shows "Applying deterministic subscription-trap rules" (not "Analyzing clauses…").
   - Run an `llm` engine audit.
   - ✅ The pipeline stepper shows "Analyzing clauses for subscription traps" and "Planning targeted audit checks".

## Schema migration to apply (existing PostgreSQL databases)

```bash
psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/003_full_input_text.sql
```

Fresh databases (new installs) get the column automatically via `Base.metadata.create_all`.
No other manual steps are needed.

# SubTrap Auditor — testing guide

## Running the suites

Full suite (offline — scripted LLM clients, throwaway SQLite relational stores; no Gemini key or network):

```bash
pytest -q
# Windows, when the default temp directory is not writable:
.\.venv\Scripts\python.exe -m pytest --tb=line --basetemp=.pytest_tmp
```

Targeted regression runs (use these whenever you touch the matching area):

```bash
pytest tests/test_regression_engine_scoring.py -q     # python-engine scoring variation, cache-key isolation, engine-accurate labels, citation repair
pytest tests/test_regression_history_threads.py -q     # thread_id-keyed score isolation, input-text persistence/restore, legacy rows
pytest tests/test_ui_contract_smoke.py -q              # New Audit reset, history input restore, collapsible sidebar, stepper labels
pytest tests/test_verifier_and_graph.py -q             # grounding/repair, scoring math, graph transitions, HITL
pytest tests/test_reliability.py -q                    # bounded repair loop + bookkeeping, single-model retry client
pytest tests/test_llm_resilience.py -q                 # retry/backoff/fail-fast/timeouts/circuit breaker, provenance-only payloads
pytest tests/test_api.py tests/test_api_reliability.py -q
pytest tests/test_auth_settings_ws.py -q               # auth, ownership, persistence, Gemini toggle, WebSocket
```

Add `--tb=line --basetemp=.pytest_tmp` on Windows as shown above.

## What the regression suites pin down

1. **Deterministic `python` scoring variation** (`tests/test_regression_engine_scoring.py`)
   - Clean/negative controls (`TRANSPARENT_POLICY_TEXT`, `NORTHSTAR_NOTES_TEXT`,
     `AMAZON_PRIVACY_NOTICE_TEXT`) score `0` / grade `A` with zero verified findings.
   - Trap-heavy policies (`HIGH_FRICTION_TERMS_TEXT`, `TRAP_CHECKOUT_HTML`) score `>= 60`
     across Roach Motel / Forced Continuity / Hidden Costs / Misdirection with grounded spans.
   - A mixed fixture (`MODERATE_TERMS_TEXT`) scores strictly between the clean and trap controls.
   - Cache keys (`backend.store.audit_cache_key`) differ across normalized text, engine
     (`python` vs `llm`), model id and owning user; identical inputs replay (`cached: true`),
     `force_rerun: true` re-executes, and a different text never replays a stale result.
2. **Thread-keyed scores** (`tests/test_regression_history_threads.py`)
   - Two runs sharing one title produce two `thread_id` rows; approving one leaves the other's
     status/score/grade/input untouched.
   - `backend.store.update_audit` mutates only the requested `thread_id` row (direct DB assertion).
3. **Full input-text persistence / restoration**
   - `audits.input_text` stores each run's complete raw input (fresh runs and cache replays).
   - `GET /api/audits/{thread_id}` returns it as `input_text`; the UI sets the textarea from it on
     history selection and deep-link restore.
   - Legacy rows without the column value return `input_text: null` with the report intact.
4. **Engine-accurate labels** (`tests/test_regression_engine_scoring.py`, `tests/test_ui_contract_smoke.py`)
   - `python` runs emit/steer the rule-based investigator stage and never the Gemini planner/
     investigator; `llm` runs emit the Gemini investigator and never the rule-based stage.
   - Citation repair is badged **Gemini LLM** on `llm` runs (backend event engine field plus the
     stepper label) and Python on `python` runs; the findings drawer words the repair step per engine.
5. **UI contract smoke checks** (`tests/test_ui_contract_smoke.py`)
   - **New Audit** clears the textarea; history selection restores `input_text`; the sidebar exposes
     a collapsible toggle with `aria-expanded` / `aria-controls` and a persisted preference;
     stepper labels match the engine rules above.

## Schema / migrations to apply

Run against the existing database (fresh databases provision everything via
`Base.metadata.create_all` at startup):

```bash
psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/001_init.sql           # users, audits, app_settings
psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/002_engine_and_cache.sql # audits.engine/from_cache, audit_cache
psql "$DATABASE_URL_WITHOUT_DRIVER" -f scripts/migrations/003_input_text.sql      # audits.input_text (nullable; legacy rows stay null)
```

Friction score / risk grade live on the `thread_id`-unique `audits` row — there is no title-keyed
lookup or upsert anywhere in `backend/store.py`, `backend/db.py` or `backend/main.py`.

## Manual UI smoke checklist (5 minutes)

1. Start backend + frontend; sign in.
2. **New Audit reset**: paste text, run or cancel, then click **New Audit** — the textarea must be empty.
3. **History restore**: run two audits with different inputs; click each history entry in turn — the
   input box repopulates with that exact run's full text, and the report/score shown matches that
   entry (never the sibling with the same title).
4. **Sidebar collapse**: toggle « / » — layout stays usable on narrow and wide viewports, keyboard
   activation works, the state persists after a page reload, and a running/loaded audit is unaffected.
5. **Engine labels**: run a Python-rules audit — the stepper shows *Rule-based investigator* and
   *Citation repair (Python)*; run a Gemini-assisted audit — it shows *Audit planner*,
   *Clause investigator (Gemini)* and *Citation repair (Gemini LLM)*, never the rule-based label.
6. **Scores**: clean policies grade A with low scores; trap-heavy policies grade D/F — scores change
   with input content and engine, and repeated identical runs replay the saved result unless
   **Force re-run** is checked.

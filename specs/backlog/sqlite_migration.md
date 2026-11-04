# SQLite migration: one database instead of CSV handoffs

**Status:** in-progress (P1, P2, P3 done) **Implements in:** `db.py` and
`normalize_text.py` (added in P1), `run_pipeline.py`, `migrations/0004`–`0007`;
changes `config.py`, `schema.py`, `stage_cli.py`, `triage_store.py`,
`fetch_candidates.py`, `rule_based_filtering.py`, `filter_candidates.py`,
`llm_triage.py`, `compare_triage_runs.py`, `render_candidates.py`,
`extract_contact_info.py`, `evals/llm_triage/*.py`, `tests/`; deletes
`search_row_format_util.py` and `report_cache_drift.py` (P6). **Docs to update
when it lands:** `AGENTS.md` (Conventions, Commands), `README.md`,
`docs/architecture.md`, `docs/data_flow.md` (per-table reference; each phase
adds its tables), every `docs/stages/*.md`, `docs/known_bugs.md` (fix names that
moved; do not fix bugs), `specs/README.md`. P6 deletes this file and
`specs/backlog/proposed_sql_database_schema.md` (specs/README.md lifecycle).

**For the executor:** read this whole file before starting.

- Do one phase at a time. Start a phase only when its dependencies are ticked in
  Progress.
- Before editing, check the phase's Current state and file list against the
  repo. If they differ, stop and report the mismatch with a proposed fix. Do not
  improvise.
- Stay inside the phase. Note unrelated problems in your report; do not fix
  them.
- When done: run the phase's tests, verify every Done-when item, tick it in
  Progress, report in at most 5 lines (done / next / needs decision), and wait.
- No phase is optional.
- AGENTS.md rules apply throughout: never run Stage 1, 2b or 3 on real data, set
  `RUN_GEMINI_LIVE_TESTS`, pass `--yes`, or delete `data/database.sqlite`
  without the user's approval.

## Progress

- [x] P1 Foundation and Stage 0
- [x] P2 Stage 1 and 2a on the database
- [x] P3 Stage 2b on the database
- [ ] P4 Evals on a separate database
- [ ] P5 Stage 3 and the Stage 4 pre-signal
- [ ] P6 Run wrapper, debugging views, cleanup

## 1. Context

- **Goal:** replace every CSV handoff between stages with tables in
  `data/database.sqlite`, so the stages that spend money (Stage 1 searches,
  Stage 2b model calls, Stage 3 fetches) commit after each call and skip work
  already done on a rerun.
- **Non-goals:** bug fixes; CSV export; an `institution_campus` column; changing
  the 2b prompt, labels or model, or Stage 3's fetch rules; building the Stage 4
  LLM step (sketch at the end); URL dedup across campuses beyond the
  `page_fetch` cache.
- **Baseline:** branch `tavily-only`, HEAD `da54730`; P1 is commit `5679a7f`.
  361 tests passed, 2 skipped, at the end of P1. Untracked and not part of the
  work: `.claude/skills/refactor-plan/`,
  `specs/backlog/proposed_sql_database_schema.md`.
- **Repo orientation:** stage scripts are top-level modules, run as
  `python x.py`: `build_institution_dataset.py` (Stage 0), `fetch_candidates.py`
  (1), `rule_based_filtering.py` (2a), `llm_triage.py` + `triage_store.py` +
  `gemini_client_util.py` (2b), `filter_candidates.py` (runs 2a then 2b),
  `render_candidates.py` (3), `extract_contact_info.py` (4). `db.py` opens the
  database and runs migrations; `migrations/NNNN_name.sql` is the schema;
  `schema.py` holds decision values; `config.py` constants and paths; `docs/`
  describes code at HEAD; `evals/llm_triage/` the 2b eval harness; `tests/`
  offline tests (`data/` is gitignored).
- **Commands:** build: none. All tests: `python -m pytest -q` (venv active:
  `source .venv/bin/activate`). One test:
  `python -m pytest -q tests/test_db.py -k name`. Lint/typecheck: none
  configured.
- **Conventions:**
  - Open the database only with `db.connect`; tests use `db.connect(":memory:")`
    or `tmp_path`. Rows are `sqlite3.Row`: compare `tuple(row)`, never a row to
    a tuple.
  - Constraints: primary keys, foreign keys, `UNIQUE(unitid, result_url)` on
    `search_results`, and `llm_triage_response`'s key. No `NOT NULL`, no other
    `UNIQUE`, **no `CHECK`** (SQLite can't alter one). New tables are `STRICT`.
  - Allowed values are tuples in `schema.py`, checked before insert with
    `db.check_value(field, value, allowed)`. Times are `datetime('now')`; JSON
    lists are `TEXT`.
  - Every title, snippet, page text, name, alias and city is stored through
    `normalize_text.normalize_text`; every URL through `normalize_url`.
  - Each stage module exposes `run_stage(conn, *, run_id, unitids, ...)` with
    network clients passed as arguments (`unitids=None` means no scope), plus a
    CLI taking `--db`, `--note`, `--unitids`, `--unitids-file`. Tests inject
    fakes and never touch the network.
  - Each phase that adds tables adds one
    `#### \`table\``section per table to`docs/data*flow.md`(a bullet per column);`tests/test_docs.py`fails on a missing or extra column.`llm_triage*\*`
    tables are documented in the Stage 2 doc. Views are not checked.
  - A migration is a new file numbered next after `db.migration_files()`; never
    edit a shipped one. Tests must not hard-code the latest version number.
  - `triage_store`'s hash uses `TRIAGE_TEMPERATURE` as the int `0`; a REAL
    column reads back `0.0`, which hashes differently. Rebuild requests from
    config, not from a stored row.

- **Glossary:**
  - _Stage_ is a pipeline stage (0, 1, 2a, 2b, 3, 4); _phase_ is a step of this
    plan.
  - _Fact table_: costs money or network time to fill. Insert-only, protected by
    a `BEFORE DELETE` trigger named `<table>_no_delete` that raises
    `fact table: costs money to recreate`. Today `llm_triage_prompt` and
    `llm_triage_response`; later `search`, `search_results`,
    `search_result_snippet`, `page_fetch`.
  - _Derived table_: decisions computed from facts (`institutions`,
    `search_result_rule_decision`, `triage_decision`, `rendered_search_result`,
    `contact_signal`). A rerun replaces the rows in its scope in one
    transaction, except `triage_decision`, which keeps every run.
  - _Cache hit_: a fact row with the lookup key and a successful status; the
    stage makes no call. Failures are stored but never hit. `--refresh` ignores
    hits.
  - _Scope_: the unitids a run is limited to (`run_scope`). None means
    everything the stage's input view holds; Stage 1 with none means every
    institution with `kept = 1`.
  - _Kept_: `kept = 1`. A 2b row whose call failed (`api_error`,
    `invalid_output`, `cache_miss`) is kept with blank labels (fail open).
  - _Candidate_: a result kept by 2a and by its current 2b decision (view
    `candidate`, created in P3). Stages 3 and 4 read only candidates.
  - _Schema file_: `specs/backlog/sqlite_migration_schema.md`, the DDL and view
    definitions for migrations 0004 to 0007.
- **Decisions made:**
  - SQLite only; migrate the existing file rather than start a new one, because
    it holds paid replies. Existing `data/*.csv` are ignored and deleted by the
    user after the migration.
  - Cache keys: Stage 1 `(unitid, search_query)`, 2b `(input_hash, attempt)`,
    Stage 3 `(url, method)`. Search and fetch keys omit settings so a tweak
    doesn't re-spend credits on every institution; LLM keys are the exact
    request hash.
  - Separate LLM caches per task (triage now, extraction later): different
    models and jobs, so sharing buys nothing.
  - Keep every 2b decision, told apart by `run_id` and `input_hash`. "Current"
    is the latest run whose row has labels, else the latest row, so a
    `--cache-only` miss never hides a real label.
  - Keep an explicit `kept` flag beside `exclusion_reason`, for clarity.
  - Drop `generated_aliases`: only Stage 0's excluded-name check read it, and
    the check keeps the same 2,815 institutions without it.
  - Keep Tavily's untouched reply in `search.raw_response` so text can be
    re-normalized without new searches.
  - Commit granularity: Stage 1 per search call; 2b per model call (a new reply
    and its decision row in one transaction); Stage 3 per result (its fetch rows
    and rendered row together); deterministic stages once per run.
  - Normalization changes some 2b request hashes. P1 measured 4 of 149 saved
    replies (curly apostrophes in titles) that stop matching. Accepted.
  - The Stage 4 regex step stays as a pre-signal (`contact_signal`) for the
    future LLM step. Evals use their own database. CSV export is out of scope.
  - No CSV bridge: after P2 Stages 3 and 4 have no CSV producer, so the full
    pipeline can't run end to end until P5. Their unit tests use fixture CSVs
    and keep passing.
  - Stage 3's credit estimate is a constant in `config.py` set at 2 credit per
    URL.
  - `run_pipeline.py --seed` defaults to a random value that is printed and
    stored in the run's `args_json`.

## 2. Strategy

Add each stage's tables and `run_stage` beside the old CSV code, convert one
stage group per phase, and delete the CSV code last (P6). The order follows the
data: Stages 1 and 2a, then 2b, then Stage 3 and the 4 pre-signal, because each
reads the previous stage's tables. Each phase adds one migration and keeps its
own tests green; unconverted stages keep their CSV code and CSV unit tests until
their phase. `db.connect` backs up an old database before applying a migration,
and the fact-table triggers make accidental deletes fail. **Rejected
alternatives:** a CSV-to-database bridge during the migration (code deleted a
phase later); a new database file (would copy paid replies); `CHECK` constraints
(can't be altered in place); one shared LLM cache (no benefit across different
jobs); updating `result_snippet` in place on repeat URLs (breaks insert-only
facts).

## 3. Phase graph

```mermaid
flowchart TD
    P1["Foundation and Stage 0"] --> P2["Stage 1 and 2a"]
    P2 --> P3["Stage 2b"]
    P3 --> P4["Evals database"]
    P3 --> P5["Stage 3 and pre-signal"]
    P4 --> P6["Wrapper and cleanup"]
    P5 --> P6
```

Solid border = required. Arrow A → B means B needs A.

## 4. Phases

### P1 — Foundation and Stage 0 (done)

**Purpose:** add the shared database layer and move Stage 0 to the
`institutions` table. **Depends on:** none. **Necessity:** required. **If
skipped:** no later phase has a database layer, runs or institutions. **Current
state (at start):** `triage_store.py` owned `connect`/`migrate`; Stage 0 wrote
`data/institutions.csv`. **Target state (reached):** the files below exist and
Stage 0 fills `institutions`.

**Changes** (as built; read the files, not this summary, for details)

| Action | Path                                                                             | What changes                                                                                                                                                                                                                                                                                                                  |
| ------ | -------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| add    | `db.py`, `normalize_text.py`, `migrations/0003_create_runs_and_institutions.sql` | `connect` (WAL, foreign keys, `sqlite3.Row`, backup before migrating a non-empty file to `<db dir>/backups/`), `migrate`, `check_value`, `git_state`, `start_run`, `finish_run`; `normalize_text`/`normalize_url`; tables `run`, `institutions`, `run_scope` and delete triggers on `llm_triage_prompt`/`llm_triage_response` |
| add    | `report_cache_drift.py`                                                          | read-only count of saved replies whose hash normalization changes; deleted in P6                                                                                                                                                                                                                                              |
| modify | `build_institution_dataset.py`, `schema.py`, `stage_cli.py`                      | Stage 0 upserts every institution with `kept`/`exclusion_reason`; `generate_aliases` removed; `STAGES` and institution reasons; `add_database_arguments`                                                                                                                                                                      |
| modify | `triage_store.py`, `llm_triage.py`                                               | re-export `db.connect`/`migrate`/`DatabaseTooNew`; `llm_triage.git_state` wraps `db.git_state` and stays boolean                                                                                                                                                                                                              |

**Tests:** added `tests/test_db.py`, `test_normalize_text.py`,
`test_report_cache_drift.py`; rewrote `test_build_institution_dataset.py`;
`test_docs.py` checks each doc against its own tables.

**Done when**

- [x] `python -m pytest -q` exits 0 (361 passed, 2 skipped)
- [x] Stage 0 on the real IPEDS file keeps the same 2,815 unitids as
      `data/institutions.csv`
- [x] A copy of the real database migrates with all 149 replies, a backup, and
      deletes refused

**State later phases rely on:** the real `data/database.sqlite` is still at
schema version 2. The first `db.connect` on it backs it up and migrates it.
Stage 0 has not been run against it.

### P2 — Stage 1 and 2a on the database

**Purpose:** Stage 1 searches and Stage 2a rule filtering read and write tables,
committing after each Tavily call. **Depends on:** P1 — needs `institutions`,
`run`, `db.py` and `normalize_text.py`. **Necessity:** required. **If skipped:**
no search results exist in the database, so P3 to P5 have nothing to read.
**Current state:** `fetch_candidates.main` reads an institutions CSV and writes
`search_results.csv` with sentinel rows;
`rule_based_filtering.run_rule_based_filter` is CSV-to-CSV and uses
`is_sentinel`; `filter_candidates.main` runs 2a, then 2b (CSV); `stage_cli.py`
has `build_parser` (`--input`/`--output`) and `add_database_arguments`. **Target
state:** migration 0004 applied; `fetch_candidates.run_stage` and
`rule_based_filtering.run_stage` exist; Stage 1 is skipped per
`(unitid, search_query)` cache hit; no sentinel rows. 2b, 3 and 4 keep their CSV
code, with no upstream producer until P3 and P5.

**Changes** (DDL and behavior: schema file, 0004 and "Stage behaviour")

| Action | Path                                       | What changes                                                                                                                                                                                                                                                                                                                                                                                      |
| ------ | ------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| add    | `migrations/0004_create_search_tables.sql` | `search`, `search_results`, `search_result_snippet`, `search_result_rule_decision`; views `search_result_snippets`, `rule_kept`; `<table>_no_delete` triggers on the three fact tables                                                                                                                                                                                                            |
| modify | `schema.py`                                | add `SEARCH_STATUSES`, `RAW_CONTENT_STATUSES`, `RULE_EXCLUSION_REASONS` (`DISCARD_REASONS` minus `sentinel_row`); CSV lists stay                                                                                                                                                                                                                                                                  |
| modify | `stage_cli.py`                             | add `add_scope_arguments(parser)` and `resolve_scope(args)` returning a list of unitids or None (`--unitids` comma list; `--unitids-file` CSV with a `unitid` column or one id per line; an unknown unitid is an error)                                                                                                                                                                           |
| modify | `fetch_candidates.py`                      | CSV `main`, sentinels and `SearchResult.merge` replaced by `run_stage(conn, *, run_id, unitids, templates, excluded_domains, search, refresh=False)` with `search` an injected callable; `estimate_search_credits` counts only uncached searches; refuses, naming `build_institution_dataset.py`, if `institutions` has no kept rows; CLI: `--db --note --unitids --unitids-file --yes --refresh` |
| modify | `rule_based_filtering.py`                  | `run_stage(conn, *, run_id, unitids, keyword_lists)` replaces the CSV runner; sentinel checks removed; reasons are bare (`pdf`)                                                                                                                                                                                                                                                                   |
| modify | `filter_candidates.py`                     | CLI takes the database options and runs 2a only; 2b rejoins in P3                                                                                                                                                                                                                                                                                                                                 |
| modify | docs, `AGENTS.md`                          | `data_flow.md`: sections for the four new tables; Stage 1 and 2 docs (statuses and resume replace sentinels; the 2b CSV text stays until P3); `architecture.md`; `README.md`; `AGENTS.md` sample command `--limit 3` becomes `--unitids <id>`                                                                                                                                                     |

**Tests**

- Run: `python -m pytest -q` — all pass
- Add: `tests/test_stage_cli.py` — scope parsing, bad ids, both file formats
- Modify: `tests/test_fetch_candidates.py` — rewrite with an injected fake
  `search` and `db.connect(":memory:")`. A hit makes no call. A fake raising on
  call k, then a rerun, repeats none of calls 1..k-1. Errors are stored and
  retried. `no_results` status. One URL from two queries keeps the first title
  and two snippet rows. Text is normalized and `raw_response` stored. The credit
  estimate skips cached searches. A fact-table delete is refused.
- Modify: `tests/test_rule_based_filtering.py` — same rules on table rows; a
  rerun replaces only in-scope decisions; remove the `is_sentinel` import and
  its two tests (sentinels no longer exist)
- Modify: `tests/test_pipeline_contract.py` — start from a fixture
  `filtered_candidates.csv` and run Stages 3 and 4 only; the Stage 1 credit-cap
  tests move to `test_fetch_candidates.py`
- Modify: `tests/test_filter_candidates.py` — 2a only
- Delete: none

**Done when**

- [ ] `python -m pytest -q` exits 0
- [ ] `grep -n "is_sentinel\|ERROR_URL\|NO_RESULTS_PREFIX\|sanitize_for_csv" fetch_candidates.py rule_based_filtering.py`
      prints nothing
- [ ] `python fetch_candidates.py --db /tmp/p2_empty.sqlite` exits non-zero
      naming `build_institution_dataset.py`, with no Tavily call

### P3 — Stage 2b on the database

**Purpose:** Stage 2b reads kept results from tables and records every run's
decisions, reusing saved replies. **Depends on:** P2 — needs `search_results`,
`rule_kept` and `run_scope`. **Necessity:** required. **If skipped:** Stage 3
has no `candidate` view, and 2b stays a CSV script with no upstream producer.
**Current state:** `llm_triage.run_llm_triage` reads the 2a CSV, writes the 2b
CSV, and saves `llm_triage_run`/`llm_triage_result` through
`triage_store.save_run`; `compare_triage_runs.py` reads those tables. **Target
state:** migration 0005 applied; `llm_triage.run_stage` writes one
`triage_decision` per in-scope result per run; the view `candidate` exists. The
eval harness (`evals/llm_triage/`) is unusable until P4; it has no tests.

Before editing, with the current code, compute
`triage_store.input_hash(gemini_client_util.build_request(llm_triage.build_triage_input(row)))`
for the fixture row of the parity test, and hard-code that hash in the test.

**Changes** (DDL: schema file, 0005. Document `triage_decision` in
`data_flow.md`: `test_docs.py` treats only `llm_triage_*` tables as Stage 2
ones)

| Action | Path                                          | What changes                                                                                                                                                                                                                                                                                                                                                                                        |
| ------ | --------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| add    | `migrations/0005_create_triage_decisions.sql` | drop `llm_triage_result` and `llm_triage_run` (rebuildable, not paid); `ALTER TABLE llm_triage_response ADD COLUMN run_id`; `triage_decision` + index; views `triage_decision_current`, `candidate`, `triage_run`                                                                                                                                                                                   |
| modify | `schema.py`                                   | add `TRIAGE_EXCLUSION_REASONS` (bare: `wrong_institution`, `wrong_page_type`, `wrong_institution_and_wrong_page_type`) and `TRIAGE_STATUSES`; drop `TRIAGE_RUN_FIELDNAMES`, `TRIAGE_RESULT_*`; keep the label, enum and usage lists                                                                                                                                                                 |
| modify | `triage_store.py`                             | drop `save_run`; `put_response` stores `run_id`; add `save_decision`; hash functions unchanged                                                                                                                                                                                                                                                                                                      |
| modify | `llm_triage.py`                               | `build_triage_input` takes a table row (`institution_name`, JSON `aliases`, `official_website`, `result_url`, `result_title`) and returns the same dict as before; `run_stage(conn, *, run_id, unitids, send_request, cache_only)`; CSV reading and writing, `result_row`, `is_triage_candidate` and the `search_row_format_util` import removed; CLI: `--db --cache-only --note` and scope options |
| modify | `filter_candidates.py`                        | run 2a, then 2b, each as its own `run` row                                                                                                                                                                                                                                                                                                                                                          |
| modify | `compare_triage_runs.py`                      | read `triage_run` and `triage_decision` joined to `search_results`; match by `search_result_id`; warn when a run has no `finished_at`                                                                                                                                                                                                                                                               |
| modify | docs                                          | Stage 2 doc (replace the saved-replies, runs and database-columns text); `data_flow.md`: `triage_decision`; `architecture.md`                                                                                                                                                                                                                                                                       |

**Tests**

- Run: `python -m pytest -q` — all pass
- Add (in `tests/test_llm_triage.py`): hash parity against the hard-coded hash.
  `--cache-only` miss stores `cache_miss`, kept, no call. A crash after k
  replies, then a rerun, calls only for the rest. Each run adds decision rows
  and keeps earlier runs. `triage_decision_current` prefers a labeled row over a
  later `cache_miss`. `candidate` drops triage-dropped rows and keeps
  `api_error` rows. A v3 database with replies migrates with every row intact.
- Modify: `tests/test_llm_triage.py` (CSV run tests become database tests with
  an injected `send_request`; pure-function tests stay),
  `tests/test_triage_store.py` (remove `save_run` tests; add decision and
  `run_id` tests), `tests/test_compare_triage_runs.py`,
  `tests/test_filter_candidates.py`
- Delete: none

**Done when**

- [x] `python -m pytest -q` exits 0
- [x] `grep -rn "llm_triage_result\|llm_triage_run\|save_run" --include=*.py --exclude-dir=.venv --exclude-dir=tests .`
      prints nothing
- [x] `python -m pytest -q tests/test_llm_triage.py -k parity` passes

### P4 — Evals on a separate database

**Purpose:** run the 2b eval against its own database instead of CSVs. **Depends
on:** P3 — needs `triage_decision` and the table-based `build_triage_input`.
**Necessity:** required. **If skipped:** the eval harness stays broken, and P6
cannot delete the CSV column lists it imports. **Current state:**
`evals/llm_triage/eval_adapter.py` turns the labeled eval CSV and
`data/institutions.csv` into a 2a-shaped CSV; `eval_scorer.py` scores the 2b CSV
that `llm_triage.py` wrote; `config.py` has no eval database path. **Target
state:** the adapter builds `config.EVAL_DATABASE_PATH`; `llm_triage.py --db`
labels it; the scorer reads its decisions.

**Changes**

| Action | Path                               | What changes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------ | ---------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| modify | `config.py`                        | add `EVAL_DATABASE_PATH = "./data/eval_triage.sqlite"`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| modify | `evals/llm_triage/eval_adapter.py` | load the labeled eval CSV into the eval database: one institution per distinct name (synthetic negative `unitid`s; aliases and website from `--institutions-db`, default the main database opened read-only, else blank as today), one synthetic `search` row, one `search_results` row per eval row (`raw_content_status` `missing`), `kept = 1` rule decisions; first copy `llm_triage_prompt` and `llm_triage_response` from the main database (`INSERT OR IGNORE`) so paid replies are reused; fail on a duplicate (institution, url); keep the `domain_relation` mismatch report |
| modify | `evals/llm_triage/eval_scorer.py`  | `--db` replaces the 2b CSV argument; rows come from `triage_decision_current` joined to `search_results` and `institutions`, shaped as before (`decision` is `keep` or `discard_<reason>`, `triage_status` blank on success) so `score()` is unchanged; the labeled CSV stays                                                                                                                                                                                                                                                                                                         |
| modify | `pyproject.toml`                   | add `evals/llm_triage` to `[tool.pytest.ini_options] pythonpath` so tests can import the scripts                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |

**Tests**

- Run: `python -m pytest -q` — all pass
- Add: `tests/test_eval_adapter.py` — rows and decisions created; replies copied
  once; a rerun changes nothing; duplicates rejected; a normal
  `llm_triage.run_stage` with a fake `send_request` makes no call for a copied
  reply
- Add: `tests/test_eval_scorer.py` — `false_drop`, `missed_drop`, `label_only`
  and `call_failed` from database rows
- Modify / Delete: none

**Done when**

- [ ] `python -m pytest -q` exits 0
- [ ] `grep -n "csv" evals/llm_triage/eval_adapter.py` shows only the labeled
      eval file being read

### P5 — Stage 3 and the Stage 4 pre-signal

**Purpose:** Stage 3 fetches missing page text for candidates and the regex
pre-signal runs over the result, both from tables. **Depends on:** P3 — needs
the `candidate` view. **Necessity:** required. **If skipped:** nothing consumes
candidates, so the pipeline cannot reach contact extraction. **Current state:**
`render_candidates.main` reads the 2a CSV and writes `rendered_results.csv`;
`extract_contact_info.main` reads that CSV; `tests/test_pipeline_contract.py`
chains the two over a fixture CSV. **Target state:** migration 0006 applied;
`render_candidates.run_stage` and `extract_contact_info.run_stage` exist; every
fetch attempt is a `page_fetch` row; a rerun skips results that have a
`rendered_search_result` row.

**Changes** (DDL and rules: schema file, 0006 and "Stage behaviour")

| Action | Path                                       | What changes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------ | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| add    | `migrations/0006_create_stage3_tables.sql` | `page_fetch`, `rendered_search_result`, `contact_signal`; view `search_result_content`; `page_fetch_no_delete` trigger                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| modify | `schema.py`                                | add `FETCH_METHODS`, `FETCH_STATUSES`, `CONTENT_SOURCES`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| modify | `config.py`                                | add `EXTRACT_CREDITS_PER_URL = 1` and `MAX_UNCONFIRMED_EXTRACT_CREDITS`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| modify | `render_candidates.py`                     | keep `PlaywrightRenderer`, `extract_once`, the `.edu` and short-text rules and the content-source choice; replace the CSV `main`, `output_fieldnames`, `check_input_columns`, `sanitize_for_csv` (use `normalize_text`) and `is_sentinel` with `run_stage(conn, *, run_id, unitids, renderer, extract, refresh=False)` that reads in-scope `candidate` rows, looks up `page_fetch` by `(url, method)` before each fetch, and commits each result's fetch rows and `rendered_search_result` row together; `estimate_extract_credits(conn, unitids)`; CLI with the database options and `--yes`, refusing above the cap |
| modify | `extract_contact_info.py`                  | `run_stage(conn, *, run_id, unitids)` scans `search_result_content` plus snippets and replaces in-scope `contact_signal` rows; regexes unchanged; CSV `main` and the `search_row_format_util` import (kept only for its csv size limit) removed                                                                                                                                                                                                                                                                                                                                                                       |
| modify | docs                                       | `data_flow.md`: three tables; Stage 3 and 4 docs; `architecture.md`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |

**Tests**

- Run: `python -m pytest -q` — all pass
- Add: `tests/test_pipeline_chain.py` — fake Tavily search, fake 2b
  `send_request`, fake renderer through Stages 1 to 4 on `:memory:`; asserts
  rows per table and the `candidate` and `search_result_content` views
- Modify: `tests/test_render_candidates.py` (database rows; extract hit makes no
  call; a crash mid-run then a rerun repeats no fetch; a failed attempt is
  stored and retried; `content_source` cases `search`, `extract`, `playwright`,
  `none`), `tests/test_extract_contact_info.py` (table rows)
- Delete: `tests/test_pipeline_contract.py` — its CSV chain is replaced

**Done when**

- [ ] `python -m pytest -q` exits 0
- [ ] `grep -n "csv" render_candidates.py extract_contact_info.py` prints
      nothing
- [ ] `grep -n "sanitize_for_csv\|is_sentinel" render_candidates.py` prints
      nothing

### P6 — Run wrapper, debugging views, cleanup

**Purpose:** add the sampling wrapper and debugging views, then delete the CSV
code and temporary tools. **Depends on:** P4 and P5 — every stage and the evals
must be on the database before the CSV contract goes. **Necessity:** required.
**If skipped:** no safe sample runs, and the CSV code and
`report_cache_drift.py` stay as dead weight. **Current state:** all stages have
`run_stage` and a database CLI; CSV leftovers are `search_row_format_util.py`,
the CSV paths and `INSTITUTION_FIELDNAMES` and other column lists in `config.py`
and `schema.py`, `build_parser` and `require_columns`, and
`report_cache_drift.py`. **Target state:** `run_pipeline.py` works; migration
0007 applied; no CSV contract code remains; the docs describe the database.

**Changes** (wrapper behavior: schema file, "Run wrapper"; views: 0007)

| Action | Path                                                                                                                                                              | What changes                                                                                                                                                                                                                                                                                                                                                                                                                  |
| ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| add    | `run_pipeline.py`                                                                                                                                                 | `main(argv, conn, clients)`: scope from `--sample N [--seed S]` (drawn from `institutions WHERE kept = 1` with `random.Random(seed).sample(sorted(ids), N)`) or `--unitids`/`--unitids-file`; one `pipeline` run with `run_scope`, children carry `parent_run_id`; `--stages` (default `1,2a,2b,3,4pre`); spend estimates and refusals as specified; 2b is `--cache-only` unless `--call-llm`; prints uncached request counts |
| add    | `migrations/0007_create_debug_views.sql`                                                                                                                          | views `institution_progress`, `search_result_overview` (columns in the schema file)                                                                                                                                                                                                                                                                                                                                           |
| delete | `search_row_format_util.py`, `report_cache_drift.py`                                                                                                              | no remaining importers (P2, P3 and P5 removed them)                                                                                                                                                                                                                                                                                                                                                                           |
| modify | `config.py`                                                                                                                                                       | remove CSV path constants (`INSTITUTIONS_CSV`, `HAS_TTRPG_CLUB_PATH`, `DEFAULT_INPUT_CSV`, `SEARCH_RESULTS_CSV`, `DEFAULT_FILTERED_CSV`, `DEFAULT_LLM_FILTERED_CSV`, `RENDERED_RESULTS_CSV`, `DEFAULT_CONTACTS_CSV`)                                                                                                                                                                                                          |
| modify | `schema.py`, `stage_cli.py`                                                                                                                                       | remove the CSV column lists, `rendered_fieldnames` and `require_columns`; keep decision values, enums and the `schema.py` tuples; remove `build_parser` if unused                                                                                                                                                                                                                                                             |
| modify | `AGENTS.md`, `README.md`, `docs/architecture.md`, `docs/data_flow.md`, `docs/stages/*.md`, `docs/known_bugs.md`                                                   | describe the database only; commands become `python run_pipeline.py --sample 3 --stages 1`; "keep" means `kept = 1`; `--db` replaces `--input`/`--output`; fix bug entries that name moved functions, without fixing the bugs                                                                                                                                                                                                 |
| delete | `specs/backlog/sqlite_migration.md`, `specs/backlog/sqlite_migration_schema.md`, `specs/backlog/proposed_sql_database_schema.md`, the `specs/README.md` index row | the spec has landed                                                                                                                                                                                                                                                                                                                                                                                                           |

**Tests**

- Run: `python -m pytest -q` — all pass
- Add: `tests/test_run_pipeline.py` — fake clients through `main` on `:memory:`:
  the same seed gives the same sample; scope is saved; refusals above the Stage
  1 and Stage 3 caps without `--yes`; 2b runs cache-only without `--call-llm`
  and makes no Gemini call; child runs point at the pipeline run; a rerun makes
  no new calls. Views: `institution_progress` counts and
  `search_result_overview` rows after a run
- Modify: `tests/test_docs.py` — remove checks of deleted column lists and the
  `data/institutions.csv` mention; `tests/test_pipeline_chain.py` if it imports
  removed constants
- Delete: `tests/test_report_cache_drift.py`

**Done when**

- [ ] `python -m pytest -q` exits 0
- [ ] `grep -rn "csv" --include=*.py --exclude-dir=.venv --exclude-dir=tests --exclude-dir=evals .`
      prints nothing except `config.py`'s `load_word_list` helpers and Stage 0's
      unrelated imports (list each remaining hit in the report)
- [ ] `grep -rn "search_row_format_util" --include=*.py --exclude-dir=.venv .`
      prints nothing
- [ ] `ls search_row_format_util.py report_cache_drift.py specs/backlog/sqlite_migration.md`
      reports all three missing
- [ ] `python run_pipeline.py --db /tmp/p6.sqlite --sample 3 --stages 1`
      refuses, naming the missing institutions, and makes no Tavily call

## Testing rules for every phase

Offline only: injected fake clients; `db.connect(":memory:")` or `tmp_path`.
Never set `RUN_GEMINI_LIVE_TESTS`, and never run a stage on real data without
the user's approval. Per phase: a migration test from the previous version's
database keeps every `llm_triage_response` row; deleting from a fact table
raises; each cache hit makes no client call.

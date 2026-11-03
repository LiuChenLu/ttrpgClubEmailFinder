# SQLite migration: one database instead of CSV handoffs

**Status:** accepted
**Implements in:** new `db.py`, `normalize_text.py`, `run_pipeline.py`,
`report_cache_drift.py` (temporary), `migrations/0003`–`0007`; changes
`config.py`, `schema.py`, `stage_cli.py`, `triage_store.py`,
`build_institution_dataset.py`, `fetch_candidates.py`, `rule_based_filtering.py`,
`filter_candidates.py`, `llm_triage.py`, `compare_triage_runs.py`,
`render_candidates.py`, `extract_contact_info.py`,
`evals/llm_triage/eval_adapter.py`, `tests/`; deletes `search_row_format_util.py`.
**Docs to update when it lands:** `AGENTS.md` (Conventions, Commands), `README.md`,
`docs/architecture.md`, `docs/data_flow.md` (rewrite as a per-table reference),
every `docs/stages/*.md`, `docs/known_bugs.md` (drop entries about CSV or
sentinel behaviour that no longer exists), `specs/README.md`. Delete
`specs/backlog/proposed_sql_database_schema.md` (superseded by this file).

## Why

CSV files are large and slow to load, repeat institution columns on every row,
make ad-hoc debugging views clumsy, and give no resume after a crash. Every
stage moves to the existing SQLite file `config.DATABASE_PATH`
(`data/database.sqlite`), which already holds paid Stage 2b replies.

## Decisions already made (don't reopen)

- SQLite only. Speed and size don't matter (~6,000 IPEDS institutions, ~3,000
  kept, ~10 results each).
- **Migrate the existing database file** with new numbered migrations; don't
  start a new file. Keep `llm_triage_prompt` and `llm_triage_response` (paid).
  Existing `data/*.csv` are ignored and deleted by the user afterwards.
- Commit granularity: Stage 1 per search call, Stage 2b per model call, Stage 3
  per search result, Stage 4 LLM (future) per model call. Deterministic stages
  (0, 2a, 4 pre-signal) commit once per run.
- Separate LLM caches per task (triage now, extraction later). No shared cache.
- Keep an explicit `kept` boolean (0/1) next to `exclusion_reason`.
- Drop `generated_aliases`: nothing reads it except Stage 0's excluded-name
  check, and the user confirmed that check gives the same kept set when it
  matches the institution name and official IPEDS aliases only. Only official
  aliases are stored.
- Keep every Stage 2b decision, told apart by `run_id` and `input_hash`.
- Keep the untouched Tavily reply (`search.raw_response`).
- Stage 4 (`extract_contact_info.py`) keeps its regex step as a pre-signal for
  the future LLM step. How much survives later is out of scope.
- Exporting to CSV is **not** part of this migration.
- Evals use a separate database.

## Principles

### Fact tables vs derived tables

- **Fact tables** hold anything that cost money or network time:
  `llm_triage_prompt`, `llm_triage_response`, `search`, `search_results`,
  `search_result_snippet`, `page_fetch`. Insert only. A `BEFORE DELETE` trigger
  on each raises `RAISE(ABORT, 'fact table: costs money to recreate')`. A future
  migration that must rebuild one drops its trigger first and says why.
- **Derived tables** hold decisions computed from facts:
  `institutions` (from the IPEDS file), `search_result_rule_decision`,
  `triage_decision`, `rendered_search_result`, `contact_signal`. A rerun
  replaces the rows in its scope (`DELETE` then `INSERT` in one transaction),
  except `triage_decision`, which keeps every run.

### Caching and resume

Each network stage's fact table is its cache. Before a call, look up the key; a
row whose status counts as a hit means no call. Failures are stored but are
never hits, so a rerun retries only failures. `run_id` is provenance only and
never part of a key. `--refresh` on a stage ignores hits and calls again.

| Stage | Fact table | Lookup key | Hit when |
| --- | --- | --- | --- |
| 1 | `search` | `(unitid, search_query)` | `status IN ('ok','no_results')` |
| 2b | `llm_triage_response` | `(input_hash, attempt)` | a row exists (as today) |
| 3 | `page_fetch` | `(url, method)` | `status IN ('succeeded','succeeded_empty')` |

Search and fetch keys deliberately leave out settings (`params_json` is stored
but not matched), so a small settings change doesn't silently re-spend credits.
LLM keys stay the exact request hash (`triage_store.input_hash`).

Resume = run the stage again. Stage 3 also skips results that already have a
`rendered_search_result` row unless `--refresh`.

Because Stage 1 starts fresh, a saved 2b reply is only reused where a new
search returns the same URL and title as the old one, so expect fewer hits
than `report_cache_drift.py` alone suggests.

### Constraints: keep the schema easy to change

- Only: primary keys, foreign keys, `UNIQUE(unitid, result_url)` on
  `search_results`, and the existing primary key of `llm_triage_response`.
- No `NOT NULL`, no other `UNIQUE`, **no `CHECK`**. SQLite can't alter a CHECK
  without rebuilding the table.
- Allowed values live in `schema.py` as tuples and are checked in Python before
  insert, using one helper in `db.py` (`check_value(field, value, allowed)`
  raising `ValueError`).
- New tables are `STRICT`. Existing tables are left as they are.
- Times are `datetime('now')` (UTC text). JSON lists are stored as `TEXT`.

### Text normalization (`normalize_text.py`)

The database stores normalized text. The untouched Tavily reply is kept in
`search.raw_response` so text can be re-derived without new searches.

- `normalize_text(text: str | None) -> str | None`. `None` stays `None`. Steps:
  `\r\n`/`\r` → `\n`; `unicodedata.normalize("NFKC")` (fullwidth `＆` → `&`,
  NBSP → space); curly quotes `‘ ’ ‚ ‛` → `'` and `“ ” „ ‟` → `"`; delete
  control characters `[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]` (keep `\t`, `\n`).
- `normalize_url(url)`: strip surrounding whitespace and delete control
  characters only. Never rewrite other characters.
- Every insert of a title, snippet, page text, institution name, alias or city
  calls `normalize_text`. Every URL insert calls `normalize_url`.
- Replaces `search_row_format_util.sanitize_for_csv`.
- Normalizing titles, names and aliases changes some 2b request hashes, so some
  saved replies won't be hit again. `report_cache_drift.py` measures this first
  (Phase 1).

### Runs and scope

- One `run` table for every stage. Stage-specific settings go in `args_json`.
  For 2b that means model, prompt_hash, prompt_version, temperature,
  thinking_level and cache_only.
- `db.start_run(conn, stage, args, *, parent_run_id=None, unitids=None, note=None)`
  inserts the run row, plus `run_scope` rows when `unitids` is given.
  `db.finish_run(conn, run_id)` sets `finished_at`. A NULL `finished_at` means
  the run crashed or is still going.
- `git_state()` moves from `llm_triage.py` to `db.py`. `git_dirty` becomes the
  number of changed or untracked files (0 = clean, NULL outside git).
- Every stage CLI takes `--db` (default `config.DATABASE_PATH`), `--unitids`
  (comma list), `--unitids-file` (a CSV with a `unitid` column, or one id per
  line) and `--note`. These replace `--input`/`--output`/`--limit`.
  - Stage 1 with no scope = every institution with `kept = 1`.
  - Later stages with no scope = everything their input view holds.
- Stages read **current views**, never a specific earlier run, so any stage can
  run alone.

## Schema

The migration runner (`triage_store.migrate`, moved to `db.py`) wraps each file
in `BEGIN`/`COMMIT` with the version bump. Files hold no `PRAGMA` and no
transaction statements.

### 0003 (Phase 1): runs, institutions, protection of the paid tables

```sql
CREATE TABLE run (
    run_id INTEGER PRIMARY KEY,
    stage TEXT,              -- schema.STAGES: '0','1','2a','2b','3','4pre','pipeline'
    parent_run_id INTEGER REFERENCES run(run_id),  -- the pipeline run, if any
    args_json TEXT,
    git_commit TEXT,
    git_dirty INTEGER,
    started_at TEXT DEFAULT (datetime('now')),
    finished_at TEXT,
    note TEXT
) STRICT;

CREATE TABLE institutions (
    unitid INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),   -- last Stage 0 run that wrote it
    institution_name TEXT,                   -- IPEDS INSTNM
    aliases TEXT,                            -- JSON list of official IPEDS aliases, IPEDS order
    official_website TEXT,                   -- IPEDS WEBADDR
    city TEXT,
    miles_to_hartford REAL,
    kept INTEGER,                            -- 1 = searched by Stage 1
    exclusion_reason TEXT                    -- schema.INSTITUTION_EXCLUSION_REASONS; NULL if kept
) STRICT;

CREATE TABLE run_scope (
    run_id INTEGER REFERENCES run(run_id),
    unitid INTEGER REFERENCES institutions(unitid),
    PRIMARY KEY (run_id, unitid)
) STRICT;

-- plus BEFORE DELETE triggers on llm_triage_prompt and llm_triage_response
```

### 0004 (Phase 2): Stage 1 and 2a

```sql
CREATE TABLE search (               -- fact: one row per Tavily search() call
    search_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),
    unitid INTEGER REFERENCES institutions(unitid),
    search_query TEXT,
    params_json TEXT,               -- depth, max_results, country, exclude_domains, raw content flag
    status TEXT,                    -- schema.SEARCH_STATUSES: ok | no_results | error
    error TEXT,                     -- str(exception); NULL unless error
    raw_response TEXT,              -- Tavily's reply as JSON, untouched; NULL on error
    searched_at TEXT DEFAULT (datetime('now'))
) STRICT;
CREATE INDEX search_lookup_idx ON search(unitid, search_query);

CREATE TABLE search_results (       -- fact: one row per (institution, URL)
    search_result_id INTEGER PRIMARY KEY,
    unitid INTEGER REFERENCES institutions(unitid),
    first_search_id INTEGER REFERENCES search(search_id),
    result_url TEXT,
    result_title TEXT,
    result_score REAL,
    raw_content_status TEXT,        -- schema.RAW_CONTENT_STATUSES: succeeded | empty | missing
    result_raw_content TEXT,        -- NULL unless succeeded
    UNIQUE (unitid, result_url)
) STRICT;

CREATE TABLE search_result_snippet (  -- fact: one snippet per (result, search)
    search_result_id INTEGER REFERENCES search_results(search_result_id),
    search_id INTEGER REFERENCES search(search_id),
    snippet TEXT,
    PRIMARY KEY (search_result_id, search_id)
) STRICT;

CREATE TABLE search_result_rule_decision (  -- derived: Stage 2a
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    kept INTEGER,
    exclusion_reason TEXT,          -- schema.RULE_EXCLUSION_REASONS; NULL if kept
    club_keywords_found TEXT,       -- JSON list
    ttrpg_keywords_found TEXT       -- JSON list
) STRICT;

-- BEFORE DELETE triggers on search, search_results, search_result_snippet

CREATE VIEW search_result_snippets AS   -- joined in search_id order
SELECT search_result_id, group_concat(snippet, char(10) || char(10)) AS result_snippet
FROM (SELECT * FROM search_result_snippet ORDER BY search_result_id, search_id)
GROUP BY search_result_id;

CREATE VIEW rule_kept AS
SELECT sr.*, s.result_snippet
FROM search_results sr
JOIN search_result_rule_decision rd
  ON rd.search_result_id = sr.search_result_id AND rd.kept = 1
LEFT JOIN search_result_snippets s ON s.search_result_id = sr.search_result_id;
```

(`group_concat` honours the subquery order in practice but SQLite doesn't
guarantee it before 3.44. Don't depend on snippet order in code or tests.)

### 0005 (Phase 3): Stage 2b

```sql
DROP TABLE llm_triage_result;   -- keyed to CSV rows; rebuildable, not paid
DROP TABLE llm_triage_run;
ALTER TABLE llm_triage_response ADD COLUMN run_id INTEGER REFERENCES run(run_id);

CREATE TABLE triage_decision (      -- derived, kept for every run
    run_id INTEGER REFERENCES run(run_id),
    search_result_id INTEGER REFERENCES search_results(search_result_id),
    input_hash TEXT,
    attempt INTEGER,                -- NULL when there is no usable reply
    title_evidence_for_page_type TEXT,
    url_evidence_for_page_type TEXT,
    page_type TEXT,
    page_type_certainty TEXT,
    title_evidence_for_institution TEXT,
    url_evidence_for_institution TEXT,
    institution TEXT,
    institution_certainty TEXT,
    status TEXT,                    -- NULL on success; api_error | invalid_output | cache_miss
    kept INTEGER,
    exclusion_reason TEXT,          -- schema.TRIAGE_EXCLUSION_REASONS; NULL if kept
    PRIMARY KEY (run_id, search_result_id),
    FOREIGN KEY (input_hash, attempt) REFERENCES llm_triage_response(input_hash, attempt)
) STRICT;
CREATE INDEX triage_decision_input_hash_idx ON triage_decision(input_hash);
```

Views:
- `triage_decision_current`: one row per `search_result_id`. Prefer the latest
  run whose row has labels (`page_type IS NOT NULL`). If no run labeled it, use
  the latest row. This way a `--cache-only` `cache_miss` never hides a real label.
- `candidate`: `rule_kept` rows whose `triage_decision_current.kept = 1`, joined
  to `institutions` (`institution_name`, `aliases`, `official_website`). Stages
  3 and 4 read only this view.
- `triage_run`: `run` rows with `stage = '2b'`, with `args_json` fields pulled
  out via `json_extract`, for `compare_triage_runs.py`.

### 0006 (Phase 4): Stage 3 and the Stage 4 pre-signal

```sql
CREATE TABLE page_fetch (           -- fact: one row per fetch attempt
    page_fetch_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),
    url TEXT,
    method TEXT,                    -- schema.FETCH_METHODS: tavily_extract | playwright
    status TEXT,                    -- schema.FETCH_STATUSES: succeeded | succeeded_empty |
                                    --   failed_per_url | failed_exception | no_response_entry
    content TEXT,                   -- NULL unless succeeded
    raw_response TEXT,              -- extract reply JSON, untouched; NULL for playwright
    error TEXT,
    fetched_at TEXT DEFAULT (datetime('now'))
) STRICT;
CREATE INDEX page_fetch_lookup_idx ON page_fetch(url, method);

CREATE TABLE rendered_search_result (   -- derived, one row per candidate handled
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    content_source TEXT,            -- schema.CONTENT_SOURCES: search | extract | playwright | none
    page_fetch_id INTEGER REFERENCES page_fetch(page_fetch_id)  -- set iff extract/playwright
) STRICT;

CREATE TABLE contact_signal (       -- derived: regex pre-signal for the Stage 4 LLM
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    has_contact_signal INTEGER,
    emails TEXT,                    -- JSON list
    discord_invites TEXT            -- JSON list
) STRICT;

-- BEFORE DELETE trigger on page_fetch

CREATE VIEW search_result_content AS
SELECT r.search_result_id, r.content_source,
       CASE r.content_source
           WHEN 'search' THEN sr.result_raw_content
           WHEN 'none'   THEN NULL
           ELSE pf.content
       END AS content
FROM rendered_search_result r
JOIN search_results sr ON sr.search_result_id = r.search_result_id
LEFT JOIN page_fetch pf ON pf.page_fetch_id = r.page_fetch_id;
```

`rendered_search_result` has a row for every candidate Stage 3 handled,
including `content_source = 'search'` (text stays in
`search_results.result_raw_content`, never copied) and `'none'`. No row means
"not handled yet", which is how resume finds the work left.

### 0007 (Phase 5): debugging views

- `institution_progress`: one row per institution. Columns: `kept`, and counts
  of searches, search errors, results, `rule_kept`, candidates, rendered and
  with a contact signal.
- `search_result_overview`: one row per search result. It replaces the wide CSV
  as the audit trail. Columns: institution name, URL, title, search query, rule
  kept/reason, current triage kept/reason/page_type/institution/status,
  content_source, `length(content)`, `has_contact_signal`.

## Stage behaviour

- **Stage 0** reads IPEDS as today. It writes every institution, kept or not,
  with the first matching exclusion rule from
  `docs/stages/stage0_build_institution_dataset.md` as the reason. It upserts
  (`INSERT … ON CONFLICT(unitid) DO UPDATE`), because rows are referenced by
  fact tables and can't be deleted. Unitids no longer in IPEDS get `kept = 0`,
  `exclusion_reason = 'missing_from_source'`. The whole run is one transaction.
  `aliases` is a JSON list in the order the current `|` splitting yields. The
  excluded-name rule checks the institution name and official aliases only
  (generated aliases are gone). `generated_aliases` and its printed count are
  removed.
- **Stage 1**, for each in-scope institution and each query template
  (`template.format(name=institution_name)`):
  - Skip on a cache hit.
  - Otherwise call Tavily. In one transaction, write the `search` row. Then, for
    each hit with a URL: `INSERT OR IGNORE` into `search_results` (the first
    sighting's title, score and content win), and `INSERT OR IGNORE` the
    snippet row.
  - Status: `error` if the call raised, `no_results` if it returned no hit with
    a URL, else `ok`.
  - Sentinel rows, `is_sentinel` and `REASON_SENTINEL_ROW` are removed.
  - The credit guard estimates only uncached searches.
- **Stage 2a** applies today's rules to in-scope `search_results` plus
  `search_result_snippets`, and replaces their rule decision rows.
  `exclusion_reason` is the bare reason (`pdf`, not `discard_pdf`).
- **Stage 2b** builds a triage input for each in-scope `rule_kept` row. It
  calls or reuses a reply as today, and inserts one `triage_decision` per row
  per run. A new reply and its decision row are written in one transaction;
  a cache hit writes only the decision row.
  - `build_triage_input` reads `institution_name`, the JSON `aliases` and
    `official_website`. It must produce byte-identical requests to today's CSV
    path for the same text (see Testing).
  - The 2b CSV output is removed. `--cache-only` stays.
- **Stage 3** is today's `render_row` logic over in-scope `candidate` rows that
  have no `rendered_search_result` row.
  - Each extract or Playwright call first checks `page_fetch` for a hit on
    `(url, method)` and reuses it.
  - Every real attempt is a `page_fetch` row. The rule that picks the final
    text stays in Python.
  - The fetch rows and the `rendered_search_result` row for one result commit
    together.
  - The old `extract_status`/`render_status` columns are no longer stored; they
    can be derived from `page_fetch`.
- **Stage 4 pre-signal** runs `extract_contact_info.py`'s regexes over
  `search_result_content` plus snippets for in-scope candidates and replaces
  their `contact_signal` rows.

## Run wrapper (`run_pipeline.py`)

- **Scope:** `--sample N --seed S`, or `--unitids` / `--unitids-file`.
  - Sampling draws from `institutions WHERE kept = 1`, using
    `random.Random(seed).sample(sorted(unitids), N)`.
  - The chosen unitids are saved in `run_scope` under a `pipeline` run.
  - Child stage runs carry `parent_run_id`.
  - `config.HAS_TTRPG_CLUB_PATH` is retired; a hand-picked list goes through
    `--unitids-file`.
- **Stages:** `--stages` (default `1,2a,2b,3,4pre`) runs the stage functions
  in-process, in order.
- **Spending:**
  - Before Stage 1, estimate uncached searches × credits. Refuse above
    `MAX_UNCONFIRMED_SEARCH_CREDITS` unless `--yes`.
  - Before Stage 3, estimate uncached extracts. Refuse above the new
    `MAX_UNCONFIRMED_EXTRACT_CREDITS` unless `--yes`.
  - 2b runs `--cache-only` unless `--call-llm` is given. The wrapper prints the
    number of uncached requests either way.
- Each stage module exposes `run_stage(conn, *, run_id, unitids, …, clients)`.
  Clients (Tavily, Gemini, renderer) are injected so tests stay offline.

## Evals

`evals/llm_triage/eval_adapter.py` loads the labeled eval CSV into
`config.EVAL_DATABASE_PATH` (`data/eval_triage.sqlite`). It creates institutions,
a synthetic `search` row per URL, `search_results` rows and `kept = 1` rule
decisions. It first copies `llm_triage_prompt` and `llm_triage_response` from the
main database (`INSERT OR IGNORE`) so paid replies are reused. Then it runs
`llm_triage.py --db data/eval_triage.sqlite`.

## Phases

Each phase adds its migration and converts its stages. Stages not yet converted
keep their CSV code untouched; no CSV↔database bridge is built. Before every
pending migration, `db.connect` copies the file to
`data/backups/database-<UTC timestamp>-v<old version>.sqlite` with
`sqlite3.Connection.backup`. `connect` also sets `PRAGMA foreign_keys = ON`,
`journal_mode = WAL`, `busy_timeout = 5000` and `row_factory = sqlite3.Row`.

1. **Foundation and Stage 0.**
   - Work: `db.py` (connect, migrate, backup, runs, `check_value`, `git_state`),
     `normalize_text.py`, migration 0003, `schema.py` allowed-value tuples, and
     Stage 0 writing `institutions`.
   - Also `report_cache_drift.py` (read-only): for each saved
     `triage_input_json`, apply the normalizers. Print how many distinct
     `input_hash` values would change, with 10 examples.
   - Done when: tests pass, and the set of kept unitids equals the unitids in
     `data/institutions.csv` (if present).
   - **Stop and show the user the drift count before Phase 2.**
2. **Stage 1 and 2a**: migration 0004, `fetch_candidates.py`,
   `rule_based_filtering.py`, `stage_cli.py`.
3. **Stage 2b**: migration 0005, `llm_triage.py`, `triage_store.py`,
   `filter_candidates.py`, `compare_triage_runs.py` (compares two `run_id`s by
   `search_result_id` and warns if a run is unfinished), eval adapter.
4. **Stage 3 and the 4 pre-signal**: migration 0006, `render_candidates.py`,
   `extract_contact_info.py`.
5. **Wrapper and cleanup**:
   - migration 0007, `run_pipeline.py`;
   - delete `search_row_format_util.py`, the CSV paths in `config.py`, the CSV
     column lists and `require_columns` in `schema.py`, and
     `report_cache_drift.py`;
   - update every doc in the header, and AGENTS.md: the commands become
     `python run_pipeline.py --sample 3 --stages 1`, "keep" means `kept = 1`,
     and `--db` replaces `--input`/`--output`.

After each phase: `python -m pytest -q` passes, and the phase's docs are
updated in the same change.

## Testing

- Offline only. Use `db.connect(":memory:")` or `tmp_path`, with injected fake
  clients. Never set `RUN_GEMINI_LIVE_TESTS`. Never run a stage on real data
  without the user's approval.
- Per phase: migration from a version-2 fixture database keeps every
  `llm_triage_response` row. Deleting from a fact table raises. Each cache hit
  makes no client call. A crash mid-run (a fake client raising on call k)
  followed by a rerun makes no repeat of calls 1..k-1.
- **Hash parity:** a fixture CSV-style row and its database row give the same
  `triage_store.input_hash` when the text needs no normalization.
- `tests/test_docs.py`: `docs/data_flow.md` lists exactly the columns in each
  table, read with `PRAGMA table_info` from a freshly migrated database.
- An end-to-end test runs `run_pipeline` on a fake sample and checks
  `institution_progress` and `search_result_overview`.
- Replace `tests/test_pipeline_contract.py` (the CSV contract) with that test.

## Out of scope

Bug fixes, CSV export, an `institution_campus` column, URL dedup across
campuses beyond the `page_fetch` cache, tuning of Stage 3 or of the regexes,
and building the Stage 4 LLM step.

## Sketch only: Stage 4 LLM tables (do not create)

To be designed after real Stage 3 output exists:
- `llm_extract_prompt` and `llm_extract_response`: the same shape as the triage
  pair, a separate cache keyed by `(input_hash, attempt)`.
- `extraction_result(run_id, search_result_id, input_hash, attempt, verdict)`,
  where verdict is `found_club | not_relevant | could_not_find_club`.
- `club_mention(club_mention_id, run_id, search_result_id, club_name)`.
- `contact(contact_id, club_mention_id, type, address, vocative)`.
- `club_contact_view`: one row per contact per mention, with institution and
  source URL.
- Committed per model call. Reads `candidate`, `search_result_content` and
  `contact_signal`.

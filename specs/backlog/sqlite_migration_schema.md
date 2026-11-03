# SQLite migration: design reference

**Part of:** [sqlite_migration.md](sqlite_migration.md), the phased plan. This
file holds the DDL and behaviour for the phases after P1. Migration 0003 and
the P1 code already exist: read `migrations/0003_create_runs_and_institutions.sql`
and `db.py` for them. Once a phase lands, its code and migration win over this
file. P6 deletes this file.

The database has no `CHECK` constraints and no `NOT NULL`. Allowed values are
tuples in `schema.py`, named in the column comments below.

## Schema

Each migration file holds no `PRAGMA` and no transaction statements: `db.migrate`
wraps it in one transaction with the version bump.

### 0004 (P2): Stage 1 and 2a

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

### 0005 (P3): Stage 2b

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

### 0006 (P5): Stage 3 and the Stage 4 pre-signal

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

### 0007 (P6): debugging views

- `institution_progress`: one row per institution. Columns: `kept`, and counts
  of searches, search errors, results, `rule_kept`, candidates, rendered and
  with a contact signal.
- `search_result_overview`: one row per search result. It replaces the wide CSV
  as the audit trail. Columns: institution name, URL, title, search query, rule
  kept/reason, current triage kept/reason/page_type/institution/status,
  content_source, `length(content)`, `has_contact_signal`.

## Stage behaviour (Stages 1 to 4)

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
    path for the same text (see P3 in the plan).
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

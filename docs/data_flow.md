# CSV columns (implemented behaviour)

The column lists are defined in [`schema.py`](../schema.py), and
`tests/test_docs.py` fails if this file and `schema.py` disagree. Each column is
listed once, under the stage that introduces it. A stage's file has every column
from earlier stages first, in order, unless it says otherwise. Files in `data/`
are gitignored and may come from older code, so don't treat them as the schema.
Planned columns belong in [`specs/`](../specs/README.md), not here.

Every stage after Stage 1 writes one row per input row. Stage 1 writes one row per
search result.

## Stage 0: `institutions.csv` (legacy)

Stage 0 no longer writes this file: it fills the `institutions` table (see
[Database tables](#database-tables)). The columns below are the old CSV, which
Stage 1 still reads until it moves to the database; a copy left in `data/` is
stale. `generated_aliases` has no counterpart in the table.

- `unitid`: IPEDS unit ID
- `college_name`: IPEDS institution name
- `aliases`: official IPEDS aliases (`IALIAS`), `|`-separated
- `generated_aliases`: generated shortened name variants, `|`-separated
- `city`: IPEDS city
- `distance`: miles from Hartford. Stage 1 drops it
- `website`: IPEDS official website (`WEBADDR`)

## Stage 1: `search_results.csv`

One row per de-duplicated search result per college, plus sentinel rows that log
an error (format in [stage 1](stages/stage1_fetch_candidates.md)). Starts with
the Stage 0 columns except `distance`.

- `search_query`: query of the best-scoring result across queries
- `result_title`: holds the exception text on error sentinel rows
- `result_url`: `ERROR` on error sentinels, blank on no-results sentinels
- `result_score`: search API relevance score
- `result_snippet`: snippets from every query that returned the hit, joined
- `raw_content_status`: search-time fetch outcome, `succeeded`, `empty` or `missing`
- `raw_content_length`: length of `result_raw_content`
- `result_raw_content`: page text as markdown; blank if the fetch failed

## Stage 2: `filtered_candidates.csv`

Rule-based only. Every input row is written, so the file is an audit trail.
Rules and decision values: [stage 2](stages/stage2_filter_candidates.md). The
columns are `decision`, then the Stage 1 columns **without `result_score`**
(dropped on purpose, so no later stage sees it), then the two audit columns.

- `decision`: `keep`, or `discard_` plus a reason from `schema.DISCARD_REASONS`
- `club_keywords_found_in_snippet`: club keywords found in title + snippet, `; `-separated
- `ttrpg_keywords_found_in_snippet`: TTRPG keywords found in title + snippet

## Stage 2b: `llm_filtered_candidates.csv`

LLM triage, run by `filter_candidates.py` after Stage 2a (see
[stage 2](stages/stage2_filter_candidates.md)).
Every Stage 2a row is written. The columns are all Stage 2a columns, then the
ones below. `decision` keeps its position and is rewritten only for rows 2b
drops. Stage 3 does not read this file yet.

Rows 2a discarded, and sentinels, get every column below blank. The label
fields are in the order the model returns them, evidence first. The same labels
are also saved per run in the SQLite database, which is not a CSV: see
[stage 2](stages/stage2_filter_candidates.md#database-columns).

- `title_evidence_for_page_type`: quote from the title behind `page_type`
- `url_evidence_for_page_type`: quote from the URL behind `page_type`
- `page_type`: `tabletop_club`, `conglomerate`, `other` or `unknown`
- `page_type_certainty`: `clear` or `probable`
- `title_evidence_for_institution`: quote from the title behind `institution`
- `url_evidence_for_institution`: quote from the URL behind `institution`
- `institution`: `supported`, `not_supported` or `unknown`
- `institution_certainty`: `clear` or `probable`
- `triage_status`: blank on success; `api_error`, `invalid_output` or (only with
  `--cache-only`) `cache_miss` when the row was kept with blank labels
- `triage_model`: `config.TRIAGE_MODEL`, for rows sent to the model
- `triage_prompt_version`: `config.TRIAGE_PROMPT_VERSION`, for rows sent to the model

`decision` gains three values: `discard_wrong_institution`,
`discard_wrong_page_type` and `discard_wrong_institution_and_wrong_page_type`
(`schema.TRIAGE_DISCARD_REASONS`).

## Stage 3: `rendered_results.csv`

Rows with `decision == "keep"` get blank or short page text repaired. All other
rows pass through with the three new columns blank. Details:
[stage 3](stages/stage3_render_candidates.md). Columns are the Stage 2 columns
**without the two keyword audit columns**, with `extract_status` inserted right
after `raw_content_status`, and `render_status` and `content_source` appended.
`raw_content_length` and `result_raw_content` are recomputed from the final text.

- `extract_status`: `succeeded`, `succeeded_empty`, `failed_per_url`,
  `failed_exception` or `no_response_entry`; blank if `extract` wasn't attempted
- `render_status`: `not_needed`, `succeeded` or `failed_per_url`; blank for
  discarded rows and sentinels
- `content_source`: `search`, `extract` or `playwright`; blank if the text is blank

`result_raw_content` is markdown or plain text depending on `content_source`.
Playwright text has no link hrefs (`mailto:`, Discord invites).

## Stage 4: `ttrpg_clubs_contacts.csv`

Offline text processing. Rows with `decision == "keep"` are scanned; all others
get the defaults below. Each row is still one search result, not one club.
Details: [stage 4](stages/stage4_extract_contact_info.md). Columns are all Stage 3
columns, then:

- `has_contact_signal`: bool; true if an email, Discord invite or contact word
  was found; `False` on unscanned rows
- `email_found`: deduplicated emails from page text and snippet, `; `-separated
- `discord_found`: Discord invites from page text, `; `-separated

## Database tables

The SQLite file at `config.DATABASE_PATH` (`data/database.sqlite`), opened with
`db.connect`. The schema is the `migrations/*.sql` files. `tests/test_docs.py`
fails if a column is missing from, or extra in, the lists below (the Stage 2b
`llm_triage_*` tables are listed in [stage 2](stages/stage2_filter_candidates.md#database-columns)).
A blank value is stored as `NULL`. The tables have no `CHECK` constraints, so
the allowed values are tuples in [`schema.py`](../schema.py), checked in Python
before a row is written (`db.check_value`).

#### `run`

One row per stage run, written when the run starts. A `NULL` `finished_at` means
the run crashed or is still going.

- `run_id`: primary key.
- `stage`: one of `schema.STAGES`.
- `parent_run_id`: foreign key to `run`: the pipeline run that started this one,
  if any.
- `args_json`: the run's settings, as JSON with sorted keys.
- `git_commit`: `HEAD` when the run started. `NULL` outside a git checkout.
- `git_dirty`: number of changed or untracked files, so the commit alone doesn't
  pin the code that ran. `NULL` outside git.
- `started_at`: UTC, set by SQLite.
- `finished_at`: set when the run completes.
- `note`: the text given to `--note`, or `NULL`.

#### `institutions`

Stage 0's output: one row per IPEDS institution, kept or not. A rerun updates
rows in place and never deletes one, because other tables will point at it.
Details: [stage 0](stages/stage0_build_institution_dataset.md).

- `unitid`: primary key. IPEDS unit ID.
- `run_id`: foreign key to `run`: the last Stage 0 run that wrote the row.
- `institution_name`: IPEDS institution name (`INSTNM`), normalized.
- `aliases`: JSON list of the official IPEDS aliases (`IALIAS`), in IPEDS order.
- `official_website`: IPEDS `WEBADDR`, as given.
- `city`: IPEDS city.
- `miles_to_hartford`: distance from Hartford, `NULL` without coordinates.
- `kept`: 1 if Stage 1 should search it, else 0.
- `exclusion_reason`: `NULL` if kept, else one of
  `schema.INSTITUTION_EXCLUSION_REASONS`.

#### `run_scope`

The institutions a run was limited to. A run with no rows here had no scope.
Primary key: (`run_id`, `unitid`).

- `run_id`: foreign key to `run`.
- `unitid`: foreign key to `institutions`.

# Data columns (implemented behaviour)

The column lists are defined in [`schema.py`](../schema.py), and
`tests/test_docs.py` fails if this file and `schema.py` disagree. Each column is
listed once, under the stage that introduces it. Legacy CSV files have every
earlier-stage column first, in order, unless noted otherwise. Files in `data/`
are gitignored and may come from older code, so don't treat them as the schema.
Planned columns belong in [`specs/`](../specs/README.md), not here.

Stages 1 and 2 have legacy CSV contracts, but write database tables now. Stage 3
also uses the database; Stage 4 still accepts the legacy rendered CSV.

## Stage 0: `institutions.csv` (legacy)

Stage 0 no longer writes this file: it fills the `institutions` table (see
[Database tables](#database-tables)). The columns below are the old CSV, kept
for older fixtures; Stage 1 reads the table. `generated_aliases` has no
counterpart in the table.

- `unitid`: IPEDS unit ID
- `college_name`: IPEDS institution name
- `aliases`: official IPEDS aliases (`IALIAS`), `|`-separated
- `generated_aliases`: generated shortened name variants, `|`-separated
- `city`: IPEDS city
- `distance`: miles from Hartford. Stage 1 drops it
- `website`: IPEDS official website (`WEBADDR`)

## Stage 1: `search_results.csv`

**Legacy CSV contract.** Stage 1 no longer writes this file: it fills the
`search*` tables below. The column list stays in `schema.py` for older CSV
fixtures. The sentinel rows it mentions no longer exist. One row per
de-duplicated search result per college. Starts with the Stage 0 columns except
`distance`.

- `search_query`: query of the best-scoring result across queries
- `result_title`: holds the exception text on error sentinel rows
- `result_url`: `ERROR` on error sentinels, blank on no-results sentinels
- `result_score`: search API relevance score
- `result_snippet`: snippets from every query that returned the hit, joined
- `raw_content_status`: search-time fetch outcome, `succeeded`, `empty` or `missing`
- `raw_content_length`: length of `result_raw_content`
- `result_raw_content`: page text as markdown; blank if the fetch failed

## Stage 2: `filtered_candidates.csv`

**Legacy CSV contract.** Stage 2a now writes `search_result_rule_decision`
(below). Stage 3 reads the `candidate` view instead. Rule-based only. The
column list stays in `schema.py` for older CSV fixtures.
Rules and decision values: [stage 2](stages/stage2_filter_candidates.md). The
columns are `decision`, then the Stage 1 columns **without `result_score`**
(dropped on purpose, so no later stage sees it), then the two audit columns.

- `decision`: `keep`, or `discard_` plus a reason from `schema.DISCARD_REASONS`
- `club_keywords_found_in_snippet`: club keywords found in title + snippet, `; `-separated
- `ttrpg_keywords_found_in_snippet`: TTRPG keywords found in title + snippet

## Stage 2b: `llm_filtered_candidates.csv`

**Legacy CSV contract: nothing writes this file any more.** Stage 2b writes
[`triage_decision`](#triage_decision) instead; the column lists stay in
`schema.py` until the CSV code is removed. The columns were all Stage 2a
columns, then the ones below, with `decision` rewritten only for rows 2b
dropped and every column below blank for rows 2a discarded. The label fields
are in the order the model returns them, evidence first.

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

`decision` gains values for discarding unsupported or unknown institutions,
other page types, and combinations of those labels
(`schema.TRIAGE_EXCLUSION_REASONS`).

## Stage 3: `rendered_results.csv`

**Legacy CSV contract:** Stage 3 now reads the `candidate` view and writes
`page_fetch` and `rendered_search_result` database rows. The column list stays
in `schema.py` for Stage 4's CSV input and older fixtures; Stage 3 no longer
emits this file. Database output details:
[stage 3](stages/stage3_render_candidates.md). The legacy columns are the Stage
2 columns **without the two keyword audit columns**, with `extract_status`
inserted right after `raw_content_status`, and `content_source` appended.
`raw_content_length` and `result_raw_content` were recomputed from the final
text.

- `extract_status` (legacy): the final Tavily extract status, or blank if no
  extraction was needed
- `content_source`: `search`, `extract` or `none`

`result_raw_content` comes from Tavily search or extraction; existing search
text and extracted text remain markdown where returned by Tavily.

## Stage 4: `ttrpg_clubs_contacts.csv`

Offline text processing. The current implementation still expects the legacy
`rendered_results.csv`; Stage 3 no longer produces it. Rows with
`decision == "keep"` are scanned; all others get the defaults below. Each row
is still one search result, not one club. Details:
[stage 4](stages/stage4_extract_contact_info.md). Columns are all Stage 3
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

#### `search`

Stage 1's fact table: one row per Tavily `search()` call, errors included. It
cost credits, so a `BEFORE DELETE` trigger refuses deletes. Written by
Stage 1 ([stage 1](stages/stage1_fetch_candidates.md)).

- `search_id`: primary key.
- `run_id`: foreign key to `run`: the Stage 1 run that made the call.
- `unitid`: foreign key to `institutions`.
- `search_query`: the query text sent.
- `params_json`: the call's settings (depth, max results, country, excluded
  domains, raw-content flag), as JSON.
- `status`: one of `schema.SEARCH_STATUSES`: `ok`, `no_results` (no hit with a
  URL) or `error` (the call raised).
- `error`: `str(exception)` on `error`, else `NULL`.
- `raw_response`: Tavily's reply as JSON, untouched, so text can be
  re-normalized without a new search. `NULL` on `error`.
- `searched_at`: UTC, set by SQLite.

#### `search_results`

Stage 1's fact table: one row per (institution, URL). The first search to see a
URL supplies its title, score and content. Deletes are refused. Unique on
(`unitid`, `result_url`).

- `search_result_id`: primary key.
- `unitid`: foreign key to `institutions`.
- `first_search_id`: foreign key to `search`: the first search that returned the
  URL.
- `result_url`: the normalized URL.
- `result_title`: the normalized title.
- `result_score`: the search API's relevance score.
- `raw_content_status`: one of `schema.RAW_CONTENT_STATUSES`: the search-time
  fetch outcome.
- `result_raw_content`: page text as markdown. `NULL` unless `succeeded`.

#### `search_result_snippet`

Stage 1's fact table: one snippet per (result, search), so a URL found by two
queries keeps both snippets. Deletes are refused. Primary key:
(`search_result_id`, `search_id`). The views `search_result_snippets` (all of a
result's snippets joined, in no guaranteed order) and `rule_kept` (results Stage
2a kept, with their joined snippets) read it; views are not checked by
`tests/test_docs.py`.

- `search_result_id`: foreign key to `search_results`.
- `search_id`: foreign key to `search`.
- `snippet`: the normalized snippet text.

#### `search_result_rule_decision`

Stage 2a's output: one row per search result. A rerun replaces the rows in its
scope. Rules: [stage 2](stages/stage2_filter_candidates.md).

- `search_result_id`: primary key. Foreign key to `search_results`.
- `run_id`: foreign key to `run`: the Stage 2a run that wrote the row.
- `kept`: 1 if the result passed every rule, else 0.
- `exclusion_reason`: `NULL` if kept, else one of
  `schema.RULE_EXCLUSION_REASONS`, bare (`pdf`, not `discard_pdf`).
- `club_keywords_found`: JSON list of club keywords found in title + snippet.
- `ttrpg_keywords_found`: JSON list of TTRPG keywords found in title + snippet.

#### `triage_decision`

Stage 2b's output: one row per in-scope `rule_kept` result per run. Rows are
only ever inserted, so every run's decisions stay side by side. Primary key:
(`run_id`, `search_result_id`). The view `triage_decision_current` picks one row
per result (the latest labeled run, else the latest run) and the view
`candidate` keeps the rule-kept results whose current row has `kept = 1`. Labels
and rules: [stage 2](stages/stage2_filter_candidates.md#llm-triage-2b).

- `run_id`: foreign key to `run`: the Stage 2b run that wrote the row.
- `search_result_id`: foreign key to `search_results`.
- `input_hash`: the key of the request sent for the result
  (`triage_store.input_hash`), set even when the call failed.
- `attempt`: the try whose reply gave the labels; with `input_hash`, a foreign
  key to `llm_triage_response`. `NULL` when there is no usable reply.
- `title_evidence_for_page_type`: quote from the title behind `page_type`.
- `url_evidence_for_page_type`: quote from the URL behind `page_type`.
- `page_type`: `tabletop_club`, `conglomerate`, `other` or `unknown`.
- `page_type_certainty`: `clear` or `probable`.
- `title_evidence_for_institution`: quote from the title behind `institution`.
- `url_evidence_for_institution`: quote from the URL behind `institution`.
- `institution`: `supported`, `not_supported` or `unknown`.
- `institution_certainty`: `clear` or `probable`.
- `status`: `NULL` on success, else one of `schema.TRIAGE_STATUSES`
  (`api_error`, `invalid_output`, `cache_miss`). The eight label columns are all
  `NULL` when `status` is set, so a labeled row whose quotes are empty strings
  can't be mistaken for an unlabeled one.
- `kept`: 1 unless the labels gave a drop reason. A failed call is kept (fail
  open).
- `exclusion_reason`: `NULL` if kept, else one of
  `schema.TRIAGE_EXCLUSION_REASONS`, bare (`wrong_page_type`).

#### `page_fetch`

Stage 3's fact table: one row per fetch attempt, failures included. It costs
credits or network time, so a `BEFORE DELETE` trigger refuses deletes. Stage 3
looks up (`url`, `method`) here before each fetch and reuses a successful row.

- `page_fetch_id`: primary key.
- `run_id`: foreign key to `run`: the Stage 3 run that made the attempt.
- `url`: the normalized URL fetched.
- `method`: currently `schema.FETCH_METHODS`: `tavily_extract`. Older databases
  may contain historical `playwright` rows.
- `status`: one of `schema.FETCH_STATUSES`: `succeeded`, `succeeded_empty`,
  `failed_per_url`, `failed_exception` or `no_response_entry`.
- `content`: page text. `NULL` unless `succeeded`.
- `raw_response`: the extract reply as JSON, untouched.
- `error`: the failure text, else `NULL`.
- `fetched_at`: UTC, set by SQLite.

#### `rendered_search_result`

Stage 3's output: one row per candidate it handled. No row means "not handled
yet", which is how a rerun finds the work left. The view `search_result_content`
joins it to the chosen text (`search` text stays in
`search_results.result_raw_content`, never copied).

- `search_result_id`: primary key. Foreign key to `search_results`.
- `run_id`: foreign key to `run`: the Stage 3 run that wrote the row.
- `content_source`: one of `schema.CONTENT_SOURCES`: `search`, `extract` or
  `none`. Older databases may contain historical `playwright` rows.
- `page_fetch_id`: foreign key to `page_fetch`. Set only for `extract`.

#### `contact_signal`

The Stage 4 regex pre-signal for the future LLM step: one row per candidate. A
rerun replaces the rows in its scope.

- `search_result_id`: primary key. Foreign key to `search_results`.
- `run_id`: foreign key to `run`: the run that wrote the row.
- `has_contact_signal`: 1 if an email or Discord invite was found, else 0.
- `emails`: JSON list of email addresses found.
- `discord_invites`: JSON list of Discord invite links found.

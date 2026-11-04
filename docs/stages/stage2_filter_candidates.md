# Stage 2 — `filter_candidates.py` (rule-based filtering, then LLM triage)

**Input (2a):** the Stage 1 tables. **Output (2a):** the
`search_result_rule_decision` table of `data/database.sqlite`. 2b is still a CSV
script: it reads `data/filtered_candidates.csv`, which nothing writes until 2b
moves to the database, and writes `data/llm_filtered_candidates.csv`. 2b also
saves its model replies and every run's results in `data/database.sqlite`; see
[Saved model replies](#saved-model-replies).

`filter_candidates.py` currently runs 2a only, as its own `run` row (options
`--db --note --unitids --unitids-file`); 2b is run with `llm_triage.py`.

- **2a, rule-based:** `rule_based_filtering.run_stage(conn, run_id=..., unitids=...,
  keyword_lists=...)` holds all the logic. It reads the in-scope `search_results`
  with their joined snippets and, in one transaction, replaces their rows in
  `search_result_rule_decision` (`kept`, a bare `exclusion_reason`, and the
  keywords found). Rows outside the scope are untouched. The CLI prints the count
  discarded per reason.
- **2b, LLM triage:** `llm_triage.run_llm_triage(input_csv, output_csv)` reads a
  2a-shaped CSV. See [LLM triage (2b)](#llm-triage-2b).

The full design is in
[`specs/stage2b_llm_triage/`](../../specs/stage2b_llm_triage/spec.md).

## Rules (2a)

A row is discarded for the first of these that matches, checked in this order:

1. **URL rule**, matched against the lowercased full URL:
   - `pdf`: the URL path ends in `.pdf`.
   - `news`: URL contains `blog`, `news`, `article`, `dailydigest`, `stories`,
     `story` or `forum`.
   - `event`: URL contains `rsvp`, `event` or `calendar`.
   - `storefront`: URL contains `store`, `shop` or `market`.
2. **Keyword gate**, reason `snippets_has_no_club_or_ttrpg_keywords`:
   `result_title` + `result_snippet` contains no club keyword and no TTRPG
   keyword. Keywords come from `config/club_keywords.txt` and
   `config/ttrpg_keywords.txt`, matched as case-insensitive substrings (not
   regexes). The page text (`result_raw_content`) is never read.

Every other row is `keep`.

URL terms are substring matches over the whole URL, host included, so they can
match inside a longer word (for example `store` in `restore`). This is accepted
for now.

## Output

Every search result gets a decision row, kept or discarded, so the table is an
audit trail. Column list: [`data_flow.md`](../data_flow.md).

`exclusion_reason` is `NULL` when kept, else one of
`schema.RULE_EXCLUSION_REASONS`, bare: `pdf`, `news`, `event`, `storefronts`,
`snippets_has_no_club_or_ttrpg_keywords` (there is no sentinel reason: the
database has no sentinel rows). Add a new reason in `schema.py` only. The CSV
form `discard_<reason>` (`schema.DISCARD_REASONS`) remains for the 2b and Stage 3
CSVs until they move.

Stage 2 never reads `result_score`: the search engine's relevance score wasn't a
reliable signal.

## Design choices

- Filtering is conservative: it discards only on a clear negative signal and
  does **not** judge whether a result really is a club page.
- Directory pages (an A-Z list of a school's clubs) are deliberately kept. They
  pass the keyword gate like any other result. Splitting a directory into
  individual clubs is not implemented in any stage.
- Vendor-hosted club pages (CampusGroups, Modern Campus Involve, Anthology
  Engage, Lounge, Corq) are not special-cased. See the TODO in
  `rule_based_filtering.py`.

## Pitfalls to know before touching filtering logic

1. **Names don't match pages.** "University of Connecticut" clubs may only ever
   say "UConn." No reliable abbreviation list exists, so avoid exact-phrase
   matching on college name as a filter condition here.
2. **Wrong-school attribution.** A query for UConn once surfaced a CCSU event
   instead. A good relevance score doesn't guarantee the result is about the
   _target_ school. Nothing in the current pipeline checks this.
3. **Amalgam/directory pages.** These should generally be kept, not discarded.

## Code specifics

- `rule_based_filtering.py` reads no files and needs no network or API key at
  import time.
- `rule_based_filtering.apply_rules(row, keyword_lists)` takes a dict with
  `result_url`, `result_title` and `result_snippet` and returns `kept`,
  `exclusion_reason` and the two keyword lists. `discard_reason` and
  `url_filtering_reason` return the reason name only.
- Tests: `tests/test_rule_based_filtering.py`,
  `tests/test_filter_candidates.py`.

## LLM triage (2b)

`llm_triage.py` holds all the pre and post processing and is deterministic. The
model call is `gemini_client_util.label_result`, passed to
`run_llm_triage`/`triage_row` as an argument, so tests and a future swap never
touch the logic. It calls `TRIAGE_MODEL` (`gemini-3.5-flash-lite`) at
`TRIAGE_TEMPERATURE` and `TRIAGE_THINKING_LEVEL`, with `config/triage_prompt.md`
and `config/llm_triage_examples.jsonl` as the system prompt and the row as the
message. The reply schema is built from `schema.py`. The client reads
`GEMINI_API_KEY` from `.env` on first use, and retries 429 and 5xx up to
`TRIAGE_API_ATTEMPTS` with backoff. A reply that isn't a JSON object comes back
as `{}`, so it is retried as invalid output. `label_result` is `build_request`
(a plain dict of everything the model sees) then `send_request`, the only code
that calls Gemini. Columns and decision values:
[`data_flow.md`](../data_flow.md).

1. **Preprocessing.** Only rows where `schema.is_keep(row)` is true and that
   aren't sentinels are sent. `build_triage_input` sends the official name,
   official `aliases` (not `generated_aliases`), title, URL and
   `domain_relation`. Snippet and page text are not sent. `domain_relation` is
   `on_domain` when `is_on_domain` finds the result host equal to, or a
   subdomain of, the last two labels of `website`'s host (scheme, `www.`, port,
   case, trailing dots, path and query ignored). IP addresses and invalid input
   give `not_on_domain`.
2. **Response checks.** `validate_response` needs every field of
   `schema.TRIAGE_LABEL_FIELDNAMES` as a string, with enum values in
   `schema.TRIAGE_ENUM_VALUES`. `check_evidence` blanks a quote that isn't a
   case-insensitive substring of the title or URL as sent after normalizing
   curly quotes to straight quotes and encoded, full-width, and small ampersands
   to `&`, and sets its certainty to `probable`. `not_supported` with no passing
   evidence becomes `unknown`.
3. **Post processing.** `drop_reason` gives `wrong_institution` (`institution`
   is `not_supported`), `wrong_page_type` (`page_type` is `other`) or
   `wrong_institution_and_wrong_page_type`, written as
   `decision=discard_<reason>`. Anything else keeps the row, `unknown` included.
4. **Failure handling.** Fails open. An exception from the client gives
   `triage_status=api_error`. A response still invalid after
   `TRIAGE_MAX_ATTEMPTS` gives `invalid_output`. Either keeps the row with blank
   labels.

Rows 2a discarded are copied through, and the new columns are blank.

### Saved model replies

`run_llm_triage` reads every reply through the SQLite database at
`config.DATABASE_PATH`, so tuning the steps after the model costs no API calls.
`triage_store.py` opens it and applies `migrations/*.sql`; those files are the
schema. The CSV is still written.

- **Key.** `triage_store.input_hash(request)` is the sha256 of the
  `build_request` dict: model, system prompt, reply schema, temperature,
  thinking level and the row sent. Anything else (`unitid`, `city`) is not in
  it, so two institution IDs with the same name, aliases, URL, title and
  `domain_relation` share one saved reply. A different model, prompt or schema
  is a miss. The key plus the `attempt` number (1 to `TRIAGE_MAX_ATTEMPTS`) is
  the primary key of `llm_triage_response`.
- **What is saved.** The reply text exactly as the model wrote it, before
  parsing and `check_evidence`, plus the request settings and token counts.
  Every column is described in [Database columns](#database-columns).
  `validate_response`, `check_evidence` and `drop_reason` rerun on every run.
- **Invalid replies** are saved, one row per attempt, so a rerun replays the bad
  answer and the retry for free. **API errors are never saved**, so the next run
  tries again. A saved row is never overwritten.
- **`--cache-only`** never calls Gemini. A row with no saved reply is kept with
  blank labels and `triage_status=cache_miss`. It and `--note "text"` (saved
  with the run) are options of both `llm_triage.py` and `filter_candidates.py`.
- The run prints how many replies were saved and how many were new calls.
- The run also prints the total and cached-content token counts for new Gemini
  calls. Cached database replies are excluded; if Gemini omits total token usage,
  the output reports how many responses lack that count.
- **Runs.** Each run is saved as a numbered row in `llm_triage_run` (model,
  prompt, settings, git commit, your `--note`) with one `llm_triage_result` row
  per Stage 2a row. Nothing is replaced, so runs with another model, prompt or
  label rules stay side by side. Compare two with
  `python compare_triage_runs.py --a 1 --b 2` (`--list` shows the ids; usage is
  in the script's docstring). The run is saved after the last row, in one
  transaction; if the run crashes there is no run, but its model replies are
  already saved, so running again costs nothing for them. The run id is not part
  of a reply's key, so every new run finds the earlier runs' saved replies.
- **Comparing label rules costs nothing.** Edit `drop_reason` or
  `check_evidence`, run `python llm_triage.py --cache-only --note "..."`, then
  compare it with the earlier run. A new model or prompt calls Gemini once per
  distinct input that has no saved reply.

### Database columns

The schema is the `migrations/*.sql` files (`0001` created the tables, `0002`
added `llm_triage_run` and gave `llm_triage_result` its `run_id`, `0003` added a
trigger that refuses deletes from `llm_triage_prompt` and `llm_triage_response`).
Opening the database, migrations and the automatic backup before a migration are
in `db.py`; `triage_store.connect` is the same function.
`tests/test_docs.py` fails if a column is missing from, or extra in, the lists
below. A blank value is stored as `NULL`.

#### `llm_triage_prompt`

One row per prompt version, so the several-KB prompt is stored once.

- `prompt_hash`: primary key. sha256 of the system prompt and the reply schema
  (`triage_store.prompt_hash`).
- `system_prompt`: the rubric and few-shot examples, as sent.
- `response_schema`: the reply JSON schema as sent, as compact JSON with sorted
  keys.
- `created_at`: when the version was first saved (UTC, set by SQLite).

#### `llm_triage_response`

The saved model replies. A migration must never drop or rewrite this table,
because the replies cost API calls to recreate. Primary key: (`input_hash`,
`attempt`).

- `input_hash`: sha256 of the whole `build_request` dict
  (`triage_store.input_hash`). The cache key.
- `attempt`: 1 for the first try, 2 for the retry after an invalid reply, up to
  `TRIAGE_MAX_ATTEMPTS`.
- `model`: model name sent, such as `gemini-3.5-flash-lite`.
- `prompt_hash`: foreign key to `llm_triage_prompt`: which prompt and schema
  were sent.
- `temperature`: temperature sent.
- `thinking_level`: `ThinkingLevel` name sent: `MINIMAL`, `LOW`, `MEDIUM` or
  `HIGH`.
- `triage_input_json`: the row as the model saw it (`contents`): university,
  aliases, URL, title and `domain_relation`.
- `raw_response`: the reply text exactly as returned, before parsing or
  `check_evidence`. Blank if the response had no text. A reply that isn't a JSON
  object is still saved here, and counts as invalid when read.
- `finish_reason`: why the model stopped, from the first candidate, as the SDK's
  enum name. Blank if the response had no candidates. Nothing in the code acts
  on it; it is for working out why a reply was invalid. Values:
  - `STOP`: a natural end, or a stop sequence. The normal value.
  - `MAX_TOKENS`: cut off at the output limit, so probably invalid JSON.
  - `SAFETY`, `BLOCKLIST`, `PROHIBITED_CONTENT`, `SPII`, `RECITATION`: stopped
    by a content filter, so the reply may be empty or partial.
  - `OTHER`: any other reason. The SDK has more values; they aren't expected here.
- `prompt_token_count`: tokens in the request (system prompt, examples and the
  row). Includes `cached_content_token_count`.
- `candidates_token_count`: tokens in the generated reply, not counting
  thinking.
- `thoughts_token_count`: tokens the model spent thinking (set by
  `thinking_level`). Not in `raw_response`. Blank if none.
- `cached_content_token_count`: the part of the prompt Gemini served from its
  own prompt cache (not this database). Blank if none.
- `tool_use_prompt_token_count`: tokens from tool results fed back to the
  model. Stage 2b uses no tools, so expect blank.
- `total_token_count`: per the SDK, `prompt_token_count` +
  `candidates_token_count` + `tool_use_prompt_token_count` +
  `thoughts_token_count`. Don't add `cached_content_token_count` on top.
- `created_at`: when the reply was saved (UTC, set by SQLite).

The six token columns use the SDK's `usage_metadata` names
(`schema.TRIAGE_USAGE_FIELDNAMES`); the SDK leaves a count out when it doesn't
apply.

#### `llm_triage_run`

One row per Stage 2b run that used the database. It is written together with the
run's `llm_triage_result` rows, so a run that crashed has neither. Earlier runs
are never changed.

- `run_id`: primary key, counting up from 1. Never reused, even after a run is
  deleted.
- `started_at`: when the run began (UTC, ISO 8601).
- `model`: model name sent.
- `prompt_hash`: foreign key to `llm_triage_prompt`: the prompt and schema sent.
- `prompt_version`: `config.TRIAGE_PROMPT_VERSION` at the time. A label you set by
  hand; `prompt_hash` is the exact record.
- `temperature`: temperature sent.
- `thinking_level`: `ThinkingLevel` name sent.
- `input_csv`: the Stage 2a file the run read, as given.
- `cache_only`: 1 if the run was `--cache-only`, else 0.
- `git_commit`: `HEAD` when the run started. `NULL` outside a git checkout.
- `git_dirty`: 1 if the working tree had uncommitted or untracked changes, so the
  commit alone doesn't pin the code that made the labels. `NULL` outside git.
- `note`: the text given to `--note`, or `NULL`.

#### `llm_triage_result`

Derived from the replies. One row per Stage 2a row per run, and rows are only
ever inserted, so two runs can be compared row by row. Primary key: (`run_id`,
`unitid`, `result_url`). Several `unitid`s can point at the same saved reply.
Unlike the CSV, where "no value" is an empty string, a column with no value here
is `NULL`.

- `run_id`: foreign key to `llm_triage_run`: the run that wrote the row.
- `unitid`: IPEDS unit ID of the Stage 2a row.
- `result_url`: result URL of the Stage 2a row.
- `stage2a_decision`: `decision` as Stage 2a wrote it.
- `decision`: `decision` after 2b, `keep` or `discard_` plus a reason. Same
  values as the CSV column.
- `input_hash`: the key of the request for this row, which joins to
  `llm_triage_response`. `NULL` if the row was never sent to the model (a 2a
  discard or a sentinel). It is set, with no matching reply, for a row that
  failed with `api_error` or `cache_miss`.
- `attempt`: the attempt whose reply gave the labels. `NULL` if there are no
  labels.
- The next eight columns (the labels) are the same as the CSV columns of those
  names, after `check_evidence`. They are all `NULL` when the row has no labels
  (never sent, or failed), so a labeled row whose evidence quotes are empty
  strings can't be mistaken for an unlabeled one. See
  [`data_flow.md`](../data_flow.md).
- `title_evidence_for_page_type`
- `url_evidence_for_page_type`
- `page_type`
- `page_type_certainty`
- `title_evidence_for_institution`
- `url_evidence_for_institution`
- `institution`
- `institution_certainty`
- `triage_status`: `NULL` on success, else `api_error`, `invalid_output` or
  `cache_miss`.
- `triage_model`: the model the row was sent to, kept so a different model's
  labels can be told apart. `NULL` if never sent.
- `triage_prompt_version`: `config.TRIAGE_PROMPT_VERSION` when the row was sent.
  `NULL` if never sent.

## Open gaps

- Deduplicate URLs across institutions to catch duplicate clubs from colleges
  that have multiple campuses. Not implemented.
- `TRIAGE_MODEL`, `TRIAGE_THINKING_LEVEL`, the prompt (`v0`) and the five
  few-shot examples are a first guess and haven't been evaluated. No eval
  exists.
- Stage 3 doesn't read the 2b file yet. The 2b CSV is still written, and is
  meant to be removed once the database is the output.
- Nothing prunes old runs: each run adds one `llm_triage_result` row per input
  row. Delete a run by `run_id` from `llm_triage_result`, then `llm_triage_run`.
  Never delete from `llm_triage_response`; those replies cost API calls.
- `compare_triage_runs.py` skips the evidence quotes, and matches rows by
  `unitid` and `result_url` only.
- Each call prints an "automatic function calling" warning from `google-genai`.
- `is_on_domain` takes the last two labels as the registrable domain, which is
  right for `.edu` only. Schools in one system (CUNY, KCTCS, PSU) share a
  domain, so their pages count as `on_domain` for each other (accepted).

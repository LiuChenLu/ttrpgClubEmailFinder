# Stage 2 — `filter_candidates.py` (rule-based filtering, then LLM triage)

**Input:** the Stage 1 tables. **Output:** the `search_result_rule_decision`
(2a) and `triage_decision` (2b) tables of `data/database.sqlite`, plus 2b's saved
model replies; see [Saved model replies](#saved-model-replies). Stages 3 and 4
read the view `candidate`: results kept by 2a and by their current 2b decision.
The inspection view `llm_filtered` shows results from each institution's latest
Stage 1 run with their latest scoped 2a and 2b decisions.

`filter_candidates.py` runs 2a, then 2b, each as its own `run` row (options
`--db --note --unitids --unitids-file --cache-only`). Without `--cache-only`, 2b
calls Gemini for every reply it hasn't saved. Each half can also be run alone:
`rule_based_filtering.py` and `llm_triage.py` take the same options (2a has no
`--cache-only`).

- **2a, rule-based:** `rule_based_filtering.run_stage(conn, run_id=..., unitids=...,
  keyword_lists=...)` holds all the logic. It reads the in-scope `search_results`
  with their joined snippets and, in one transaction, replaces their rows in
  `search_result_rule_decision` (`kept`, a bare `exclusion_reason`, and the
  keywords found). Rows outside the scope are untouched. The CLI prints the count
  discarded per reason.
- **2b, LLM triage:** `llm_triage.run_stage(conn, run_id=..., unitids=...,
  send_request=..., cache_only=...)` triages the in-scope `rule_kept` rows and
  adds one `triage_decision` row per result for the run. See
  [LLM triage (2b)](#llm-triage-2b).
- **Inspection view and WAL:** Migration `0009` refreshes `llm_filtered`
  automatically when the database is opened. If the latest Stage 1 run used
  `--unitids-file`, the view includes saved results for every institution in
  that run's resolved scope, including results from earlier cached searches.
  Otherwise it includes results for every kept institution. Its 2a and 2b
  decisions are the latest scoped decisions for each institution. It exposes
  the 2b label, evidence, certainty and decision columns using their exact
  `triage_decision` names and values; these columns are `NULL` when no 2b
  decision is available. After both 2a and 2b complete,
  `filter_candidates.py` runs `PRAGMA wal_checkpoint(TRUNCATE)`. If SQLite
  reports the WAL busy, the
  command warns and continues; if either filtering stage fails, it skips the
  checkpoint.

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
   - `not_allowed_tld`: the parsed hostname is missing or its final label is
     not one of `com`, `org`, `edu`, `us`, `school`, `education` or `academy`.
     Subdomains are allowed when their final label is allowed. Existing URL
     rules above take precedence, so a URL matching one of them is counted
     under that reason instead.
   - `date_in_url`: the full URL contains date-shaped text for years 2000–2030:
     year-month with `/`, `-`, `_` or `.`, optionally followed by a day using
     the same separator; compact `YYYYMM`; or month-first `MM/YYYY` and
     `MM-YYYY`. Month and day ranges are checked, but calendar validity is not.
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
`not_allowed_tld`, `date_in_url`, `snippets_has_no_club_or_ttrpg_keywords`
(there is no sentinel reason: the database has no sentinel rows). Add a new
reason in `schema.py` only. The CLI tally reports discarded results by reason,
including the number discarded by `not_allowed_tld`. The CSV form
`discard_<reason>` (`schema.DISCARD_REASONS`) remains for legacy CSV inputs.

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
model call is passed in (`send_request` to `run_stage`, `label_result` to
`triage_row`), so tests and a future swap never touch the logic. It calls `TRIAGE_MODEL` (`gemini-3.5-flash-lite`) at
`TRIAGE_TEMPERATURE` and `TRIAGE_THINKING_LEVEL`, with `config/triage_prompt.md`
and `config/llm_triage_examples.jsonl` as the system prompt and the row as the
message. The reply schema is built from `schema.py`. The client reads
`GEMINI_API_KEY` from `.env` on first use, and retries 429 and 5xx up to
`TRIAGE_API_ATTEMPTS` with backoff. A reply that isn't a JSON object comes back
as `{}`, so it is retried as invalid output. `label_result` is `build_request`
(a plain dict of everything the model sees) then `send_request`, the only code
that calls Gemini. Columns and decision values:
[`data_flow.md`](../data_flow.md#triage_decision).

1. **Preprocessing.** Only in-scope rows of the view `rule_kept` (results 2a
   kept) are sent. `build_triage_input` takes the row joined to `institutions`
   and sends `institution_name`, the official `aliases` (a JSON list), title, URL
   and `domain_relation`. Snippet and page text are not sent. The dict is the
   same as the old CSV path built for the same text, so saved replies still
   match (`test_request_hash_parity_for_the_fixture_row` pins one hash).
   `domain_relation` is `on_domain` when `is_on_domain` finds the result host
   equal to, or a subdomain of, the last two labels of `official_website`'s host
   (scheme, `www.`, port, case, trailing dots, path and query ignored). IP
   addresses, invalid input and a missing website give `not_on_domain`.
2. **Response checks.** `validate_response` needs every field of
   `schema.TRIAGE_LABEL_FIELDNAMES` as a string, with enum values in
   `schema.TRIAGE_ENUM_VALUES`. `check_evidence` blanks a quote that isn't a
   case-insensitive substring of the title or URL as sent after normalizing
   curly quotes to straight quotes and encoded, full-width, and small ampersands
   to `&`, and sets its certainty to `probable`. `not_supported` with no passing
   evidence becomes `unknown`.
3. **Post processing.** `drop_reason` gives `wrong_institution` (`institution`
   is `not_supported`), `unknown_institution` (`institution` is `unknown`),
   `wrong_page_type` (`page_type` is `other`), or a combined reason when the
   institution label and page type both trigger a drop
   (`schema.TRIAGE_EXCLUSION_REASONS`), stored bare as `exclusion_reason` with
   `kept = 0`. Other labels, including `page_type = unknown`, keep the row.
4. **Failure handling.** Fails open. An exception from the client gives
   `status = api_error`. A response still invalid after `TRIAGE_MAX_ATTEMPTS`
   gives `invalid_output`. Either keeps the row with NULL labels.

Results 2a discarded get no `triage_decision` row.

### Saved model replies

`run_stage` reads every reply through `llm_triage_response`, so tuning the
steps after the model costs no API calls. `triage_store.py` reads and writes the
replies and decisions; `db.py` opens the database and applies
`migrations/*.sql`, which are the schema.

- **Key.** `triage_store.input_hash(request)` is the sha256 of the
  `build_request` dict: model, system prompt, reply schema, temperature,
  thinking level and the row sent. Anything else (`unitid`, `city`) is not in
  it, so two institutions with the same name, aliases, URL, title and
  `domain_relation` share one saved reply. A different model, prompt or schema
  is a miss. The key plus the `attempt` number (1 to `TRIAGE_MAX_ATTEMPTS`) is
  the primary key of `llm_triage_response`.
- **What is saved.** The reply text exactly as the model wrote it, before
  parsing and `check_evidence`, plus the request settings, token counts and the
  run that paid for it. Every column is described in
  [Database columns](#database-columns). `validate_response`, `check_evidence`
  and `drop_reason` rerun on every run.
- **Invalid replies** are saved, one row per attempt, so a rerun replays the bad
  answer and the retry for free. **API errors are never saved**, so the next run
  tries again. A saved row is never overwritten.
- **Commits.** A result's new replies and its `triage_decision` row commit in one
  transaction; a cache hit writes only the decision row. A crash loses at most
  the result in flight, and a rerun calls Gemini only for the results left.
- **`--cache-only`** never calls Gemini. A result with no saved reply is kept
  with NULL labels and `status = cache_miss`.
- The run prints the decisions per reason and failure status, plus
  `unknown_institution_total`, the sum of `unknown_institution` and
  `unknown_institution_and_wrong_page_type`. It also prints how many replies
  were saved and how many were new calls, and the total and cached-content token
  counts for new Gemini calls. Cached database replies are excluded; if Gemini
  omits total token usage, the output reports how many responses lack that count.
- **Runs.** Each run is a `run` row with `stage = '2b'` whose `args_json` holds
  the model, `prompt_hash`, `prompt_version`, temperature, thinking level and
  `cache_only` (the view `triage_run` pulls them out), plus the git commit and
  `--note`. Each run adds one `triage_decision` row per in-scope result and never
  changes earlier runs, so runs with another model, prompt or label rules stay
  side by side. Compare two with `python compare_triage_runs.py --a 1 --b 2`
  (`--list` shows the ids; usage is in the script's docstring). The run id is
  not part of a reply's key, so every new run finds the earlier runs' replies.
- **Current decision.** The view `triage_decision_current` holds one row per
  result: the latest run that labeled it (`page_type` not NULL), else the latest
  run. A `--cache-only` miss therefore never hides a real label. The view
  `candidate` is `rule_kept` joined to `institutions`, limited to results whose
  current decision has `kept = 1`.
- **Comparing label rules costs nothing.** Edit `drop_reason` or
  `check_evidence`, run `python llm_triage.py --cache-only --note "..."`, then
  compare it with the earlier run. A new model or prompt calls Gemini once per
  distinct input that has no saved reply.

### Database columns

The schema is the `migrations/*.sql` files (`0001` created the tables, `0003`
added a trigger that refuses deletes from `llm_triage_prompt` and
`llm_triage_response`, `0005` dropped the CSV-keyed `llm_triage_result` and
`llm_triage_run` and added `llm_triage_response.run_id`). Opening the database,
migrations and the automatic backup before a migration are in `db.py`;
`triage_store.connect` is the same function. `triage_decision` is described in
[`data_flow.md`](../data_flow.md#triage_decision). `tests/test_docs.py` fails if a
column is missing from, or extra in, the lists below. A blank value is stored as
`NULL`.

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
- `run_id`: foreign key to `run`: the Stage 2b run whose call returned the reply.
  `NULL` for replies saved before migration 0005. A later run that reuses the
  reply doesn't change it.

The six token columns use the SDK's `usage_metadata` names
(`schema.TRIAGE_USAGE_FIELDNAMES`); the SDK leaves a count out when it doesn't
apply.

## Eval harness

`evals/llm_triage/` scores 2b against `labeled_coverage.csv` in its own database,
`config.EVAL_DATABASE_PATH` (`data/eval_triage.sqlite`), never the main one:

```bash
python evals/llm_triage/eval_adapter.py            # load the labeled rows
python llm_triage.py --db data/eval_triage.sqlite  # spends quota; ask first
python evals/llm_triage/eval_scorer.py             # reads triage_decision_current
```

The adapter creates one institution per distinct name (negative `unitid`s;
aliases and website from `--institutions-db`, default the main database opened
read-only, with the eval's `institution_domain` as the fallback website), one
`search_results` row per labeled row, and a kept 2a decision for each. It first
copies saved prompts and replies from `--institutions-db` (`run_id` dropped), so
replies already paid for are reused. Rerunning it changes nothing. An
(institution, URL) pair repeated in the CSV is an error.

## Open gaps

- Deduplicate URLs across institutions to catch duplicate clubs from colleges
  that have multiple campuses. Not implemented.
- `TRIAGE_MODEL`, `TRIAGE_THINKING_LEVEL`, the prompt (`v0`) and the five
  few-shot examples are a first guess and haven't been evaluated. No eval
  exists.
- Stage 4 still reads a legacy CSV, so the database pipeline does not yet reach
  contact extraction. See [Stage 3](stage3_render_candidates.md) and
  [Stage 4](stage4_extract_contact_info.md).
- Nothing prunes old runs: each run adds one `triage_decision` row per in-scope
  result. Never delete from `llm_triage_response`; those replies cost API calls.
- `compare_triage_runs.py` skips the evidence quotes.
- Each call prints an "automatic function calling" warning from `google-genai`.
- `is_on_domain` takes the last two labels as the registrable domain, which is
  right for `.edu` only. Schools in one system (CUNY, KCTCS, PSU) share a
  domain, so their pages count as `on_domain` for each other (accepted).

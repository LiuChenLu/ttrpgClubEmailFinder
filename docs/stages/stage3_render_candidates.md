# Stage 3 - `render_candidates.py`

**Input:** the `candidate` view in `data/database.sqlite`

**Output:** `page_fetch` and `rendered_search_result`; final text is exposed by
the `search_result_content` view.

Re-fetches blank candidate text with Tavily `extract`. Existing non-blank
search text is retained. Successful extracts are cached by URL and can satisfy
candidates across institutions.

`--unitids` and `--unitids-file` use the shared scope parser. With either
option, Stage 3 renders unhandled current candidates for those institutions.
With no scope, it selects kept candidates from the latest completed Stage 2b
run. `--all` selects all unhandled current candidates and cannot be combined
with a unitid scope. A row already in `rendered_search_result` is skipped.

The stage records a Stage 3 `run` and commits each handled result. If it stops
mid-run, rerunning the same scope picks up candidates without a
`rendered_search_result` row. `page_fetch` keeps every extract attempt,
including failures. Successful extracts are reused on later runs.

Before creating a run or making network calls, the CLI estimates uncached
Tavily extracts from one captured candidate snapshot. Above
`MAX_UNCONFIRMED_EXTRACT_CREDITS`, it refuses unless `--yes` is passed.

Options: `--db`, `--note`, `--unitids`, `--unitids-file`, `--all`, and `--yes`.

## Row handling

1. **Selection:** the `candidate` view already limits rows to the current
   Stage 2 keep set. The default further limits it to rows in the latest
   completed 2b run; explicit unitids select all matching candidates; `--all`
   removes that run/scope restriction. Already-rendered results are skipped.
2. **Existing text:** non-blank `result_raw_content` remains the final text.
   The row is persisted with `content_source = 'search'` and no fetch ID.
3. **Blank text:** Tavily `extract` runs with `EXTRACT_DEPTH = "advanced"` for
   up to `EXTRACT_MAX_ATTEMPTS` attempts. Only `failed_per_url`,
   `failed_exception`, and `no_response_entry` are retried.
   `succeeded_empty` means the page itself was empty and is final.
4. **Final source:** successful text is `extract`; a blank result is `none`.
   The original search text and raw search status remain on `search_results`.

## Cache and persistence

`page_fetch` stores every extract attempt. `_CachedExtractor` checks for the
latest successful or empty extract by `(url, tavily_extract)` before calling
Tavily. Retries are persisted individually and each candidate's final
`rendered_search_result` row commits independently.

If a run stops, rerunning the scope processes candidates without a rendered row.
The cache lookup does not include campus or institution settings.

## Stored values

Allowed `page_fetch.method`, `page_fetch.status`, and
`rendered_search_result.content_source` values are listed in
[`data_flow.md`](../data_flow.md).

The database may contain older Playwright fact rows created by earlier builds.
Those historical rows are not deleted or rewritten. New Stage 3 runs do not
create or consume them.

## Accepted tradeoffs

- A missing `TAVILY_API_KEY` is detected before the Stage 3 run is recorded when
  uncached extracts are needed.
- Cost estimates count one credit per unique uncached URL. Retries can spend up
  to `EXTRACT_MAX_ATTEMPTS` calls per URL, so the estimate is not a hard
  maximum.
- Extract success is cached across institutions because the key is URL and
  method. It does not vary by campus or institution.

## Code specifics

- Tunable constants are in the render section of `config.py`.
- `render_row(row, extract=...)` holds the per-row blank-text rule and accepts
  an extract function for offline tests.
- `_CachedExtractor` owns extract cache lookup, retries, call counts, and fetch
  persistence.
- `run_stage()` uses one candidate snapshot, commits each final row, and passes
  the exact cache fetch ID for successful extracts.
- Tests are in `test_render_candidates.py` and need no network or API key.

## Open gaps

- Tavily `extract` may not recover JS-heavy pages; short or stubbed non-empty
  text is not re-rendered and is retained as search text.
- Each completed candidate commits independently. A rerun skips completed rows.
- Cost estimates do not model retry calls or Tavily's measured credit rate.

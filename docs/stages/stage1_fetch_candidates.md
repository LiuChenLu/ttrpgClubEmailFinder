# Stage 1 — `fetch_candidates.py`

**Output:** the `search`, `search_results` and `search_result_snippet` tables of
`data/database.sqlite` (columns in [data_flow.md](../data_flow.md)).

Tavily search only. `run_stage` runs every query template for each in-scope
institution (the `--unitids` scope, else every institution with `kept = 1`).
Each call is committed on its own: one `search` row, then a `search_results`
row per hit with a URL. A URL is stored once per institution; the first search to
see it supplies its title, score and page text, and every search that returns it
adds its own snippet row (snippets differ between queries and Stage 2a looks for
keywords in any of them). Titles, snippets and page text go through
`normalize_text`, URLs through `normalize_url`, and Tavily's reply is kept
untouched in `search.raw_response`.

Raw content comes from the search call (`include_raw_content`).
[Stage 3](stage3_render_candidates.md) repairs blank or suspiciously short
content after [Stage 2](stage2_filter_candidates.md) filters candidates.

## Resume and cache

A search is skipped when a `search` row with the same `(unitid, search_query)`
and status `ok` or `no_results` exists. The settings (depth, result count,
excluded domains) are not part of the key, so changing one does not re-spend
credits on institutions already searched. An `error` row is kept but never a
hit, so a rerun retries it. `--refresh` ignores hits. A crash loses at most the
call in flight.

`status` is `error` if the call raised (`error` holds `str(exception)`),
`no_results` if it returned no hit with a URL, else `ok`. There are no sentinel
rows. Each Stage 1 run records whether `--unitids-file` was supplied so the
`llm_filtered` view can use that file's institution scope.

## Pitfalls to know before touching search/fetch logic

1. **`website` (IPEDS official site) is not a domain filter.** Club pages
   routinely live off that domain.
2. **Vendor-hosted club pages.** Many clubs live on platforms like CampusGroups,
   Modern Campus Involve, Anthology Engage, Corq, or Lounge, not the
   university's own domain. This is why fetching must not be restricted to
   `.edu`. The only `.edu` condition is Stage 3's short-content trigger.
   Detecting these pages by header markers is not currently implemented.
3. **Multi-campus systems** (SUNY, UC, Penn State) — queries use each campus's
   own name (e.g. "SUNY Oneonta") rather than the system name, so we find clubs
   that exist on only one campus.
4. **Must check full results.** Even if we see an email, Discord, or other
   contact signal in the snippet, we still need to check the full result. For
   example, conglam pages can surface an email address in the snippet, but the
   email can be for a different club.
5. **JS-heavy pages come back blank or stubbed.** Tavily can't render pages like
   Anthology Engage (UConn and Skidmore return nothing; MIT's directory renders
   fine). Stage 3 handles these for candidates kept by Stage 2.

## Tavily notes

- `search()` runs per query template per college
  - `search_depth="advanced"` (2 credits) beats `"basic"`/`"fast"` (1 credit) on
    relevance — currently used everywhere
  - `exclude_domains` filters generic social/wiki/review sites.
  - `country` is set to `"united states"` to boost content from the US.
  - `include_raw_content` is set to `True` for all fetches, which fetches the
    cleaned and parsed HTML content for each result.
- Track credit spend against budget before scaling up.
- It may be worthwhile to implement retry logic for when Tavily fails to return
  a result — not yet implemented.

## Running it and the credit guard

```bash
python fetch_candidates.py --unitids 129020          # one institution
python fetch_candidates.py --unitids-file ids.csv    # a sample
python fetch_candidates.py --yes                     # every kept institution
```

Options: `--db`, `--note`, `--unitids`, `--unitids-file`, `--yes`, `--refresh`.
It refuses, naming `build_institution_dataset.py`, if `institutions` has no kept
rows. Before searching it estimates credits as the number of *uncached*
searches times credits per search (2 at `advanced`). Above
`MAX_UNCONFIRMED_SEARCH_CREDITS` in `config.py` it exits before recording a run
or calling Tavily, unless `--yes` is given. A full run is a few thousand
searches, so only the user starts one.

## Open gaps

- Consider a cheap `"basic"` first pass instead of always using `"advanced"`.
- `SLEEP_BETWEEN_COLLEGES_S` may need to grow at full volume; check Tavily's
  rate limits.
- No retry inside a run: a failed search is retried only by a later run.

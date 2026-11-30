"""Stage 1: search for candidate TTRPG club pages and record the raw results.

For each in-scope institution we run every query template through Tavily, asking
for each hit's page text. Every call is saved at once (a `search` row, plus the
`search_results` and `search_result_snippet` rows for its hits), so a crashed or
interrupted run loses nothing, and a rerun skips every (institution, query) that
already has a successful search. Failed searches are stored but retried.

Page text comes from the search call only. Hits whose text came back blank or
suspiciously short are repaired by render_candidates.py (Stage 3), which
re-fetches kept rows with Tavily extract() and Playwright after Stage 2 filters.

This makes no judgement about whether a result is a club page and computes no
keyword signals. rule_based_filtering.py reads these tables as Stage 2a.

Setup:
    pip install tavily-python python-dotenv
    Create .env with: TAVILY_API_KEY=tvly-... and TTRPG_DEBUG=0 or 1

Set TTRPG_DEBUG=1 in .env for per-institution funnel logging.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import time
from collections.abc import Callable, Sequence

import db
import schema
import stage_cli
from config import (
    EXCLUDED_DOMAINS_PATH,
    MAX_RESULTS_PER_QUERY, MAX_UNCONFIRMED_SEARCH_CREDITS,
    QUERY_TEMPLATES_PATH, RAW_CONTENT_FORMAT,
    SEARCH_COUNTRY, SEARCH_DEPTH,
    SLEEP_BETWEEN_COLLEGES_S,
    load_query_templates, load_word_list,
)
from normalize_text import normalize_text, normalize_url

DEBUG = os.environ.get("TTRPG_DEBUG") == "1"

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
logger = logging.getLogger("fetch_candidates")
logger.setLevel(logging.DEBUG if DEBUG else logging.WARNING)


# Credits one search() call costs at each search_depth (Tavily's pricing).
CREDITS_PER_SEARCH = {"advanced": 2}

# A search with one of these statuses is a cache hit; an error is retried.
_CACHED_STATUSES = (schema.SEARCH_STATUS_OK, schema.SEARCH_STATUS_NO_RESULTS)


def search_params(excluded_domains: Sequence[str]) -> dict:
    """The settings of every search call. Stored with each `search` row, but not
    part of the cache key: tweaking one must not re-spend credits on every
    institution already searched.
    """
    return {
        "max_results": MAX_RESULTS_PER_QUERY,
        "search_depth": SEARCH_DEPTH,
        "country": SEARCH_COUNTRY,
        "include_raw_content": RAW_CONTENT_FORMAT,
        "exclude_domains": list(excluded_domains),
    }


def raw_content_status(raw: object) -> str:
    """What the search call returned as a hit's page text."""
    if raw is None:
        return "missing"
    if not normalize_text(str(raw)).strip():
        return "empty"
    return "succeeded"


def in_scope_institutions(
    conn: sqlite3.Connection, unitids: Sequence[int] | None
) -> list[tuple[int, str]]:
    """(unitid, name) to search: the scope as given, else every kept institution."""
    if unitids is None:
        rows = conn.execute(
            "SELECT unitid, institution_name FROM institutions WHERE kept = 1"
            " ORDER BY unitid"
        ).fetchall()
    else:
        rows = [
            conn.execute(
                "SELECT unitid, institution_name FROM institutions WHERE unitid = ?",
                (unitid,),
            ).fetchone()
            for unitid in unitids
        ]
        rows = [r for r in rows if r is not None]
    return [(r["unitid"], r["institution_name"]) for r in rows]


def _is_cached(conn: sqlite3.Connection, unitid: int, query: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM search WHERE unitid = ? AND search_query = ?"
        " AND status IN (?, ?) LIMIT 1",
        (unitid, query, *_CACHED_STATUSES),
    ).fetchone() is not None


def estimate_search_credits(
    conn: sqlite3.Connection,
    unitids: Sequence[int] | None,
    templates: Sequence[str],
    refresh: bool = False,
) -> tuple[int, int]:
    """(searches still to run, credits they cost). Cached searches are free."""
    pending = 0
    for unitid, name in in_scope_institutions(conn, unitids):
        for template in templates:
            if refresh or not _is_cached(conn, unitid, template.format(name=name)):
                pending += 1
    return pending, pending * CREDITS_PER_SEARCH.get(SEARCH_DEPTH, 1)


def refuse_if_no_institutions(conn: sqlite3.Connection) -> None:
    """Stage 1 reads `institutions`, which Stage 0 fills."""
    kept = conn.execute(
        "SELECT count(*) FROM institutions WHERE kept = 1"
    ).fetchone()[0]
    if not kept:
        raise SystemExit(
            "The institutions table has no kept rows. Run "
            "build_institution_dataset.py first."
        )


def _save_search(
    conn: sqlite3.Connection, *, run_id: int, unitid: int, query: str,
    params: dict, response: dict | None, error: str | None,
) -> int:
    """Write one search call and its hits in one transaction; return the number
    of hits with a URL."""
    hits = []
    if response is not None:
        for hit in response.get("results") or []:
            url = normalize_url(hit.get("url") or "")
            if url:
                hits.append((url, hit))
    if error is not None:
        status = schema.SEARCH_STATUS_ERROR
    elif not hits:
        status = schema.SEARCH_STATUS_NO_RESULTS
    else:
        status = schema.SEARCH_STATUS_OK
    db.check_value("search.status", status, schema.SEARCH_STATUSES)

    snippets: dict[int, list[str]] = {}
    with conn:
        search_id = conn.execute(
            "INSERT INTO search (run_id, unitid, search_query, params_json, status,"
            " error, raw_response) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, unitid, query,
                json.dumps(params, sort_keys=True, ensure_ascii=False),
                status,
                normalize_text(error) if error is not None else None,
                json.dumps(response, ensure_ascii=False)
                if response is not None else None,
            ),
        ).lastrowid
        for url, hit in hits:
            raw = hit.get("raw_content")
            raw_status = db.check_value(
                "search_results.raw_content_status",
                raw_content_status(raw), schema.RAW_CONTENT_STATUSES,
            )
            # The first sighting's title, score and text win: updating them
            # would break insert-only facts.
            conn.execute(
                "INSERT OR IGNORE INTO search_results (unitid, first_search_id,"
                " result_url, result_title, result_score, raw_content_status,"
                " result_raw_content) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    unitid, search_id, url,
                    normalize_text(hit.get("title") or ""),
                    hit.get("score", 0.0), raw_status,
                    normalize_text(raw) if raw_status == "succeeded" else None,
                ),
            )
            result_id = conn.execute(
                "SELECT search_result_id FROM search_results"
                " WHERE unitid = ? AND result_url = ?",
                (unitid, url),
            ).fetchone()[0]
            snippet = normalize_text(hit.get("content") or "")
            if snippet and snippet not in snippets.setdefault(result_id, []):
                snippets[result_id].append(snippet)
        # One row per (result, search): two hits of one reply that normalize to
        # the same URL share a row, so their snippets are joined, not dropped.
        for result_id, parts in snippets.items():
            conn.execute(
                "INSERT INTO search_result_snippet"
                " (search_result_id, search_id, snippet) VALUES (?, ?, ?)",
                (result_id, search_id, "\n\n".join(parts)),
            )
    return len(hits)


def run_stage(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    unitids: Sequence[int] | None,
    templates: Sequence[str],
    excluded_domains: Sequence[str],
    search: Callable[..., dict],
    refresh: bool = False,
    sleep_s: float = 0,
) -> dict[str, int]:
    """Search every in-scope institution with every template, skipping searches
    already saved. `search` is called like `TavilyClient.search` (keyword
    arguments) and is injected so tests never reach the network. Each call is
    committed before the next, so a crash keeps everything before it.

    Returns counts: searched, cached, errors.
    """
    params = search_params(excluded_domains)
    counts = {"searched": 0, "cached": 0, "errors": 0}
    for unitid, name in in_scope_institutions(conn, unitids):
        called = False
        for template in templates:
            query = template.format(name=name)
            if not refresh and _is_cached(conn, unitid, query):
                counts["cached"] += 1
                continue
            response, error = None, None
            try:
                response = search(query=query, **params)
            except Exception as e:  # noqa: BLE001 - any failure is stored, not fatal
                error = str(e)
                logger.debug("%s: query %r raised: %s", name, query, e)
            n_hits = _save_search(
                conn, run_id=run_id, unitid=unitid, query=query,
                params=params, response=response, error=error,
            )
            called = True
            counts["searched"] += 1
            counts["errors"] += error is not None
            logger.debug("%s: %r -> %d hits with a URL", name, query, n_hits)
        if called and sleep_s:
            time.sleep(sleep_s)
    return counts


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 1: search Tavily for candidate club pages."
    )
    stage_cli.add_database_arguments(parser)
    stage_cli.add_scope_arguments(parser)
    parser.add_argument(
        "--yes", dest="assume_yes", action="store_true",
        help="run even if the estimated Tavily cost exceeds the safety cap",
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="search again even where a successful search is saved",
    )
    args = parser.parse_args(argv)

    conn = db.connect(args.database_path)
    try:
        # Checked before anything is written, so a refusal records no run and
        # spends no credits.
        refuse_if_no_institutions(conn)
        try:
            unitids = stage_cli.resolve_scope(args, conn)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        templates = load_query_templates(QUERY_TEMPLATES_PATH)
        excluded_domains = load_word_list(EXCLUDED_DOMAINS_PATH)

        pending, credits = estimate_search_credits(
            conn, unitids, templates, args.refresh
        )
        if credits > MAX_UNCONFIRMED_SEARCH_CREDITS and not args.assume_yes:
            raise SystemExit(
                f"Estimated {credits} Tavily credits ({pending} uncached "
                f"searches, search_depth={SEARCH_DEPTH}) exceeds "
                f"{MAX_UNCONFIRMED_SEARCH_CREDITS}. Pass --yes to run, or "
                "--unitids / --unitids-file to run a sample."
            )

        # Built before the run row is written, so a missing API key fails
        # without leaving an unfinished run behind.
        from tavily_client_util import tavily  # imported late: needs no key above

        client = tavily()
        run_id = db.start_run(
            conn, "1",
            {
                "refresh": args.refresh,
                "templates": list(templates),
                "unitids_file": args.unitids_file is not None,
            },
            unitids=unitids, note=args.note,
        )
        counts = run_stage(
            conn, run_id=run_id, unitids=unitids, templates=templates,
            excluded_domains=excluded_domains, search=client.search,
            refresh=args.refresh, sleep_s=SLEEP_BETWEEN_COLLEGES_S,
        )
        db.finish_run(conn, run_id)
        print(
            f"Stage 1 run {run_id}: {counts['searched']} searches "
            f"({counts['errors']} errors), {counts['cached']} cached."
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()

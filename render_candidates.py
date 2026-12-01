"""Stage 3: repair blank page text for kept candidates.

Reads kept rows from the database's `candidate` view and stores Tavily extract
attempts and selected content in the Stage 3 tables. Blank text is extracted
with retries for transient failures. Existing search text is retained without
a network call.

Setup:
    pip install tavily-python python-dotenv
    Create .env with: TAVILY_API_KEY=tvly-... and TTRPG_DEBUG=0 or 1

Set TTRPG_DEBUG=1 in .env for per-row extract() logging.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import db
import stage_cli
from config import (
    EXTRACT_CREDITS_PER_URL,
    EXTRACT_DEPTH,
    EXTRACT_MAX_ATTEMPTS,
    EXTRACT_RETRY_SLEEP_S,
    MAX_UNCONFIRMED_EXTRACT_CREDITS,
    RAW_CONTENT_FORMAT,
)
from normalize_text import normalize_text
from schema import CONTENT_SOURCES, FETCH_METHODS, FETCH_STATUSES, is_keep
from tavily_client_util import tavily


DEBUG = os.environ.get("TTRPG_DEBUG") == "1"

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
logger = logging.getLogger("render_candidates")
logger.setLevel(logging.DEBUG if DEBUG else logging.WARNING)

_SCOPE_CHUNK = 500
_EXTRACT_METHOD = "tavily_extract"
_EXTRACT_SUCCESS_STATUSES = ("succeeded", "succeeded_empty")


class ExtractStatus:
    """Outcome of one Tavily extract call."""

    SUCCEEDED = "succeeded"
    SUCCEEDED_EMPTY = "succeeded_empty"
    FAILED_PER_URL = "failed_per_url"
    FAILED_EXCEPTION = "failed_exception"
    NO_RESPONSE_ENTRY = "no_response_entry"


# Empty successful extracts mean the page itself is empty, so retrying is wasted.
RETRYABLE = {
    ExtractStatus.FAILED_PER_URL,
    ExtractStatus.FAILED_EXCEPTION,
    ExtractStatus.NO_RESPONSE_ENTRY,
}


class ContentSource:
    """Where a row's final content came from."""

    SEARCH = "search"
    EXTRACT = "extract"
    NONE = "none"


@dataclass(frozen=True)
class FetchAttempt:
    """One extract attempt, including the response saved for audit and reuse."""

    status: str
    text: str
    raw_response: str | None = None
    error: str | None = None


def is_blank(text: str) -> bool:
    return not text.strip()


def _extract_once(url: str, client=None) -> FetchAttempt:
    """One extract() call for one URL, retaining the raw response."""
    try:
        response = (client if client is not None else tavily()).extract(
            urls=[url],
            format=RAW_CONTENT_FORMAT,
            extract_depth=EXTRACT_DEPTH,
        )
    except Exception as e:
        logger.debug("extract() raised for %s: %s", url, e)
        return FetchAttempt(ExtractStatus.FAILED_EXCEPTION, "", error=str(e))

    raw_response = json.dumps(response, ensure_ascii=False)
    if response.get("results"):
        text = normalize_text(response["results"][0].get("raw_content") or "") or ""
        if text:
            return FetchAttempt(ExtractStatus.SUCCEEDED, text, raw_response)
        return FetchAttempt(ExtractStatus.SUCCEEDED_EMPTY, "", raw_response)

    if response.get("failed_results"):
        error = response["failed_results"][0].get("error", "")
        logger.debug("extract() failed for %s: %s", url, error)
        return FetchAttempt(
            ExtractStatus.FAILED_PER_URL,
            "",
            raw_response,
            str(error),
        )

    return FetchAttempt(ExtractStatus.NO_RESPONSE_ENTRY, "", raw_response)


def extract_once(url: str) -> tuple[str, str]:
    """One extract() call for one URL. Returns (status, page text)."""
    attempt = _extract_once(url)
    return attempt.status, attempt.text


def extract_with_retries(url: str) -> tuple[str, str]:
    """Up to EXTRACT_MAX_ATTEMPTS extract() calls, retrying failures only."""
    result = FetchAttempt("", "")
    for attempt_index in range(EXTRACT_MAX_ATTEMPTS):
        if attempt_index:
            time.sleep(EXTRACT_RETRY_SLEEP_S)
        result = _extract_once(url)
        if result.status not in RETRYABLE:
            break
    return result.status, result.text


def _normalize_attempt(result: FetchAttempt | tuple[str, str]) -> FetchAttempt:
    if isinstance(result, FetchAttempt):
        return result
    return FetchAttempt(result[0], result[1])


def render_row(
    row: dict,
    extract: Callable[[str], FetchAttempt | tuple[str, str]] = _extract_once,
) -> dict:
    """Apply the Stage 3 content-repair rule to one candidate."""
    out = dict(row)
    if not is_keep(row):
        out.update(
            extract_status="",
            raw_content_length=0,
            result_raw_content="",
            content_source="",
        )
        return out

    url = row["result_url"]
    content = row["result_raw_content"] or ""
    if is_blank(content):
        content = ""

    extract_status = ""
    if not content:
        attempt = _normalize_attempt(extract(url))
        extract_status = attempt.status
        logger.debug(
            "%s: extract %s, %d chars",
            url,
            attempt.status,
            len(attempt.text),
        )
        if not is_blank(attempt.text):
            content = attempt.text

    source = (
        ContentSource.EXTRACT
        if extract_status == ExtractStatus.SUCCEEDED
        else ContentSource.SEARCH
        if content
        else ContentSource.NONE
    )
    out.update(
        extract_status=extract_status,
        raw_content_length=len(content),
        result_raw_content=content,
        content_source=source,
    )
    return out


def _latest_completed_triage_run(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT run_id FROM run WHERE stage = '2b' AND finished_at IS NOT NULL"
        " ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    return row["run_id"] if row else None


def _candidate_rows(
    conn: sqlite3.Connection,
    unitids: Sequence[int] | None,
    *,
    all_candidates: bool = False,
) -> list[sqlite3.Row]:
    """Pending candidates in a unit scope, all scopes, or the latest 2b run."""
    if unitids is not None and all_candidates:
        raise ValueError("--all cannot be combined with --unitids or --unitids-file")

    query = (
        "SELECT c.*, 'keep' AS decision FROM candidate c"
        " WHERE NOT EXISTS (SELECT 1 FROM rendered_search_result r"
        " WHERE r.search_result_id = c.search_result_id)"
    )
    if unitids is not None:
        rows: list[sqlite3.Row] = []
        for offset in range(0, len(unitids), _SCOPE_CHUNK):
            chunk = list(unitids[offset:offset + _SCOPE_CHUNK])
            marks = ",".join("?" for _ in chunk)
            rows.extend(
                conn.execute(
                    query + f" AND c.unitid IN ({marks})"
                    " ORDER BY c.search_result_id",
                    chunk,
                ).fetchall()
            )
        return sorted(rows, key=lambda row: row["search_result_id"])

    if all_candidates:
        return conn.execute(query + " ORDER BY c.search_result_id").fetchall()

    latest_run_id = _latest_completed_triage_run(conn)
    if latest_run_id is None:
        return []
    return conn.execute(
        "SELECT c.*, 'keep' AS decision FROM candidate c"
        " JOIN triage_decision td ON td.search_result_id = c.search_result_id"
        " WHERE td.run_id = ? AND td.kept = 1"
        " AND NOT EXISTS (SELECT 1 FROM rendered_search_result r"
        " WHERE r.search_result_id = c.search_result_id)"
        " ORDER BY c.search_result_id",
        (latest_run_id,),
    ).fetchall()


def _successful_fetch(
    conn: sqlite3.Connection,
    url: str,
    method: str,
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT page_fetch_id, status, content FROM page_fetch"
        " WHERE url = ? AND method = ?"
        f" AND status IN ({','.join('?' for _ in _EXTRACT_SUCCESS_STATUSES)})"
        " ORDER BY page_fetch_id DESC LIMIT 1",
        (url, method, *_EXTRACT_SUCCESS_STATUSES),
    ).fetchone()


def _save_fetch(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    url: str,
    method: str,
    status: str,
    content: str | None = None,
    raw_response: str | None = None,
    error: str | None = None,
) -> int:
    db.check_value("method", method, FETCH_METHODS)
    db.check_value("status", status, FETCH_STATUSES)
    cursor = conn.execute(
        "INSERT INTO page_fetch (run_id, url, method, status, content,"
        " raw_response, error) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, url, method, status, content, raw_response, error),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("SQLite did not return the inserted page_fetch id")
    return cursor.lastrowid


class _CachedExtractor:
    """Tavily cache lookup and retry persistence for one Stage 3 run."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: int,
        extract: Callable[[str], FetchAttempt | tuple[str, str]],
    ) -> None:
        self._conn = conn
        self._run_id = run_id
        self._extract = extract
        self.extract_calls = 0
        self.last_fetch_id: int | None = None

    def extract(self, url: str) -> FetchAttempt:
        cached = _successful_fetch(self._conn, url, _EXTRACT_METHOD)
        if cached is not None:
            self.last_fetch_id = cached["page_fetch_id"]
            return FetchAttempt(cached["status"], cached["content"] or "")

        self.last_fetch_id = None
        result = FetchAttempt("", "")
        for attempt_index in range(EXTRACT_MAX_ATTEMPTS):
            if attempt_index:
                time.sleep(EXTRACT_RETRY_SLEEP_S)
            result = _normalize_attempt(self._extract(url))
            self.extract_calls += 1
            self.last_fetch_id = _save_fetch(
                self._conn,
                run_id=self._run_id,
                url=url,
                method=_EXTRACT_METHOD,
                status=result.status,
                content=result.text if result.status == ExtractStatus.SUCCEEDED else None,
                raw_response=result.raw_response,
                error=result.error,
            )
            if result.status not in RETRYABLE:
                break
        return result


def estimate_extract_credits(
    conn: sqlite3.Connection,
    unitids: Sequence[int] | None,
    *,
    all_candidates: bool = False,
    candidate_rows: Sequence[sqlite3.Row] | None = None,
) -> tuple[int, int]:
    """(uncached URLs needing extract, estimated credits)."""
    rows = (
        candidate_rows
        if candidate_rows is not None
        else _candidate_rows(conn, unitids, all_candidates=all_candidates)
    )
    uncached_urls = {
        row["result_url"]
        for row in rows
        if is_blank(row["result_raw_content"] or "")
        and _successful_fetch(conn, row["result_url"], _EXTRACT_METHOD) is None
    }
    return len(uncached_urls), len(uncached_urls) * EXTRACT_CREDITS_PER_URL


def run_stage(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    unitids: Sequence[int] | None,
    extract: Callable[[str], FetchAttempt] | None = None,
    all_candidates: bool = False,
    candidate_rows: Sequence[sqlite3.Row] | None = None,
) -> Counter:
    """Render pending candidates and persist each result and extract attempt."""
    rows = (
        candidate_rows
        if candidate_rows is not None
        else _candidate_rows(conn, unitids, all_candidates=all_candidates)
    )
    counts: Counter = Counter()
    extractor = _CachedExtractor(
        conn,
        run_id=run_id,
        extract=extract if extract is not None else _extract_once,
    )

    for row in rows:
        with conn:
            rendered = render_row(dict(row), extractor.extract)
            content_source = rendered["content_source"] or ContentSource.NONE
            db.check_value("content_source", content_source, CONTENT_SOURCES)
            page_fetch_id = (
                extractor.last_fetch_id
                if content_source == ContentSource.EXTRACT
                else None
            )
            conn.execute(
                "INSERT INTO rendered_search_result"
                " (search_result_id, run_id, content_source, page_fetch_id)"
                " VALUES (?, ?, ?, ?)",
                (
                    row["search_result_id"],
                    run_id,
                    content_source,
                    page_fetch_id,
                ),
            )
        counts["rendered"] += 1
        counts[content_source] += 1
    counts["extract_calls"] = extractor.extract_calls
    return counts


def run_from_args(args: argparse.Namespace) -> int:
    if args.all and (args.unitids is not None or args.unitids_file is not None):
        raise SystemExit(
            "--all cannot be combined with --unitids or --unitids-file"
        )
    conn = db.connect(args.database_path)
    try:
        try:
            unitids = stage_cli.resolve_scope(args, conn)
        except ValueError as e:
            raise SystemExit(str(e)) from None

        rows = _candidate_rows(
            conn,
            unitids,
            all_candidates=args.all,
        )
        pending, credits = estimate_extract_credits(
            conn,
            unitids,
            all_candidates=args.all,
            candidate_rows=rows,
        )
        if credits > MAX_UNCONFIRMED_EXTRACT_CREDITS and not args.assume_yes:
            raise SystemExit(
                f"Estimated {credits} Tavily credits ({pending} uncached extracts) "
                f"exceeds {MAX_UNCONFIRMED_EXTRACT_CREDITS}. Pass --yes to run, "
                "or --unitids / --unitids-file to run a sample."
            )

        extract_client = tavily() if pending else None

        def extract(url: str) -> FetchAttempt:
            return _extract_once(url, extract_client)

        source_run_id = (
            _latest_completed_triage_run(conn)
            if unitids is None and not args.all
            else None
        )
        run_id = db.start_run(
            conn,
            "3",
            {"all": args.all, "source_run_id": source_run_id},
            unitids=unitids,
            note=args.note,
        )
        counts = run_stage(
            conn,
            run_id=run_id,
            unitids=unitids,
            extract=extract,
            all_candidates=args.all,
            candidate_rows=rows,
        )
        db.finish_run(conn, run_id)
        print(
            f"Stage 3 run {run_id}: rendered {counts['rendered']} candidates "
            f"({counts['extract_calls']} Tavily extracts)."
        )
        return run_id
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 3: repair blank page text for kept candidates."
    )
    stage_cli.add_database_arguments(parser)
    stage_cli.add_scope_arguments(parser)
    parser.add_argument(
        "--all",
        action="store_true",
        help="render every currently kept candidate, not just the latest Stage 2b run",
    )
    parser.add_argument(
        "--yes",
        dest="assume_yes",
        action="store_true",
        help="run even if the estimated Tavily cost exceeds the safety cap",
    )
    run_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    main()

"""Stage 2a's rule-based filter: keyword signals plus a keep/discard decision.

A result is kept if its title + snippet hit at least one club OR ttrpg
keyword. That is the only keyword gate: the page text (result_raw_content) is
never read. PDF results, low-relevance URL types and hosts with an unapproved
top-level domain are always discarded.

Matching is a case-insensitive substring test, not a regex: each line of a
keyword file is a literal string, so regex syntax in one matches literally.

The functions read only result_url, result_title and result_snippet from a row.
Importing this module reads no files and needs no network access or API key.
run_stage() reads the Stage 1 tables and replaces the in-scope rows of
`search_result_rule_decision`.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

import db
import stage_cli
from config import (
    ALLOWED_URL_TLDS,
    CLUB_KEYWORDS_PATH,
    TTRPG_KEYWORDS_PATH,
    load_word_list,
)
from schema import (
    REASON_EVENT,
    REASON_DATE_IN_URL,
    REASON_NEWS,
    REASON_FORUM,
    REASON_WIKI,
    REASON_NO_KEYWORDS,
    REASON_NOT_ALLOWED_TLD,
    REASON_PDF,
    REASON_STOREFRONTS,
    RULE_EXCLUSION_REASONS,
)
from url_parsing_utils import extract_host

DATE_IN_URL = re.compile(
    r"(?<!\d)(?:"
    r"20(?:[0-2]\d|30)(?P<sep>[/._-])(?:0[1-9]|1[0-2])"
    r"(?:(?P=sep)(?:0[1-9]|[12]\d|3[01]))?"
    r"|20(?:[0-2]\d|30)(?:0[1-9]|1[0-2])"
    r"|(?:0[1-9]|1[0-2])[-/]20(?:[0-2]\d|30)"
    r")(?!\d)"
)

# Ordered (reason, URL substrings) pairs. The first reason with a hit wins.
URL_TERMS = (
    (
        REASON_NEWS,
        ("news", "article", "dailydigest", "stories", "story", "journal", "podcast"),
    ),
    (REASON_FORUM, ("blog", "forum", "thread")),
    (REASON_EVENT, ("rsvp", "event", "calendar")),
    (REASON_WIKI, ("wiki",)),
    (REASON_STOREFRONTS, ("store", "shop", "market")),
)


@dataclass(frozen=True)
class KeywordLists:
    """The two lowercased word lists a row is matched against."""

    ttrpg: list[str]
    club: list[str]


def load_keyword_lists() -> KeywordLists:
    return KeywordLists(
        ttrpg=load_word_list(TTRPG_KEYWORDS_PATH),
        club=load_word_list(CLUB_KEYWORDS_PATH),
    )


def find_keywords(text: str, keywords: list[str]) -> list[str]:
    lowered = text.lower()
    return [kw for kw in keywords if kw in lowered]


def url_filtering_reason(url: str) -> str | None:
    """Return the first matching URL discard reason, if any."""
    lowered_url = url.lower()
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return REASON_NOT_ALLOWED_TLD
    if path.endswith(".pdf"):
        return REASON_PDF

    for reason, terms in URL_TERMS:
        if any(term in lowered_url for term in terms):
            return reason

    host = extract_host(url)
    if host is None:
        return REASON_NOT_ALLOWED_TLD
    labels = host.split(".")
    if (
        len(labels) < 2
        or not all(labels)
        or labels[-1] not in ALLOWED_URL_TLDS
    ):
        return REASON_NOT_ALLOWED_TLD
    if DATE_IN_URL.search(lowered_url):
        return REASON_DATE_IN_URL
    return None


def keyword_hits(
    row: dict, ttrpg_kw: list[str], club_kw: list[str]
) -> tuple[list[str], list[str]]:
    """(club keywords, ttrpg keywords) found in the result's title and snippet."""
    snippet = f"{row['result_title'] or ''} {row['result_snippet'] or ''}"
    return find_keywords(snippet, club_kw), find_keywords(snippet, ttrpg_kw)


# TODO: special-case club hosting vendors, each identifiable from the page
# source: CampusGroups ("Powered by CampusGroups"), Modern Campus Involve,
# Anthology Engage, Lounge, Corq. This is a keep-signal, so it has to run
# before the discard rules in discard_reason(). Stage 2 doesn't read page text,
# so this would have to match on result_url instead, or move to a stage that
# has the page.

# Directory pages (an A-Z list of a school's clubs) are deliberately kept: they
# go through the snippet gate like any other result, so a club keyword alone
# passes one, whether or not it lists a TTRPG club. Splitting a directory into
# individual clubs is not implemented in any stage yet, so Stage 2 doesn't
# need to detect them.


def discard_reason(
    row: dict, club_found: list[str], ttrpg_found: list[str]
) -> str | None:
    """The first matching reason from schema.RULE_EXCLUSION_REASONS, else None."""
    url_reason = url_filtering_reason(row["result_url"])
    if url_reason:
        return url_reason
    return None if (club_found or ttrpg_found) else REASON_NO_KEYWORDS


def apply_rules(row: dict, keyword_lists: KeywordLists) -> dict:
    """The decision columns this stage owns, as stored in the database."""
    club, ttrpg = keyword_hits(row, keyword_lists.ttrpg, keyword_lists.club)
    reason = discard_reason(row, club, ttrpg)
    return {
        "kept": int(reason is None),
        "exclusion_reason": reason,
        "club_keywords_found": club,
        "ttrpg_keywords_found": ttrpg,
    }


_SCOPE_CHUNK = 500  # stay well under SQLite's bound-variable limit


def _in_scope_rows(
    conn: sqlite3.Connection, unitids: Sequence[int] | None
) -> list[sqlite3.Row]:
    query = (
        "SELECT sr.search_result_id, sr.result_url, sr.result_title,"
        " s.result_snippet FROM search_results sr"
        " LEFT JOIN search_result_snippets s"
        " ON s.search_result_id = sr.search_result_id"
    )
    if unitids is None:
        return conn.execute(query + " ORDER BY sr.search_result_id").fetchall()
    rows: list[sqlite3.Row] = []
    for i in range(0, len(unitids), _SCOPE_CHUNK):
        chunk = list(unitids[i : i + _SCOPE_CHUNK])
        marks = ",".join("?" * len(chunk))
        rows += conn.execute(
            f"{query} WHERE sr.unitid IN ({marks}) ORDER BY sr.search_result_id", chunk
        ).fetchall()
    return rows


def run_stage(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    unitids: Sequence[int] | None,
    keyword_lists: KeywordLists,
) -> Counter:
    """Decide every in-scope search result and replace its rule decision, all in
    one transaction. Returns how many results were kept or dropped per reason
    (`"kept"` for kept ones).
    """
    counts: Counter = Counter()
    decisions = []
    for row in _in_scope_rows(conn, unitids):
        result = apply_rules(dict(row), keyword_lists)
        if result["exclusion_reason"] is not None:
            db.check_value(
                "exclusion_reason", result["exclusion_reason"], RULE_EXCLUSION_REASONS
            )
        counts[result["exclusion_reason"] or "kept"] += 1
        decisions.append(
            (
                row["search_result_id"],
                run_id,
                result["kept"],
                result["exclusion_reason"],
                json.dumps(result["club_keywords_found"], ensure_ascii=False),
                json.dumps(result["ttrpg_keywords_found"], ensure_ascii=False),
            )
        )
    with conn:
        # The primary key is the result, so this replaces earlier decisions.
        conn.executemany(
            "INSERT OR REPLACE INTO search_result_rule_decision (search_result_id,"
            " run_id, kept, exclusion_reason, club_keywords_found,"
            " ttrpg_keywords_found) VALUES (?, ?, ?, ?, ?, ?)",
            decisions,
        )
    return counts


def add_run_arguments(parser: argparse.ArgumentParser) -> None:
    stage_cli.add_database_arguments(parser)
    stage_cli.add_scope_arguments(parser)


def run_from_args(args: argparse.Namespace) -> Counter:
    """Open the database, run Stage 2a as its own `run` row, return the counts."""
    conn = db.connect(args.database_path)
    try:
        try:
            unitids = stage_cli.resolve_scope(args, conn)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        run_id = db.start_run(conn, "2a", {}, unitids=unitids, note=args.note)
        counts = run_stage(
            conn, run_id=run_id, unitids=unitids, keyword_lists=load_keyword_lists()
        )
        db.finish_run(conn, run_id)
    finally:
        conn.close()
    print(f"Stage 2a run {run_id}: kept {counts['kept']}. Discarded by reason:")
    for reason in RULE_EXCLUSION_REASONS:
        print(f"  {reason}: {counts[reason]}")
    return counts


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 2a: rule-based filtering of search results."
    )
    add_run_arguments(parser)
    run_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    main()

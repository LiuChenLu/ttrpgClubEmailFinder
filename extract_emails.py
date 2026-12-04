"""Stage 4 input loader: read kept page content without changing the database."""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import stage_cli
from check_page_content_for_institution_match import (
    check_page_content_for_institution_match,
)
from config import DATABASE_PATH
from contact_form_search import contact_form_likely
from email_string_search import email_string_search
from schema import CERTAINTY_PROBABLE, INSTITUTION_SUPPORTED

_SCOPE_CHUNK = 500
_DEBUG_MISMATCH_EXAMPLE_LIMIT = 5


@dataclass(frozen=True)
class PageContent:
    search_result_id: int
    unitid: int
    url: str
    content: str
    institution_name: str | None = None
    aliases: tuple[str, ...] = ()
    institution_certainty: str | None = None
    triaged_institution: str | None = None


def _connect_read_only(database_path: str) -> sqlite3.Connection:
    uri = f"{Path(database_path).resolve().as_uri()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def _result_rows(conn: sqlite3.Connection, unitids: Sequence[int]) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    for offset in range(0, len(unitids), _SCOPE_CHUNK):
        chunk = list(unitids[offset : offset + _SCOPE_CHUNK])
        values = ",".join("(?)" for _ in chunk)
        rows.extend(
            conn.execute(
                f"""
                WITH requested(unitid) AS (VALUES {values}),
                result_run AS (
                    SELECT sr.unitid, search.run_id, sr.search_result_id
                    FROM requested
                    JOIN search_results sr ON sr.unitid = requested.unitid
                    JOIN search ON search.search_id = sr.first_search_id
                    JOIN run ON run.run_id = search.run_id AND run.stage = '1'
                    UNION
                    SELECT sr.unitid, search.run_id, sr.search_result_id
                    FROM requested
                    JOIN search ON search.unitid = requested.unitid
                    JOIN run ON run.run_id = search.run_id AND run.stage = '1'
                    JOIN search_result_snippet snippet
                      ON snippet.search_id = search.search_id
                    JOIN search_results sr
                      ON sr.search_result_id = snippet.search_result_id
                     AND sr.unitid = requested.unitid
                ),
                latest_result_run AS (
                    SELECT unitid, MAX(run_id) AS run_id
                    FROM result_run
                    GROUP BY unitid
                )
                SELECT DISTINCT
                    sr.search_result_id,
                    sr.unitid,
                    sr.result_url,
                    i.institution_name,
                    i.aliases,
                    COALESCE(
                        CASE rendered.content_source
                            WHEN 'search' THEN sr.result_raw_content
                            WHEN 'none' THEN NULL
                            ELSE page_fetch.content
                        END,
                        sr.result_raw_content
                    ) AS content,
                    rule.search_result_id AS rule_decision_id,
                    rule.kept AS rule_kept,
                    triage.search_result_id AS triage_decision_id,
                    triage.kept AS triage_kept,
                    triage.institution AS triaged_institution,
                    triage.institution_certainty
                FROM latest_result_run latest
                JOIN result_run
                  ON result_run.unitid = latest.unitid
                 AND result_run.run_id = latest.run_id
                JOIN search_results sr
                  ON sr.search_result_id = result_run.search_result_id
                JOIN institutions i ON i.unitid = sr.unitid
                LEFT JOIN search_result_rule_decision rule
                  ON rule.search_result_id = sr.search_result_id
                LEFT JOIN triage_decision_current triage
                  ON triage.search_result_id = sr.search_result_id
                LEFT JOIN rendered_search_result rendered
                  ON rendered.search_result_id = sr.search_result_id
                LEFT JOIN page_fetch
                  ON page_fetch.page_fetch_id = rendered.page_fetch_id
                ORDER BY sr.unitid, sr.search_result_id
                """,
                chunk,
            ).fetchall()
        )
    return rows


def load_page_contents(database_path: str, unitids: Sequence[int]) -> list[PageContent]:
    """Load current kept results from each unitid's latest result-bearing Stage 1 run.

    Result associations come from each result's first search and later saved
    snippets. Runs without any associated results (for example, cache-hit runs)
    are ignored. Missing Stage 2 decisions are errors; discarded results and
    blank content are omitted. Returned strings outlive the closed connection.
    """
    unitids = list(dict.fromkeys(unitids))
    if not unitids:
        return []

    conn = _connect_read_only(database_path)
    try:
        conn.row_factory = sqlite3.Row
        known = {
            row["unitid"]
            for row in conn.execute("SELECT unitid FROM institutions").fetchall()
        }
        unknown = [unitid for unitid in unitids if unitid not in known]
        if unknown:
            raise ValueError(f"unknown unitids (not in institutions): {unknown}")

        pages: list[PageContent] = []
        for row in _result_rows(conn, unitids):
            result_id = row["search_result_id"]
            rule_kept = row["rule_kept"]
            if row["rule_decision_id"] is None or rule_kept not in (0, 1):
                raise ValueError(
                    f"search result {result_id} has no valid Stage 2a decision"
                )
            if not rule_kept:
                continue

            triage_kept = row["triage_kept"]
            if row["triage_decision_id"] is None or triage_kept not in (0, 1):
                raise ValueError(
                    f"search result {result_id} has no valid Stage 2b decision"
                )
            if not triage_kept:
                continue

            content = row["content"]
            if content is None:
                continue
            if not isinstance(content, str):
                raise TypeError(f"search result {result_id} content is not text")
            if not content.strip():
                continue
            aliases_value = row["aliases"]
            if aliases_value is None or not aliases_value.strip():
                aliases = ()
            else:
                try:
                    decoded_aliases = json.loads(aliases_value)
                except json.JSONDecodeError as error:
                    raise ValueError(
                        f"institution {row['unitid']} aliases are not valid JSON"
                    ) from error
                if not isinstance(decoded_aliases, list) or not all(
                    isinstance(alias, str) for alias in decoded_aliases
                ):
                    raise ValueError(
                        f"institution {row['unitid']} aliases must be a JSON list of strings"
                    )
                aliases = tuple(decoded_aliases)
            pages.append(
                PageContent(
                    search_result_id=result_id,
                    unitid=row["unitid"],
                    url=row["result_url"],
                    content=content,
                    institution_name=row["institution_name"],
                    aliases=aliases,
                    institution_certainty=row["institution_certainty"],
                    triaged_institution=row["triaged_institution"],
                )
            )
        return pages
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Load kept page content for in-memory email extraction."
    )
    parser.add_argument(
        "--db",
        dest="database_path",
        default=DATABASE_PATH,
        help=f"SQLite database (default: {DATABASE_PATH})",
    )
    stage_cli.add_scope_arguments(
        parser,
        include_unitids=False,
        unitids_file_required=True,
    )
    args = parser.parse_args(argv)
    try:
        unitids = stage_cli.resolve_scope(args)
    except ValueError as e:
        parser.error(str(e))

    pages = load_page_contents(args.database_path, unitids or [])
    pages_with_emails = 0
    pages_with_contact_forms = 0
    pages_with_contact_info = 0
    probable_pages_not_matching_institution = 0
    probable_pages_matching_institution = 0
    email_examples: list[tuple[str, str]] = []
    mismatch_examples: list[PageContent] = []
    example_unitids: set[int] = set()
    for page in pages:
        page_emails = email_string_search(page.content)
        has_contact_form = contact_form_likely(page.content)
        if page_emails:
            pages_with_emails += 1
            email_examples.extend(
                (email, page.url)
                for email in page_emails[: max(0, 10 - len(email_examples))]
            )
            if (
                page.triaged_institution == INSTITUTION_SUPPORTED
                and page.institution_certainty == CERTAINTY_PROBABLE
            ):
                match = check_page_content_for_institution_match(
                    page.content,
                    institution_name=page.institution_name,
                    aliases=page.aliases,
                )
                if match.status == "not_matched":
                    probable_pages_not_matching_institution += 1
                    if (
                        page.unitid not in example_unitids
                        and len(mismatch_examples) < _DEBUG_MISMATCH_EXAMPLE_LIMIT
                    ):
                        mismatch_examples.append(page)
                        example_unitids.add(page.unitid)
                else:
                    probable_pages_matching_institution += 1
        if has_contact_form:
            pages_with_contact_forms += 1
        if page_emails or has_contact_form:
            pages_with_contact_info += 1

    print(
        f"Loaded {len(pages)} kept page contents; "
        f"{pages_with_emails} contain at least one email; "
        f"{pages_with_contact_forms} likely contain a contact form; "
        f"{pages_with_contact_info} have contact information."
    )
    print(
        "Pages labeled probable with email but not matching the institution "
        f"name or aliases: {probable_pages_not_matching_institution}.\n"
        "Pages labeled probable with email and matching the institution "
        f"name or aliases: {probable_pages_matching_institution}."
    )
    if email_examples:
        print("First 10 emails found:")
        for email, url in email_examples:
            print(f"- {email} ({url})")
    if mismatch_examples:
        print("Example institutions and URLs (up to 5):")
        for page in mismatch_examples:
            institution = page.institution_name or f"unitid {page.unitid}"
            print(f"- {institution}: {page.url}")
    print("Email persistence is not implemented yet.")


if __name__ == "__main__":
    main()

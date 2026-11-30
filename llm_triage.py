"""Stage 2b: LLM triage of the results Stage 2a kept.

All the pre and post processing is here and is deterministic. The one
non-deterministic step, the LLM call, is `gemini_client_util.label_result`,
passed in as an argument so tests (and a future swap of model) never touch this
logic. Spec: specs/stage2b_llm_triage/spec.md.

Fails open: a result whose call fails is kept with blank labels and a `status`,
because a false drop loses a club page for good.

Importing this module reads no files and needs no network access or API key.
run_stage() reads the in-scope `rule_kept` rows and adds one `triage_decision`
row per result for the run.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence

import db
import gemini_client_util
import stage_cli
import triage_store
from config import (
    TRIAGE_MAX_ATTEMPTS,
    TRIAGE_PROMPT_VERSION,
)
from schema import (
    CERTAINTY_PROBABLE,
    INSTITUTION_NOT_SUPPORTED,
    INSTITUTION_UNKNOWN,
    PAGE_TYPE_OTHER,
    REASON_UNKNOWN_INSTITUTION,
    REASON_UNKNOWN_INSTITUTION_AND_WRONG_PAGE_TYPE,
    REASON_WRONG_INSTITUTION,
    REASON_WRONG_INSTITUTION_AND_PAGE_TYPE,
    REASON_WRONG_PAGE_TYPE,
    TRIAGE_ENUM_VALUES,
    TRIAGE_EXCLUSION_REASONS,
    TRIAGE_LABEL_FIELDNAMES,
    TRIAGE_STATUS_API_ERROR,
    TRIAGE_STATUS_CACHE_MISS,
    TRIAGE_STATUS_INVALID_OUTPUT,
    TRIAGE_STATUSES,
)
from url_parsing_utils import extract_host, registrable_domain

ON_DOMAIN = "on_domain"
NOT_ON_DOMAIN = "not_on_domain"
_EVIDENCE_CHARACTERS = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\uff06": "&",
        "\ufe60": "&",
    }
)


def _normalize_evidence_text(text: str) -> str:
    return text.replace("%26", "&").translate(_EVIDENCE_CHARACTERS).lower()


# (evidence field, the text it must quote, the certainty a failed quote lowers)
EVIDENCE_CHECKS = (
    ("title_evidence_for_page_type", "title", "page_type_certainty"),
    ("url_evidence_for_page_type", "url", "page_type_certainty"),
    ("title_evidence_for_institution", "title", "institution_certainty"),
    ("url_evidence_for_institution", "url", "institution_certainty"),
)
INSTITUTION_EVIDENCE_FIELDS = (
    "title_evidence_for_institution",
    "url_evidence_for_institution",
)


class InvalidResponse(ValueError):
    """The model's response doesn't match the response schema."""


# --- Preprocessing -------------------------------------------------------------


def is_on_domain(url: str, website: str) -> bool:
    """Whether `url`'s host is `website`'s registrable domain or a subdomain of it.

    Scheme, "www.", port, case, trailing dots, path and query don't matter.
    Invalid input and IP addresses are False, the weaker signal
    (label_rules.md says most true club pages are off the school's domain).
    Schools in one system (e.g. CUNY) share a domain, so they match each other.
    """
    domain = registrable_domain(website)
    host = extract_host(url)
    if domain is None or host is None:
        return False
    return host == domain or host.endswith("." + domain)


def _aliases(value: str | None) -> list[str]:
    """`institutions.aliases` is a JSON list; NULL or blank means none."""
    if not value:
        return []
    return [a.strip() for a in json.loads(value) if a.strip()]


def build_triage_input(row) -> dict:
    """The only fields of a result the model sees.

    `row` is a table row (or dict) with `institution_name`, the JSON `aliases`,
    `official_website`, `result_url` and `result_title`. Official aliases only:
    the snippet and the page text are not sent. The dict must stay identical for
    the same text, or every saved reply stops matching (see the parity test).
    """
    url = row["result_url"]
    return {
        "university": row["institution_name"],
        "aliases": _aliases(row["aliases"]),
        "url": url,
        "title": row["result_title"],
        "domain_relation": (
            ON_DOMAIN if is_on_domain(url, row["official_website"] or "") else NOT_ON_DOMAIN
        ),
    }


# --- Checks on the model's response ---------------------------------------------


def validate_response(response: object) -> dict:
    """Raise InvalidResponse unless every schema field is present, a string,
    and (for the enum fields) an allowed value.
    """
    if not isinstance(response, dict):
        raise InvalidResponse(f"expected an object, got {type(response).__name__}")
    if set(response) != set(TRIAGE_LABEL_FIELDNAMES):
        raise InvalidResponse(f"fields {sorted(response)} do not match the schema")
    for name in TRIAGE_LABEL_FIELDNAMES:
        if not isinstance(response[name], str):
            raise InvalidResponse(f"{name} is not a string")
    for name, allowed in TRIAGE_ENUM_VALUES.items():
        value = response[name]
        if value not in allowed:
            raise InvalidResponse(f"{name}={value!r} is not one of {allowed}")
    return dict(response)


def check_evidence(labels: dict, triage_input: dict) -> dict:
    """Repair evidence the model didn't actually quote. Returns a new dict.

    1. A non-empty evidence field that isn't a substring (ignoring case) of the
       title or URL as sent is blanked, and its certainty becomes `probable`.
    2. `not_supported` needs evidence that passed check 1, otherwise
       `institution` becomes `unknown`: never drop on missing evidence.
    """
    checked = dict(labels)
    for field, source, certainty_field in EVIDENCE_CHECKS:
        quote = checked[field]
        if not quote:
            continue
        if _normalize_evidence_text(quote) not in _normalize_evidence_text(
            triage_input[source]
        ):
            checked[field] = ""
            checked[certainty_field] = CERTAINTY_PROBABLE

    has_evidence = any(checked[f] for f in INSTITUTION_EVIDENCE_FIELDS)
    if checked["institution"] == INSTITUTION_NOT_SUPPORTED and not has_evidence:
        checked["institution"] = INSTITUTION_UNKNOWN
    return checked


# --- Post processing -------------------------------------------------------------


def drop_reason(labels: dict) -> str | None:
    """The Stage 2b reason to drop a row, or None to keep it.

    `not_supported`, `unknown` institution labels and `other` page types drop.
    Tune this on the *_certainty and *_evidence_* fields.
    """
    wrong_institution = labels["institution"] == INSTITUTION_NOT_SUPPORTED
    unknown_institution = labels["institution"] == INSTITUTION_UNKNOWN
    wrong_page_type = labels["page_type"] == PAGE_TYPE_OTHER
    if wrong_institution and wrong_page_type:
        return REASON_WRONG_INSTITUTION_AND_PAGE_TYPE
    if unknown_institution and wrong_page_type:
        return REASON_UNKNOWN_INSTITUTION_AND_WRONG_PAGE_TYPE
    if wrong_institution:
        return REASON_WRONG_INSTITUTION
    if unknown_institution:
        return REASON_UNKNOWN_INSTITUTION
    if wrong_page_type:
        return REASON_WRONG_PAGE_TYPE
    return None


def should_drop(labels: dict) -> bool:
    return drop_reason(labels) is not None


# --- One row -----------------------------------------------------------------------


def uncached_label_result(triage_input: dict, attempt: int) -> dict:
    """A `label_result` that always calls the model and saves nothing."""
    return gemini_client_util.label_result(triage_input)


def cached_label_result(
    conn,
    send_request: Callable[[dict], object] | None = None,
    cache_only: bool = False,
    stats: Counter | None = None,
    run_id: int | None = None,
) -> Callable[[dict, int], dict]:
    """A `label_result` that reads the saved reply for (input, attempt) first.

    On a miss it calls `send_request` and saves the reply (marked with `run_id`)
    without committing: `run_stage` commits it together with the result's
    decision row. An exception from `send_request` propagates and saves
    nothing, so a failed call is never replayed. An invalid reply is saved like
    any other: a later run replays the same bad answer, then the same retry, at
    no cost. With `cache_only` a miss raises `triage_store.CacheMiss` and the
    model is never called. `stats` counts "saved" and "called". `send_request`
    defaults to `gemini_client_util.send_request`; tests pass a fake.
    """
    stats = stats if stats is not None else Counter()
    send_request = send_request or gemini_client_util.send_request

    def label_result(triage_input: dict, attempt: int) -> dict:
        request = gemini_client_util.build_request(triage_input)
        saved = triage_store.get_response(conn, request, attempt)
        if saved is not None:
            stats["saved"] += 1
            return gemini_client_util.parse_reply(saved["raw_response"])
        if cache_only:
            raise triage_store.CacheMiss(f"no saved reply for attempt {attempt}")
        details = gemini_client_util.response_details(send_request(request))
        triage_store.put_response(
            conn, request, attempt, details, run_id=run_id, commit=False
        )
        stats["called"] += 1
        total_tokens = details["total_token_count"]
        if total_tokens is None:
            stats["total_token_count_missing"] += 1
        else:
            stats["total_token_count"] += total_tokens
        stats["cached_content_token_count"] += (
            details["cached_content_token_count"] or 0
        )
        return gemini_client_util.parse_reply(details["raw_response"])

    return label_result


def label_with_retry(
    triage_input: dict, label_result: Callable[[dict, int], dict]
) -> tuple[dict, str, int | None]:
    """(checked labels, status, attempt). Labels are blank when status isn't,
    and `attempt` is the try whose reply gave the labels (None if none).

    `label_result(triage_input, attempt)` gets the attempt number (1-based) so a
    saved reply can be found for each try. An exception from the client is
    final: it retries 429 and 5xx itself. An invalid response is retried until
    TRIAGE_MAX_ATTEMPTS. A `CacheMiss` is its own status, not an API error.
    """
    blank = dict.fromkeys(TRIAGE_LABEL_FIELDNAMES, "")
    for attempt in range(1, TRIAGE_MAX_ATTEMPTS + 1):
        try:
            response = label_result(triage_input, attempt)
        except triage_store.CacheMiss:
            return blank, TRIAGE_STATUS_CACHE_MISS, None
        except Exception:
            return blank, TRIAGE_STATUS_API_ERROR, None
        try:
            labels = check_evidence(validate_response(response), triage_input)
            return labels, "", attempt
        except InvalidResponse:
            continue
    return blank, TRIAGE_STATUS_INVALID_OUTPUT, None


def triage_row(
    row, label_result: Callable[[dict, int], dict] = uncached_label_result
) -> dict:
    """The Stage 2b result for one `rule_kept` row: the labels, `status` (""
    on success), `attempt` (the try whose reply gave the labels, None if none),
    `kept` and `exclusion_reason` (None when kept). A failed call keeps the row.
    """
    labels, status, attempt = label_with_retry(build_triage_input(row), label_result)
    reason = None if status else drop_reason(labels)
    return {
        **labels,
        "status": status,
        "attempt": attempt,
        "kept": reason is None,
        "exclusion_reason": reason,
    }


# --- The database step -------------------------------------------------------------


def run_args(cache_only: bool) -> dict:
    """The settings saved in the run's `args_json` (read by the `triage_run`
    view). Model, prompt and settings don't depend on the row, so a request
    built from an empty input describes the run.
    """
    request = gemini_client_util.build_request({})
    return {
        "model": request["model"],
        "prompt_hash": triage_store.prompt_hash(request),
        "prompt_version": TRIAGE_PROMPT_VERSION,
        "temperature": request["temperature"],
        "thinking_level": request["thinking_level"],
        "cache_only": cache_only,
    }


_SCOPE_CHUNK = 500  # stay well under SQLite's bound-variable limit


def _in_scope_rows(
    conn: sqlite3.Connection, unitids: Sequence[int] | None
) -> list[sqlite3.Row]:
    query = (
        "SELECT rk.search_result_id, rk.unitid, rk.result_url, rk.result_title,"
        " i.institution_name, i.aliases, i.official_website"
        " FROM rule_kept rk JOIN institutions i ON i.unitid = rk.unitid"
    )
    if unitids is None:
        return conn.execute(query + " ORDER BY rk.search_result_id").fetchall()
    rows: list[sqlite3.Row] = []
    for i in range(0, len(unitids), _SCOPE_CHUNK):
        chunk = list(unitids[i:i + _SCOPE_CHUNK])
        marks = ",".join("?" * len(chunk))
        rows += conn.execute(
            f"{query} WHERE rk.unitid IN ({marks}) ORDER BY rk.search_result_id",
            chunk,
        ).fetchall()
    return rows


def run_stage(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    unitids: Sequence[int] | None,
    send_request: Callable[[dict], object] | None = None,
    cache_only: bool = False,
) -> Counter:
    """Triage every in-scope result Stage 2a kept and add one `triage_decision`
    row per result under `run_id`. Earlier runs' rows are kept.

    Each reply is read from `llm_triage_response` first; Gemini
    (`send_request`, default `gemini_client_util.send_request`) is called only
    for a miss, and never with `cache_only` (a miss is then kept with status
    `cache_miss`). A new reply and its decision row commit together, so a
    crash loses at most the result in flight and a rerun pays only for the rest.

    Returns counts: `kept`, each exclusion reason, each status, and the reply
    counts `saved`, `called` and token totals.
    """
    counts: Counter = Counter()
    label_result = cached_label_result(
        conn, send_request, cache_only=cache_only, stats=counts, run_id=run_id
    )
    for row in _in_scope_rows(conn, unitids):
        request = gemini_client_util.build_request(build_triage_input(row))
        try:
            result = triage_row(row, label_result)
            labeled = not result["status"]
            triage_store.save_decision(
                conn,
                run_id=run_id,
                search_result_id=row["search_result_id"],
                input_hash=triage_store.input_hash(request),
                attempt=result["attempt"],
                labels=result if labeled else None,
                status=result["status"] or None,
                exclusion_reason=result["exclusion_reason"],
                commit=False,
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        counts[result["exclusion_reason"] or "kept"] += 1
        if result["status"]:
            counts[result["status"]] += 1
    return counts


def print_summary(run_id: int, counts: Counter) -> None:
    print(f"Stage 2b run {run_id}: kept {counts['kept']}. Dropped by reason:")
    for reason in TRIAGE_EXCLUSION_REASONS:
        print(f"  {reason}: {counts[reason]}")
    unknown_institution_total = (
        counts[REASON_UNKNOWN_INSTITUTION]
        + counts[REASON_UNKNOWN_INSTITUTION_AND_WRONG_PAGE_TYPE]
    )
    print(f"  unknown_institution_total: {unknown_institution_total}")
    for status in TRIAGE_STATUSES:
        print(f"  triage failed, kept ({status}): {counts[status]}")
    print(f"  model replies: {counts['saved']} saved, {counts['called']} new calls")
    total_usage = f"{counts['total_token_count']} total"
    if counts["total_token_count_missing"]:
        total_usage += (
            f" ({counts['total_token_count_missing']} response(s) "
            "missing total token usage)"
        )
    print(
        f"  token usage (new calls): {total_usage}, "
        f"{counts['cached_content_token_count']} cached-content"
    )
    print("  compare runs: compare_triage_runs.py")


def add_run_arguments(parser: argparse.ArgumentParser) -> None:
    """--db, --note, the scope options and --cache-only. filter_candidates.py
    uses the same set for 2a and 2b.
    """
    stage_cli.add_database_arguments(parser)
    stage_cli.add_scope_arguments(parser)
    parser.add_argument(
        "--cache-only", action="store_true",
        help="use saved model replies only; never call Gemini",
    )


def run_from_args(
    args: argparse.Namespace, send_request: Callable[[dict], object] | None = None
) -> int:
    """Open the database, run Stage 2b as its own `run` row, return its id."""
    conn = db.connect(args.database_path)
    try:
        try:
            unitids = stage_cli.resolve_scope(args, conn)
        except ValueError as e:
            raise SystemExit(str(e)) from None
        run_id = db.start_run(
            conn, "2b", run_args(args.cache_only), unitids=unitids, note=args.note
        )
        counts = run_stage(
            conn, run_id=run_id, unitids=unitids,
            send_request=send_request, cache_only=args.cache_only,
        )
        db.finish_run(conn, run_id)
    finally:
        conn.close()
    print_summary(run_id, counts)
    return run_id


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 2b: LLM triage of the results Stage 2a kept."
    )
    add_run_arguments(parser)
    run_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    main()

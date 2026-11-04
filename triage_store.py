"""Stage 2b's saved model replies and each run's decisions in the database.

Opening the database and its migrations are in db.py. Saved model replies
(`llm_triage_response`) cost money to recreate, so no migration may drop or
rewrite that table, and a trigger refuses deletes from it. Described in
docs/stages/stage2_filter_candidates.md.

Importing this module reads no files and opens no database.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable

import db
from schema import (
    TRIAGE_EXCLUSION_REASONS,
    TRIAGE_LABEL_FIELDNAMES,
    TRIAGE_STATUSES,
    TRIAGE_USAGE_FIELDNAMES,
)

# The connection and migration code is shared by every stage and lives in db.py;
# these names stay importable from here for the Stage 2b code that uses them.
connect = db.connect
migrate = db.migrate
migration_files = db.migration_files
schema_version = db.schema_version
DatabaseTooNew = db.DatabaseTooNew


class CacheMiss(LookupError):
    """No saved reply, and the caller asked not to call the model."""


RESPONSE_COLUMNS = [
    "input_hash", "attempt", "model", "prompt_hash", "temperature",
    "thinking_level", "triage_input_json", "raw_response", "finish_reason",
    *TRIAGE_USAGE_FIELDNAMES, "run_id",
]
DECISION_COLUMNS = [
    "run_id", "search_result_id", "input_hash", "attempt",
    *TRIAGE_LABEL_FIELDNAMES, "status", "kept", "exclusion_reason",
]


def _write(conn: sqlite3.Connection, commit: bool, write: Callable[[], None]) -> None:
    """Run `write` in its own transaction, or inside the caller's when not `commit`."""
    if not commit:
        write()
        return
    with conn:
        write()


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def input_hash(request: dict) -> str:
    """The key of a `gemini_client_util.build_request` dict.

    It covers everything the model sees (model, system prompt, reply schema,
    temperature, thinking level, contents), so changing any of them is a miss.
    Nothing outside the model's input is in it, so two search results that differ
    only in `unitid` have the same key.
    """
    return _sha256(_canonical_json(request))


def prompt_hash(request: dict) -> str:
    """Key of the prompt version: the system prompt and the reply schema."""
    return _sha256(
        _canonical_json(
            {
                "system_instruction": request["system_instruction"],
                "response_json_schema": request["response_json_schema"],
            }
        )
    )


def _save_prompt(conn: sqlite3.Connection, request: dict) -> str:
    """Save the prompt version once and return its hash. Doesn't commit."""
    key = prompt_hash(request)
    conn.execute(
        "INSERT OR IGNORE INTO llm_triage_prompt"
        " (prompt_hash, system_prompt, response_schema) VALUES (?, ?, ?)",
        (
            key,
            request["system_instruction"],
            _canonical_json(request["response_json_schema"]),
        ),
    )
    return key


def get_response(conn: sqlite3.Connection, request: dict, attempt: int) -> dict | None:
    """The saved row for this request and attempt as a dict, or None."""
    cursor = conn.execute(
        "SELECT * FROM llm_triage_response WHERE input_hash = ? AND attempt = ?",
        (input_hash(request), attempt),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return dict(zip((column[0] for column in cursor.description), row))


def put_response(
    conn: sqlite3.Connection,
    request: dict,
    attempt: int,
    details: dict,
    *,
    run_id: int | None = None,
    commit: bool = True,
) -> None:
    """Save one reply; `details` is `gemini_client_util.response_details`.

    A row already saved for the same input and attempt is kept, never replaced:
    the first reply is the one every later tuning run must see. `run_id` is the
    run that paid for the call. Commits at once unless `commit` is False, which
    `llm_triage.run_stage` uses to commit a new reply together with its decision.
    """
    values = {
        "input_hash": input_hash(request),
        "attempt": attempt,
        "model": request["model"],
        "prompt_hash": prompt_hash(request),
        "temperature": request["temperature"],
        "thinking_level": request["thinking_level"],
        "triage_input_json": request["contents"],
        "raw_response": details.get("raw_response"),
        "finish_reason": details.get("finish_reason"),
        **{name: details.get(name) for name in TRIAGE_USAGE_FIELDNAMES},
        "run_id": run_id,
    }

    def write() -> None:
        _save_prompt(conn, request)
        conn.execute(
            f"INSERT OR IGNORE INTO llm_triage_response ({', '.join(RESPONSE_COLUMNS)})"
            f" VALUES ({', '.join('?' for _ in RESPONSE_COLUMNS)})",
            [values[name] for name in RESPONSE_COLUMNS],
        )

    _write(conn, commit, write)


def save_decision(
    conn: sqlite3.Connection,
    *,
    run_id: int,
    search_result_id: int,
    input_hash: str | None,
    attempt: int | None,
    labels: dict | None,
    status: str | None,
    exclusion_reason: str | None,
    commit: bool = True,
) -> None:
    """Insert one `triage_decision` row. Earlier runs' rows are never touched.

    `labels` is None when there is no usable reply; every label column is then
    NULL, so a labeled row whose evidence quotes are empty can't be mistaken for
    an unlabeled one. The row is kept unless `exclusion_reason` is given. Raises
    ValueError, before writing, for a status or reason not in `schema.py`.
    """
    if status is not None:
        db.check_value("status", status, TRIAGE_STATUSES)
    if exclusion_reason is not None:
        db.check_value("exclusion_reason", exclusion_reason, TRIAGE_EXCLUSION_REASONS)
    values = {
        "run_id": run_id,
        "search_result_id": search_result_id,
        "input_hash": input_hash,
        "attempt": attempt,
        **{name: (labels or {}).get(name) for name in TRIAGE_LABEL_FIELDNAMES},
        "status": status,
        "kept": int(exclusion_reason is None),
        "exclusion_reason": exclusion_reason,
    }
    _write(conn, commit, lambda: conn.execute(
        f"INSERT INTO triage_decision ({', '.join(DECISION_COLUMNS)})"
        f" VALUES ({', '.join('?' for _ in DECISION_COLUMNS)})",
        [values[name] for name in DECISION_COLUMNS],
    ))

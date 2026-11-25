"""The pipeline's SQLite database: opening it, keeping its schema current, and
recording runs.

The schema lives in `config.MIGRATIONS_DIR`, one `NNNN_name.sql` file per change
(numbered from 0001 with no gaps). The file's version is SQLite's
`PRAGMA user_version`: the number of the last migration applied. Add a new file
and never edit one that has shipped. Fact tables (anything that cost money or
network time to fill) are insert-only: a `BEFORE DELETE` trigger refuses
deletes, and no migration may drop or rewrite one without dropping its trigger
first and saying why. Described in docs/architecture.md.

Importing this module reads no files and opens no database.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timezone

import schema
from config import DATABASE_PATH, MIGRATIONS_DIR

_MIGRATION_NAME = re.compile(r"(\d{4})_[A-Za-z0-9_]+\.sql")

BUSY_TIMEOUT_MS = 5000


class DatabaseTooNew(RuntimeError):
    """The file was written by newer code than this checkout."""


# --- Migrations ------------------------------------------------------------------


def migration_files(migrations_dir: str = MIGRATIONS_DIR) -> list[str]:
    """Paths of the migration files in order. Raises ValueError if a file is
    misnamed, or the numbers don't run 1, 2, 3... with no gap or repeat, since
    the number is what the database version is compared against.
    """
    names = sorted(os.listdir(migrations_dir))
    sql_names = [n for n in names if n.endswith(".sql")]
    for index, name in enumerate(sql_names, start=1):
        match = _MIGRATION_NAME.fullmatch(name)
        if not match or int(match.group(1)) != index:
            raise ValueError(
                f"{migrations_dir}: expected migration number {index:04d} "
                f"(NNNN_name.sql), found {name!r}"
            )
    return [os.path.join(migrations_dir, n) for n in sql_names]


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def checkpoint_wal(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Checkpoint and truncate the WAL, returning its status and frame counts."""
    busy, log_frames, checkpointed_frames = conn.execute(
        "PRAGMA wal_checkpoint(TRUNCATE)"
    ).fetchone()
    return busy, log_frames, checkpointed_frames


def _check_not_too_new(version: int, files: list[str], migrations_dir: str) -> None:
    if version > len(files):
        raise DatabaseTooNew(
            f"database is at schema version {version}, but {migrations_dir} "
            f"only has {len(files)} migrations"
        )


def migrate(conn: sqlite3.Connection, migrations_dir: str = MIGRATIONS_DIR) -> None:
    """Apply every migration file the database hasn't had, oldest first.

    Raises DatabaseTooNew rather than guess at a schema it doesn't know.
    """
    files = migration_files(migrations_dir)
    version = schema_version(conn)
    _check_not_too_new(version, files, migrations_dir)
    for number, path in enumerate(files[version:], start=version + 1):
        with open(path, encoding="utf-8") as f:
            script = f.read()
        # executescript commits first, so the transaction is opened in the
        # script text. Each file runs in one transaction together with its
        # version bump, so a file that fails leaves the previous version. The
        # version number can't be a bound parameter.
        try:
            conn.executescript(
                f"BEGIN;\n{script}\nPRAGMA user_version = {number};\nCOMMIT;"
            )
        except sqlite3.Error:
            if conn.in_transaction:
                conn.rollback()
            raise


def backup_database(
    conn: sqlite3.Connection, path: str, backup_dir: str, version: int
) -> str:
    """Copy the open database to `<backup_dir>/<name>-<UTC time>-v<version>.sqlite`
    and return the new path. Never overwrites an earlier backup.
    """
    os.makedirs(backup_dir, exist_ok=True)
    stem = os.path.splitext(os.path.basename(path))[0]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = os.path.join(backup_dir, f"{stem}-{stamp}-v{version}.sqlite")
    repeat = 1
    while os.path.exists(target):
        target = os.path.join(backup_dir, f"{stem}-{stamp}-v{version}-{repeat}.sqlite")
        repeat += 1
    destination = sqlite3.connect(target)
    try:
        conn.backup(destination)
    finally:
        destination.close()
    return target


def connect(
    path: str = DATABASE_PATH,
    migrations_dir: str = MIGRATIONS_DIR,
    backup_dir: str | None = None,
) -> sqlite3.Connection:
    """Open the database (creating the file and its folder), bring the schema up
    to date, and return a connection whose rows act like dicts (`sqlite3.Row`).
    `":memory:"` works for tests.

    Foreign keys are enforced (off by default in SQLite, and per connection).
    A file database uses WAL mode so a viewer can read while a stage writes.

    Before applying a migration to a database that already has data, the file is
    copied to `backup_dir` (default: a `backups` folder next to it), because the
    saved model replies in it cost money to recreate.
    """
    is_memory = path == ":memory:"
    if not is_memory:
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if not is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
        files = migration_files(migrations_dir)
        version = schema_version(conn)
        _check_not_too_new(version, files, migrations_dir)
        # Version 0 is a new file: nothing in it to lose.
        if not is_memory and 0 < version < len(files):
            backup_database(
                conn,
                path,
                backup_dir or os.path.join(os.path.dirname(path) or ".", "backups"),
                version,
            )
        migrate(conn, migrations_dir)
    except Exception:
        conn.close()
        raise
    return conn


# --- Values -----------------------------------------------------------------------


def check_value(field: str, value: object, allowed: Collection[object]) -> object:
    """Return `value` if it is in `allowed`, else raise ValueError.

    The database has no CHECK constraints (SQLite can't change one without
    rebuilding the table), so each stage checks the values it writes against the
    tuples in `schema.py` before inserting. `None` is not special: a caller whose
    column may be NULL tests for that before calling.
    """
    if value not in allowed:
        raise ValueError(f"{field}: {value!r} is not one of {sorted(map(str, allowed))}")
    return value


def git_state(cwd: str | None = None) -> tuple[str | None, int | None]:
    """(HEAD commit, number of uncommitted or untracked files), so a run records
    which code made it. (None, None) when this isn't a git checkout or git isn't
    installed. Untracked files count: a new file can change the output too.
    """
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd, capture_output=True, text=True, check=True,
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=cwd, capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None, None
    return head, len([line for line in status.splitlines() if line.strip()])




# --- Runs -------------------------------------------------------------------------


def start_run(
    conn: sqlite3.Connection,
    stage: str,
    args: dict | None = None,
    *,
    parent_run_id: int | None = None,
    unitids: Iterable[int] | None = None,
    note: str | None = None,
    get_git_state: Callable[[], tuple[str | None, int | None]] = git_state,
) -> int:
    """Record that a stage run began, and return its `run_id`.

    Committed at once, so a run that crashes still has a row, with a NULL
    `finished_at`. `args` is stored as JSON. `unitids`, if given, is saved as the
    run's scope; every id must be in `institutions` or nothing is written.
    """
    check_value("stage", stage, schema.STAGES)
    commit, dirty = get_git_state()
    with conn:
        run_id = conn.execute(
            "INSERT INTO run (stage, parent_run_id, args_json, git_commit,"
            " git_dirty, note) VALUES (?, ?, ?, ?, ?, ?)",
            (
                stage,
                parent_run_id,
                json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str),
                commit,
                dirty,
                note,
            ),
        ).lastrowid
        if unitids is not None:
            conn.executemany(
                "INSERT INTO run_scope (run_id, unitid) VALUES (?, ?)",
                [(run_id, unitid) for unitid in sorted(set(unitids))],
            )
    return run_id


def finish_run(conn: sqlite3.Connection, run_id: int) -> None:
    """Mark a run finished. A run without this crashed or is still going."""
    with conn:
        conn.execute(
            "UPDATE run SET finished_at = datetime('now') WHERE run_id = ?", (run_id,)
        )

"""Offline tests of db.py and migration 0003: connecting, backups, protection of
the saved replies, runs and run scope. Uses temporary files and in-memory
databases only.
"""

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

import db
import schema

ROOT = Path(__file__).parent.parent
RESPONSE_COLUMNS = (
    "(input_hash, attempt, model, prompt_hash, temperature, thinking_level,"
    " triage_input_json)"
)
NO_GIT = lambda: (None, None)  # noqa: E731


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def save_prompt_and_replies(connection, attempts=(1,)):
    connection.execute(
        "INSERT INTO llm_triage_prompt (prompt_hash, system_prompt, response_schema)"
        " VALUES ('p', 'rubric', '{}')"
    )
    for attempt in attempts:
        connection.execute(
            f"INSERT INTO llm_triage_response {RESPONSE_COLUMNS}"
            " VALUES ('h', ?, 'm', 'p', 0, 'LOW', '{}')",
            (attempt,),
        )
    connection.commit()


def add_institution(connection, unitid=1):
    connection.execute(
        "INSERT INTO institutions (unitid, kept) VALUES (?, 1)", (unitid,)
    )


def migrations_up_to(tmp_path, count):
    """A folder holding only the first `count` real migrations."""
    folder = tmp_path / f"migrations_{count}"
    folder.mkdir()
    for path in db.migration_files()[:count]:
        (folder / Path(path).name).write_text(Path(path).read_text())
    return str(folder)


def count_rows(connection, table):
    return connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# --- connect ---------------------------------------------------------------------


def test_rows_act_like_dicts(conn):
    row = conn.execute("SELECT 1 AS one, 'x' AS letter").fetchone()

    assert (row["one"], row["letter"]) == (1, "x")


def test_foreign_keys_are_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO run_scope (run_id, unitid) VALUES (99, 99)")


def test_a_file_database_uses_wal_and_a_busy_timeout(tmp_path):
    connection = db.connect(str(tmp_path / "database.sqlite"))

    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS
    connection.close()


def test_checkpoint_wal_truncates_the_wal_file(tmp_path):
    path = str(tmp_path / "database.sqlite")
    connection = db.connect(path)
    connection.execute("CREATE TABLE checkpoint_test (value TEXT)")
    connection.execute("INSERT INTO checkpoint_test VALUES ('committed')")
    connection.commit()

    busy, log_frames, checkpointed_frames = db.checkpoint_wal(connection)

    assert busy == 0
    assert checkpointed_frames == log_frames
    assert os.path.getsize(f"{path}-wal") == 0
    connection.close()


def test_the_real_migrations_create_the_phase_1_tables(conn):
    names = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }

    assert {"run", "institutions", "run_scope"} <= names
    assert db.schema_version(conn) == len(db.migration_files())


def test_the_phase_1_tables_are_strict_with_no_checks_not_nulls_or_uniques():
    sql = (ROOT / "migrations" / "0003_create_runs_and_institutions.sql").read_text()
    code = "\n".join(line.split("--")[0] for line in sql.splitlines())

    assert code.count("STRICT") == 3
    for word in ("CHECK", "NOT NULL", "UNIQUE"):
        assert word not in code.upper()


# --- backups ---------------------------------------------------------------------


def test_a_new_database_is_not_backed_up(tmp_path):
    db.connect(str(tmp_path / "database.sqlite")).close()

    assert not (tmp_path / "backups").exists()


def test_an_up_to_date_database_is_not_backed_up_again(tmp_path):
    path = str(tmp_path / "database.sqlite")
    db.connect(path).close()

    db.connect(path).close()

    assert not (tmp_path / "backups").exists()


def test_an_old_database_is_backed_up_before_it_is_migrated(tmp_path):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 2))
    save_prompt_and_replies(old)
    old.close()

    db.connect(path).close()

    (backup,) = (tmp_path / "backups").iterdir()
    assert backup.name.endswith("-v2.sqlite")
    saved = sqlite3.connect(backup)
    assert saved.execute("PRAGMA user_version").fetchone()[0] == 2
    assert saved.execute("SELECT COUNT(*) FROM llm_triage_response").fetchone()[0] == 1
    saved.close()


def test_two_backups_in_one_second_do_not_overwrite_each_other(tmp_path):
    connection = db.connect(str(tmp_path / "database.sqlite"))

    first = db.backup_database(connection, "database.sqlite", str(tmp_path / "b"), 2)
    second = db.backup_database(connection, "database.sqlite", str(tmp_path / "b"), 2)

    assert first != second and os.path.exists(first) and os.path.exists(second)
    connection.close()


def test_a_custom_backup_folder_is_used(tmp_path):
    path = str(tmp_path / "database.sqlite")
    db.connect(path, migrations_up_to(tmp_path, 2)).close()

    db.connect(path, backup_dir=str(tmp_path / "elsewhere")).close()

    assert len(list((tmp_path / "elsewhere").iterdir())) == 1


def test_a_database_from_newer_code_is_refused_without_a_backup(tmp_path):
    path = str(tmp_path / "database.sqlite")
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {len(db.migration_files()) + 1}")
    raw.close()

    with pytest.raises(db.DatabaseTooNew):
        db.connect(path)

    assert not (tmp_path / "backups").exists()


# --- the saved replies are protected -----------------------------------------------


def test_the_saved_replies_cannot_be_deleted(conn):
    save_prompt_and_replies(conn)

    with pytest.raises(sqlite3.DatabaseError, match="costs money to recreate"):
        conn.execute("DELETE FROM llm_triage_response")
    with pytest.raises(sqlite3.DatabaseError, match="costs money to recreate"):
        conn.execute("DELETE FROM llm_triage_prompt")

    assert count_rows(conn, "llm_triage_response") == 1


def test_migrating_a_database_with_replies_keeps_every_one(tmp_path):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 2))
    save_prompt_and_replies(old, attempts=(1, 2, 3))
    old.close()

    new = db.connect(path)

    assert count_rows(new, "llm_triage_response") == 3


# --- check_value -----------------------------------------------------------------


def test_check_value_returns_an_allowed_value():
    assert db.check_value("stage", "2b", schema.STAGES) == "2b"


def test_check_value_names_the_field_and_the_options():
    with pytest.raises(ValueError, match="stage.*'9'.*2b"):
        db.check_value("stage", "9", schema.STAGES)


def test_check_value_rejects_removed_stage():
    with pytest.raises(ValueError):
        db.check_value("stage", "4pre", schema.STAGES)


def test_check_value_rejects_none_unless_it_is_allowed():
    with pytest.raises(ValueError):
        db.check_value("stage", None, schema.STAGES)


# --- git_state ---------------------------------------------------------------------


def git(path, *args):
    subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)


def test_git_state_counts_changed_and_untracked_files(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "t@example.com")
    git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a")
    git(tmp_path, "add", "a.txt")
    git(tmp_path, "commit", "-qm", "first")
    clean = db.git_state(str(tmp_path))
    (tmp_path / "a.txt").write_text("changed")
    (tmp_path / "new.txt").write_text("new")

    dirty = db.git_state(str(tmp_path))

    assert clean[1] == 0
    assert dirty == (clean[0], 2)


def test_git_state_is_none_outside_a_git_checkout(tmp_path):
    assert db.git_state(str(tmp_path)) == (None, None)


# --- runs ----------------------------------------------------------------------------


def test_a_started_run_is_saved_with_its_arguments_and_is_unfinished(conn):
    run_id = db.start_run(
        conn, "1", {"b": 2, "a": "é"}, note="try", get_git_state=lambda: ("abc", 3)
    )

    run = conn.execute("SELECT * FROM run WHERE run_id = ?", (run_id,)).fetchone()

    assert (run["stage"], run["note"], run["git_commit"], run["git_dirty"]) == (
        "1", "try", "abc", 3,
    )
    assert run["args_json"] == '{"a": "é", "b": 2}'
    assert run["started_at"] is not None and run["finished_at"] is None


def test_finishing_a_run_sets_finished_at(conn):
    run_id = db.start_run(conn, "0", get_git_state=NO_GIT)

    db.finish_run(conn, run_id)

    assert conn.execute("SELECT finished_at FROM run").fetchone()["finished_at"]


def test_a_run_row_survives_a_crash_after_it_starts(tmp_path):
    path = str(tmp_path / "database.sqlite")
    first = db.connect(path)
    db.start_run(first, "2b", get_git_state=NO_GIT)
    first.close()  # no finish_run: the process died

    second = db.connect(path)

    (row,) = second.execute("SELECT stage, finished_at FROM run").fetchall()
    assert (row["stage"], row["finished_at"]) == ("2b", None)


def test_an_unknown_stage_is_refused_before_anything_is_written(conn):
    with pytest.raises(ValueError):
        db.start_run(conn, "stage nine", get_git_state=NO_GIT)

    assert count_rows(conn, "run") == 0


def test_a_scoped_run_saves_its_unitids_once_each(conn):
    for unitid in (1, 2, 3):
        add_institution(conn, unitid)

    run_id = db.start_run(conn, "pipeline", unitids=[3, 1, 3], get_git_state=NO_GIT)

    scope = [
        r["unitid"]
        for r in conn.execute(
            "SELECT unitid FROM run_scope WHERE run_id = ? ORDER BY unitid", (run_id,)
        )
    ]
    assert scope == [1, 3]


def test_an_unscoped_run_has_no_scope_rows(conn):
    db.start_run(conn, "1", get_git_state=NO_GIT)

    assert count_rows(conn, "run_scope") == 0


def test_a_scope_with_an_unknown_unitid_writes_no_run_at_all(conn):
    add_institution(conn, 1)

    with pytest.raises(sqlite3.IntegrityError):
        db.start_run(conn, "pipeline", unitids=[1, 404], get_git_state=NO_GIT)

    assert (count_rows(conn, "run"), count_rows(conn, "run_scope")) == (0, 0)


def test_a_child_run_points_at_its_parent(conn):
    parent = db.start_run(conn, "pipeline", get_git_state=NO_GIT)

    child = db.start_run(conn, "1", parent_run_id=parent, get_git_state=NO_GIT)

    row = conn.execute(
        "SELECT parent_run_id FROM run WHERE run_id = ?", (child,)
    ).fetchone()
    assert row["parent_run_id"] == parent


# --- migration 0004: search tables --------------------------------------------------

SEARCH_FACT_TABLES = ("search", "search_results", "search_result_snippet")


def add_search_rows(connection):
    add_institution(connection)
    connection.execute(
        "INSERT INTO search (search_id, unitid, search_query, status)"
        " VALUES (1, 1, 'q', 'ok')"
    )
    connection.execute(
        "INSERT INTO search_results (search_result_id, unitid, first_search_id, result_url)"
        " VALUES (1, 1, 1, 'https://a.edu/x')"
    )
    connection.execute(
        "INSERT INTO search_result_snippet VALUES (1, 1, 'a snippet')"
    )
    connection.commit()


def test_migration_0004_creates_the_search_tables_and_views(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}

    assert {
        "search", "search_results", "search_result_snippet",
        "search_result_rule_decision", "search_result_snippets", "rule_kept",
    } <= names


def test_the_search_tables_are_strict_with_no_checks_or_not_nulls():
    sql = (ROOT / "migrations" / "0004_create_search_tables.sql").read_text()
    code = "\n".join(line.split("--")[0] for line in sql.splitlines())

    assert code.count("STRICT") == 4
    for word in ("CHECK", "NOT NULL"):
        assert word not in code.upper()
    assert code.upper().count("UNIQUE") == 1  # only search_results (unitid, url)


@pytest.mark.parametrize("table", SEARCH_FACT_TABLES)
def test_a_search_fact_table_refuses_deletes(conn, table):
    add_search_rows(conn)

    with pytest.raises(sqlite3.DatabaseError, match="costs money to recreate"):
        conn.execute(f"DELETE FROM {table}")

    assert count_rows(conn, table) == 1


def test_the_rule_decision_table_can_be_replaced(conn):
    add_search_rows(conn)
    conn.execute(
        "INSERT INTO search_result_rule_decision (search_result_id, kept)"
        " VALUES (1, 1)"
    )

    conn.execute("DELETE FROM search_result_rule_decision")

    assert count_rows(conn, "search_result_rule_decision") == 0


def test_a_url_is_unique_per_institution(conn):
    add_search_rows(conn)
    add_institution(conn, unitid=2)

    conn.execute(
        "INSERT INTO search_results (unitid, result_url) VALUES (2, 'https://a.edu/x')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO search_results (unitid, result_url)"
            " VALUES (1, 'https://a.edu/x')"
        )


def test_rule_kept_holds_only_kept_results_with_their_snippets(conn):
    add_search_rows(conn)
    conn.execute(
        "INSERT INTO search_results (search_result_id, unitid, result_url)"
        " VALUES (2, 1, 'https://a.edu/y')"
    )
    conn.executemany(
        "INSERT INTO search_result_rule_decision (search_result_id, kept)"
        " VALUES (?, ?)",
        [(1, 1), (2, 0)],
    )

    rows = conn.execute("SELECT search_result_id, result_snippet FROM rule_kept")

    assert [tuple(r) for r in rows] == [(1, "a snippet")]


def test_search_rule_values_come_from_schema():
    assert schema.SEARCH_STATUSES == ("ok", "no_results", "error")
    assert schema.RAW_CONTENT_STATUSES == ("succeeded", "empty", "missing")
    assert "sentinel_row" not in schema.RULE_EXCLUSION_REASONS
    assert set(schema.RULE_EXCLUSION_REASONS) == (
        set(schema.DISCARD_REASONS) - {"sentinel_row"}
    )


def test_migrating_from_version_3_keeps_every_reply_and_adds_the_search_tables(
    tmp_path,
):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 3))
    save_prompt_and_replies(old, attempts=(1, 2))
    old.close()

    new = db.connect(path)

    assert count_rows(new, "llm_triage_response") == 2
    assert count_rows(new, "search") == 0
    assert db.schema_version(new) == len(db.migration_files())


STAGE3_TABLES = ("page_fetch", "rendered_search_result")


def add_stage3_rows(connection):
    add_search_rows(connection)
    connection.execute(
        "INSERT INTO page_fetch (page_fetch_id, url, method, status, content)"
        " VALUES (1, 'https://a.edu/x', 'tavily_extract', 'succeeded', 'page text')"
    )
    connection.commit()


def test_stage_3_tables_and_view_remain_after_cleanup_migration(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master")}

    assert set(STAGE3_TABLES) | {"search_result_content"} <= names
    assert "contact_signal" not in names


def test_migration_0010_removes_contact_signal_from_existing_databases(tmp_path):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 9))
    assert old.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'contact_signal'"
    ).fetchone()
    old.close()

    updated = db.connect(path)
    names = {row["name"] for row in updated.execute("SELECT name FROM sqlite_master")}

    assert "contact_signal" not in names
    updated.close()


def test_migration_0007_view_shows_latest_search_and_filter_decisions(conn):
    add_institution(conn)
    conn.execute(
        "UPDATE institutions SET institution_name = 'Example College' WHERE unitid = 1"
    )
    search_run = db.start_run(conn, "1", unitids=[1], get_git_state=NO_GIT)
    search_id = conn.execute(
        "INSERT INTO search (run_id, unitid, search_query, status)"
        " VALUES (?, 1, 'club query', 'ok')",
        (search_run,),
    ).lastrowid
    result_id = conn.execute(
        "INSERT INTO search_results (unitid, first_search_id, result_url, result_title,"
        " raw_content_status, result_raw_content)"
        " VALUES (1, ?, 'https://example.edu/club', 'Game Club', 'succeeded', 'page')",
        (search_id,),
    ).lastrowid
    conn.execute(
        "INSERT INTO search_result_snippet VALUES (?, ?, 'club snippet')",
        (result_id, search_id),
    )
    rule_run = db.start_run(conn, "2a", unitids=[1], get_git_state=NO_GIT)
    conn.execute(
        "INSERT INTO search_result_rule_decision (search_result_id, run_id, kept)"
        " VALUES (?, ?, 1)",
        (result_id, rule_run),
    )
    triage_run = db.start_run(conn, "2b", unitids=[1], get_git_state=NO_GIT)
    conn.execute(
        "INSERT INTO triage_decision (run_id, search_result_id,"
        " title_evidence_for_page_type, url_evidence_for_page_type,"
        " page_type, page_type_certainty, title_evidence_for_institution,"
        " url_evidence_for_institution, institution, institution_certainty,"
        " status, kept, exclusion_reason)"
        " VALUES (?, ?, 'Game Club', '/club', 'tabletop_club', 'clear',"
        " 'Example College', 'example.edu', 'supported', 'probable', NULL, 1, NULL)",
        (triage_run, result_id),
    )

    row = conn.execute("SELECT * FROM llm_filtered").fetchone()

    assert (
        row["unitid"],
        row["search_run_id"],
        row["rule_run_id"],
        row["triage_run_id"],
        row["decision"],
        row["institution_name"],
        row["result_url"],
        row["result_title"],
        row["raw_content_status"],
        row["result_raw_content"],
        row["result_snippet"],
        row["title_evidence_for_page_type"],
        row["url_evidence_for_page_type"],
        row["page_type"],
        row["page_type_certainty"],
        row["title_evidence_for_institution"],
        row["url_evidence_for_institution"],
        row["institution"],
        row["institution_certainty"],
        row["status"],
        row["kept"],
        row["exclusion_reason"],
    ) == (
        1,
        search_run,
        rule_run,
        triage_run,
        "keep",
        "Example College",
        "https://example.edu/club",
        "Game Club",
        "succeeded",
        "page",
        "club snippet",
        "Game Club",
        "/club",
        "tabletop_club",
        "clear",
        "Example College",
        "example.edu",
        "supported",
        "probable",
        None,
        1,
        None,
    )


def add_inspection_result(connection, unitid, run_id):
    search_id = connection.execute(
        "INSERT INTO search (run_id, unitid, search_query, status)"
        " VALUES (?, ?, 'query', 'ok')",
        (run_id, unitid),
    ).lastrowid
    result_id = connection.execute(
        "INSERT INTO search_results (unitid, first_search_id, result_url)"
        " VALUES (?, ?, ?)",
        (unitid, search_id, f"https://example.edu/{unitid}"),
    ).lastrowid
    connection.execute(
        "INSERT INTO search_result_snippet VALUES (?, ?, ?)",
        (result_id, search_id, f"snippet {unitid}"),
    )


def test_llm_filtered_uses_file_scope_and_includes_older_searches(conn):
    for unitid in (1, 2, 3):
        add_institution(conn, unitid)
    earlier_run = db.start_run(conn, "1", get_git_state=NO_GIT)
    for unitid in (1, 2, 3):
        add_inspection_result(conn, unitid, earlier_run)

    # This file-scoped run can be entirely served from cache and have no search
    # rows of its own.
    db.start_run(
        conn, "1", {"unitids_file": True}, unitids=[1, 2], get_git_state=NO_GIT
    )

    rows = conn.execute(
        "SELECT unitid, search_run_id, result_url, result_snippet"
        " FROM llm_filtered ORDER BY unitid"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (1, earlier_run, "https://example.edu/1", "snippet 1"),
        (2, earlier_run, "https://example.edu/2", "snippet 2"),
    ]


def test_llm_filtered_defaults_to_all_kept_institutions_without_file_scope(conn):
    for unitid in (1, 2, 3):
        add_institution(conn, unitid)
    conn.execute("UPDATE institutions SET kept = 0 WHERE unitid = 3")
    earlier_run = db.start_run(conn, "1", get_git_state=NO_GIT)
    for unitid in (1, 2, 3):
        add_inspection_result(conn, unitid, earlier_run)

    # Legacy runs and --unitids runs without --unitids-file use the default
    # institution set rather than limiting the view to the run scope.
    db.start_run(conn, "1", {}, unitids=[1], get_git_state=NO_GIT)

    rows = conn.execute(
        "SELECT unitid FROM llm_filtered ORDER BY unitid"
    ).fetchall()
    assert [row["unitid"] for row in rows] == [1, 2]


def test_migration_0007_replaces_an_existing_view(tmp_path):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 6))
    old.execute("CREATE VIEW llm_filtered AS SELECT 'stale' AS stale")
    old.close()

    updated = db.connect(path)

    columns = [
        row["name"] for row in updated.execute("PRAGMA table_info(llm_filtered)")
    ]
    assert columns == [
        "unitid", "search_run_id", "rule_run_id", "triage_run_id", "decision",
        "institution_name", "result_url", "result_title", "raw_content_status",
        "result_raw_content", "result_snippet", "title_evidence_for_page_type",
        "url_evidence_for_page_type", "page_type", "page_type_certainty",
        "title_evidence_for_institution", "url_evidence_for_institution",
        "institution", "institution_certainty", "status", "kept",
        "exclusion_reason",
    ]
    updated.close()


def test_the_stage_3_tables_are_strict_with_no_checks_not_nulls_or_uniques():
    path = next(p for p in db.migration_files() if "0006" in Path(p).name)
    code = "\n".join(
        line.split("--")[0] for line in Path(path).read_text().splitlines()
    )

    assert code.count("STRICT") == 3
    for word in ("CHECK", "NOT NULL", "UNIQUE"):
        assert word not in code.upper()


def test_the_page_fetch_fact_table_refuses_deletes(conn):
    add_stage3_rows(conn)

    with pytest.raises(sqlite3.DatabaseError, match="costs money to recreate"):
        conn.execute("DELETE FROM page_fetch")

    assert count_rows(conn, "page_fetch") == 1


def test_the_derived_stage_3_tables_can_be_replaced(conn):
    add_stage3_rows(conn)
    conn.execute(
        "INSERT INTO rendered_search_result (search_result_id, content_source)"
        " VALUES (1, 'search')"
    )

    conn.execute("DELETE FROM rendered_search_result")

    assert count_rows(conn, "rendered_search_result") == 0


def test_search_result_content_picks_the_text_by_content_source(conn):
    add_stage3_rows(conn)
    conn.execute(
        "UPDATE search_results SET result_raw_content = 'search text' WHERE search_result_id = 1"
    )
    for result_id in (2, 3, 4):
        conn.execute(
            "INSERT INTO search_results (search_result_id, unitid, result_url)"
            " VALUES (?, 1, ?)",
            (result_id, f"https://a.edu/{result_id}"),
        )
    conn.executemany(
        "INSERT INTO rendered_search_result"
        " (search_result_id, content_source, page_fetch_id) VALUES (?, ?, ?)",
        [(1, "search", None), (2, "extract", 1), (3, "playwright", 1), (4, "none", None)],
    )

    rows = conn.execute(
        "SELECT search_result_id, content FROM search_result_content ORDER BY 1"
    )

    assert [tuple(r) for r in rows] == [
        (1, "search text"), (2, "page text"), (3, "page text"), (4, None),
    ]


def test_stage_3_values_come_from_schema():
    assert schema.FETCH_METHODS == ("tavily_extract",)
    assert schema.FETCH_STATUSES == (
        "succeeded", "succeeded_empty", "failed_per_url", "failed_exception",
        "no_response_entry",
    )
    assert schema.CONTENT_SOURCES == ("search", "extract", "none")


def test_migrating_from_version_5_keeps_every_reply_and_adds_the_stage_3_tables(
    tmp_path,
):
    path = str(tmp_path / "database.sqlite")
    old = db.connect(path, migrations_up_to(tmp_path, 5))
    save_prompt_and_replies(old, attempts=(1, 2))
    old.close()

    new = db.connect(path)

    assert count_rows(new, "llm_triage_response") == 2
    assert count_rows(new, "page_fetch") == 0
    assert db.schema_version(new) == len(db.migration_files())

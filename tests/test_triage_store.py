"""Offline tests of the Stage 2b database: schema creation and migrations. Uses
temporary files and in-memory databases only.
"""

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

import config
import db
import gemini_client_util
import schema
import triage_store

ROOT = Path(__file__).parent.parent
TABLES = {"llm_triage_prompt", "llm_triage_response", "triage_decision"}
FIRST_MIGRATION = "0001_create_triage_tables.sql"


def latest_version():
    return len(triage_store.migration_files())


@pytest.fixture
def migrations_dir(tmp_path):
    """A temporary copy of the real migrations, so a test can add or break one."""
    folder = tmp_path / "migrations"
    shutil.copytree(ROOT / "migrations", folder)
    return folder


def table_names(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {name for (name,) in rows}


def columns(conn, table):
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def insert_prompt(conn, prompt_hash="p1"):
    conn.execute(
        "INSERT INTO llm_triage_prompt (prompt_hash, system_prompt, response_schema)"
        " VALUES (?, 'rubric', '{}')",
        (prompt_hash,),
    )


def insert_response(conn, input_hash="h1", attempt=1, prompt_hash="p1"):
    conn.execute(
        "INSERT INTO llm_triage_response (input_hash, attempt, model, prompt_hash,"
        " temperature, thinking_level, triage_input_json) VALUES (?, ?, 'm', ?, 0,"
        " 'LOW', '{}')",
        (input_hash, attempt, prompt_hash),
    )


def test_the_default_paths():
    assert config.DATABASE_PATH == "./data/database.sqlite"
    assert config.MIGRATIONS_DIR == "./migrations"


def test_the_first_migration_file_is_where_the_tables_come_from():
    assert [Path(p).name for p in triage_store.migration_files()][0] == FIRST_MIGRATION


def test_connect_creates_the_tables_at_the_latest_version():
    conn = triage_store.connect(":memory:")

    assert TABLES <= table_names(conn)
    assert triage_store.schema_version(conn) == latest_version()


def test_connect_creates_the_file_and_its_folder(tmp_path):
    path = tmp_path / "new_folder" / "database.sqlite"

    triage_store.connect(str(path)).close()

    assert path.exists()


def test_connecting_again_keeps_the_saved_replies(tmp_path):
    path = str(tmp_path / "database.sqlite")
    conn = triage_store.connect(path)
    insert_prompt(conn)
    insert_response(conn)
    conn.commit()
    conn.close()

    conn = triage_store.connect(path)

    assert conn.execute("SELECT COUNT(*) FROM llm_triage_response").fetchone()[0] == 1
    assert triage_store.schema_version(conn) == latest_version()


def test_response_columns_use_the_sdk_usage_metadata_names():
    conn = triage_store.connect(":memory:")

    assert {
        "prompt_token_count",
        "candidates_token_count",
        "thoughts_token_count",
        "cached_content_token_count",
        "tool_use_prompt_token_count",
        "total_token_count",
    } <= set(columns(conn, "llm_triage_response"))


def test_decision_columns_are_exactly_what_save_decision_writes():
    conn = triage_store.connect(":memory:")

    assert columns(conn, "triage_decision") == triage_store.DECISION_COLUMNS
    assert set(schema.TRIAGE_LABEL_FIELDNAMES) <= set(triage_store.DECISION_COLUMNS)


def test_response_columns_are_exactly_what_put_response_writes():
    conn = triage_store.connect(":memory:")

    assert set(columns(conn, "llm_triage_response")) == {
        *triage_store.RESPONSE_COLUMNS, "created_at"
    }


def test_a_response_needs_a_saved_prompt():
    conn = triage_store.connect(":memory:")

    with pytest.raises(sqlite3.IntegrityError):
        insert_response(conn, prompt_hash="never_saved")


def test_one_response_per_input_and_attempt_but_retries_are_kept():
    conn = triage_store.connect(":memory:")
    insert_prompt(conn)
    insert_response(conn, attempt=1)
    insert_response(conn, attempt=2)

    with pytest.raises(sqlite3.IntegrityError):
        insert_response(conn, attempt=1)




def test_a_later_migration_file_runs_once_and_keeps_existing_rows(
    tmp_path, migrations_dir
):
    path = str(tmp_path / "database.sqlite")
    conn = triage_store.connect(path, str(migrations_dir))
    insert_prompt(conn)
    insert_response(conn)
    conn.commit()
    conn.close()
    next_file = f"{latest_version() + 1:04d}_add_note.sql"
    (migrations_dir / next_file).write_text(
        "ALTER TABLE triage_decision ADD COLUMN note TEXT;"
    )

    conn = triage_store.connect(path, str(migrations_dir))

    assert "note" in columns(conn, "triage_decision")
    assert triage_store.schema_version(conn) == latest_version() + 1
    assert conn.execute("SELECT COUNT(*) FROM llm_triage_response").fetchone()[0] == 1
    conn.close()
    triage_store.connect(path, str(migrations_dir)).close()  # must not re-apply it


def test_a_failing_migration_file_changes_nothing_and_keeps_the_old_version(
    tmp_path, migrations_dir
):
    path = str(tmp_path / "database.sqlite")
    triage_store.connect(path, str(migrations_dir)).close()
    broken = migrations_dir / f"{latest_version() + 1:04d}_broken.sql"
    broken.write_text(
        "CREATE TABLE half_done (x TEXT); SELECT * FROM does_not_exist;"
    )

    with pytest.raises(sqlite3.Error):
        triage_store.connect(path, str(migrations_dir))

    broken.unlink()
    conn = triage_store.connect(path, str(migrations_dir))
    assert "half_done" not in table_names(conn)
    assert triage_store.schema_version(conn) == latest_version()


def test_a_database_from_newer_code_is_refused(tmp_path):
    path = str(tmp_path / "database.sqlite")
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {latest_version() + 1}")
    raw.close()

    with pytest.raises(triage_store.DatabaseTooNew):
        triage_store.connect(path)


@pytest.mark.parametrize(
    "extra",
    ["{gap}_gap.sql", "0001_repeat.sql", "2_short_number.sql", "{next} spaces.sql"],
)
def test_misnumbered_or_misnamed_migration_files_are_rejected(migrations_dir, extra):
    extra = extra.format(
        gap=f"{latest_version() + 2:04d}", next=f"{latest_version() + 1:04d}"
    )
    (migrations_dir / extra).write_text("SELECT 1;")

    with pytest.raises(ValueError):
        triage_store.migration_files(str(migrations_dir))


def test_files_that_are_not_sql_are_ignored(migrations_dir):
    (migrations_dir / "README.md").write_text("notes")

    assert len(triage_store.migration_files(str(migrations_dir))) == latest_version()


# --- hashing and saved replies ---------------------------------------------------

TRIAGE_INPUT = {
    "university": "Example College",
    "aliases": ["EC"],
    "url": "https://example.edu/clubs/tabletop",
    "title": "Tabletop Club | Example College",
    "domain_relation": "on_domain",
}
DETAILS = {
    "raw_response": '{"page_type": "other"}',
    "finish_reason": "STOP",
    "prompt_token_count": 120,
    "candidates_token_count": 30,
    "thoughts_token_count": 7,
    "cached_content_token_count": None,
    "tool_use_prompt_token_count": None,
    "total_token_count": 157,
}


def make_request(**overrides):
    return {**gemini_client_util.build_request(TRIAGE_INPUT), **overrides}


def test_the_same_request_has_the_same_hash_whatever_the_key_order():
    request = make_request()
    reordered = dict(reversed(list(request.items())))

    assert triage_store.input_hash(request) == triage_store.input_hash(reordered)


@pytest.mark.parametrize(
    "change",
    [
        {"model": "another-model"},
        {"temperature": 0.7},
        {"thinking_level": "HIGH"},
        {"system_instruction": "a different rubric"},
        {"response_json_schema": {"type": "object"}},
        {"contents": '{"title": "Chess Club"}'},
    ],
    ids=lambda change: next(iter(change)),
)
def test_anything_the_model_sees_changes_the_hash(change):
    assert triage_store.input_hash(make_request(**change)) != triage_store.input_hash(
        make_request()
    )


def test_prompt_hash_changes_with_the_prompt_or_schema_only():
    base = triage_store.prompt_hash(make_request())

    assert triage_store.prompt_hash(make_request(model="x", contents="{}")) == base
    assert triage_store.prompt_hash(make_request(system_instruction="new")) != base
    assert triage_store.prompt_hash(make_request(response_json_schema={})) != base


def test_a_saved_reply_comes_back_with_everything_that_was_saved():
    conn = triage_store.connect(":memory:")
    request = make_request()

    triage_store.put_response(conn, request, 1, DETAILS)
    saved = triage_store.get_response(conn, request, 1)

    assert saved["input_hash"] == triage_store.input_hash(request)
    assert saved["attempt"] == 1
    assert saved["model"] == request["model"]
    assert saved["temperature"] == request["temperature"]
    assert saved["thinking_level"] == request["thinking_level"]
    assert saved["triage_input_json"] == request["contents"]
    assert json.loads(saved["triage_input_json"]) == TRIAGE_INPUT
    assert saved["raw_response"] == DETAILS["raw_response"]
    assert saved["finish_reason"] == "STOP"
    for name in schema.TRIAGE_USAGE_FIELDNAMES:
        assert saved[name] == DETAILS[name]
    assert saved["cached_content_token_count"] is None


def test_the_prompt_is_stored_once_for_many_replies():
    conn = triage_store.connect(":memory:")
    for title in ("A", "B", "C"):
        request = make_request(contents=json.dumps({"title": title}))
        triage_store.put_response(conn, request, 1, DETAILS)

    assert conn.execute("SELECT COUNT(*) FROM llm_triage_prompt").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM llm_triage_response").fetchone()[0] == 3
    (system_prompt,) = tuple(conn.execute("SELECT system_prompt FROM llm_triage_prompt").fetchone())
    assert system_prompt == gemini_client_util.system_prompt()


def test_a_miss_is_none_and_attempts_are_separate():
    conn = triage_store.connect(":memory:")
    request = make_request()
    triage_store.put_response(conn, request, 1, DETAILS)

    assert triage_store.get_response(conn, request, 2) is None
    assert triage_store.get_response(conn, make_request(model="other"), 1) is None


def test_saving_again_keeps_the_first_reply():
    conn = triage_store.connect(":memory:")
    request = make_request()
    triage_store.put_response(conn, request, 1, DETAILS)

    triage_store.put_response(conn, request, 1, {**DETAILS, "raw_response": "changed"})

    assert triage_store.get_response(conn, request, 1)["raw_response"] == (
        DETAILS["raw_response"]
    )


def test_a_saved_reply_is_on_disk_after_put_without_an_explicit_commit(tmp_path):
    path = str(tmp_path / "database.sqlite")
    conn = triage_store.connect(path)
    triage_store.put_response(conn, make_request(), 1, DETAILS)

    other = triage_store.connect(path)  # a second connection sees it

    assert triage_store.get_response(other, make_request(), 1) is not None


# --- decisions and the paying run -------------------------------------------------------

NO_GIT = lambda: (None, None)  # noqa: E731


def add_result(conn, search_result_id=1):
    conn.execute("INSERT OR IGNORE INTO institutions (unitid, kept) VALUES (1, 1)")
    conn.execute(
        "INSERT INTO search_results (search_result_id, unitid, result_url)"
        " VALUES (?, 1, ?)",
        (search_result_id, f"https://example.edu/{search_result_id}"),
    )
    conn.commit()


def read_table(conn, table):
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]


def decision(conn, run_id, **overrides):
    values = dict(
        run_id=run_id, search_result_id=1, input_hash=None, attempt=None,
        labels=None, status=None, exclusion_reason=None,
    )
    values.update(overrides)
    triage_store.save_decision(conn, **values)


def labels(**overrides):
    values = dict.fromkeys(schema.TRIAGE_LABEL_FIELDNAMES, "")
    values.update(page_type="tabletop_club", institution="supported")
    values.update(overrides)
    return values


def test_put_response_stores_the_run_that_paid_for_the_reply():
    conn = triage_store.connect(":memory:")
    run_id = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    triage_store.put_response(conn, make_request(), 1, DETAILS, run_id=run_id)
    triage_store.put_response(conn, make_request(model="m2"), 1, DETAILS)

    assert [r["run_id"] for r in read_table(conn, "llm_triage_response")] == [
        run_id, None
    ]


def test_a_later_run_does_not_take_over_a_saved_reply():
    conn = triage_store.connect(":memory:")
    first = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)
    second = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    triage_store.put_response(conn, make_request(), 1, DETAILS, run_id=first)
    triage_store.put_response(conn, make_request(), 1, DETAILS, run_id=second)

    assert [r["run_id"] for r in read_table(conn, "llm_triage_response")] == [first]


def test_put_response_without_commit_is_rolled_back_with_the_callers_transaction():
    conn = triage_store.connect(":memory:")

    triage_store.put_response(conn, make_request(), 1, DETAILS, commit=False)
    conn.rollback()

    assert read_table(conn, "llm_triage_response") == []


def test_save_decision_writes_labels_reply_link_and_kept():
    conn = triage_store.connect(":memory:")
    add_result(conn)
    run_id = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)
    triage_store.put_response(conn, make_request(), 2, DETAILS, run_id=run_id)
    key = triage_store.input_hash(make_request())

    decision(
        conn, run_id, input_hash=key, attempt=2,
        labels=labels(page_type="other"), exclusion_reason="wrong_page_type",
    )

    (row,) = read_table(conn, "triage_decision")
    assert (row["run_id"], row["search_result_id"], row["input_hash"], row["attempt"]) == (
        run_id, 1, key, 2
    )
    assert (row["page_type"], row["title_evidence_for_page_type"]) == ("other", "")
    assert (row["status"], row["kept"], row["exclusion_reason"]) == (
        None, 0, "wrong_page_type"
    )


def test_a_failed_decision_is_kept_with_null_labels():
    conn = triage_store.connect(":memory:")
    add_result(conn)
    run_id = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    decision(conn, run_id, input_hash="never-answered", status="api_error")

    (row,) = read_table(conn, "triage_decision")
    assert {row[f] for f in schema.TRIAGE_LABEL_FIELDNAMES} == {None}
    assert (row["kept"], row["status"], row["attempt"]) == (1, "api_error", None)


@pytest.mark.parametrize(
    "bad", [{"status": "timeout"}, {"exclusion_reason": "discard_wrong_page_type"}]
)
def test_save_decision_refuses_values_not_in_schema(bad):
    conn = triage_store.connect(":memory:")
    add_result(conn)
    run_id = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    with pytest.raises(ValueError):
        decision(conn, run_id, **bad)

    assert read_table(conn, "triage_decision") == []


def test_a_decision_must_point_at_a_saved_reply_when_it_names_an_attempt():
    conn = triage_store.connect(":memory:")
    add_result(conn)
    run_id = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    with pytest.raises(sqlite3.IntegrityError):
        decision(conn, run_id, input_hash="missing", attempt=1, labels=labels())


def test_each_run_keeps_its_own_decision_for_a_result():
    conn = triage_store.connect(":memory:")
    add_result(conn)
    first = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)
    second = db.start_run(conn, "2b", {}, get_git_state=NO_GIT)

    decision(conn, first, labels=labels())
    decision(conn, second, status="cache_miss")

    assert [(r["run_id"], r["status"]) for r in read_table(conn, "triage_decision")] == [
        (first, None), (second, "cache_miss")
    ]
    with pytest.raises(sqlite3.IntegrityError):
        decision(conn, first, labels=labels())


def test_triage_status_and_reason_values_come_from_schema():
    assert schema.TRIAGE_STATUSES == ("api_error", "invalid_output", "cache_miss")
    assert schema.TRIAGE_EXCLUSION_REASONS == (
        "wrong_institution",
        "wrong_page_type",
        "wrong_institution_and_wrong_page_type",
        "unknown_institution",
        "unknown_institution_and_wrong_page_type",
    )


def test_compare_fields_skip_the_quotes():
    assert not [f for f in schema.TRIAGE_COMPARE_FIELDNAMES if "evidence" in f]


def test_the_run_id_is_not_part_of_the_reply_cache_key():
    request = make_request()

    assert "run_id" not in request
    assert triage_store.input_hash(request) == triage_store.input_hash(
        make_request()
    )


def test_upgrading_a_version_1_database_keeps_replies_and_ends_with_decisions(
    tmp_path, migrations_dir
):
    path = str(tmp_path / "database.sqlite")
    only_first = tmp_path / "first_only"
    only_first.mkdir()
    shutil.copy(migrations_dir / FIRST_MIGRATION, only_first)
    conn = triage_store.connect(path, str(only_first))
    insert_prompt(conn)
    insert_response(conn)
    conn.commit()
    assert triage_store.schema_version(conn) == 1
    conn.close()

    conn = triage_store.connect(path, str(migrations_dir))

    assert triage_store.schema_version(conn) == latest_version()
    assert conn.execute("SELECT COUNT(*) FROM llm_triage_response").fetchone()[0] == 1
    assert "triage_decision" in table_names(conn)
    assert not {"llm_triage_run", "llm_triage_result"} & table_names(conn)

"""Offline tests of compare_triage_runs.py. Builds Stage 2b runs and their
`triage_decision` rows in a temporary database; never calls Gemini."""

import sqlite3

import pytest

import compare_triage_runs as compare
import db as database
import gemini_client_util
import llm_triage
import schema
import triage_store

COMMIT = "abc1234567890"


def result(unitid=1, url="https://example.edu/a", **overrides):
    """One decision row; `decision` and `triage_status` are spelled as the
    report shows them and stored as `kept`/`exclusion_reason` and `status`."""
    values = dict.fromkeys(schema.TRIAGE_LABEL_FIELDNAMES)
    values.update(
        unitid=unitid, url=url, decision="keep", triage_status=None,
        page_type="tabletop_club", page_type_certainty="clear",
        institution="supported", institution_certainty="clear",
    )
    values.update(overrides)
    return values


def _result_id(conn, unitid, url):
    conn.execute("INSERT OR IGNORE INTO institutions (unitid, kept) VALUES (?, 1)", (unitid,))
    conn.execute(
        "INSERT OR IGNORE INTO search_results (unitid, result_url) VALUES (?, ?)",
        (unitid, url),
    )
    return conn.execute(
        "SELECT search_result_id FROM search_results WHERE unitid = ? AND result_url = ?",
        (unitid, url),
    ).fetchone()[0]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "database.sqlite")
    conn = database.connect(path)

    def save(results, note=None, git_dirty=False, cache_only=False, finished=True,
             args=None):
        run_id = database.start_run(
            conn, "2b", args or llm_triage.run_args(cache_only), note=note,
            get_git_state=lambda: (COMMIT, int(git_dirty)),
        )
        for r in results:
            kept = r["decision"] == schema.KEEP
            conn.execute(
                "INSERT INTO triage_decision (run_id, search_result_id, status, kept,"
                f" exclusion_reason, {', '.join(schema.TRIAGE_LABEL_FIELDNAMES)})"
                f" VALUES (?, ?, ?, ?, ?{', ?' * len(schema.TRIAGE_LABEL_FIELDNAMES)})",
                (
                    run_id, _result_id(conn, r["unitid"], r["url"]), r["triage_status"],
                    int(kept),
                    None if kept else r["decision"].removeprefix(schema.DISCARD_PREFIX),
                    *(r[f] for f in schema.TRIAGE_LABEL_FIELDNAMES),
                ),
            )
        conn.commit()
        if finished:
            database.finish_run(conn, run_id)
        return run_id

    yield conn, save, path
    conn.close()


def test_identical_runs_have_no_changes(db):
    conn, save, _ = db
    rows = [result(1), result(2)]
    a, b = save(rows), save(rows)

    c = compare.compare_runs(conn, a, b)

    assert (c.in_both, c.identical, c.changed) == (2, 2, [])
    assert c.only_in_a == c.only_in_b == []


def test_a_changed_decision_is_found_with_the_fields_that_differ(db):
    conn, save, _ = db
    a = save([result(1), result(2)])
    b = save([
        result(1),
        result(2, decision="discard_wrong_page_type", page_type="other"),
    ])

    c = compare.compare_runs(conn, a, b)

    assert (c.in_both, c.identical) == (2, 1)
    (unitid, url, differences), = c.changed
    assert unitid == 2
    assert differences == {
        "decision": ("keep", "discard_wrong_page_type"),
        "page_type": ("tabletop_club", "other"),
    }
    assert c.decision_moves == {("keep", "discard_wrong_page_type"): 1}


def test_rows_in_only_one_run_are_listed_separately(db):
    conn, save, _ = db
    a = save([result(1), result(2)])
    b = save([result(2), result(3)])

    c = compare.compare_runs(conn, a, b)

    assert c.only_in_a == [(1, "https://example.edu/a")]
    assert c.only_in_b == [(3, "https://example.edu/a")]
    assert (c.in_both, c.identical) == (1, 1)


def test_the_same_unitid_with_two_urls_is_two_rows(db):
    conn, save, _ = db
    rows = [result(1, "https://a"), result(1, "https://b")]
    a = save(rows)
    b = save([
        result(1, "https://a"),
        result(1, "https://b", decision="discard_wrong_institution"),
    ])

    c = compare.compare_runs(conn, a, b)

    assert [(u, url) for u, url, _ in c.changed] == [(1, "https://b")]


def test_null_and_a_value_are_a_difference_but_two_nulls_are_not(db):
    conn, save, _ = db
    labeled = result(1)
    failed = result(1, page_type=None, page_type_certainty=None, institution=None,
                    institution_certainty=None, triage_status="api_error")
    a, b, c_run = save([labeled]), save([failed]), save([failed])

    changed = compare.compare_runs(conn, a, b)
    same = compare.compare_runs(conn, b, c_run)

    assert changed.changed[0][2]["page_type"] == ("tabletop_club", None)
    assert changed.changed[0][2]["triage_status"] == (None, "api_error")
    assert same.changed == [] and same.identical == 1


def test_evidence_quotes_are_not_compared(db):
    conn, save, _ = db
    a = save([result(title_evidence_for_page_type="Tabletop")])
    b = save([result(title_evidence_for_page_type="Tabletop Club")])

    assert compare.compare_runs(conn, a, b).changed == []


def test_fields_limits_what_counts_as_a_change(db):
    conn, save, _ = db
    a = save([result(page_type="tabletop_club")])
    b = save([result(page_type="other")])

    only_decision = compare.compare_runs(conn, a, b, ["decision"])
    only_type = compare.compare_runs(conn, a, b, ["page_type"])

    assert only_decision.changed == [] and only_decision.identical == 1
    assert len(only_type.changed) == 1


def test_an_unknown_field_is_refused(db):
    conn, save, _ = db
    a, b = save([result()]), save([result()])

    with pytest.raises(ValueError, match="unitid"):
        compare.compare_runs(conn, a, b, ["unitid"])


def test_an_unknown_run_id_is_refused(db):
    conn, save, _ = db
    a = save([result()])

    with pytest.raises(compare.RunNotFound, match="no Stage 2b run 99"):
        compare.compare_runs(conn, a, 99)


def test_a_run_of_another_stage_is_not_a_triage_run(db):
    conn, save, _ = db
    a = save([result()])
    other = database.start_run(conn, "2a", {}, get_git_state=lambda: (None, None))

    with pytest.raises(compare.RunNotFound):
        compare.compare_runs(conn, a, other)


def test_an_unfinished_run_is_flagged_in_the_report_and_the_list(db):
    conn, save, _ = db
    a = save([result()])
    b = save([result()], finished=False)

    c = compare.compare_runs(conn, a, b)

    assert compare.unfinished_runs(c) == [b]
    assert f"warning: run {b} has no finished_at" in compare.format_report(c)
    assert f"run {a} has no finished_at" not in compare.format_report(c)
    assert "(not finished)" in compare.format_runs(compare.list_runs(conn))


def test_list_runs_shows_row_counts_and_the_note(db):
    conn, save, _ = db
    save([result(1), result(2)], note="baseline")
    save([result(1)], git_dirty=True, cache_only=True)

    runs = compare.list_runs(conn)
    text = compare.format_runs(runs)

    assert [r["result_rows"] for r in runs] == [2, 1]
    assert 'note: "baseline"' in text
    assert "uncommitted changes" in text and "cache-only" in text
    assert "2 rows" in text


def test_the_report_summarises_decision_moves_and_flags_a_different_prompt(db):
    conn, save, _ = db
    a = save([result(1)], note="before")
    other = dict(gemini_client_util.build_request({}), system_instruction="changed")
    b = save(
        [result(1, decision="discard_wrong_page_type")], note="after",
        args={**llm_triage.run_args(False), "prompt_hash": triage_store.prompt_hash(other)},
    )

    text = compare.format_report(compare.compare_runs(conn, a, b))

    assert "keep -> discard_wrong_page_type" in text
    assert "prompt or reply schema differs" in text
    assert 'note: "before"' in text and 'note: "after"' in text
    assert "changed:   1" in text


def test_the_report_limits_changed_rows_and_says_how_to_see_the_rest(db):
    conn, save, _ = db
    ids = range(5)
    a = save([result(i) for i in ids])
    b = save([result(i, decision="discard_wrong_institution") for i in ids])
    c = compare.compare_runs(conn, a, b)

    limited = compare.format_report(c, limit=2)
    everything = compare.format_report(c, limit=0)

    assert "Changed rows (2 of 5)" in limited and "3 more (use --limit 0)" in limited
    assert "Changed rows (5 of 5)" in everything and "more" not in everything


def test_main_lists_and_compares_and_exits_zero(db, capsys):
    conn, save, path = db
    a = save([result(1)])
    b = save([result(1, decision="discard_wrong_institution")])

    assert compare.main(["--list", "--database", path]) == 0
    assert "run 1" in capsys.readouterr().out
    assert compare.main(["--a", str(a), "--b", str(b), "--database", path]) == 0
    assert "keep -> discard_wrong_institution" in capsys.readouterr().out


def test_main_reports_errors_on_stderr_and_exits_one(db, capsys, tmp_path):
    _, save, path = db
    save([result()])

    assert compare.main(["--a", "1", "--b", "9", "--database", path]) == 1
    assert "no Stage 2b run 9" in capsys.readouterr().err
    missing = str(tmp_path / "nope.sqlite")
    assert compare.main(["--list", "--database", missing]) == 1
    assert "no database" in capsys.readouterr().err


def test_main_needs_both_runs_and_refuses_the_same_run_twice(db):
    _, save, path = db
    save([result()])

    for argv in (["--a", "1"], [], ["--a", "1", "--b", "1"]):
        with pytest.raises(SystemExit) as exit_info:
            compare.main([*argv, "--database", path])
        assert exit_info.value.code == 2


def test_a_missing_database_is_not_created(tmp_path):
    missing = tmp_path / "nope.sqlite"

    compare.main(["--list", "--database", str(missing)])

    assert not missing.exists()


def test_the_connection_is_read_only(db):
    _, _, path = db
    conn = compare.open_readonly(path)

    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM triage_decision")


def test_a_database_older_than_the_code_gives_a_clear_error(tmp_path, capsys):
    path = tmp_path / "old.sqlite"
    sqlite3.connect(path).close()

    assert compare.main(["--list", "--database", str(path)]) == 1
    assert "older than this code" in capsys.readouterr().err


def test_the_docstring_documents_every_option():
    doc = compare.__doc__

    for flag in ("--list", "--a", "--b", "--fields", "--limit", "--database"):
        assert flag in doc, flag
    for name in schema.TRIAGE_COMPARE_FIELDNAMES:
        assert name in doc, name

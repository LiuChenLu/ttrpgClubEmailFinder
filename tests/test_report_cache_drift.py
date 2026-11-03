"""Offline tests of report_cache_drift.py. Builds a small database with the real
migrations and real `triage_store`/`gemini_client_util` hashing, so the report
is checked against the hashes Stage 2b actually saves.
"""

import json
import sqlite3

import pytest

import db
import gemini_client_util
import report_cache_drift
import triage_store

DETAILS = {"raw_response": "{}", "finish_reason": "STOP"}


def triage_input(**overrides):
    return {
        "university": "Example College",
        "aliases": ["EC"],
        "url": "https://example.edu/clubs",
        "title": "Tabletop Club",
        "domain_relation": "on_domain",
        **overrides,
    }


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def save(conn, **overrides):
    request = gemini_client_util.build_request(triage_input(**overrides))
    triage_store.put_response(conn, request, 1, DETAILS)
    return triage_store.input_hash(request)


def test_text_that_needs_no_normalizing_is_unchanged(conn):
    save(conn)

    drift = report_cache_drift.find_drift(conn)

    assert (drift.total, drift.unchanged, drift.changed) == (1, 1, [])


def test_a_curly_quote_in_the_title_would_stop_matching(conn):
    old_hash = save(conn, title="Dungeon\u2019s Edge Club")

    drift = report_cache_drift.find_drift(conn)

    ((changed_hash, old, new),) = drift.changed
    assert changed_hash == old_hash
    assert old["title"] == "Dungeon\u2019s Edge Club"
    assert new["title"] == "Dungeon's Edge Club"


def test_the_university_name_and_aliases_are_normalized_too(conn):
    save(conn, university="St.\u00a0John\u2019s", aliases=["\u201cSJ\u201d"])

    ((_, _, new),) = report_cache_drift.find_drift(conn).changed

    assert new["university"] == "St. John's"
    assert new["aliases"] == ['"SJ"']


def test_a_url_with_unicode_is_not_rewritten(conn):
    save(conn, url="https://example.edu/it\u2019s")

    drift = report_cache_drift.find_drift(conn)

    assert (drift.unchanged, drift.changed) == (1, [])


def test_attempts_of_one_input_count_once(conn):
    request = gemini_client_util.build_request(triage_input())
    triage_store.put_response(conn, request, 1, DETAILS)
    triage_store.put_response(conn, request, 2, DETAILS)

    assert report_cache_drift.find_drift(conn).total == 1


def test_a_reply_whose_old_hash_does_not_recompute_is_unverifiable(conn):
    save(conn, title="Dungeon\u2019s Edge")
    conn.execute("UPDATE llm_triage_response SET temperature = 0.9")
    conn.commit()

    drift = report_cache_drift.find_drift(conn)

    assert (drift.unverifiable, drift.changed, drift.unchanged) == (1, [], 0)


def test_a_reply_with_unreadable_input_is_unverifiable(conn):
    save(conn)
    conn.execute("UPDATE llm_triage_response SET triage_input_json = 'not json'")
    conn.commit()

    assert report_cache_drift.find_drift(conn).unverifiable == 1


def test_the_report_lists_counts_and_the_changed_fields(conn):
    save(conn)
    save(conn, title="Dungeon\u2019s Edge")

    text = report_cache_drift.format_report(report_cache_drift.find_drift(conn), 10)

    assert "Saved replies (distinct input hashes): 2" in text
    assert "would stop matching:        1" in text
    assert "title: 'Dungeon\u2019s Edge' -> \"Dungeon's Edge\"" in text


def test_the_report_shows_at_most_the_requested_examples(conn):
    for n in range(3):
        save(conn, title=f"Club\u2019s {n}")

    text = report_cache_drift.format_report(report_cache_drift.find_drift(conn), 2)

    assert text.count("title:") == 2


def test_main_never_writes_to_the_database(tmp_path, capsys):
    path = str(tmp_path / "database.sqlite")
    connection = db.connect(path)
    save(connection, title="Dungeon\u2019s Edge")
    connection.close()
    before = (tmp_path / "database.sqlite").read_bytes()

    report_cache_drift.main(["--db", path])

    assert "would stop matching:        1" in capsys.readouterr().out
    assert (tmp_path / "database.sqlite").read_bytes() == before
    assert not (tmp_path / "backups").exists()


def test_main_refuses_a_missing_database_instead_of_creating_it(tmp_path):
    with pytest.raises(sqlite3.OperationalError):
        report_cache_drift.main(["--db", str(tmp_path / "nope.sqlite")])

    assert not (tmp_path / "nope.sqlite").exists()

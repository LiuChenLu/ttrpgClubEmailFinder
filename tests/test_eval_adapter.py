import csv
import json

import pytest

import db
import eval_adapter
import gemini_client_util
import llm_triage
import triage_store

FIELDS = [
    "id", "institution", "aliases", "title", "url", "institution_domain",
    "domain_relation",
]


def eval_row(id, institution="Example College", url="https://example.edu/tabletop", **kw):
    row = dict.fromkeys(FIELDS, "")
    row.update(
        id=id, institution=institution, title="Tabletop Club", url=url,
        institution_domain="example.edu", domain_relation="on_domain",
    )
    row.update(kw)
    return row


def write_eval(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return path


class Reply:
    text = json.dumps({
        "title_evidence_for_page_type": "Tabletop Club",
        "url_evidence_for_page_type": "tabletop",
        "page_type": "tabletop_club",
        "page_type_certainty": "clear",
        "title_evidence_for_institution": "Example College",
        "url_evidence_for_institution": "example.edu",
        "institution": "supported",
        "institution_certainty": "clear",
    })
    usage_metadata = type("Usage", (), {"total_token_count": 1})()


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def main_db(tmp_path):
    """A main database holding one institution and one paid reply for the eval
    row's request (attempt 1)."""
    path = str(tmp_path / "main.sqlite")
    main = db.connect(path)
    main.execute(
        "INSERT INTO institutions (unitid, institution_name, aliases,"
        " official_website, kept) VALUES (7, 'Example College', ?, 'example.edu', 1)",
        (json.dumps(["Example U"]),),
    )
    request = gemini_client_util.build_request(llm_triage.build_triage_input({
        "institution_name": "Example College", "aliases": json.dumps(["Example U"]),
        "official_website": "example.edu", "result_url": "https://example.edu/tabletop",
        "result_title": "Tabletop Club",
    }))
    run_id = db.start_run(main, "2b")
    triage_store.put_response(
        main, request, 1, gemini_client_util.response_details(Reply()), run_id=run_id
    )
    main.close()
    return path


def load(conn, tmp_path, rows, institutions_db="/nonexistent.sqlite"):
    return eval_adapter.adapt_eval_csv(
        write_eval(tmp_path / "eval.csv", rows), "unused", institutions_db, conn=conn
    )


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_creates_institutions_results_and_rule_decisions(conn, tmp_path, main_db):
    rows = [
        eval_row("C01"),
        eval_row("C02", institution="Other College", institution_domain="other.edu",
                 domain_relation="not_on_domain"),
    ]
    assert load(conn, tmp_path, rows, main_db) == 2
    inst = conn.execute(
        "SELECT unitid, institution_name, aliases, official_website, kept"
        " FROM institutions ORDER BY unitid DESC"
    ).fetchall()
    assert [tuple(r) for r in inst] == [
        (-1, "Example College", json.dumps(["Example U"]), "example.edu", 1),
        (-2, "Other College", "[]", "other.edu", 1),
    ]
    assert count(conn, "search") == 1
    results = conn.execute(
        "SELECT unitid, result_url, result_title, raw_content_status FROM search_results"
        " ORDER BY unitid DESC"
    ).fetchall()
    assert tuple(results[0]) == (-1, "https://example.edu/tabletop", "Tabletop Club", "missing")
    assert conn.execute(
        "SELECT count(*) FROM rule_kept WHERE unitid < 0"
    ).fetchone()[0] == 2


def test_eval_aliases_win_over_the_institutions_database(conn, tmp_path, main_db):
    load(conn, tmp_path, [eval_row("C01", aliases="A | B")], main_db)
    assert conn.execute("SELECT aliases FROM institutions").fetchone()[0] == json.dumps(["A", "B"])


def test_replies_copied_once_and_rerun_changes_nothing(conn, tmp_path, main_db):
    rows = [eval_row("C01")]
    load(conn, tmp_path, rows, main_db)
    assert count(conn, "llm_triage_response") == 1
    assert conn.execute("SELECT run_id FROM llm_triage_response").fetchone()[0] is None
    tables = ["institutions", "search", "search_results", "search_result_rule_decision",
              "llm_triage_response", "llm_triage_prompt", "run"]
    before = {t: count(conn, t) for t in tables}
    load(conn, tmp_path, rows, main_db)
    assert {t: count(conn, t) for t in tables} == before


def test_rerun_adds_only_new_rows(conn, tmp_path, main_db):
    load(conn, tmp_path, [eval_row("C01")], main_db)
    load(conn, tmp_path, [eval_row("C01"), eval_row("C03", url="https://example.edu/b")], main_db)
    assert count(conn, "institutions") == 1
    assert count(conn, "search_results") == 2
    assert count(conn, "search") == 1


def test_duplicate_institution_and_url_is_rejected(conn, tmp_path):
    rows = [eval_row("C01"), eval_row("C02")]
    with pytest.raises(ValueError, match="duplicate"):
        load(conn, tmp_path, rows)
    assert count(conn, "search_results") == 0


def test_same_url_for_two_institutions_is_allowed(conn, tmp_path):
    load(conn, tmp_path, [eval_row("C01"), eval_row("C02", institution="Other")])
    assert count(conn, "search_results") == 2


def test_triage_makes_no_call_for_a_copied_reply(conn, tmp_path, main_db):
    load(conn, tmp_path, [eval_row("C01")], main_db)
    calls = []
    run_id = db.start_run(conn, "2b")
    counts = llm_triage.run_stage(
        conn, run_id=run_id, unitids=None,
        send_request=lambda request: calls.append(request),
    )
    assert calls == []
    assert counts["saved"] == 1 and counts["called"] == 0
    assert conn.execute(
        "SELECT page_type FROM triage_decision_current"
    ).fetchone()[0] == "tabletop_club"


def test_domain_relation_mismatch_is_reported(conn, tmp_path, capsys):
    load(conn, tmp_path, [eval_row("C01", domain_relation="not_on_domain")])
    assert "['C01']" in capsys.readouterr().out

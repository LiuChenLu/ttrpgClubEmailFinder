import pytest

import db
import eval_scorer
import schema

LABELED = {
    "id": "X1", "institution": "Example College", "url": "https://example.edu/a",
    "title": "T", "case": "c", "notes": "", "label_confidence": "clear",
    "decision_confidence": "firm", "expected_page_type": "tabletop_club",
    "expected_institution": "supported", "expected_decision": "keep",
}

LABELS = dict(
    page_type="tabletop_club", institution="supported",
    page_type_certainty="clear", institution_certainty="clear",
    title_evidence_for_page_type="t", url_evidence_for_page_type="u",
    title_evidence_for_institution="t", url_evidence_for_institution="u",
)


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    for _ in range(3):
        connection.execute("INSERT INTO run (stage) VALUES ('2b')")
    yield connection
    connection.close()


def add_decision(conn, *, url="https://example.edu/a", kept=1, reason=None,
                 status=None, run_id=1, **labels):
    conn.execute(
        "INSERT OR IGNORE INTO institutions (unitid, institution_name, kept)"
        " VALUES (-1, 'Example College', 1)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO search (search_id, unitid, search_query, status)"
        " VALUES (1, -1, 'q', 'ok')"
    )
    conn.execute(
        "INSERT OR IGNORE INTO search_results (unitid, first_search_id, result_url)"
        " VALUES (-1, 1, ?)", (url,)
    )
    result_id = conn.execute(
        "SELECT search_result_id FROM search_results WHERE result_url = ?", (url,)
    ).fetchone()[0]
    values = {**({} if status else LABELS), **labels}
    conn.execute(
        "INSERT INTO triage_decision (run_id, search_result_id, status, kept,"
        " exclusion_reason, page_type, institution, page_type_certainty,"
        " institution_certainty, title_evidence_for_page_type,"
        " url_evidence_for_page_type, title_evidence_for_institution,"
        " url_evidence_for_institution) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, result_id, status, kept, reason, values.get("page_type"),
         values.get("institution"), values.get("page_type_certainty"),
         values.get("institution_certainty"), values.get("title_evidence_for_page_type"),
         values.get("url_evidence_for_page_type"),
         values.get("title_evidence_for_institution"),
         values.get("url_evidence_for_institution")),
    )
    conn.commit()


def flags(conn, **expected):
    wrong, _ = eval_scorer.score([{**LABELED, **expected}], eval_scorer.read_decisions(conn))
    return [w["flag"] for w in wrong]


def test_correct_row_is_not_wrong(conn):
    add_decision(conn)
    assert flags(conn) == []


def test_false_drop(conn):
    add_decision(conn, kept=0, reason=schema.TRIAGE_EXCLUSION_REASONS[0])
    assert flags(conn) == ["false_drop"]
    assert eval_scorer.read_decisions(conn)[0]["decision"].startswith("discard_")


def test_missed_drop(conn):
    add_decision(conn)
    assert flags(conn, expected_decision="discard_wrong_institution") == ["missed_drop"]


def test_label_only(conn):
    add_decision(conn, page_type="other")
    assert flags(conn) == ["label_only"]


def test_call_failed_blank_labels_kept(conn):
    add_decision(conn, status="api_error")
    row = eval_scorer.read_decisions(conn)[0]
    assert row["decision"] == "keep" and row["triage_status"] == "api_error"
    assert flags(conn) == ["call_failed"]


def test_success_has_blank_status_and_current_run_wins(conn):
    add_decision(conn, run_id=1, page_type="other")
    add_decision(conn, run_id=2)
    add_decision(conn, run_id=3, status="cache_miss")
    rows = eval_scorer.read_decisions(conn)
    assert len(rows) == 1 and rows[0]["triage_status"] == "" and rows[0]["page_type"] == "tabletop_club"

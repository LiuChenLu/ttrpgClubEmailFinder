import argparse
import json
from collections import Counter
from pathlib import Path

import pytest

import config
import db
import gemini_client_util
import llm_triage
import schema
import triage_store

SPEC_SCHEMA = Path(__file__).parent.parent / "specs/stage2b_llm_triage/schema.json"


def make_row(**overrides):
    """A `rule_kept` row joined to `institutions`, as `run_stage` reads it."""
    row = {
        "institution_name": "Example College",
        "aliases": json.dumps(["Example U", "EC"]),
        "official_website": "https://example.edu",
        "result_title": "Tabletop Club | Example College",
        "result_url": "https://example.edu/clubs/tabletop",
    }
    row.update(overrides)
    return row


def make_labels(**overrides):
    labels = {
        "title_evidence_for_page_type": "Tabletop Club",
        "url_evidence_for_page_type": "tabletop",
        "page_type": "tabletop_club",
        "page_type_certainty": "clear",
        "title_evidence_for_institution": "Example College",
        "url_evidence_for_institution": "example.edu",
        "institution": "supported",
        "institution_certainty": "clear",
    }
    labels.update(overrides)
    return labels


def fixed_labels(**overrides):
    """A label_result that returns the same labels for every row."""
    return lambda triage_input, attempt: make_labels(**overrides)


# --- schema and domain check --------------------------------------------------------


def test_schema_py_matches_the_spec_schema_json_in_field_order_and_enums():
    spec_schema = json.loads(SPEC_SCHEMA.read_text(encoding="utf-8"))

    assert list(spec_schema["properties"]) == schema.TRIAGE_LABEL_FIELDNAMES
    for name, allowed in schema.TRIAGE_ENUM_VALUES.items():
        assert list(allowed) == spec_schema["properties"][name]["enum"]


@pytest.mark.parametrize(
    "url, website",
    [
        ("https://example.edu/clubs", "https://example.edu"),
        ("example.edu", "https://example.edu"),
        ("https://www.example.edu/clubs", "example.edu"),
        ("https://EXAMPLE.edu./Clubs?x=1", "www.example.edu/"),
        ("https://example.edu:8443/clubs", "https://www.example.edu"),
        ("https://clubs.example.edu/tabletop", "https://www.example.edu/home"),
        ("https://example.edu/clubs", "https://sub.example.edu"),
        ("https://hartford.uconn.edu/", "https://www.uconn.edu"),
        ("https://www.qcc.cuny.edu/clubs", "https://www.bcc.cuny.edu/"),
    ],
)
def test_is_on_domain_true_for_the_websites_domain_or_a_subdomain(url, website):
    assert llm_triage.is_on_domain(url, website) is True


@pytest.mark.parametrize(
    "url, website",
    [
        ("https://notexample.edu/clubs", "https://example.edu"),
        ("https://example.edu.evil.com/", "https://example.edu"),
        ("https://other.edu/example.edu", "https://example.edu"),
        ("https://other.edu/?u=example.edu", "https://example.edu"),
        ("https://example.com/clubs", "https://example.edu"),
        ("https://192.168.0.1/clubs", "https://example.edu"),
        ("https://example.edu/clubs", "https://192.168.0.1"),
        ("", "https://example.edu"),
        ("https://example.edu/clubs", ""),
        ("https://example.edu/clubs", "not a url"),
        ("https://[bad/", "https://example.edu"),
    ],
)
def test_is_on_domain_false_for_other_hosts_ips_and_invalid_input(url, website):
    assert llm_triage.is_on_domain(url, website) is False


# --- preprocessing -----------------------------------------------------------------


def test_build_triage_input_sends_only_name_aliases_title_url_and_domain_relation():
    triage_input = llm_triage.build_triage_input(make_row())

    assert triage_input == {
        "university": "Example College",
        "aliases": ["Example U", "EC"],
        "url": "https://example.edu/clubs/tabletop",
        "title": "Tabletop Club | Example College",
        "domain_relation": "on_domain",
    }


def test_request_hash_parity_for_the_fixture_row():
    # Computed on the pre-SQLite code (dict-based `build_triage_input`). P3 turns
    # the fixture into a table row but must keep this hash, or every saved reply
    # stops matching. The hash covers the whole request (prompt, schema, model,
    # settings), so a deliberate change to those fails here too: that means every
    # saved reply would miss and cost quota to recreate. Don't just update the
    # hash to get green.
    request = gemini_client_util.build_request(
        llm_triage.build_triage_input(make_row())
    )

    assert triage_store.input_hash(request) == (
        "f3c8a81acb37914dc697250d9a0aa4127293179b619b09a30702ef39bbff62e4"
    )


def test_build_triage_input_handles_a_school_with_no_aliases():
    assert llm_triage.build_triage_input(make_row(aliases="[]"))["aliases"] == []
    assert llm_triage.build_triage_input(make_row(aliases=None))["aliases"] == []


# --- response checks -----------------------------------------------------------------


def test_validate_response_accepts_a_valid_response():
    assert llm_triage.validate_response(make_labels()) == make_labels()


@pytest.mark.parametrize(
    "response",
    [
        "not a dict",
        {},
        {**make_labels(), "extra": "x"},
        {k: v for k, v in make_labels().items() if k != "institution"},
        make_labels(page_type=None),
        make_labels(page_type="club"),
        make_labels(institution_certainty="certain"),
    ],
)
def test_validate_response_rejects_malformed_responses(response):
    with pytest.raises(llm_triage.InvalidResponse):
        llm_triage.validate_response(response)


def test_check_evidence_keeps_quotes_found_in_the_input_ignoring_case():
    triage_input = llm_triage.build_triage_input(make_row())
    labels = make_labels(title_evidence_for_page_type="tabletop club")

    assert llm_triage.check_evidence(labels, triage_input) == labels


@pytest.mark.parametrize(
    ("title", "evidence"),
    [
        (
            "Club ‘R’ and ’S’ use “T” and ”U”",
            "Club 'R' and 'S' use \"T\" and \"U\"",
        ),
        (
            "Club 'R' and 'S' use \"T\" and \"U\"",
            "Club ‘R’ and ’S’ use “T” and ”U”",
        ),
    ],
)
def test_check_evidence_normalizes_curly_quotes(title, evidence):
    triage_input = llm_triage.build_triage_input(make_row(result_title=title))
    labels = make_labels(
        title_evidence_for_page_type=evidence, title_evidence_for_institution=""
    )

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked["title_evidence_for_page_type"] == evidence
    assert checked["page_type_certainty"] == "clear"


@pytest.mark.parametrize(
    ("source", "source_text", "evidence"),
    [
        ("title", "Tabletop & Board Game Club", "Tabletop ＆ Board Game Club"),
        ("title", "Tabletop ＆ Board Game Club", "Tabletop & Board Game Club"),
        ("title", "Tabletop ﹠ Board Game Club", "Tabletop & Board Game Club"),
        ("title", "Tabletop & Board Game Club", "Tabletop ﹠ Board Game Club"),
        (
            "url",
            "https://example.edu/clubs/tabletop%26board-game",
            "tabletop&board-game",
        ),
        (
            "url",
            "https://example.edu/clubs/tabletop&board-game",
            "tabletop%26board-game",
        ),
    ],
)
def test_check_evidence_normalizes_ampersands(source, source_text, evidence):
    triage_input = llm_triage.build_triage_input(
        make_row(**{f"result_{source}": source_text})
    )
    evidence_field = f"{source}_evidence_for_page_type"
    labels = make_labels(
        **{evidence_field: evidence, "title_evidence_for_institution": ""}
    )

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked[evidence_field] == evidence
    assert checked["page_type_certainty"] == "clear"


def test_check_evidence_blanks_a_made_up_quote_and_makes_its_certainty_probable():
    triage_input = llm_triage.build_triage_input(make_row())
    labels = make_labels(
        url_evidence_for_page_type="chess-club", page_type_certainty="clear"
    )

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked["url_evidence_for_page_type"] == ""
    assert checked["page_type_certainty"] == "probable"
    assert checked["institution_certainty"] == "clear"


def test_check_evidence_does_not_accept_a_title_quote_that_is_only_in_the_url():
    triage_input = llm_triage.build_triage_input(make_row())
    labels = make_labels(title_evidence_for_institution="example.edu")

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked["title_evidence_for_institution"] == ""
    assert checked["institution_certainty"] == "probable"


def test_not_supported_without_passing_evidence_becomes_unknown():
    triage_input = llm_triage.build_triage_input(make_row())
    labels = make_labels(
        institution="not_supported",
        title_evidence_for_institution="Other University",
        url_evidence_for_institution="",
    )

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked["institution"] == "unknown"


def test_not_supported_with_one_passing_evidence_field_stays_not_supported():
    triage_input = llm_triage.build_triage_input(make_row())
    labels = make_labels(
        institution="not_supported",
        title_evidence_for_institution="Other University",
        url_evidence_for_institution="example.edu",
    )

    checked = llm_triage.check_evidence(labels, triage_input)

    assert checked["institution"] == "not_supported"


# --- post processing -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, None),
        ({"page_type": "other"}, "wrong_page_type"),
        ({"institution": "not_supported"}, "wrong_institution"),
        (
            {"page_type": "other", "institution": "not_supported"},
            "wrong_institution_and_wrong_page_type",
        ),
        ({"institution": "unknown"}, "unknown_institution"),
        (
            {"page_type": "other", "institution": "unknown"},
            "unknown_institution_and_wrong_page_type",
        ),
        ({"page_type": "unknown", "institution": "supported"}, None),
        ({"page_type": "conglomerate"}, None),
    ],
)
def test_drop_reason(overrides, expected):
    labels = make_labels(**overrides)

    assert llm_triage.drop_reason(labels) == expected
    assert llm_triage.should_drop(labels) is (expected is not None)


def test_every_drop_reason_is_a_listed_triage_discard_reason():
    reasons = {
        llm_triage.drop_reason(make_labels(page_type=p, institution=i))
        for p in ("other", "tabletop_club")
        for i in ("not_supported", "unknown", "supported")
    } - {None}

    assert reasons == set(schema.TRIAGE_EXCLUSION_REASONS)


# --- one row ----------------------------------------------------------------------------


def test_triage_row_sends_the_model_only_the_triage_input():
    sent = []

    def label_result(triage_input, attempt):
        sent.append(triage_input)
        return make_labels()

    llm_triage.triage_row(make_row(), label_result)

    assert sent == [llm_triage.build_triage_input(make_row())]


def test_triage_row_drops_with_a_bare_reason():
    result = llm_triage.triage_row(make_row(), fixed_labels(page_type="other"))

    assert (result["kept"], result["exclusion_reason"]) == (False, "wrong_page_type")
    assert result["page_type"] == "other"
    assert (result["status"], result["attempt"]) == ("", 1)


def test_api_error_keeps_the_row_with_blank_labels_and_does_not_retry():
    calls = []

    def label_result(triage_input, attempt):
        calls.append(triage_input)
        raise TimeoutError("boom")

    result = llm_triage.triage_row(make_row(), label_result)

    assert len(calls) == 1
    assert (result["kept"], result["exclusion_reason"]) == (True, None)
    assert result["status"] == "api_error"
    assert {result[f] for f in schema.TRIAGE_LABEL_FIELDNAMES} == {""}


def test_invalid_output_is_retried_once_then_kept_with_blank_labels():
    calls = []

    def label_result(triage_input, attempt):
        calls.append(triage_input)
        return {"page_type": "other"}

    result = llm_triage.triage_row(make_row(), label_result)

    assert len(calls) == 2
    assert result["kept"] is True
    assert result["status"] == "invalid_output"
    assert {result[f] for f in schema.TRIAGE_LABEL_FIELDNAMES} == {""}


def test_invalid_output_that_is_fixed_by_the_retry_is_labeled():
    responses = iter([{"page_type": "other"}, make_labels(page_type="other")])

    result = llm_triage.triage_row(
        make_row(), lambda triage_input, attempt: next(responses)
    )

    assert result["exclusion_reason"] == "wrong_page_type"
    assert (result["status"], result["attempt"]) == ("", 2)


# --- run_stage on the database ------------------------------------------------------------


class FakeResponse:
    def __init__(self, text, **usage):
        self.text = text
        self.usage_metadata = type("Usage", (), usage)()


class FakeModel:
    """A send_request that records its calls and answers from a script. A
    BaseException in the script (not caught as an API error) simulates a crash.
    """

    def __init__(self, *texts, cached_content_token_count=0):
        self.texts = list(texts)
        self.requests = []
        self.cached_content_token_count = cached_content_token_count

    def __call__(self, request):
        self.requests.append(request)
        text = self.texts.pop(0) if self.texts else json.dumps(make_labels())
        if isinstance(text, BaseException):
            raise text
        return FakeResponse(
            text,
            prompt_token_count=10,
            total_token_count=12,
            cached_content_token_count=self.cached_content_token_count,
        )


class Crash(BaseException):
    """Not an Exception, so label_with_retry doesn't turn it into api_error."""


NO_GIT = lambda: (None, None)  # noqa: E731 - keeps the tests off the real repo


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def add_result(conn, search_result_id, unitid=1, rule_kept=True, **overrides):
    """One institution (if new), search result and Stage 2a decision, built from
    `make_row(**overrides)`. A default URL the institution already has gets a
    suffix, so it stays unique per (unitid, result_url)."""
    row = make_row(**overrides)
    taken = conn.execute(
        "SELECT 1 FROM search_results WHERE unitid = ? AND result_url = ?",
        (unitid, row["result_url"]),
    ).fetchone()
    if taken and "result_url" not in overrides:
        row["result_url"] += f"/{search_result_id}"
    conn.execute(
        "INSERT OR IGNORE INTO institutions (unitid, institution_name, aliases,"
        " official_website, kept) VALUES (?, ?, ?, ?, 1)",
        (unitid, row["institution_name"], row["aliases"], row["official_website"]),
    )
    conn.execute(
        "INSERT OR IGNORE INTO search (search_id, unitid, search_query, status)"
        " VALUES (?, ?, 'q', 'ok')",
        (unitid, unitid),
    )
    conn.execute(
        "INSERT INTO search_results (search_result_id, unitid, first_search_id,"
        " result_url, result_title) VALUES (?, ?, ?, ?, ?)",
        (search_result_id, unitid, unitid, row["result_url"], row["result_title"]),
    )
    conn.execute(
        "INSERT INTO search_result_rule_decision (search_result_id, kept,"
        " exclusion_reason) VALUES (?, ?, ?)",
        (search_result_id, int(rule_kept), None if rule_kept else "pdf"),
    )
    conn.commit()


def triage(conn, send_request=None, cache_only=False, unitids=None):
    """One Stage 2b run; returns (run_id, counts)."""
    run_id = db.start_run(
        conn, "2b", llm_triage.run_args(cache_only), unitids=unitids,
        get_git_state=NO_GIT,
    )
    counts = llm_triage.run_stage(
        conn, run_id=run_id, unitids=unitids,
        send_request=send_request or FakeModel(), cache_only=cache_only,
    )
    db.finish_run(conn, run_id)
    return run_id, counts


def decisions(conn, run_id):
    return {
        r["search_result_id"]: dict(r)
        for r in conn.execute(
            "SELECT * FROM triage_decision WHERE run_id = ?", (run_id,)
        )
    }


def count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_run_stage_writes_one_decision_per_rule_kept_result(conn):
    add_result(conn, 1)
    add_result(conn, 2, result_title="Chess Club", result_url="https://example.edu/chess")
    add_result(conn, 3, rule_kept=False, result_url="https://example.edu/a.pdf")
    model = FakeModel(json.dumps(make_labels()), json.dumps(make_labels(page_type="other")))

    run_id, counts = triage(conn, model)

    rows = decisions(conn, run_id)
    assert sorted(rows) == [1, 2]  # 2a's discard is never sent
    assert (rows[1]["kept"], rows[1]["exclusion_reason"]) == (1, None)
    assert (rows[2]["kept"], rows[2]["exclusion_reason"]) == (0, "wrong_page_type")
    assert rows[1]["page_type"] == "tabletop_club" and rows[1]["status"] is None
    assert rows[1]["attempt"] == 1
    request = gemini_client_util.build_request(llm_triage.build_triage_input(make_row()))
    assert rows[1]["input_hash"] == triage_store.input_hash(request)
    assert (counts["kept"], counts["wrong_page_type"], counts["called"]) == (1, 1, 2)


def test_a_new_reply_is_saved_with_the_run_that_paid_for_it(conn):
    add_result(conn, 1)

    first, _ = triage(conn)
    triage(conn)

    assert [tuple(r) for r in conn.execute("SELECT run_id FROM llm_triage_response")] == [
        (first,)
    ]


def test_run_stage_honours_the_scope(conn):
    add_result(conn, 1, unitid=1)
    add_result(conn, 2, unitid=2, result_title="Chess Club")

    run_id, _ = triage(conn, unitids=[2])

    assert sorted(decisions(conn, run_id)) == [2]


def test_a_second_run_makes_zero_model_calls_and_gives_the_same_labels(conn):
    add_result(conn, 1)
    add_result(conn, 2, result_title="Chess Club")
    first_model, second_model = FakeModel(), FakeModel()

    a, _ = triage(conn, first_model)
    b, counts = triage(conn, second_model)

    assert len(first_model.requests) == 2
    assert second_model.requests == []
    assert counts["saved"] == 2
    strip = lambda rows: {k: {**v, "run_id": None} for k, v in rows.items()}  # noqa: E731
    assert strip(decisions(conn, a)) == strip(decisions(conn, b))


def test_two_unitids_with_the_same_model_input_share_one_call(conn):
    add_result(conn, 1, unitid=100)
    add_result(conn, 2, unitid=200)
    model = FakeModel()

    run_id, _ = triage(conn, model)

    assert len(model.requests) == 1
    rows = decisions(conn, run_id)
    assert rows[1]["input_hash"] == rows[2]["input_hash"]
    assert count(conn, "llm_triage_response") == 1


def test_a_changed_model_calls_the_model_again(conn, monkeypatch):
    add_result(conn, 1)
    triage(conn)
    monkeypatch.setattr(gemini_client_util, "TRIAGE_MODEL", "another-model")
    other_model = FakeModel()

    triage(conn, other_model)

    assert [r["model"] for r in other_model.requests] == ["another-model"]


def test_an_invalid_reply_and_its_retry_are_saved_and_replayed_for_free(conn):
    add_result(conn, 1)
    first_model = FakeModel('{"page_type": "other"}', json.dumps(make_labels()))

    triage(conn, first_model)
    second_model = FakeModel()
    run_id, _ = triage(conn, second_model)

    assert len(first_model.requests) == 2
    assert second_model.requests == []
    assert decisions(conn, run_id)[1]["attempt"] == 2
    attempts = conn.execute("SELECT attempt FROM llm_triage_response ORDER BY attempt")
    assert [tuple(r) for r in attempts] == [(1,), (2,)]


def test_an_api_error_is_kept_not_saved_and_retried_next_run(conn):
    add_result(conn, 1)

    failed, _ = triage(conn, FakeModel(TimeoutError("boom")))
    retry_model = FakeModel()
    retried, _ = triage(conn, retry_model)

    row = decisions(conn, failed)[1]
    assert (row["status"], row["kept"], row["attempt"], row["page_type"]) == (
        "api_error", 1, None, None
    )
    assert row["input_hash"] is not None
    assert len(retry_model.requests) == 1
    assert decisions(conn, retried)[1]["status"] is None


def test_the_label_rules_can_change_without_a_new_call(conn, monkeypatch):
    add_result(conn, 1)
    first, _ = triage(conn, FakeModel(json.dumps(make_labels(page_type="other"))))
    monkeypatch.setattr(llm_triage, "drop_reason", lambda labels: None)
    model = FakeModel()

    tuned, _ = triage(conn, model)

    assert model.requests == []
    assert decisions(conn, first)[1]["kept"] == 0
    assert (decisions(conn, tuned)[1]["kept"], decisions(conn, tuned)[1]["page_type"]) == (
        1, "other"
    )


def test_cache_only_miss_is_kept_as_cache_miss_and_makes_no_call(conn):
    add_result(conn, 1)
    triage(conn)
    add_result(conn, 2, result_title="Chess Club")
    model = FakeModel()

    run_id, counts = triage(conn, model, cache_only=True)

    assert model.requests == []
    rows = decisions(conn, run_id)
    assert (rows[1]["status"], rows[1]["page_type"]) == (None, "tabletop_club")
    assert (rows[2]["status"], rows[2]["kept"], rows[2]["page_type"]) == (
        "cache_miss", 1, None
    )
    assert rows[2]["input_hash"] is not None and rows[2]["attempt"] is None
    assert count(conn, "llm_triage_response") == 1
    assert counts["cache_miss"] == 1


def test_a_crash_after_k_replies_then_a_rerun_calls_only_for_the_rest(conn):
    for i in range(1, 6):
        add_result(conn, i, result_title=f"Club {i}", result_url=f"https://example.edu/{i}")
    crashing = FakeModel(*[json.dumps(make_labels())] * 3, Crash())

    with pytest.raises(Crash):
        triage(conn, crashing)

    assert count(conn, "llm_triage_response") == 3
    assert count(conn, "triage_decision") == 3
    rerun_model = FakeModel()
    run_id, counts = triage(conn, rerun_model)
    sent_titles = [json.loads(r["contents"])["title"] for r in rerun_model.requests]
    assert sent_titles == ["Club 4", "Club 5"]
    assert (counts["saved"], counts["called"]) == (3, 2)
    assert sorted(decisions(conn, run_id)) == [1, 2, 3, 4, 5]


def test_each_run_adds_decision_rows_and_keeps_earlier_runs(conn):
    add_result(conn, 1)
    add_result(conn, 2, result_title="Chess Club")
    first, _ = triage(conn)
    before = decisions(conn, first)

    second, _ = triage(conn, unitids=None)
    third, _ = triage(conn, unitids=[1])

    assert decisions(conn, first) == before
    assert count(conn, "triage_decision") == 2 + 2 + 2  # unitid 1 holds both results
    assert len({first, second, third}) == 3


def test_triage_decision_current_prefers_a_labeled_row_over_a_later_cache_miss(
    conn, monkeypatch
):
    add_result(conn, 1)
    labeled, _ = triage(conn, FakeModel(json.dumps(make_labels(page_type="other"))))
    monkeypatch.setattr(gemini_client_util, "TRIAGE_MODEL", "another-model")

    missed, _ = triage(conn, cache_only=True)  # the new model has no saved reply

    assert decisions(conn, missed)[1]["status"] == "cache_miss"
    (current,) = conn.execute("SELECT * FROM triage_decision_current").fetchall()
    assert (current["run_id"], current["page_type"], current["kept"]) == (
        labeled, "other", 0
    )


def test_triage_decision_current_takes_the_latest_labeled_run(conn, monkeypatch):
    add_result(conn, 1)
    triage(conn, FakeModel(json.dumps(make_labels(page_type="other"))))
    monkeypatch.setattr(gemini_client_util, "TRIAGE_MODEL", "another-model")

    later, _ = triage(conn)

    (current,) = conn.execute("SELECT * FROM triage_decision_current").fetchall()
    assert (current["run_id"], current["kept"]) == (later, 1)


def test_triage_decision_current_falls_back_to_the_latest_unlabeled_row(conn):
    add_result(conn, 1)
    triage(conn, FakeModel(TimeoutError("boom")))
    later, _ = triage(conn, cache_only=True)

    (current,) = conn.execute("SELECT * FROM triage_decision_current").fetchall()
    assert (current["run_id"], current["status"]) == (later, "cache_miss")


def test_candidate_drops_triage_dropped_rows_and_keeps_api_errors(conn):
    add_result(conn, 1)  # labeled and kept
    add_result(conn, 2, result_title="Chess Club")  # labeled other: dropped
    add_result(conn, 3, result_title="Board Game Night")  # api_error: kept
    add_result(conn, 4, rule_kept=False, result_title="PDF")  # 2a dropped
    add_result(conn, 5, unitid=2, result_title="Not triaged")  # out of scope below

    def send_request(request):
        title = json.loads(request["contents"])["title"]
        if title == "Board Game Night":
            raise TimeoutError("boom")
        page_type = "other" if title == "Chess Club" else "tabletop_club"
        return FakeResponse(json.dumps(make_labels(page_type=page_type)))

    triage(conn, send_request, unitids=[1])

    rows = conn.execute(
        "SELECT search_result_id, institution_name, aliases, official_website"
        " FROM candidate ORDER BY search_result_id"
    ).fetchall()
    assert [r["search_result_id"] for r in rows] == [1, 3]
    assert rows[0]["institution_name"] == "Example College"
    assert json.loads(rows[0]["aliases"]) == ["Example U", "EC"]


def test_the_cli_runs_stage_2b_as_its_own_run(tmp_path, capsys):
    path = str(tmp_path / "database.sqlite")
    setup = db.connect(path)
    add_result(setup, 1)
    setup.close()
    parser = argparse.ArgumentParser()
    llm_triage.add_run_arguments(parser)
    args = parser.parse_args(["--db", path, "--cache-only", "--note", "hi"])

    run_id = llm_triage.run_from_args(args, send_request=FakeModel())

    check = db.connect(path)
    run = check.execute("SELECT * FROM triage_run WHERE run_id = ?", (run_id,)).fetchone()
    assert (run["note"], run["cache_only"], run["model"]) == ("hi", 1, config.TRIAGE_MODEL)
    assert run["prompt_version"] == config.TRIAGE_PROMPT_VERSION
    assert run["finished_at"] is not None
    output = capsys.readouterr().out
    assert f"Stage 2b run {run_id}" in output
    assert "triage failed, kept (cache_miss): 1" in output


def test_the_summary_prints_reply_and_token_usage(conn, capsys):
    add_result(conn, 1)
    run_id, counts = triage(conn, FakeModel(cached_content_token_count=3))
    llm_triage.print_summary(run_id, counts)
    first_output = capsys.readouterr().out
    assert "model replies: 0 saved, 1 new calls" in first_output
    assert "token usage (new calls): 12 total, 3 cached-content" in first_output

    run_id, counts = triage(conn)
    llm_triage.print_summary(run_id, counts)

    second_output = capsys.readouterr().out
    assert "model replies: 1 saved, 0 new calls" in second_output
    assert "token usage (new calls): 0 total, 0 cached-content" in second_output


def test_summary_reports_unknown_institution_total_including_combined_reason(capsys):
    counts = Counter(
        {
            schema.REASON_UNKNOWN_INSTITUTION: 4,
            schema.REASON_UNKNOWN_INSTITUTION_AND_WRONG_PAGE_TYPE: 105,
        }
    )

    llm_triage.print_summary(23, counts)

    output = capsys.readouterr().out
    assert "  unknown_institution: 4\n" in output
    assert "  unknown_institution_and_wrong_page_type: 105\n" in output
    assert "  unknown_institution_total: 109\n" in output


def test_a_version_4_database_with_replies_migrates_with_every_row_intact(tmp_path):
    path = str(tmp_path / "database.sqlite")
    v4 = tmp_path / "migrations_4"
    v4.mkdir()
    for file in db.migration_files()[:4]:
        (v4 / Path(file).name).write_text(Path(file).read_text())
    old = db.connect(path, str(v4))
    old.execute(
        "INSERT INTO llm_triage_prompt (prompt_hash, system_prompt, response_schema)"
        " VALUES ('p', 'rubric', '{}')"
    )
    for attempt in (1, 2):
        old.execute(
            "INSERT INTO llm_triage_response (input_hash, attempt, model, prompt_hash,"
            " temperature, thinking_level, triage_input_json, raw_response,"
            " total_token_count) VALUES ('h', ?, 'm', 'p', 0, 'LOW', '{}', ?, ?)",
            (attempt, f"reply {attempt}", attempt),
        )
    old.commit()
    before = [tuple(r) for r in old.execute(
        "SELECT * FROM llm_triage_response ORDER BY attempt"
    )]
    old.close()

    new = db.connect(path)

    after = [tuple(r) for r in new.execute(
        "SELECT * FROM llm_triage_response ORDER BY attempt"
    )]
    assert [row[:-1] for row in after] == before  # every old column unchanged
    assert [row[-1] for row in after] == [None, None]  # the new run_id column
    tables = {r[0] for r in new.execute("SELECT name FROM sqlite_master")}
    assert {"triage_decision", "candidate", "triage_run"} <= tables
    assert not {"llm_triage_result", "llm_triage_run"} & tables
    assert db.schema_version(new) == len(db.migration_files())

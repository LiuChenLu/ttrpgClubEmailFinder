import json

import pytest

import db
import rule_based_filtering as filtering
import schema


@pytest.fixture
def keyword_lists():
    return filtering.KeywordLists(ttrpg=["tabletop"], club=["gaming club"])


def make_row(**overrides):
    row = {
        "result_title": "",
        "result_url": "https://example.edu/clubs",
        "result_snippet": "",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize(
    ("text", "keywords", "expected"),
    [
        ("Join the TABLETOP group", ["tabletop"], ["tabletop"]),
        ("Gaming club information", ["gaming club"], ["gaming club"]),
        ("no matching phrase", ["tabletop", "gaming club"], []),
        ("regex characters .* stay literal", [".*"], [".*"]),
    ],
)
def test_find_keywords_uses_case_insensitive_literal_substrings(
    text, keywords, expected
):
    assert filtering.find_keywords(text, keywords) == expected


@pytest.mark.parametrize(
    ("url", "expected_reason"),
    [
        ("https://example.edu/files/guide.PDF?download=1", "pdf"),
        ("https://example.edu/NEWS/club", "news"),
        ("https://example.edu/calendar/club", "event"),
        ("https://example.edu/calendar/2026/11", "event"),
        ("https://example.edu/shop/club", "storefronts"),
        (
            "https://www.sciencedaily.com/releases/2021/11/26/1126063326.htm",
            schema.REASON_DATE_IN_URL,
        ),
        (
            "https://www.sciencedaily.com/releases/2026/11/261126063326.htm",
            schema.REASON_DATE_IN_URL,
        ),
        ("https://example.edu/2021-11", schema.REASON_DATE_IN_URL),
        ("https://example.edu/2021_11", schema.REASON_DATE_IN_URL),
        ("https://example.edu/2021.11", schema.REASON_DATE_IN_URL),
        ("https://example.edu/202111", schema.REASON_DATE_IN_URL),
        ("https://example.edu/11/2021", schema.REASON_DATE_IN_URL),
        ("https://example.edu/11-2021", schema.REASON_DATE_IN_URL),
        ("https://example.edu/2030/12", schema.REASON_DATE_IN_URL),
        ("https://example.edu/2031/01", None),
        ("https://example.edu/2026/13", None),
        ("https://example.edu/1202611", None),
        ("https://example.edu/2026/clubs", None),
        ("https://example.xyz/2026/11", schema.REASON_NOT_ALLOWED_TLD),
        ("https://example.edu/clubs/tabletop", None),
        ("https://example.edu/not-a.pdf-page", None),
        ("https://amazon.ca", schema.REASON_NOT_ALLOWED_TLD),
        ("https://amazon.com", None),
        ("https://clubs.example.school", None),
        ("https://AMAZON.COM:443/clubs", None),
        ("https://example.com.ca/clubs", schema.REASON_NOT_ALLOWED_TLD),
        ("https://example.ca/path/example.com", schema.REASON_NOT_ALLOWED_TLD),
        ("https://example.ca/news", "news"),
        ("https://", schema.REASON_NOT_ALLOWED_TLD),
        ("https://[invalid", schema.REASON_NOT_ALLOWED_TLD),
        ("/clubs", schema.REASON_NOT_ALLOWED_TLD),
    ],
)
def test_url_filtering_reason(url, expected_reason):
    assert filtering.url_filtering_reason(url) == expected_reason


@pytest.mark.parametrize(
    "tld", ["com", "org", "edu", "us", "school", "education", "academy"]
)
def test_url_filtering_allows_each_configured_tld(tld):
    assert filtering.url_filtering_reason(f"https://clubs.example.{tld}/") is None


def test_keyword_hits_match_title_and_snippet_not_page_text(keyword_lists):
    row = make_row(
        result_title="Gaming Club",
        result_snippet="A tabletop group",
        result_raw_content="unrelated",
    )

    assert filtering.keyword_hits(row, keyword_lists.ttrpg, keyword_lists.club) == (
        ["gaming club"], ["tabletop"],
    )


def test_keyword_hits_accept_a_result_with_no_snippet(keyword_lists):
    row = make_row(result_title="Tabletop", result_snippet=None)

    assert filtering.keyword_hits(row, ["tabletop"], []) == ([], ["tabletop"])


@pytest.mark.parametrize(
    ("row", "club", "ttrpg", "expected_reason"),
    [
        (make_row(result_url="https://example.edu/file.pdf"), [], [], "pdf"),
        (make_row(result_url="https://example.edu/news"), ["x"], ["y"], "news"),
        (make_row(), [], [], schema.REASON_NO_KEYWORDS),
        (make_row(), ["gaming club"], [], None),
        (make_row(), [], ["tabletop"], None),
    ],
)
def test_discard_reason(row, club, ttrpg, expected_reason):
    assert filtering.discard_reason(row, club, ttrpg) == expected_reason


def test_apply_rules_returns_a_keep_with_keyword_evidence(keyword_lists):
    result = filtering.apply_rules(
        make_row(result_title="Tabletop gaming club"), keyword_lists
    )

    assert result == {
        "kept": 1,
        "exclusion_reason": None,
        "club_keywords_found": ["gaming club"],
        "ttrpg_keywords_found": ["tabletop"],
    }


def test_apply_rules_gives_a_bare_discard_reason(keyword_lists):
    result = filtering.apply_rules(make_row(result_title="Dining hall"), keyword_lists)

    assert result["kept"] == 0
    assert result["exclusion_reason"] == "snippets_has_no_club_or_ttrpg_keywords"


def test_every_reason_the_rules_can_give_is_allowed():
    assert schema.REASON_SENTINEL_ROW not in schema.RULE_EXCLUSION_REASONS
    for reason in (reason for reason, _ in filtering.URL_TERMS):
        assert reason in schema.RULE_EXCLUSION_REASONS
    assert schema.REASON_NOT_ALLOWED_TLD in schema.RULE_EXCLUSION_REASONS
    assert schema.REASON_DATE_IN_URL in schema.RULE_EXCLUSION_REASONS


def test_run_stage_counts_tld_filtered_results(conn, keyword_lists):
    conn.execute(
        "INSERT INTO search_results (search_result_id, unitid, first_search_id,"
        " result_url, result_title) VALUES (6, 1, 1, ?, 'Tabletop club')",
        ("https://amazon.ca",),
    )

    _, counts = run(conn, keyword_lists)

    assert counts[schema.REASON_NOT_ALLOWED_TLD] == 1
    assert decisions(conn)[6] == (0, schema.REASON_NOT_ALLOWED_TLD)


# --- run_stage ------------------------------------------------------------------


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    for unitid in (1, 2):
        connection.execute(
            "INSERT INTO institutions (unitid, institution_name, kept) VALUES (?, ?, 1)",
            (unitid, f"College {unitid}"),
        )
    connection.execute(
        "INSERT INTO search (search_id, unitid, search_query, status) VALUES (1, 1, 'q', 'ok')"
    )
    results = [
        (1, 1, "https://example.edu/a", "Tabletop gaming club"),
        (2, 1, "https://example.edu/files/guide.pdf", "Tabletop club"),
        (3, 1, "https://example.edu/news/club", "Tabletop club"),
        (4, 2, "https://example.edu/dining", "Dining hall"),
        (5, 2, "https://example.edu/b", "Dining hall"),
    ]
    for result_id, unitid, url, title in results:
        connection.execute(
            "INSERT INTO search_results (search_result_id, unitid, first_search_id,"
            " result_url, result_title) VALUES (?, ?, 1, ?, ?)",
            (result_id, unitid, url, title),
        )
    # Result 5 passes only through its snippet; result 1 has two snippets.
    connection.executemany(
        "INSERT INTO search_result_snippet VALUES (?, 1, ?)",
        [(1, "Join the group"), (5, "A tabletop night")],
    )
    yield connection
    connection.close()


def decisions(conn):
    return {
        r["search_result_id"]: (r["kept"], r["exclusion_reason"])
        for r in conn.execute("SELECT * FROM search_result_rule_decision")
    }


def run(conn, keyword_lists, unitids=None):
    run_id = db.start_run(conn, "2a", {}, unitids=unitids)
    return run_id, filtering.run_stage(
        conn, run_id=run_id, unitids=unitids, keyword_lists=keyword_lists
    )


def test_run_stage_applies_the_same_rules_to_table_rows(conn, keyword_lists):
    _, counts = run(conn, keyword_lists)

    assert decisions(conn) == {
        1: (1, None),
        2: (0, "pdf"),
        3: (0, "news"),
        4: (0, "snippets_has_no_club_or_ttrpg_keywords"),
        5: (1, None),
    }
    assert counts == {"kept": 2, "pdf": 1, "news": 1,
                      "snippets_has_no_club_or_ttrpg_keywords": 1}
    row = conn.execute(
        "SELECT club_keywords_found, ttrpg_keywords_found FROM"
        " search_result_rule_decision WHERE search_result_id = 1").fetchone()
    assert (json.loads(row[0]), json.loads(row[1])) == (["gaming club"], ["tabletop"])


def test_rule_kept_view_lists_the_kept_results_with_their_snippets(conn, keyword_lists):
    run(conn, keyword_lists)

    rows = conn.execute(
        "SELECT search_result_id, result_snippet FROM rule_kept ORDER BY 1").fetchall()
    assert [tuple(r) for r in rows] == [(1, "Join the group"), (5, "A tabletop night")]


def test_a_rerun_replaces_only_the_in_scope_decisions(conn, keyword_lists):
    run(conn, keyword_lists)
    first_run = conn.execute("SELECT max(run_id) FROM run").fetchone()[0]
    # A tighter keyword list now drops result 1, which is in scope; result 5 is not.
    stricter = filtering.KeywordLists(ttrpg=["nothing"], club=["nothing"])

    second_run, _ = run(conn, stricter, unitids=[1])

    assert decisions(conn)[1] == (0, "snippets_has_no_club_or_ttrpg_keywords")
    assert decisions(conn)[5] == (1, None)
    owners = {r[0]: r[1] for r in conn.execute(
        "SELECT search_result_id, run_id FROM search_result_rule_decision")}
    assert owners[1] == second_run and owners[5] == first_run
    assert conn.execute("SELECT count(*) FROM search_result_rule_decision").fetchone()[0] == 5


def test_a_rerun_with_no_change_leaves_one_row_per_result(conn, keyword_lists):
    run(conn, keyword_lists)
    run(conn, keyword_lists)

    assert len(decisions(conn)) == 5

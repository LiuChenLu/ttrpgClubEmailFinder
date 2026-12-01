import argparse

import db
import pytest
import render_candidates
from render_candidates import ContentSource, ExtractStatus, FetchAttempt, render_row


def filtered_row(decision="discard"):
    return {
        "decision": decision,
        "unitid": "1",
        "college_name": "Example College",
        "search_query": "tabletop club",
        "result_title": "Tabletop Club",
        "result_url": "https://clubs.example.org/tabletop",
        "result_snippet": "Join the club",
        "raw_content_status": "empty",
        "raw_content_length": "0",
        "result_raw_content": "",
    }


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    yield connection
    connection.close()


def add_run(conn, stage, unitids=None):
    return db.start_run(
        conn,
        stage,
        unitids=unitids,
        get_git_state=lambda: (None, None),
    )


def add_candidates(conn, candidates):
    unitids = sorted({candidate["unitid"] for candidate in candidates})
    for unitid in unitids:
        conn.execute(
            "INSERT INTO institutions (unitid, kept, institution_name)"
            " VALUES (?, 1, ?)",
            (unitid, f"College {unitid}"),
        )
    for candidate in candidates:
        conn.execute(
            "INSERT INTO search_results"
            " (search_result_id, unitid, result_url, result_title,"
            " raw_content_status, result_raw_content)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                candidate["id"],
                candidate["unitid"],
                candidate["url"],
                candidate.get("title", "Tabletop Club"),
                "succeeded" if candidate.get("content") else "empty",
                candidate.get("content"),
            ),
        )
    rule_run = add_run(conn, "2a", unitids)
    for candidate in candidates:
        conn.execute(
            "INSERT INTO search_result_rule_decision"
            " (search_result_id, run_id, kept) VALUES (?, ?, 1)",
            (candidate["id"], rule_run),
        )
    db.finish_run(conn, rule_run)


def add_triage_run(conn, candidates):
    unitids = sorted({candidate["unitid"] for candidate in candidates})
    run_id = add_run(conn, "2b", unitids)
    for candidate in candidates:
        conn.execute(
            "INSERT INTO triage_decision"
            " (run_id, search_result_id, page_type, kept) VALUES (?, ?, ?, 1)",
            (run_id, candidate["id"], "tabletop_club"),
        )
    db.finish_run(conn, run_id)
    return run_id


def add_stage3_run(conn, unitids=None):
    return add_run(conn, "3", unitids)


def test_discard_row_skips_extract():
    row = filtered_row()

    def fail_if_called(url):
        pytest.fail(f"discarded row must not call extract for {url}")

    result = render_row(row, fail_if_called)

    assert result["result_raw_content"] == ""
    assert result["extract_status"] == ""
    assert result["content_source"] == ""


def test_kept_blank_row_uses_extract_and_preserves_decision():
    row = filtered_row(decision="keep")
    result = render_row(
        row,
        lambda url: FetchAttempt(
            ExtractStatus.SUCCEEDED,
            "Contact tabletop@example.org",
        ),
    )

    assert result["decision"] == "keep"
    assert result["result_raw_content"] == "Contact tabletop@example.org"
    assert result["content_source"] == ContentSource.EXTRACT


def test_existing_search_text_is_kept_without_extract():
    row = filtered_row(decision="keep")
    row["result_raw_content"] = "A complete page already captured by search."

    def fail_if_called(url):
        pytest.fail(f"unexpected extract call for {url}")

    result = render_row(row, fail_if_called)

    assert result["result_raw_content"] == "A complete page already captured by search."
    assert result["content_source"] == ContentSource.SEARCH


def test_candidate_selection_uses_scope_all_or_latest_completed_triage_run(conn):
    candidates = [
        {"id": 1, "unitid": 10, "url": "https://a.example.org"},
        {"id": 2, "unitid": 20, "url": "https://b.example.org"},
    ]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates[:1])
    latest_run_id = add_triage_run(conn, candidates[1:])

    assert [
        r["search_result_id"]
        for r in render_candidates._candidate_rows(conn, [10])
    ] == [1]
    assert [
        r["search_result_id"]
        for r in render_candidates._candidate_rows(
            conn,
            None,
            all_candidates=True,
        )
    ] == [1, 2]
    assert [
        r["search_result_id"]
        for r in render_candidates._candidate_rows(conn, None)
    ] == [2]
    assert render_candidates._latest_completed_triage_run(conn) == latest_run_id


def test_default_selection_ignores_an_unfinished_triage_run(conn):
    candidates = [{"id": 1, "unitid": 10, "url": "https://a.example.org"}]
    add_candidates(conn, candidates)
    completed_run_id = add_triage_run(conn, candidates)
    add_run(conn, "2b", [10])

    assert render_candidates._latest_completed_triage_run(conn) == completed_run_id
    assert [
        r["search_result_id"]
        for r in render_candidates._candidate_rows(conn, None)
    ] == [1]


def test_render_stage_persists_content_and_successful_extract_cache(conn):
    candidates = [{"id": 1, "unitid": 10, "url": "https://a.example.org"}]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10])
    calls = []

    def extract(url):
        calls.append(url)
        return FetchAttempt(
            ExtractStatus.SUCCEEDED,
            "Contact tabletop@example.org",
        )

    counts = render_candidates.run_stage(
        conn,
        run_id=run_id,
        unitids=[10],
        extract=extract,
    )

    assert counts["rendered"] == 1
    assert calls == ["https://a.example.org"]
    rendered = conn.execute(
        "SELECT content_source, page_fetch_id FROM rendered_search_result"
    ).fetchone()
    assert rendered["content_source"] == ContentSource.EXTRACT
    assert conn.execute(
        "SELECT content FROM search_result_content WHERE search_result_id = 1"
    ).fetchone()["content"] == "Contact tabletop@example.org"

    rerun_id = add_stage3_run(conn, [10])
    rerun = render_candidates.run_stage(
        conn,
        run_id=rerun_id,
        unitids=[10],
        extract=extract,
    )
    assert rerun["rendered"] == 0
    assert len(calls) == 1


def test_successful_fetch_is_shared_for_same_url_across_unitids(conn):
    candidates = [
        {"id": 1, "unitid": 10, "url": "https://shared.example.org"},
        {"id": 2, "unitid": 20, "url": "https://shared.example.org"},
    ]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10, 20])
    calls = []

    def extract(url):
        calls.append(url)
        return FetchAttempt(ExtractStatus.SUCCEEDED, "Shared page text")

    counts = render_candidates.run_stage(
        conn,
        run_id=run_id,
        unitids=[10, 20],
        extract=extract,
    )

    assert counts["rendered"] == 2
    assert calls == ["https://shared.example.org"]
    assert conn.execute(
        "SELECT COUNT(DISTINCT page_fetch_id) FROM rendered_search_result"
    ).fetchone()[0] == 1


def test_extract_failures_are_recorded_and_retried(conn, monkeypatch):
    candidates = [{"id": 1, "unitid": 10, "url": "https://a.example.org"}]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10])
    attempts = iter(
        [
            FetchAttempt(ExtractStatus.FAILED_EXCEPTION, "", error="temporary"),
            FetchAttempt(ExtractStatus.SUCCEEDED, "Recovered page"),
        ]
    )
    sleep_calls = []
    monkeypatch.setattr(
        render_candidates.time,
        "sleep",
        lambda seconds: sleep_calls.append(seconds),
    )

    counts = render_candidates.run_stage(
        conn,
        run_id=run_id,
        unitids=[10],
        extract=lambda url: next(attempts),
    )

    fetches = conn.execute(
        "SELECT status, error FROM page_fetch ORDER BY page_fetch_id"
    ).fetchall()
    assert counts["extract_calls"] == 2
    assert [row["status"] for row in fetches] == [
        ExtractStatus.FAILED_EXCEPTION,
        ExtractStatus.SUCCEEDED,
    ]
    assert fetches[0]["error"] == "temporary"
    assert conn.execute(
        "SELECT content_source FROM rendered_search_result"
    ).fetchone()["content_source"] == ContentSource.EXTRACT
    assert sleep_calls == [render_candidates.EXTRACT_RETRY_SLEEP_S]


def test_empty_extract_is_persisted_as_none(conn):
    candidates = [{"id": 1, "unitid": 10, "url": "https://a.example.org"}]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10])

    counts = render_candidates.run_stage(
        conn,
        run_id=run_id,
        unitids=[10],
        extract=lambda url: FetchAttempt(ExtractStatus.SUCCEEDED_EMPTY, ""),
    )

    assert counts[ContentSource.NONE] == 1
    assert tuple(
        conn.execute(
            "SELECT content_source, page_fetch_id FROM rendered_search_result"
        ).fetchone()
    ) == (ContentSource.NONE, None)
    assert conn.execute(
        "SELECT content FROM search_result_content WHERE search_result_id = 1"
    ).fetchone()["content"] is None
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT method, status FROM page_fetch ORDER BY page_fetch_id"
        ).fetchall()
    ] == [("tavily_extract", "succeeded_empty")]


def test_failed_extract_reuses_no_success_and_leaves_candidate_unfinished(conn):
    candidates = [{"id": 1, "unitid": 10, "url": "https://a.example.org"}]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10])

    counts = render_candidates.run_stage(
        conn,
        run_id=run_id,
        unitids=[10],
        extract=lambda url: FetchAttempt(
            ExtractStatus.FAILED_EXCEPTION,
            "",
            error="temporary",
        ),
    )

    assert counts[ContentSource.NONE] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM rendered_search_result"
    ).fetchone()[0] == 1
    rerun_id = add_stage3_run(conn, [10])
    rerun = render_candidates.run_stage(
        conn,
        run_id=rerun_id,
        unitids=[10],
        extract=lambda url: FetchAttempt(
            ExtractStatus.FAILED_EXCEPTION,
            "",
            error="temporary",
        ),
    )
    assert rerun["rendered"] == 0


def test_cached_extractor_is_independently_testable(conn):
    conn.execute(
        "INSERT INTO institutions (unitid, kept, institution_name)"
        " VALUES (10, 1, 'Test College')"
    )
    run_id = add_stage3_run(conn, [10])
    attempts = iter(
        [
            FetchAttempt(ExtractStatus.FAILED_PER_URL, "", error="retry"),
            FetchAttempt(ExtractStatus.SUCCEEDED, "Recovered"),
        ]
    )
    extractor = render_candidates._CachedExtractor(
        conn,
        run_id=run_id,
        extract=lambda url: next(attempts),
    )

    result = extractor.extract("https://a.example.org")

    assert result.status == ExtractStatus.SUCCEEDED
    assert result.text == "Recovered"
    assert extractor.extract_calls == 2
    assert extractor.last_fetch_id is not None


def test_extract_credit_estimate_counts_unique_uncached_blank_urls(conn):
    candidates = [
        {"id": 1, "unitid": 10, "url": "https://shared.example.org"},
        {"id": 2, "unitid": 20, "url": "https://shared.example.org"},
        {"id": 3, "unitid": 20, "url": "https://cached.example.org"},
    ]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates)
    run_id = add_stage3_run(conn, [10, 20])
    render_candidates._save_fetch(
        conn,
        run_id=run_id,
        url="https://cached.example.org",
        method="tavily_extract",
        status=ExtractStatus.SUCCEEDED,
        content="cached",
    )

    assert render_candidates.estimate_extract_credits(
        conn,
        [10, 20],
    ) == (1, 1)


def test_cli_uses_shared_database_and_unitid_flags(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        render_candidates,
        "run_from_args",
        lambda args: captured.update(vars(args)),
    )

    render_candidates.main(
        ["--db", "test.sqlite", "--unitids-file", "schools.txt", "--yes"]
    )

    assert captured["database_path"] == "test.sqlite"
    assert captured["unitids_file"] == "schools.txt"
    assert captured["assume_yes"] is True
    assert captured["all"] is False


def test_main_records_only_the_latest_completed_run_by_default(
    tmp_path,
    monkeypatch,
):
    database_path = tmp_path / "candidates.sqlite"
    conn = db.connect(str(database_path))
    candidates = [
        {
            "id": 1,
            "unitid": 10,
            "url": "https://old.example.org",
            "content": "Old page content.",
        },
        {
            "id": 2,
            "unitid": 20,
            "url": "https://latest.example.org",
            "content": "Latest page content.",
        },
    ]
    add_candidates(conn, candidates)
    add_triage_run(conn, candidates[:1])
    latest_run_id = add_triage_run(conn, candidates[1:])
    conn.close()

    render_candidates.main(["--db", str(database_path)])

    conn = db.connect(str(database_path))
    try:
        rendered = conn.execute(
            "SELECT search_result_id, run_id FROM rendered_search_result"
        ).fetchall()
        stage3_run = conn.execute(
            "SELECT args_json FROM run WHERE stage = '3'"
        ).fetchone()
    finally:
        conn.close()
    assert [row["search_result_id"] for row in rendered] == [2]
    assert stage3_run["args_json"] == (
        f'{{"all": false, "source_run_id": {latest_run_id}}}'
    )


def test_run_stage_rejects_all_with_an_explicit_scope(conn):
    with pytest.raises(ValueError, match="cannot be combined"):
        render_candidates._candidate_rows(
            conn,
            [10],
            all_candidates=True,
        )


def test_run_from_args_rejects_all_with_a_unitid_scope():
    with pytest.raises(SystemExit, match="cannot be combined"):
        render_candidates.run_from_args(
            argparse.Namespace(
                database_path=":memory:",
                note=None,
                unitids="10",
                unitids_file=None,
                all=True,
                assume_yes=False,
            )
        )

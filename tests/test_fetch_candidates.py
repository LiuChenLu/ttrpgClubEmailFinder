"""Offline tests of Stage 1 on the database: an injected fake `search` and an
in-memory database. Nothing here reaches Tavily."""

import json

import pytest

import db
import fetch_candidates as fc

TEMPLATES = ["{name} club", "{name} tabletop"]


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    for unitid, name, kept in ((1, "Alpha College", 1), (2, "Beta College", 1),
                               (3, "Gamma College", 0)):
        connection.execute(
            "INSERT INTO institutions (unitid, institution_name, kept) VALUES (?, ?, ?)",
            (unitid, name, kept),
        )
    yield connection
    connection.close()


class FakeSearch:
    """Answers from `replies` by query; a query not in it returns no hits.
    `fail_on` is the 1-based call number that raises."""

    def __init__(self, replies=None, fail_on=None):
        self.replies = replies or {}
        self.fail_on = fail_on
        self.queries = []

    def __call__(self, *, query, **params):
        self.queries.append(query)
        if self.fail_on == len(self.queries):
            raise RuntimeError("429 usage limit")
        return self.replies.get(query, {"results": []})


def hit(url, title="Title", content="snip", raw="page text " * 5, score=0.5):
    return {"url": url, "title": title, "content": content,
            "raw_content": raw, "score": score}


def run(conn, search, unitids=None, **kw):
    run_id = db.start_run(conn, "1", {}, unitids=unitids)
    counts = fc.run_stage(
        conn, run_id=run_id, unitids=unitids, templates=TEMPLATES,
        excluded_domains=["reddit.com"], search=search, **kw,
    )
    return run_id, counts


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_default_scope_is_every_kept_institution(conn):
    search = FakeSearch()
    run(conn, search)

    assert sorted(search.queries) == sorted(
        [t.format(name=n) for t in TEMPLATES for n in ("Alpha College", "Beta College")]
    )


def test_a_cache_hit_makes_no_call(conn):
    run(conn, FakeSearch())
    second = FakeSearch()

    _, counts = run(conn, second)

    assert second.queries == []
    assert counts == {"searched": 0, "cached": 4, "errors": 0}


def test_refresh_ignores_the_cache(conn):
    run(conn, FakeSearch(), unitids=[1])
    again = FakeSearch()

    run(conn, again, unitids=[1], refresh=True)

    assert len(again.queries) == 2


def test_a_crash_then_a_rerun_repeats_none_of_the_earlier_calls(conn):
    crashing = FakeSearch(fail_on=3)

    def boom(**kw):
        try:
            return crashing(**kw)
        except RuntimeError:
            raise KeyboardInterrupt  # not an Exception: nothing catches it

    with pytest.raises(KeyboardInterrupt):
        run(conn, boom)
    assert crashing.queries == [
        "Alpha College club", "Alpha College tabletop", "Beta College club",
    ]
    assert count(conn, "search") == 2  # calls 1 and 2 were committed

    rerun = FakeSearch()
    run(conn, rerun)

    assert rerun.queries == ["Beta College club", "Beta College tabletop"]


def test_an_error_is_stored_and_retried(conn):
    run(conn, FakeSearch(fail_on=1), unitids=[1])

    row = conn.execute("SELECT status, error, raw_response FROM search"
                       " WHERE search_query = 'Alpha College club'").fetchone()
    assert tuple(row) == ("error", "429 usage limit", None)

    retry = FakeSearch()
    _, counts = run(conn, retry, unitids=[1])

    assert retry.queries == ["Alpha College club"]  # the other query was cached
    assert counts["searched"] == 1
    assert count(conn, "search") == 3


def test_no_results_is_a_status_and_is_cached(conn):
    run(conn, FakeSearch({"Alpha College club": {"results": [{"title": "no url"}]}}),
        unitids=[1])

    statuses = {r[0]: r[1] for r in conn.execute(
        "SELECT search_query, status FROM search")}
    assert statuses == {"Alpha College club": "no_results",
                        "Alpha College tabletop": "no_results"}
    assert count(conn, "search_results") == 0
    again = FakeSearch()
    run(conn, again, unitids=[1])
    assert again.queries == []


def test_one_url_from_two_queries_keeps_the_first_title_and_two_snippets(conn):
    search = FakeSearch({
        "Alpha College club": {"results": [hit("https://a.edu/x", "First", "snip one", score=0.9)]},
        "Alpha College tabletop": {"results": [hit("https://a.edu/x", "Second", "snip two", score=0.1)]},
    })
    run(conn, search, unitids=[1])

    rows = conn.execute("SELECT result_title, result_score FROM search_results").fetchall()
    assert [tuple(r) for r in rows] == [("First", 0.9)]
    snippets = conn.execute("SELECT snippet FROM search_result_snippet").fetchall()
    assert sorted(r[0] for r in snippets) == ["snip one", "snip two"]


def test_text_is_normalized_and_the_raw_response_is_kept(conn):
    reply = {"results": [hit(" https://a.edu/x ", "Dungeon’s Club", "a“b”",
                             raw="Line\r\ntwo " * 5)]}
    run(conn, FakeSearch({"Alpha College club": reply}), unitids=[1])

    row = conn.execute("SELECT result_url, result_title, raw_content_status,"
                       " result_raw_content FROM search_results").fetchone()
    assert row["result_url"] == "https://a.edu/x"
    assert row["result_title"] == "Dungeon's Club"
    assert row["raw_content_status"] == "succeeded"
    assert "\r" not in row["result_raw_content"]
    assert conn.execute("SELECT snippet FROM search_result_snippet").fetchone()[0] == 'a"b"'
    stored = conn.execute("SELECT raw_response FROM search"
                          " WHERE search_query = 'Alpha College club'").fetchone()[0]
    assert json.loads(stored) == reply  # untouched: the curly quote is still there


@pytest.mark.parametrize(("raw", "status", "text"), [
    ("  \n", "empty", None), (None, "missing", None), ("real text", "succeeded", "real text"),
])
def test_raw_content_status(conn, raw, status, text):
    reply = {"results": [hit("https://a.edu/x", raw=raw)]}
    run(conn, FakeSearch({"Alpha College club": reply}), unitids=[1])

    row = conn.execute("SELECT raw_content_status, result_raw_content FROM search_results").fetchone()
    assert tuple(row) == (status, text)


def test_params_are_stored_with_each_search(conn):
    run(conn, FakeSearch(), unitids=[1])

    params = json.loads(conn.execute("SELECT params_json FROM search").fetchone()[0])
    assert params["exclude_domains"] == ["reddit.com"]
    assert params["search_depth"] == fc.SEARCH_DEPTH


def test_the_credit_estimate_skips_cached_searches(conn):
    assert fc.estimate_search_credits(conn, None, TEMPLATES) == (4, 8)
    run(conn, FakeSearch(), unitids=[1])

    assert fc.estimate_search_credits(conn, None, TEMPLATES) == (2, 4)
    assert fc.estimate_search_credits(conn, None, TEMPLATES, refresh=True) == (4, 8)


def test_a_fact_table_delete_is_refused(conn):
    run(conn, FakeSearch({"Alpha College club": {"results": [hit("https://a.edu/x")]}}),
        unitids=[1])

    for table in ("search", "search_results", "search_result_snippet"):
        with pytest.raises(Exception, match="costs money to recreate"):
            conn.execute(f"DELETE FROM {table}")


# --- the CLI and its refusals ---------------------------------------------------


@pytest.fixture
def no_tavily(monkeypatch):
    """Any attempt to build the Tavily client fails the test."""
    import tavily_client_util

    def fail():
        pytest.fail("a refused run must not reach Tavily")

    monkeypatch.setattr(tavily_client_util, "tavily", fail)


def test_cli_refuses_when_no_institutions_are_kept(tmp_path, no_tavily):
    path = str(tmp_path / "empty.sqlite")

    with pytest.raises(SystemExit, match="build_institution_dataset.py"):
        fc.main(["--db", path])


def test_cli_refuses_a_run_over_the_credit_cap_without_yes(tmp_path, monkeypatch, no_tavily):
    path = str(tmp_path / "db.sqlite")
    connection = db.connect(path)
    for i in range(60):
        connection.execute(
            "INSERT INTO institutions (unitid, institution_name, kept) VALUES (?, ?, 1)",
            (i, f"College {i}"),
        )
    connection.commit()
    connection.close()
    monkeypatch.setattr(fc, "load_query_templates", lambda _: ["{name} club"])
    monkeypatch.setattr(fc, "load_word_list", lambda _: [])

    with pytest.raises(SystemExit, match="--yes"):
        fc.main(["--db", path])

    connection = db.connect(path)
    assert count(connection, "run") == 0  # the refusal wrote nothing
    connection.close()


def test_cli_rejects_an_unknown_unitid(tmp_path, no_tavily):
    path = str(tmp_path / "db.sqlite")
    connection = db.connect(path)
    connection.execute("INSERT INTO institutions (unitid, kept) VALUES (1, 1)")
    connection.commit()
    connection.close()

    with pytest.raises(SystemExit, match="unknown unitids"):
        fc.main(["--db", path, "--unitids", "99"])


def test_two_hits_of_one_reply_with_the_same_url_keep_both_snippets(conn):
    reply = {"results": [hit("https://a.edu/x", content="first"),
                         hit(" https://a.edu/x ", content="second")]}
    run(conn, FakeSearch({"Alpha College club": reply}), unitids=[1])

    snippets = conn.execute("SELECT snippet FROM search_result_snippet").fetchall()
    assert len(snippets) == 1
    assert set(snippets[0][0].split("\n\n")) == {"first", "second"}


def _cli_db_with_institutions(tmp_path, n):
    path = str(tmp_path / "db.sqlite")
    connection = db.connect(path)
    for i in range(n):
        connection.execute(
            "INSERT INTO institutions (unitid, institution_name, kept) VALUES (?, ?, 1)",
            (i, f"College {i}"),
        )
    connection.commit()
    connection.close()
    return path


class RecordingClient:
    def __init__(self):
        self.queries = []

    def search(self, *, query, **params):
        self.queries.append(query)
        return {"results": []}


@pytest.fixture
def fake_tavily(monkeypatch):
    import tavily_client_util

    client = RecordingClient()
    monkeypatch.setattr(tavily_client_util, "tavily", lambda: client)
    monkeypatch.setattr(fc, "load_query_templates", lambda _: ["{name} club"])
    monkeypatch.setattr(fc, "load_word_list", lambda _: [])
    monkeypatch.setattr(fc, "SLEEP_BETWEEN_COLLEGES_S", 0)
    return client


def test_cli_yes_overrides_the_credit_cap(tmp_path, fake_tavily):
    path = _cli_db_with_institutions(tmp_path, 60)

    fc.main(["--db", path, "--yes"])

    assert len(fake_tavily.queries) == 60


def test_cli_unitids_sample_runs_under_the_cap_without_yes(tmp_path, fake_tavily):
    path = _cli_db_with_institutions(tmp_path, 60)

    fc.main(["--db", path, "--unitids", "0,1,2"])

    assert fake_tavily.queries == ["College 0 club", "College 1 club", "College 2 club"]
    connection = db.connect(path)
    args = json.loads(connection.execute("SELECT args_json FROM run").fetchone()[0])
    connection.close()
    assert args["unitids_file"] is False


def test_cli_records_when_a_unitids_file_was_used(tmp_path, fake_tavily):
    path = _cli_db_with_institutions(tmp_path, 2)
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("0\n1\n")

    fc.main(["--db", path, "--unitids-file", str(unitids_file)])

    connection = db.connect(path)
    args = json.loads(connection.execute("SELECT args_json FROM run").fetchone()[0])
    connection.close()
    assert args["unitids_file"] is True


def test_cli_a_failing_client_leaves_no_run_row(tmp_path, monkeypatch):
    import tavily_client_util

    def no_key():
        raise KeyError("TAVILY_API_KEY")

    monkeypatch.setattr(tavily_client_util, "tavily", no_key)
    monkeypatch.setattr(fc, "load_query_templates", lambda _: ["{name} club"])
    monkeypatch.setattr(fc, "load_word_list", lambda _: [])
    path = _cli_db_with_institutions(tmp_path, 1)

    with pytest.raises(KeyError):
        fc.main(["--db", path])

    connection = db.connect(path)
    assert count(connection, "run") == 0
    connection.close()

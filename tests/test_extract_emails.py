import sqlite3

import db
import extract_emails
import pytest


def add_run(conn, stage, unitids=None):
    return db.start_run(
        conn,
        stage,
        unitids=unitids,
        get_git_state=lambda: (None, None),
    )


def add_search_result(conn, run_id, unitid, result_id, content, *, snippet=True):
    search_id = conn.execute(
        "INSERT INTO search (run_id, unitid, search_query, status)"
        " VALUES (?, ?, 'tabletop club', 'ok')",
        (run_id, unitid),
    ).lastrowid
    conn.execute(
        "INSERT INTO search_results"
        " (search_result_id, unitid, first_search_id, result_url,"
        " raw_content_status, result_raw_content)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            result_id,
            unitid,
            search_id,
            f"https://example.org/{result_id}",
            "succeeded" if content else "empty",
            content,
        ),
    )
    if snippet:
        conn.execute(
            "INSERT INTO search_result_snippet"
            " (search_result_id, search_id, snippet) VALUES (?, ?, 'club')",
            (result_id, search_id),
        )


def add_decisions(
    conn, result_id, rule_kept=1, triage_kept=1, institution_certainty=None
):
    rule_run = add_run(conn, "2a")
    conn.execute(
        "INSERT INTO search_result_rule_decision"
        " (search_result_id, run_id, kept) VALUES (?, ?, ?)",
        (result_id, rule_run, rule_kept),
    )
    if rule_kept:
        triage_run = add_run(conn, "2b")
        conn.execute(
            "INSERT INTO triage_decision"
            " (run_id, search_result_id, page_type, kept, institution_certainty)"
            " VALUES (?, ?, ?, ?, ?)",
            (
                triage_run,
                result_id,
                "tabletop_club",
                triage_kept,
                institution_certainty,
            ),
        )


def create_database(path):
    conn = db.connect(str(path))
    conn.execute(
        "INSERT INTO institutions (unitid, institution_name, kept)"
        " VALUES (1, 'College One', 1), (2, 'College Two', 1)"
    )
    return conn


def test_loads_latest_result_run_per_unit_preferring_rendered_text(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    old_run = add_run(conn, "1", [1])
    add_search_result(conn, old_run, 1, 10, "Old content.")
    add_decisions(conn, 10)

    unit_two_run = add_run(conn, "1", [2])
    add_search_result(conn, unit_two_run, 2, 20, "Unit two content.")
    add_decisions(conn, 20)

    latest_run = add_run(conn, "1", [1])
    add_search_result(conn, latest_run, 1, 11, "Search content.")
    add_decisions(conn, 11)
    page_fetch_id = conn.execute(
        "INSERT INTO page_fetch (url, method, status, content)"
        " VALUES ('https://example.org/11', 'tavily_extract', 'succeeded',"
        " 'Rendered content.')"
    ).lastrowid
    conn.execute(
        "INSERT INTO rendered_search_result"
        " (search_result_id, content_source, page_fetch_id)"
        " VALUES (11, 'extract', ?)",
        (page_fetch_id,),
    )
    add_run(conn, "1", [1])
    conn.commit()
    conn.close()

    pages = extract_emails.load_page_contents(str(path), [1, 2])

    assert [(page.search_result_id, page.content) for page in pages] == [
        (11, "Rendered content."),
        (20, "Unit two content."),
    ]


def test_loads_results_across_unitid_query_chunks(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = db.connect(str(path))
    conn.executemany(
        "INSERT INTO institutions (unitid, institution_name, kept)"
        " VALUES (?, ?, 1)",
        ((unitid, f"College {unitid}") for unitid in range(1, 502)),
    )
    run_id = add_run(conn, "1", [1, 501])
    add_search_result(conn, run_id, 1, 10, "First chunk.")
    add_decisions(conn, 10)
    add_search_result(conn, run_id, 501, 11, "Second chunk.")
    add_decisions(conn, 11)
    conn.commit()
    conn.close()

    pages = extract_emails.load_page_contents(str(path), list(range(1, 502)))

    assert [
        (page.unitid, page.search_result_id, page.content) for page in pages
    ] == [
        (1, 10, "First chunk."),
        (501, 11, "Second chunk."),
    ]


def test_loads_institution_name_aliases_and_triage_certainty(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    conn.execute(
        "UPDATE institutions SET aliases = '[\"College One\", \"C1\"]'"
        " WHERE unitid = 1"
    )
    run_id = add_run(conn, "1", [1])
    add_search_result(conn, run_id, 1, 10, "College One club contact.")
    add_decisions(conn, 10, institution_certainty="probable")
    conn.commit()
    conn.close()

    [page] = extract_emails.load_page_contents(str(path), [1])

    assert page.institution_name == "College One"
    assert page.aliases == ("College One", "C1")
    assert page.institution_certainty == "probable"


def test_loads_result_without_a_snippet_link(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    run_id = add_run(conn, "1", [1])
    add_search_result(conn, run_id, 1, 10, "Search content.", snippet=False)
    add_decisions(conn, 10)
    conn.commit()
    conn.close()

    pages = extract_emails.load_page_contents(str(path), [1])

    assert [page.content for page in pages] == ["Search content."]


def test_falls_back_to_search_text_when_no_rendered_result_exists(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    run_id = add_run(conn, "1", [1])
    add_search_result(conn, run_id, 1, 10, "Search fallback.")
    add_decisions(conn, 10)
    conn.commit()
    conn.close()

    pages = extract_emails.load_page_contents(str(path), [1])

    assert [(page.search_result_id, page.content) for page in pages] == [
        (10, "Search fallback.")
    ]


def test_skips_discarded_and_blank_results(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    run_id = add_run(conn, "1", [1])
    add_search_result(conn, run_id, 1, 10, "Discarded.")
    add_decisions(conn, 10, rule_kept=0)
    add_search_result(conn, run_id, 1, 11, " ")
    add_decisions(conn, 11)
    add_search_result(conn, run_id, 1, 12, "Not kept by triage.")
    add_decisions(conn, 12, triage_kept=0)
    conn.commit()
    conn.close()

    assert extract_emails.load_page_contents(str(path), [1]) == []


@pytest.mark.parametrize(
    ("rule_decision", "triage_decision", "message"),
    [
        (False, True, "Stage 2a"),
        (True, False, "Stage 2b"),
    ],
)
def test_missing_decision_stops_loading(
    tmp_path, rule_decision, triage_decision, message
):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    run_id = add_run(conn, "1", [1])
    add_search_result(conn, run_id, 1, 10, "Content.")
    if rule_decision:
        rule_run = add_run(conn, "2a")
        conn.execute(
            "INSERT INTO search_result_rule_decision"
            " (search_result_id, run_id, kept) VALUES (10, ?, 1)",
            (rule_run,),
        )
    if triage_decision:
        triage_run = add_run(conn, "2b")
        conn.execute(
            "INSERT INTO triage_decision"
            " (run_id, search_result_id, page_type, kept)"
            " VALUES (?, 10, 'tabletop_club', 1)",
            (triage_run,),
        )
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match=message):
        extract_emails.load_page_contents(str(path), [1])


def test_rejects_unknown_unitids(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match=r"unknown unitids.*999"):
        extract_emails.load_page_contents(str(path), [999])


def test_main_resolves_required_unitids_file(tmp_path, monkeypatch):
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("1\n", encoding="utf-8")
    captured = {}

    def load_page_contents(database_path, unitids):
        captured["database_path"] = database_path
        captured["unitids"] = unitids
        return []

    monkeypatch.setattr(extract_emails, "load_page_contents", load_page_contents)

    extract_emails.main(
        ["--db", "test.sqlite", "--unitids-file", str(unitids_file)]
    )

    assert captured == {"database_path": "test.sqlite", "unitids": [1]}


def test_main_counts_pages_with_at_least_one_email(
    tmp_path, monkeypatch, capsys
):
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("1\n", encoding="utf-8")
    pages = [
        extract_emails.PageContent(1, 1, "https://example.org/1", "one"),
        extract_emails.PageContent(2, 1, "https://example.org/2", "none"),
        extract_emails.PageContent(3, 1, "https://example.org/3", "two"),
    ]
    searched = []
    checked_for_forms = []

    monkeypatch.setattr(
        extract_emails, "load_page_contents", lambda *_: pages
    )

    def email_search(content):
        searched.append(content)
        return {
            "one": ["first@clubs.edu", "second@clubs.edu"],
            "none": [],
            "two": ["last@clubs.edu"],
        }[content]

    monkeypatch.setattr(extract_emails, "email_string_search", email_search)

    def contact_form_likely(content):
        checked_for_forms.append(content)
        return content in ("one", "none")

    monkeypatch.setattr(extract_emails, "contact_form_likely", contact_form_likely)

    extract_emails.main(["--unitids-file", str(unitids_file)])

    assert searched == ["one", "none", "two"]
    assert checked_for_forms == ["one", "none", "two"]
    assert capsys.readouterr().out == (
        "Loaded 3 kept page contents; 2 contain at least one email; "
        "2 likely contain a contact form; 3 have contact information."
        "\n"
        "Pages labeled probable with email but not matching the institution "
        "name or aliases: 0.\n"
        "Pages labeled probable with email and matching the institution "
        "name or aliases: 0.\n"
        "First 10 emails found:\n"
        "- first@clubs.edu (https://example.org/1)\n"
        "- second@clubs.edu (https://example.org/1)\n"
        "- last@clubs.edu (https://example.org/3)\n"
        "Email persistence is not implemented yet.\n"
    )


def test_main_checks_only_email_pages_triaged_probable(
    tmp_path, monkeypatch, capsys
):
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("1\n", encoding="utf-8")
    pages = [
        extract_emails.PageContent(
            1,
            1,
            "https://example.org/1",
            "probable-no-match",
            "College One",
            ("C1",),
            "probable",
            extract_emails.INSTITUTION_SUPPORTED,
        ),
        extract_emails.PageContent(
            2,
            1,
            "https://example.org/2",
            "probable-no-email",
            "College One",
            ("C1",),
            "probable",
            extract_emails.INSTITUTION_SUPPORTED,
        ),
        extract_emails.PageContent(
            3,
            1,
            "https://example.org/3",
            "probable-match College Two",
            "College Two",
            (),
            "probable",
            extract_emails.INSTITUTION_SUPPORTED,
        ),
        extract_emails.PageContent(
            4,
            1,
            "https://example.org/4",
            "clear-certainty",
            "College One",
            ("C1",),
            "clear",
        ),
    ]
    monkeypatch.setattr(
        extract_emails, "load_page_contents", lambda *_: pages
    )
    monkeypatch.setattr(
        extract_emails,
        "email_string_search",
        lambda content: (
            ["club@example.edu"]
            if content != "probable-no-email"
            else []
        ),
    )
    checked = []
    matcher = extract_emails.check_page_content_for_institution_match

    def track_match(content, *, institution_name, aliases):
        checked.append(content)
        return matcher(
            content,
            institution_name=institution_name,
            aliases=aliases,
        )

    monkeypatch.setattr(
        extract_emails, "check_page_content_for_institution_match", track_match
    )

    extract_emails.main(["--unitids-file", str(unitids_file)])

    assert checked == ["probable-no-match", "probable-match College Two"]
    assert (
        "Pages labeled probable with email but not matching the institution "
        "name or aliases: 1."
    ) in capsys.readouterr().out


def test_main_prints_up_to_five_distinct_mismatch_institutions(
    tmp_path, monkeypatch, capsys
):
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("1\n", encoding="utf-8")
    pages = [
        extract_emails.PageContent(
            search_result_id=unitid,
            unitid=unitid,
            url=f"https://example.org/{unitid}",
            content="club contact",
            institution_name=f"College {unitid}",
            institution_certainty="probable",
            triaged_institution=extract_emails.INSTITUTION_SUPPORTED,
        )
        for unitid in range(1, 7)
    ]
    monkeypatch.setattr(
        extract_emails, "load_page_contents", lambda *_: pages
    )
    monkeypatch.setattr(
        extract_emails, "email_string_search", lambda _: ["club@example.edu"]
    )

    extract_emails.main(["--unitids-file", str(unitids_file)])

    output = capsys.readouterr().out
    assert (
        "Pages labeled probable with email but not matching the institution "
        "name or aliases: 6."
    ) in output
    assert "Example institutions and URLs (up to 5):" in output
    example_lines = [
        line for line in output.splitlines() if line.startswith("- College ")
    ]
    assert example_lines == [
        f"- College {unitid}: https://example.org/{unitid}"
        for unitid in range(1, 6)
    ]


def test_main_prints_no_more_than_ten_emails(tmp_path, monkeypatch, capsys):
    unitids_file = tmp_path / "unitids.txt"
    unitids_file.write_text("1\n", encoding="utf-8")
    page = extract_emails.PageContent(
        1, 1, "https://example.org/1", "many addresses"
    )
    emails = [f"member{index}@clubs.edu" for index in range(12)]

    monkeypatch.setattr(
        extract_emails, "load_page_contents", lambda *_: [page]
    )
    monkeypatch.setattr(
        extract_emails, "email_string_search", lambda _: emails
    )

    extract_emails.main(["--unitids-file", str(unitids_file)])

    output = capsys.readouterr().out
    email_lines = [
        line for line in output.splitlines() if line.startswith("- ")
    ]
    assert len(email_lines) == 10
    assert email_lines[0] == "- member0@clubs.edu (https://example.org/1)"
    assert email_lines[-1] == "- member9@clubs.edu (https://example.org/1)"


def test_connection_closes_after_loading(tmp_path, monkeypatch):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    conn.commit()
    conn.close()

    class TrackedConnection:
        def __init__(self, connection):
            self.connection = connection
            self.closed = False

        @property
        def row_factory(self):
            return self.connection.row_factory

        @row_factory.setter
        def row_factory(self, value):
            self.connection.row_factory = value

        def execute(self, *args):
            return self.connection.execute(*args)

        def close(self):
            self.closed = True
            self.connection.close()

    tracked = TrackedConnection(
        sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    )
    monkeypatch.setattr(
        extract_emails, "_connect_read_only", lambda _: tracked
    )

    assert extract_emails.load_page_contents(str(path), [1]) == []
    assert tracked.closed


def test_database_connection_is_read_only(tmp_path):
    path = tmp_path / "database.sqlite"
    conn = create_database(path)
    conn.commit()
    conn.close()

    read_only = extract_emails._connect_read_only(str(path))
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            read_only.execute("CREATE TABLE unexpected (id INTEGER)")
    finally:
        read_only.close()

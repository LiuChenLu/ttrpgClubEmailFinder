import json

import pandas as pd
import pytest

import build_institution_dataset


@pytest.mark.parametrize(
    ("raw_aliases", "expected"),
    [
        ("First Alias; Second Alias", "First Alias|Second Alias"),
        ("First Alias,Second Alias", "First Alias|Second Alias"),
        ("First Alias | Second Alias", "First Alias|Second Alias"),
        ("UH System / UH", "UH System|UH"),
        ("'UH System/UH'", "'UH System|UH'"),
        (
            "Southern Christian University  Regions University",
            "Southern Christian University|Regions University",
        ),
        ("First Alias\tSecond Alias", "First Alias|Second Alias"),
        ("First Alias\nSecond Alias", "First Alias|Second Alias"),
        ("First Alias\rSecond Alias", "First Alias|Second Alias"),
        ("First Alias\fSecond Alias", "First Alias|Second Alias"),
        ("First Alias\vSecond Alias", "First Alias|Second Alias"),
        ("  First Alias  ", "First Alias"),
        ("", ""),
        (None, ""),
    ],
)
def test_normalize_aliases(raw_aliases, expected):
    assert build_institution_dataset.normalize_aliases(raw_aliases) == expected



def ipeds_row(unitid, **overrides):
    row = {
        "UNITID": unitid,
        "INSTNM": f"College {unitid}",
        "IALIAS": "",
        "CITY": "Town",
        "LONGITUD": -72.7,
        "LATITUDE": 41.8,
        "WEBADDR": f"https://c{unitid}.edu",
        "CYACTIVE": 1,
        "SECTOR": 1,
        "ICLEVEL": 1,
        "FTE": 400,
    }
    return {**row, **overrides}


@pytest.fixture
def no_excluded_terms(monkeypatch):
    monkeypatch.setattr(build_institution_dataset, "load_word_list", lambda _p: [])


def by_unitid(result):
    return {row["unitid"]: row for row in result.to_dict("records")}


def test_process_ipeds_keeps_every_row_and_says_why_one_is_excluded(
    monkeypatch, capsys
):
    monkeypatch.setattr(
        build_institution_dataset, "load_word_list", lambda _p: ["cosmetology"]
    )
    df = pd.DataFrame(
        [
            ipeds_row(1, IALIAS="Cosmetology Training Institute"),
            ipeds_row(2, IALIAS="Former College Name"),
        ]
    )

    result = build_institution_dataset.process_ipeds(df)
    rows = by_unitid(result)

    assert result.columns.tolist() == build_institution_dataset.INSTITUTION_COLUMNS
    assert (rows[1]["kept"], rows[1]["exclusion_reason"]) == (0, "trade_keyword_small")
    assert rows[2]["kept"] == 1
    assert pd.isna(rows[2]["exclusion_reason"])
    assert json.loads(rows[2]["aliases"]) == ["Former College Name"]
    assert "Keeping 1 of 2 institutions" in capsys.readouterr().out


def test_only_the_name_and_official_aliases_are_checked_for_trade_terms(
    monkeypatch,
):
    monkeypatch.setattr(
        build_institution_dataset, "load_word_list", lambda _p: ["cosmetology"]
    )
    df = pd.DataFrame(
        [
            ipeds_row(1, INSTNM="Cosmetology Academy"),
            ipeds_row(2, IALIAS="Cosmetology Annex"),
            ipeds_row(3, INSTNM="Hair College", IALIAS="Salon Hair"),
        ]
    )

    rows = by_unitid(build_institution_dataset.process_ipeds(df))

    assert [rows[u]["kept"] for u in (1, 2, 3)] == [0, 0, 1]


def test_the_first_matching_rule_is_the_reason(no_excluded_terms):
    df = pd.DataFrame(
        [
            ipeds_row(1, CYACTIVE=0, SECTOR=0, WEBADDR="https://c.org"),
            ipeds_row(2, SECTOR=0, WEBADDR="https://c.org"),
            ipeds_row(3, WEBADDR="https://c.org"),
            ipeds_row(4, FTE=10),
            ipeds_row(5, ICLEVEL=3, FTE=5000),
            ipeds_row(6, WEBADDR=None),
        ]
    )

    rows = by_unitid(build_institution_dataset.process_ipeds(df))

    assert {u: r["exclusion_reason"] for u, r in rows.items()} == {
        1: "inactive", 2: "admin_unit", 3: "not_edu",
        4: "small_for_level", 5: "small_for_level", 6: "not_edu",
    }


def test_a_missing_fte_does_not_trigger_a_size_rule(no_excluded_terms):
    df = pd.DataFrame([ipeds_row(1, FTE=None), ipeds_row(2, FTE=-1)])

    rows = by_unitid(build_institution_dataset.process_ipeds(df))

    assert [rows[1]["kept"], rows[2]["kept"]] == [1, 1]


def test_values_are_normalized_and_missing_ones_are_null(no_excluded_terms):
    df = pd.DataFrame(
        [
            ipeds_row(
                1, INSTNM="St.\u00a0John\u2019s College", CITY=None,
                LONGITUD=None, WEBADDR=" https://stjohns.edu/\n",
            )
        ]
    )

    (row,) = build_institution_dataset.process_ipeds(df).to_dict("records")

    assert row["institution_name"] == "St. John's College"
    assert pd.isna(row["city"])
    assert pd.isna(row["miles_to_hartford"])
    assert row["official_website"] == "https://stjohns.edu/"


def test_rows_are_ordered_by_distance_then_unitid_with_unknown_last(
    no_excluded_terms,
):
    df = pd.DataFrame(
        [
            ipeds_row(3, LONGITUD=None),
            ipeds_row(2, LONGITUD=-70.0),
            ipeds_row(1, LONGITUD=-72.69, LATITUDE=41.76),
        ]
    )

    result = build_institution_dataset.process_ipeds(df)

    assert result["unitid"].tolist() == [1, 2, 3]


# --- the database step -----------------------------------------------------------


@pytest.fixture
def conn():
    import db

    connection = db.connect(":memory:")
    yield connection
    connection.close()


def run_stage0(conn, rows, monkeypatch):
    monkeypatch.setattr(build_institution_dataset, "load_word_list", lambda _p: [])
    build_institution_dataset.main([], conn=conn, read=lambda: pd.DataFrame(rows))


def test_main_writes_a_finished_run_and_its_institutions(conn, monkeypatch):
    run_stage0(conn, [ipeds_row(1), ipeds_row(2, CYACTIVE=0)], monkeypatch)

    (run,) = conn.execute("SELECT * FROM run").fetchall()
    rows = {r["unitid"]: r for r in conn.execute("SELECT * FROM institutions")}

    assert (run["stage"], run["finished_at"] is not None) == ("0", True)
    assert {u: (r["kept"], r["exclusion_reason"]) for u, r in rows.items()} == {
        1: (1, None), 2: (0, "inactive"),
    }
    assert rows[1]["run_id"] == run["run_id"]


def test_rerunning_updates_rows_in_place_and_keeps_what_points_at_them(
    conn, monkeypatch
):
    run_stage0(conn, [ipeds_row(1, INSTNM="Old Name")], monkeypatch)
    conn.execute("INSERT INTO run_scope (run_id, unitid) VALUES (1, 1)")
    conn.commit()

    run_stage0(conn, [ipeds_row(1, INSTNM="New Name", CYACTIVE=0)], monkeypatch)

    row = conn.execute("SELECT * FROM institutions WHERE unitid = 1").fetchone()
    assert (row["institution_name"], row["kept"], row["run_id"]) == ("New Name", 0, 2)
    assert conn.execute("SELECT COUNT(*) FROM run_scope").fetchone()[0] == 1


def test_an_institution_missing_from_ipeds_is_marked_not_deleted(conn, monkeypatch):
    run_stage0(conn, [ipeds_row(1), ipeds_row(2)], monkeypatch)
    conn.execute("INSERT INTO run_scope (run_id, unitid) VALUES (1, 2)")
    conn.commit()

    run_stage0(conn, [ipeds_row(1)], monkeypatch)

    row = conn.execute("SELECT * FROM institutions WHERE unitid = 2").fetchone()
    assert (row["kept"], row["exclusion_reason"]) == (0, "missing_from_source")


def test_a_write_that_fails_part_way_changes_nothing(conn, monkeypatch):
    run_stage0(conn, [ipeds_row(1)], monkeypatch)
    rows = build_institution_dataset.process_ipeds(
        pd.DataFrame([ipeds_row(1, INSTNM="Changed"), ipeds_row(2)])
    )
    # The second row can't be bound, so the first row's update must roll back.
    rows["city"] = rows["city"].astype(object)
    rows.loc[rows["unitid"] == 2, "city"] = object()

    with pytest.raises(Exception):
        build_institution_dataset.write_institutions(conn, rows, run_id=1)

    assert [
        (r["unitid"], r["institution_name"])
        for r in conn.execute("SELECT * FROM institutions")
    ] == [(1, "College 1")]

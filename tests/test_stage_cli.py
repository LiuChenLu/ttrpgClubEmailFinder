"""Offline tests of stage_cli's scope options."""

import argparse

import pytest

import db
import stage_cli


def parse(*argv):
    parser = argparse.ArgumentParser()
    stage_cli.add_scope_arguments(parser)
    return parser.parse_args(list(argv))


def scope(*argv, conn=None):
    return stage_cli.resolve_scope(parse(*argv), conn)


@pytest.fixture
def conn():
    connection = db.connect(":memory:")
    for unitid in (1, 2, 3):
        connection.execute(
            "INSERT INTO institutions (unitid, kept) VALUES (?, 1)", (unitid,)
        )
    yield connection
    connection.close()


def test_no_scope_options_mean_no_scope():
    assert scope() is None


def test_unitids_is_a_comma_list_with_spaces_and_repeats_removed():
    assert scope("--unitids", "3, 1,3,,2") == [3, 1, 2]


def test_a_unitid_that_is_not_a_number_is_an_error():
    with pytest.raises(ValueError, match="'x'"):
        scope("--unitids", "1,x")


def test_a_csv_file_with_a_unitid_column(tmp_path):
    path = tmp_path / "ids.csv"
    path.write_text("college_name,unitid\nA,10\nB,20\n\n", encoding="utf-8")

    assert scope("--unitids-file", str(path)) == [10, 20]


def test_a_text_file_with_one_id_per_line(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("10\n\n 20 \n", encoding="utf-8")

    assert scope("--unitids-file", str(path)) == [10, 20]


def test_a_bad_value_in_a_file_names_the_file(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("10\nabc\n", encoding="utf-8")

    with pytest.raises(ValueError, match="ids.txt"):
        scope("--unitids-file", str(path))


def test_an_empty_file_is_an_empty_scope_not_no_scope(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("", encoding="utf-8")

    assert scope("--unitids-file", str(path)) == []


def test_both_options_are_combined_without_repeats(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("2\n3\n", encoding="utf-8")

    assert scope("--unitids", "1,2", "--unitids-file", str(path)) == [1, 2, 3]


def test_an_unknown_unitid_is_an_error_naming_it(conn):
    with pytest.raises(ValueError, match="99"):
        scope("--unitids", "1,99", conn=conn)


def test_known_unitids_pass_the_check(conn):
    assert scope("--unitids", "2,1", conn=conn) == [2, 1]

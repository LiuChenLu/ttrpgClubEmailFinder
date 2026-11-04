import filter_candidates


def test_main_runs_only_the_rule_filter_with_the_database_options(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        filter_candidates.rule_based_filtering, "run_from_args",
        lambda args: seen.append((args.database_path, args.note, args.unitids)),
    )
    db_path = str(tmp_path / "x.sqlite")

    filter_candidates.main(["--db", db_path, "--note", "hi", "--unitids", "1,2"])

    assert seen == [(db_path, "hi", "1,2")]


def test_it_no_longer_takes_csv_paths():
    import pytest

    with pytest.raises(SystemExit):
        filter_candidates.main(["--input", "a.csv"])

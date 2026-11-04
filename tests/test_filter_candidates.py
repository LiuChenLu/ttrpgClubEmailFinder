import pytest

import filter_candidates


def test_main_runs_2a_then_2b_with_the_same_options(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(
        filter_candidates.rule_based_filtering, "run_from_args",
        lambda args: seen.append(("2a", args.database_path, args.note, args.unitids)),
    )
    monkeypatch.setattr(
        filter_candidates.llm_triage, "run_from_args",
        lambda args: seen.append(("2b", args.database_path, args.note, args.cache_only)),
    )
    db_path = str(tmp_path / "x.sqlite")

    filter_candidates.main(
        ["--db", db_path, "--note", "hi", "--unitids", "1,2", "--cache-only"]
    )

    assert seen == [("2a", db_path, "hi", "1,2"), ("2b", db_path, "hi", True)]


def test_2a_and_2b_are_separate_runs_on_the_database(tmp_path, monkeypatch, capsys):
    import db

    path = str(tmp_path / "x.sqlite")
    conn = db.connect(path)
    conn.execute("INSERT INTO institutions (unitid, institution_name, kept) VALUES (1, 'C', 1)")
    conn.commit()
    conn.close()

    filter_candidates.main(["--db", path, "--cache-only"])

    conn = db.connect(path)
    stages = [tuple(r) for r in conn.execute(
        "SELECT stage, finished_at IS NOT NULL FROM run ORDER BY run_id"
    )]
    assert stages == [("2a", 1), ("2b", 1)]


def test_it_no_longer_takes_csv_paths():
    with pytest.raises(SystemExit):
        filter_candidates.main(["--input", "a.csv"])

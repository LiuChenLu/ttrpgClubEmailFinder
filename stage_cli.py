"""Command-line options shared by the stage scripts.

Every stage that reads and writes a CSV takes --input and --output, so running
a stage on a sample never requires editing config.py. A stage that has moved to
the database takes --db and --note instead (`add_database_arguments`). Has no
dependency on the tavily package.
"""

from __future__ import annotations

import argparse
import csv
import sqlite3

from config import DATABASE_PATH


def add_database_arguments(parser: argparse.ArgumentParser) -> None:
    """--db and --note, for a stage that reads or writes the database."""
    parser.add_argument(
        "--db", dest="database_path", default=DATABASE_PATH,
        help=f"SQLite database (default: {DATABASE_PATH})",
    )
    parser.add_argument(
        "--note", default=None, help="free text saved on this run's `run` row",
    )


def add_scope_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_unitids: bool = True,
    unitids_file_required: bool = False,
) -> None:
    """Add --unitids and/or --unitids-file scope options to a stage parser."""
    if include_unitids:
        parser.add_argument(
            "--unitids",
            default=None,
            help="comma-separated unitids to limit the run to",
        )
    else:
        parser.set_defaults(unitids=None)
    parser.add_argument(
        "--unitids-file",
        default=None,
        required=unitids_file_required,
        help="CSV with a `unitid` column, or a text file with one unitid per line",
    )


def _parse_unitid(text: str, source: str) -> int:
    try:
        return int(text.strip())
    except ValueError:
        raise ValueError(f"{source}: {text!r} is not a unitid") from None


def _read_unitids_file(path: str) -> list[int]:
    with open(path, newline="", encoding="utf-8") as f:
        lines = [line for line in f.read().splitlines() if line.strip()]
    if not lines:
        return []
    header = next(csv.reader([lines[0]]))
    if "unitid" in [h.strip() for h in header]:
        with open(path, newline="", encoding="utf-8") as f:
            return [
                _parse_unitid(row["unitid"], path)
                for row in csv.DictReader(f)
                if (row["unitid"] or "").strip()
            ]
    return [_parse_unitid(line, path) for line in lines]


def resolve_scope(
    args: argparse.Namespace, conn: sqlite3.Connection | None = None
) -> list[int] | None:
    """The unitids named by --unitids and --unitids-file (duplicates dropped,
    first-seen order), or None when neither is given, which means no scope.

    Raises ValueError for a value that isn't an integer. With `conn`, also
    raises ValueError naming every unitid that is not in `institutions`, so a
    typo doesn't silently run on nothing.
    """
    if args.unitids is None and args.unitids_file is None:
        return None
    found: list[int] = []
    if args.unitids is not None:
        found += [
            _parse_unitid(part, "--unitids")
            for part in args.unitids.split(",") if part.strip()
        ]
    if args.unitids_file is not None:
        found += _read_unitids_file(args.unitids_file)
    unitids = list(dict.fromkeys(found))
    if conn is not None:
        known = {r[0] for r in conn.execute("SELECT unitid FROM institutions")}
        unknown = [u for u in unitids if u not in known]
        if unknown:
            raise ValueError(f"unknown unitids (not in institutions): {unknown}")
    return unitids


def build_parser(
    description: str, default_input: str, default_output: str
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--input", dest="input_csv", default=default_input,
        help=f"input CSV (default: {default_input})",
    )
    parser.add_argument(
        "--output", dest="output_csv", default=default_output,
        help=f"output CSV (default: {default_output})",
    )
    return parser

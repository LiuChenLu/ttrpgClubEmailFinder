"""Command-line options shared by the stage scripts.

Every stage that reads and writes a CSV takes --input and --output, so running
a stage on a sample never requires editing config.py. A stage that has moved to
the database takes --db and --note instead (`add_database_arguments`). Has no
dependency on the tavily package.
"""

from __future__ import annotations

import argparse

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

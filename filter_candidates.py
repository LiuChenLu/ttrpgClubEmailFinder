"""Stage 2 entry point: the rule-based filter (2a), then LLM triage (2b), on the
database. Each is its own `run` row, so either can be rerun alone.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import db
import llm_triage
import rule_based_filtering


def _checkpoint_wal(database_path: str) -> None:
    conn = db.connect(database_path)
    try:
        busy, log_frames, checkpointed_frames = db.checkpoint_wal(conn)
    finally:
        conn.close()
    if busy:
        print(
            "WARNING: WAL checkpoint could not complete for "
            f"{database_path} ({checkpointed_frames}/{log_frames} frames "
            "checkpointed; database is busy).",
            file=sys.stderr,
        )


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 2: rule-based filtering (2a), then LLM triage (2b)."
    )
    # A superset of 2a's options (--db, --note, scope), plus --cache-only.
    llm_triage.add_run_arguments(parser)
    args = parser.parse_args(argv)
    rule_based_filtering.run_from_args(args)
    llm_triage.run_from_args(args)
    _checkpoint_wal(args.database_path)


if __name__ == "__main__":
    main()

"""Stage 2 entry point. Runs the rule-based filter (2a) on the database.

LLM triage (2b) still runs from its own CSV script until it moves to the
database; it rejoins this entry point then.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

import rule_based_filtering


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Stage 2: rule-based filtering of search results (2a only)."
    )
    rule_based_filtering.add_run_arguments(parser)
    rule_based_filtering.run_from_args(parser.parse_args(argv))


if __name__ == "__main__":
    main()

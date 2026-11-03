"""Count the saved Stage 2b replies that `normalize_text` would stop matching.

The database stores normalized text, and a Stage 2b request hash covers the
title, university name and aliases the model saw. Where normalizing changes one
of those, the old reply is never hit again and the row costs a new model call.
This reads every saved reply, applies the normalizers to its input, and reports
how many hashes would change. It is read-only: the file is opened with
`mode=ro`, so it never migrates, backs up or writes. Temporary: deleted with the
CSV code in the last phase of specs/backlog/sqlite_migration.md.

    python report_cache_drift.py [--db data/database.sqlite] [--examples 10]

The old hash is recomputed first from the saved prompt and settings. A reply
whose recomputed hash doesn't match is counted as `unverifiable` and left out of
the drift count, because its new hash couldn't be trusted either.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import dataclass, field

import triage_store
from config import DATABASE_PATH
from normalize_text import normalize_text, normalize_url


@dataclass
class Drift:
    total: int = 0
    unverifiable: int = 0
    unchanged: int = 0
    # (input_hash, old triage input, new triage input) per distinct old hash.
    changed: list[tuple[str, dict, dict]] = field(default_factory=list)


def normalize_triage_input(triage_input: dict) -> dict:
    """The model-visible input as Stage 2b will build it from database text.

    `domain_relation` is kept as saved: it comes from the URL host and the
    school's website, and `normalize_url` only strips whitespace and control
    characters, which can't change a host.
    """
    result = dict(triage_input)
    if "university" in result:
        result["university"] = normalize_text(result["university"])
    if "aliases" in result:
        result["aliases"] = [normalize_text(a) for a in result["aliases"]]
    if "title" in result:
        result["title"] = normalize_text(result["title"])
    if "url" in result:
        result["url"] = normalize_url(result["url"])
    return result


def _temperatures(saved: float) -> list[float | int]:
    """The values the request's `temperature` may have had before it was saved.

    The column is REAL, so a request that hashed the integer 0 reads back as
    0.0, and JSON writes those differently (`0` and `0.0`), which changes the
    hash. Try the saved value, then the integer it may have been.
    """
    if float(saved).is_integer():
        return [int(saved), saved]
    return [saved]


def _request(
    row: sqlite3.Row, prompt: sqlite3.Row, contents: str, temperature: float | int
) -> dict:
    """A `gemini_client_util.build_request` dict rebuilt from saved rows."""
    return {
        "model": row["model"],
        "system_instruction": prompt["system_prompt"],
        "response_json_schema": json.loads(prompt["response_schema"]),
        "temperature": temperature,
        "thinking_level": row["thinking_level"],
        "contents": contents,
    }


def find_drift(conn: sqlite3.Connection) -> Drift:
    """Compare every saved reply's hash with the hash its normalized input gets.

    One row per distinct `input_hash` is counted: later attempts of the same
    input share it.
    """
    conn.row_factory = sqlite3.Row
    prompts = {
        p["prompt_hash"]: p for p in conn.execute("SELECT * FROM llm_triage_prompt")
    }
    drift = Drift()
    seen: set[str] = set()
    rows = conn.execute(
        "SELECT input_hash, model, prompt_hash, temperature, thinking_level,"
        " triage_input_json FROM llm_triage_response ORDER BY input_hash, attempt"
    )
    for row in rows:
        if row["input_hash"] in seen:
            continue
        seen.add(row["input_hash"])
        drift.total += 1
        prompt = prompts.get(row["prompt_hash"])
        try:
            old_input = json.loads(row["triage_input_json"])
        except (TypeError, ValueError):
            old_input = None
        if prompt is None or not isinstance(old_input, dict):
            drift.unverifiable += 1
            continue
        temperature = next(
            (
                t
                for t in _temperatures(row["temperature"])
                if triage_store.input_hash(
                    _request(row, prompt, row["triage_input_json"], t)
                )
                == row["input_hash"]
            ),
            None,
        )
        if temperature is None:
            drift.unverifiable += 1
            continue
        new_input = normalize_triage_input(old_input)
        new_request = _request(
            row, prompt, json.dumps(new_input, ensure_ascii=False), temperature
        )
        if triage_store.input_hash(new_request) == row["input_hash"]:
            drift.unchanged += 1
        else:
            drift.changed.append((row["input_hash"], old_input, new_input))
    return drift


def format_report(drift: Drift, examples: int) -> str:
    lines = [
        f"Saved replies (distinct input hashes): {drift.total}",
        f"  unchanged by normalization: {drift.unchanged}",
        f"  would stop matching:        {len(drift.changed)}",
        f"  unverifiable (old hash did not recompute): {drift.unverifiable}",
    ]
    for input_hash, old, new in drift.changed[:examples]:
        changes = [
            f"    {key}: {old[key]!r} -> {new[key]!r}"
            for key in old
            if new.get(key) != old[key]
        ]
        lines.append(f"  {input_hash[:12]}")
        lines.extend(changes)
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--db", dest="database_path", default=DATABASE_PATH)
    parser.add_argument("--examples", type=int, default=10)
    args = parser.parse_args(argv)
    conn = sqlite3.connect(f"file:{args.database_path}?mode=ro", uri=True)
    try:
        print(format_report(find_drift(conn), args.examples))
    finally:
        conn.close()


if __name__ == "__main__":
    main()

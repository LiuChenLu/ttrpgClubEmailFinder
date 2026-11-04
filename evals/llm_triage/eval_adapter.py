"""Load the labeled eval CSV into the eval database that llm_triage.py can label.

Each distinct institution name becomes an institution with a synthetic negative
`unitid`; each eval row becomes a `search_results` row that Stage 2a "kept", so
the model sees every row. Aliases and website come from `--institutions-db`
(default: the main database, opened read-only). First the saved model replies
are copied from that database (`INSERT OR IGNORE`), so replies already paid for
are reused.

Usage:
    python evals/llm_triage/eval_adapter.py [labeled_csv] [--db data/eval_triage.sqlite]
        [--institutions-db data/database.sqlite]
Then label it and score it:
    python llm_triage.py --db data/eval_triage.sqlite
    python evals/llm_triage/eval_scorer.py --db data/eval_triage.sqlite
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import config
import db
from llm_triage import build_triage_input
from normalize_text import normalize_text, normalize_url
from triage_store import RESPONSE_COLUMNS

HERE = Path(__file__).resolve().parent
LABELED_CSV = HERE / "labeled_coverage.csv"
# The one search row every eval result points at; also how a rerun finds it.
EVAL_QUERY = "eval_adapter"


def open_read_only(path: str | os.PathLike) -> sqlite3.Connection | None:
    """The database at `path` without changing it (no migration, no backup), or
    None if there is no file.
    """
    if not os.path.exists(path):
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def copy_replies(source: sqlite3.Connection, conn: sqlite3.Connection) -> int:
    """Copy saved prompts and replies not already in `conn`; return the number of
    replies added. `run_id` is dropped: it names a run in the source database.
    """
    if not (_has_table(source, "llm_triage_prompt") and _has_table(source, "llm_triage_response")):
        return 0
    before = conn.execute("SELECT count(*) FROM llm_triage_response").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO llm_triage_prompt (prompt_hash, system_prompt, response_schema)"
        " VALUES (?, ?, ?)",
        source.execute(
            "SELECT prompt_hash, system_prompt, response_schema FROM llm_triage_prompt"
        ).fetchall(),
    )
    have = set(_columns(source, "llm_triage_response"))
    copied = [c for c in RESPONSE_COLUMNS if c != "run_id" and c in have]
    conn.executemany(
        f"INSERT OR IGNORE INTO llm_triage_response ({', '.join(copied)})"
        f" VALUES ({', '.join('?' for _ in copied)})",
        [tuple(r) for r in source.execute(
            f"SELECT {', '.join(copied)} FROM llm_triage_response"
        )],
    )
    return conn.execute("SELECT count(*) FROM llm_triage_response").fetchone()[0] - before


def load_official(source: sqlite3.Connection | None) -> dict[str, set[tuple[str, str]]]:
    """institution_name -> distinct (aliases JSON, official_website) pairs."""
    by_name: dict[str, set[tuple[str, str]]] = defaultdict(set)
    if source is None or not _has_table(source, "institutions"):
        return by_name
    for r in source.execute(
        "SELECT institution_name, aliases, official_website FROM institutions"
    ):
        by_name[r["institution_name"]].add((r["aliases"] or "", r["official_website"] or ""))
    return by_name


def eval_aliases(rows: list[dict]) -> str:
    """The eval rows' own `|`-separated aliases for one institution, as a JSON
    list, or "" when no row has any. Rows that disagree are an error.
    """
    values = {r["aliases"] for r in rows if r["aliases"]}
    if len(values) > 1:
        raise ValueError(f"{rows[0]['institution']}: eval rows give different aliases: {sorted(values)}")
    if not values:
        return ""
    return json.dumps([a.strip() for a in values.pop().split("|") if a.strip()])


def adapt_eval_csv(
    eval_csv: str | os.PathLike = LABELED_CSV,
    eval_db: str = config.EVAL_DATABASE_PATH,
    institutions_db: str | os.PathLike = config.DATABASE_PATH,
    *,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Load the eval into the eval database and return the eval row count.

    Safe to repeat: rows already there are left alone and no run is recorded
    when there is nothing new. `conn` lets a test pass its own connection.
    Raises ValueError, before writing, if an (institution, URL) pair repeats.
    """
    with open(eval_csv, newline="", encoding="utf-8") as f:
        eval_rows = list(csv.DictReader(f))

    seen: set[tuple[str, str]] = set()
    for r in eval_rows:
        key = (r["institution"], normalize_url(r["url"]))
        if key in seen:
            raise ValueError(f"duplicate (institution, url) in {eval_csv}: {key} (id {r['id']})")
        seen.add(key)

    by_institution: dict[str, list[dict]] = defaultdict(list)
    for r in eval_rows:
        by_institution[r["institution"]].append(r)

    source = open_read_only(institutions_db)
    own = conn is None
    conn = conn or db.connect(eval_db)
    try:
        official = load_official(source)
        missing = sorted(n for n in by_institution if n not in official)
        ambiguous = sorted(n for n in by_institution if len(official.get(n, ())) > 1)
        if missing:
            print(f"not in {institutions_db}, aliases left blank: {missing}")
        if ambiguous:
            print(f"several alias values in {institutions_db}, left blank: {ambiguous}")

        with conn:
            if source is not None:
                added = copy_replies(source, conn)
                if added:
                    print(f"copied {added} saved replies from {institutions_db}")
            _load_rows(conn, by_institution, official)
    finally:
        if source is not None:
            source.close()
        if own:
            conn.close()

    mismatches = domain_relation_mismatches(eval_rows, eval_db, conn=None if own else conn)
    if mismatches:
        print(f"domain_relation differs from the eval's value for: {mismatches}")
    return len(eval_rows)


def _load_rows(
    conn: sqlite3.Connection,
    by_institution: dict[str, list[dict]],
    official: dict[str, set[tuple[str, str]]],
) -> None:
    """Insert what's missing, inside the caller's transaction."""
    unitids: dict[str, int] = {}
    new_institutions = []
    for name, rows in by_institution.items():
        found = conn.execute(
            "SELECT unitid FROM institutions WHERE institution_name = ? AND unitid < 0",
            (normalize_text(name),),
        ).fetchone()
        if found:
            unitids[name] = found[0]
            continue
        # Next free negative id, so existing eval rows keep theirs.
        low = conn.execute("SELECT min(unitid) FROM institutions").fetchone()[0]
        unitid = min(low or 0, 0) - 1 - len(new_institutions)
        unitids[name] = unitid
        pairs = official.get(name, set())
        aliases, website = next(iter(pairs)) if len(pairs) == 1 else ("", "")
        # A value in the eval row wins; the eval's domain stands in for a
        # website the institutions database lacks.
        new_institutions.append((
            unitid, normalize_text(name), eval_aliases(rows) or aliases or json.dumps([]),
            website or rows[0]["institution_domain"],
        ))

    existing = {
        (r["unitid"], r["result_url"])
        for r in conn.execute("SELECT unitid, result_url FROM search_results WHERE unitid < 0")
    }
    new_results = [
        (unitids[r["institution"]], normalize_url(r["url"]), normalize_text(r["title"]))
        for rows in by_institution.values() for r in rows
        if (unitids[r["institution"]], normalize_url(r["url"])) not in existing
    ]
    if not new_institutions and not new_results:
        return

    search_run = db.start_run(conn, "1", {"eval": True}, note="eval_adapter")
    rule_run = db.start_run(conn, "2a", {"eval": True}, note="eval_adapter")
    conn.executemany(
        "INSERT INTO institutions (unitid, run_id, institution_name, aliases,"
        " official_website, kept) VALUES (?, ?, ?, ?, ?, 1)",
        [(u, search_run, n, a, w) for u, n, a, w in new_institutions],
    )
    search = conn.execute(
        "SELECT search_id FROM search WHERE search_query = ?", (EVAL_QUERY,)
    ).fetchone()
    if search:
        search_id = search[0]
    else:
        search_id = conn.execute(
            "INSERT INTO search (run_id, unitid, search_query, params_json, status)"
            " VALUES (?, ?, ?, ?, 'ok')",
            (search_run, new_results[0][0], EVAL_QUERY, json.dumps({"eval": True})),
        ).lastrowid
    for unitid, url, title in new_results:
        result_id = conn.execute(
            "INSERT INTO search_results (unitid, first_search_id, result_url,"
            " result_title, raw_content_status) VALUES (?, ?, ?, ?, 'missing')",
            (unitid, search_id, url, title),
        ).lastrowid
        # Pretend Stage 2a kept every row, so the model sees all of them.
        conn.execute(
            "INSERT INTO search_result_rule_decision (search_result_id, run_id, kept)"
            " VALUES (?, ?, 1)",
            (result_id, rule_run),
        )
    db.finish_run(conn, search_run)
    db.finish_run(conn, rule_run)


def domain_relation_mismatches(
    eval_rows: list[dict], eval_db: str, *, conn: sqlite3.Connection | None = None
) -> list[str]:
    """Eval ids whose domain_relation, as the pipeline computes it from the
    loaded institution and URL, differs from the value the eval was labeled with.
    """
    own = conn is None
    conn = conn or db.connect(eval_db)
    try:
        loaded = {
            (r["institution_name"], r["result_url"]): r
            for r in conn.execute(
                "SELECT i.institution_name, i.aliases, i.official_website,"
                " sr.result_url, sr.result_title FROM search_results sr"
                " JOIN institutions i ON i.unitid = sr.unitid"
            )
        }
    finally:
        if own:
            conn.close()
    return [
        e["id"]
        for e in eval_rows
        if (row := loaded.get((normalize_text(e["institution"]), normalize_url(e["url"]))))
        and build_triage_input(row)["domain_relation"] != e["domain_relation"]
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("eval_csv", nargs="?", default=LABELED_CSV)
    parser.add_argument("--db", default=config.EVAL_DATABASE_PATH)
    parser.add_argument("--institutions-db", default=config.DATABASE_PATH)
    args = parser.parse_args()
    count = adapt_eval_csv(args.eval_csv, args.db, args.institutions_db)
    print(f"{count} eval rows in {args.db}")

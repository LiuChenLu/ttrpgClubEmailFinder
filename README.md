# TTRPG Club Email Finder

A pipeline that finds contact info (email, Discord) for tabletop-RPG and gaming
clubs at US colleges. It starts from the IPEDS institution list, searches for
club pages with Tavily, filters the results, re-fetches JavaScript-heavy pages
with Playwright, and extracts contact signals into a CSV.

**Current state:** the pipeline runs end to end and writes one row per search
result with contact signals. It does not yet identify individual clubs, check
which school a page belongs to, or use an LLM. Those are planned; see
[`specs/`](specs/README.md).

## Running it

Each stage is a script that reads the previous stage's CSV and writes its own
under `data/` (gitignored). The stage table is in
[`docs/architecture.md`](docs/architecture.md).

```bash
python build_institution_dataset.py
python fetch_candidates.py --unitids 129020   # Stage 1, a cheap sample
python filter_candidates.py --unitids 129020 --cache-only  # Stage 2a, then 2b
python render_candidates.py
python extract_contact_info.py
```

Stage 2b saves every Gemini reply and each run's decisions in
`data/database.sqlite`, so a rerun reuses the replies for free; drop
`--cache-only` to call Gemini for replies not saved yet. List and compare
runs with `python compare_triage_runs.py --list` (usage is in the script's
docstring; details in
[`docs/stages/stage2_filter_candidates.md`](docs/stages/stage2_filter_candidates.md)).

Stages 0, 1, 2a and 2b read and write `data/database.sqlite`
(`--db` to use another file). Stages 3 and 4 still take `--input` and
`--output`; they move to the database in later phases of
[`specs/backlog/sqlite_migration.md`](specs/backlog/sqlite_migration.md), and
until then nothing produces the CSVs they read. Stage 1 searches every kept
institution unless `--unitids` or `--unitids-file` limits it, and skips searches
already saved. A full run is `python fetch_candidates.py --yes`; it spends
Tavily credits, so check
[`docs/stages/stage1_fetch_candidates.md`](docs/stages/stage1_fetch_candidates.md)
first.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
playwright install chromium
```

- Create a `.env` file in the repository root with `TAVILY_API_KEY=...`
  (gitignored). Stages 1 and 3 need it.
- Stage 0 needs the IPEDS Access database at the path in `config.py`
  (`IPEDS_DB_PATH`) and the `mdb-export` command from `mdbtools`.
- Stage 2b and the scratch scripts in `tmp/` use `google-genai`, which the base
  install includes. It reads `GEMINI_API_KEY` from `.env`.

## Tests

```bash
python -m pytest -q
```

They run offline. Known mismatches between code and intent are in
[`docs/known_bugs.md`](docs/known_bugs.md).

## Where to look

| Path               | What it holds                                                  |
| ------------------ | -------------------------------------------------------------- |
| `*.py` (top level) | Stage scripts and shared helpers                               |
| `schema.py`        | Column lists, decision values and discard reasons              |
| `config.py`        | Constants and paths                                            |
| `config/`          | Word lists and query templates the code reads                  |
| `tests/`           | pytest tests                                                   |
| `docs/`            | **What is implemented.** Describes the code at HEAD            |
| `specs/`           | **What is planned.** Not implemented; safe to iterate on       |
| `data/`, `tmp/`    | Local data and scratch scripts (gitignored)                    |
| `AGENTS.md`        | Instructions for AI coding agents                              |

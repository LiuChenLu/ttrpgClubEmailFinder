"""Runs Stages 3 and 4 on a fixture Stage 2 CSV, offline, and checks each
stage's output against the column lists in schema.py. This is what catches a
stage that stops producing a column the next stage needs. Stages 1 and 2a are on
the database and are tested in test_fetch_candidates.py and
test_rule_based_filtering.py; until Stage 3 moves, nothing produces this CSV."""

import csv

import pytest

import extract_contact_info
import render_candidates
import schema

# Longer than config.SHORT_CONTENT_CHARS, so Stage 3 never needs Playwright.
LONG_PAGE = "Email club@example.edu or discord.gg/abc123. " + "Meets weekly. " * 100


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return reader.fieldnames, list(reader)


def filtered_row(decision, url, title):
    return {
        "decision": decision, "unitid": "0", "college_name": "College 0",
        "aliases": "Example U", "generated_aliases": "Example", "city": "Town",
        "website": "https://example.edu", "search_query": "College 0 club",
        "result_title": title, "result_url": url,
        "result_snippet": "Join us", "raw_content_status": "succeeded",
        "raw_content_length": str(len(LONG_PAGE)), "result_raw_content": LONG_PAGE,
        "club_keywords_found_in_snippet": "", "ttrpg_keywords_found_in_snippet": "",
    }


def write_filtered_csv(path):
    rows = [
        filtered_row(schema.KEEP, "https://example.edu/clubs/tabletop", "Tabletop Club"),
        filtered_row(schema.discard_decision(schema.REASON_PDF),
                     "https://example.edu/files/guide.pdf", "Tabletop Club guide"),
        filtered_row(schema.discard_decision(schema.REASON_NO_KEYWORDS),
                     "https://example.edu/dining", "Dining hall"),
    ]
    with path.open("w", newline="", encoding="utf-8") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=schema.FILTERED_FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


class FakeRenderer:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def fetch_text(self, url):
        pytest.fail("every kept row has long content, so nothing needs rendering")


@pytest.fixture
def pipeline_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(render_candidates, "PlaywrightRenderer", FakeRenderer)
    paths = {
        name: tmp_path / f"{name}.csv" for name in ("filtered", "rendered", "contacts")
    }
    write_filtered_csv(paths["filtered"])
    render_candidates.main(str(paths["filtered"]), str(paths["rendered"]))
    extract_contact_info.main(str(paths["rendered"]), str(paths["contacts"]))
    return paths


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("filtered", schema.FILTERED_FIELDNAMES),
        ("rendered", schema.RENDERED_FIELDNAMES),
        ("contacts", schema.CONTACT_FIELDNAMES),
    ],
)
def test_each_stage_writes_exactly_the_schema_columns(pipeline_outputs, name, expected):
    fieldnames, _ = read_csv(pipeline_outputs[name])

    assert fieldnames == expected


def test_decisions_survive_every_stage_and_only_keep_is_scanned(pipeline_outputs):
    _, rows = read_csv(pipeline_outputs["contacts"])

    assert [r["decision"] for r in rows] == [
        schema.KEEP,
        schema.discard_decision(schema.REASON_PDF),
        schema.discard_decision(schema.REASON_NO_KEYWORDS),
    ]
    assert [r["has_contact_signal"] for r in rows] == ["True", "False", "False"]
    assert rows[0]["email_found"] == "club@example.edu"
    assert rows[0]["discord_found"] == "discord.gg/abc123"


def test_every_decision_value_is_keep_or_a_known_discard_reason(pipeline_outputs):
    _, rows = read_csv(pipeline_outputs["filtered"])
    allowed = {schema.KEEP, *map(schema.discard_decision, schema.DISCARD_REASONS)}

    assert {r["decision"] for r in rows} <= allowed


def test_stage_two_drops_result_score_and_stage_three_drops_keyword_columns():
    assert "result_score" in schema.SEARCH_RESULTS_FIELDNAMES
    assert "result_score" not in schema.FILTERED_FIELDNAMES
    assert not set(schema.KEYWORD_FIELDNAMES) & set(schema.RENDERED_FIELDNAMES)

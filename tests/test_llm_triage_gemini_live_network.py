"""Live Stage 2b tests: these call the real Gemini API over the network.

They spend Gemini quota, so they are skipped unless RUN_GEMINI_LIVE_TESTS=1 is
set. An agent must never set it without the user's approval (see AGENTS.md).

    RUN_GEMINI_LIVE_TESTS=1 python -m pytest tests/test_llm_triage_gemini_live_network.py

Model output varies, so these check the shape of the result (a valid, evidence
checked reply) and not one exact label.
"""

import os

import pytest

import config
import db
import gemini_client_util
import llm_triage
import schema

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_GEMINI_LIVE_TESTS") != "1",
    reason="live Gemini test: set RUN_GEMINI_LIVE_TESTS=1 to run (spends quota)",
)

ROW = {
    "institution_name": "Champlain College",
    "aliases": "[]",
    "official_website": "https://www.champlain.edu",
    "result_title": "Tabletop Games Club | Champlain College, Burlington, VT",
    "result_url": (
        "https://www.champlain.edu/clubs-activities-affinity-groups/"
        "tabletop-games-club"
    ),
}


def test_label_result_returns_a_reply_that_passes_the_response_checks():
    triage_input = llm_triage.build_triage_input(ROW)

    response = gemini_client_util.label_result(triage_input)

    labels = llm_triage.check_evidence(
        llm_triage.validate_response(response), triage_input
    )
    assert set(labels) == set(schema.TRIAGE_LABEL_FIELDNAMES)


def test_run_stage_labels_a_result_and_saves_the_reply():
    conn = db.connect(":memory:")
    conn.execute(
        "INSERT INTO institutions (unitid, institution_name, aliases,"
        " official_website, kept) VALUES (1, ?, ?, ?, 1)",
        (ROW["institution_name"], ROW["aliases"], ROW["official_website"]),
    )
    conn.execute(
        "INSERT INTO search_results (search_result_id, unitid, result_url,"
        " result_title) VALUES (1, 1, ?, ?)",
        (ROW["result_url"], ROW["result_title"]),
    )
    conn.execute(
        "INSERT INTO search_result_rule_decision (search_result_id, kept) VALUES (1, 1)"
    )
    conn.commit()
    run_id = db.start_run(conn, "2b", llm_triage.run_args(False))

    llm_triage.run_stage(conn, run_id=run_id, unitids=None)

    row = conn.execute("SELECT * FROM triage_decision").fetchone()
    assert row["status"] is None
    assert row["page_type"] in schema.TRIAGE_ENUM_VALUES["page_type"]
    reply = conn.execute("SELECT model, run_id FROM llm_triage_response").fetchone()
    assert tuple(reply) == (config.TRIAGE_MODEL, run_id)

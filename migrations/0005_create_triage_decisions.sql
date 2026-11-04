-- Stage 2b decisions on the database. Described in docs/data_flow.md
-- (triage_decision) and docs/stages/stage2_filter_candidates.md (llm_triage_*).
-- No BEGIN/COMMIT and no PRAGMA user_version here: db.migrate wraps the file in
-- one transaction together with the version bump.

-- Keyed to CSV rows, and derived from the saved replies: rebuildable, not paid.
DROP TABLE llm_triage_result;
DROP TABLE llm_triage_run;

-- The run whose call paid for the reply. NULL for replies saved before 0005.
ALTER TABLE llm_triage_response ADD COLUMN run_id INTEGER REFERENCES run(run_id);

-- Derived, kept for every run so runs can be compared.
CREATE TABLE triage_decision (
    run_id INTEGER REFERENCES run(run_id),
    search_result_id INTEGER REFERENCES search_results(search_result_id),
    input_hash TEXT,
    attempt INTEGER,                -- NULL when there is no usable reply
    title_evidence_for_page_type TEXT,
    url_evidence_for_page_type TEXT,
    page_type TEXT,
    page_type_certainty TEXT,
    title_evidence_for_institution TEXT,
    url_evidence_for_institution TEXT,
    institution TEXT,
    institution_certainty TEXT,
    status TEXT,                    -- schema.TRIAGE_STATUSES; NULL on success
    kept INTEGER,
    exclusion_reason TEXT,          -- schema.TRIAGE_EXCLUSION_REASONS; NULL if kept
    PRIMARY KEY (run_id, search_result_id),
    FOREIGN KEY (input_hash, attempt) REFERENCES llm_triage_response(input_hash, attempt)
) STRICT;
CREATE INDEX triage_decision_input_hash_idx ON triage_decision(input_hash);
-- triage_decision_current looks rows up by result; the primary key starts with run_id.
CREATE INDEX triage_decision_search_result_idx ON triage_decision(search_result_id);

-- One row per result: the latest run that labeled it, else the latest run, so a
-- --cache-only cache_miss never hides a real label.
CREATE VIEW triage_decision_current AS
SELECT td.*
FROM triage_decision td
WHERE td.run_id = (
    SELECT t2.run_id FROM triage_decision t2
    WHERE t2.search_result_id = td.search_result_id
    ORDER BY (t2.page_type IS NOT NULL) DESC, t2.run_id DESC
    LIMIT 1
);

-- What Stages 3 and 4 read: kept by 2a and by the current 2b decision.
CREATE VIEW candidate AS
SELECT rk.*, i.institution_name, i.aliases, i.official_website
FROM rule_kept rk
JOIN triage_decision_current td
  ON td.search_result_id = rk.search_result_id AND td.kept = 1
JOIN institutions i ON i.unitid = rk.unitid;

-- Stage 2b runs with their settings pulled out of args_json, for
-- compare_triage_runs.py.
CREATE VIEW triage_run AS
SELECT run_id, parent_run_id, started_at, finished_at, git_commit, git_dirty, note,
       json_extract(args_json, '$.model') AS model,
       json_extract(args_json, '$.prompt_hash') AS prompt_hash,
       json_extract(args_json, '$.prompt_version') AS prompt_version,
       json_extract(args_json, '$.temperature') AS temperature,
       json_extract(args_json, '$.thinking_level') AS thinking_level,
       json_extract(args_json, '$.cache_only') AS cache_only
FROM run
WHERE stage = '2b';

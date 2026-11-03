-- Runs, the institutions table, and protection of the paid Stage 2b tables.
-- Described in docs/data_flow.md. No BEGIN/COMMIT and no PRAGMA user_version
-- here: db.migrate wraps the file in one transaction together with the version
-- bump.

-- One row per stage run, for every stage. A NULL finished_at means the run
-- crashed or is still going.
CREATE TABLE run (
    run_id INTEGER PRIMARY KEY,
    stage TEXT,                                     -- schema.STAGES
    parent_run_id INTEGER REFERENCES run(run_id),   -- the pipeline run, if any
    args_json TEXT,
    git_commit TEXT,
    git_dirty INTEGER,                              -- changed or untracked files; NULL outside git
    started_at TEXT DEFAULT (datetime('now')),
    finished_at TEXT,
    note TEXT
) STRICT;

-- Derived from IPEDS by Stage 0. Rows are never deleted, because fact tables
-- point at them: an institution that leaves the source is marked instead.
CREATE TABLE institutions (
    unitid INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),          -- last Stage 0 run that wrote the row
    institution_name TEXT,                          -- IPEDS INSTNM
    aliases TEXT,                                   -- JSON list of official IPEDS aliases
    official_website TEXT,                          -- IPEDS WEBADDR
    city TEXT,
    miles_to_hartford REAL,
    kept INTEGER,                                   -- 1 = searched by Stage 1
    exclusion_reason TEXT                           -- schema.INSTITUTION_EXCLUSION_REASONS; NULL if kept
) STRICT;

-- The institutions a run was limited to. A run with no rows here had no scope.
CREATE TABLE run_scope (
    run_id INTEGER REFERENCES run(run_id),
    unitid INTEGER REFERENCES institutions(unitid),
    PRIMARY KEY (run_id, unitid)
) STRICT;

-- The saved model replies and their prompts cost money to recreate. A later
-- migration that must rebuild either drops its trigger first and says why.
CREATE TRIGGER llm_triage_prompt_no_delete BEFORE DELETE ON llm_triage_prompt
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

CREATE TRIGGER llm_triage_response_no_delete BEFORE DELETE ON llm_triage_response
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

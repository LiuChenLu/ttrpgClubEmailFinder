-- Stage 3 page fetches, the pages' chosen text, and the Stage 4 regex
-- pre-signal. Described in docs/data_flow.md.
-- No BEGIN/COMMIT and no PRAGMA user_version here: db.migrate wraps the file in
-- one transaction together with the version bump.

-- Fact: one row per fetch attempt, failures included.
CREATE TABLE page_fetch (
    page_fetch_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),
    url TEXT,
    method TEXT,                    -- schema.FETCH_METHODS: tavily_extract | playwright
    status TEXT,                    -- schema.FETCH_STATUSES: succeeded | succeeded_empty |
                                    --   failed_per_url | failed_exception | no_response_entry
    content TEXT,                   -- NULL unless succeeded
    raw_response TEXT,              -- extract reply JSON, untouched; NULL for playwright
    error TEXT,
    fetched_at TEXT DEFAULT (datetime('now'))
) STRICT;
CREATE INDEX page_fetch_lookup_idx ON page_fetch(url, method);

-- Derived: one row per candidate Stage 3 handled. No row means "not handled
-- yet", which is how a rerun finds the work left.
CREATE TABLE rendered_search_result (
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    content_source TEXT,            -- schema.CONTENT_SOURCES: search | extract | playwright | none
    page_fetch_id INTEGER REFERENCES page_fetch(page_fetch_id)  -- set iff extract/playwright
) STRICT;

-- Derived: regex pre-signal for the Stage 4 LLM. A rerun replaces the rows in
-- its scope.
CREATE TABLE contact_signal (
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    has_contact_signal INTEGER,
    emails TEXT,                    -- JSON list
    discord_invites TEXT            -- JSON list
) STRICT;

-- Fetches cost Tavily credits or network time to recreate.
CREATE TRIGGER page_fetch_no_delete BEFORE DELETE ON page_fetch
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

-- The page text Stage 3 settled on. 'search' text stays in
-- search_results.result_raw_content and is never copied.
CREATE VIEW search_result_content AS
SELECT r.search_result_id, r.content_source,
       CASE r.content_source
           WHEN 'search' THEN sr.result_raw_content
           WHEN 'none'   THEN NULL
           ELSE pf.content
       END AS content
FROM rendered_search_result r
JOIN search_results sr ON sr.search_result_id = r.search_result_id
LEFT JOIN page_fetch pf ON pf.page_fetch_id = r.page_fetch_id;

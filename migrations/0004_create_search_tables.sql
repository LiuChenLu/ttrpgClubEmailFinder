-- Stage 1 searches and Stage 2a rule decisions. Described in docs/data_flow.md.
-- No BEGIN/COMMIT and no PRAGMA user_version here: db.migrate wraps the file in
-- one transaction together with the version bump.

-- Fact: one row per Tavily search() call, errors included.
CREATE TABLE search (
    search_id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES run(run_id),
    unitid INTEGER REFERENCES institutions(unitid),
    search_query TEXT,
    params_json TEXT,               -- depth, max_results, country, exclude_domains, raw content flag
    status TEXT,                    -- schema.SEARCH_STATUSES: ok | no_results | error
    error TEXT,                     -- str(exception); NULL unless error
    raw_response TEXT,              -- Tavily's reply as JSON, untouched; NULL on error
    searched_at TEXT DEFAULT (datetime('now'))
) STRICT;
CREATE INDEX search_lookup_idx ON search(unitid, search_query);

-- Fact: one row per (institution, URL). The first sighting's text wins.
CREATE TABLE search_results (
    search_result_id INTEGER PRIMARY KEY,
    unitid INTEGER REFERENCES institutions(unitid),
    first_search_id INTEGER REFERENCES search(search_id),
    result_url TEXT,
    result_title TEXT,
    result_score REAL,
    raw_content_status TEXT,        -- schema.RAW_CONTENT_STATUSES: succeeded | empty | missing
    result_raw_content TEXT,        -- NULL unless succeeded
    UNIQUE (unitid, result_url)
) STRICT;

-- Fact: one snippet per (result, search).
CREATE TABLE search_result_snippet (
    search_result_id INTEGER REFERENCES search_results(search_result_id),
    search_id INTEGER REFERENCES search(search_id),
    snippet TEXT,
    PRIMARY KEY (search_result_id, search_id)
) STRICT;

-- Derived: Stage 2a. A rerun replaces the rows in its scope.
CREATE TABLE search_result_rule_decision (
    search_result_id INTEGER PRIMARY KEY REFERENCES search_results(search_result_id),
    run_id INTEGER REFERENCES run(run_id),
    kept INTEGER,
    exclusion_reason TEXT,          -- schema.RULE_EXCLUSION_REASONS; NULL if kept
    club_keywords_found TEXT,       -- JSON list
    ttrpg_keywords_found TEXT       -- JSON list
) STRICT;

-- Searches cost Tavily credits to recreate.
CREATE TRIGGER search_no_delete BEFORE DELETE ON search
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

CREATE TRIGGER search_results_no_delete BEFORE DELETE ON search_results
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

CREATE TRIGGER search_result_snippet_no_delete BEFORE DELETE ON search_result_snippet
BEGIN
    SELECT RAISE(ABORT, 'fact table: costs money to recreate');
END;

-- Snippets of one result joined in search_id order. SQLite doesn't guarantee
-- group_concat honours the subquery order before 3.44: don't depend on it.
CREATE VIEW search_result_snippets AS
SELECT search_result_id, group_concat(snippet, char(10) || char(10)) AS result_snippet
FROM (SELECT * FROM search_result_snippet ORDER BY search_result_id, search_id)
GROUP BY search_result_id;

CREATE VIEW rule_kept AS
SELECT sr.*, s.result_snippet
FROM search_results sr
JOIN search_result_rule_decision rd
  ON rd.search_result_id = sr.search_result_id AND rd.kept = 1
LEFT JOIN search_result_snippets s ON s.search_result_id = sr.search_result_id;

-- Stage 2 inspection view. Described in docs/stages/stage2_filter_candidates.md.
-- No BEGIN/COMMIT and no PRAGMA user_version here: db.migrate wraps the file in
-- one transaction together with the version bump.

DROP VIEW IF EXISTS llm_filtered;

CREATE VIEW llm_filtered AS
WITH
latest_stage1 AS (
    SELECT rs.unitid, MAX(rs.run_id) AS run_id
    FROM run_scope rs
    JOIN run r ON r.run_id = rs.run_id AND r.stage = '1'
    GROUP BY rs.unitid
),
latest_stage2a AS (
    SELECT rs.unitid, MAX(rs.run_id) AS run_id
    FROM run_scope rs
    JOIN run r ON r.run_id = rs.run_id AND r.stage = '2a'
    GROUP BY rs.unitid
),
latest_stage2b AS (
    SELECT rs.unitid, MAX(rs.run_id) AS run_id
    FROM run_scope rs
    JOIN run r ON r.run_id = rs.run_id AND r.stage = '2b'
    GROUP BY rs.unitid
),
latest_run_hits AS (
    SELECT s.unitid, s.run_id AS search_run_id,
           ss.search_result_id, ss.snippet
    FROM latest_stage1 l
    JOIN search s ON s.unitid = l.unitid AND s.run_id = l.run_id
    JOIN search_result_snippet ss ON ss.search_id = s.search_id
),
returned AS (
    SELECT unitid, search_run_id, search_result_id,
           group_concat(snippet, char(10) || char(10)) AS result_snippet
    FROM latest_run_hits
    GROUP BY unitid, search_run_id, search_result_id
)
SELECT
    x.unitid,
    x.search_run_id,
    rd.run_id AS rule_run_id,
    td.run_id AS triage_run_id,
    CASE
        WHEN rd.search_result_id IS NULL THEN 'no 2a decision'
        WHEN rd.kept = 0 THEN 'discard (rule: ' || rd.exclusion_reason || ')'
        WHEN td.search_result_id IS NULL THEN 'kept (no 2b decision)'
        WHEN td.kept = 0 THEN 'discard (LLM: ' || td.exclusion_reason || ')'
        WHEN td.status IS NOT NULL THEN 'kept (LLM status: ' || td.status || ')'
        ELSE 'keep'
    END AS decision,
    i.institution_name,
    sr.result_url,
    sr.result_title,
    sr.raw_content_status,
    sr.result_raw_content,
    x.result_snippet
FROM returned x
JOIN search_results sr ON sr.search_result_id = x.search_result_id
JOIN institutions i ON i.unitid = x.unitid
LEFT JOIN latest_stage2a lr ON lr.unitid = x.unitid
LEFT JOIN search_result_rule_decision rd
    ON rd.search_result_id = x.search_result_id AND rd.run_id = lr.run_id
LEFT JOIN latest_stage2b lt ON lt.unitid = x.unitid
LEFT JOIN triage_decision td
    ON td.search_result_id = x.search_result_id AND td.run_id = lt.run_id;

-- Stage 2 inspection view. Preserve the scope from migration 0008 and expose
-- the triage labels with their database column names and values.
-- No BEGIN/COMMIT and no PRAGMA user_version here: db.migrate wraps the file in
-- one transaction together with the version bump.

DROP VIEW IF EXISTS llm_filtered;

CREATE VIEW llm_filtered AS
WITH
latest_stage1_run AS (
    SELECT run_id, args_json
    FROM run
    WHERE stage = '1'
    ORDER BY run_id DESC
    LIMIT 1
),
target_institutions AS (
    SELECT rs.unitid
    FROM latest_stage1_run l
    JOIN run_scope rs ON rs.run_id = l.run_id
    WHERE json_extract(l.args_json, '$.unitids_file') = 1

    UNION

    SELECT i.unitid
    FROM institutions i
    WHERE COALESCE(
        (SELECT json_extract(args_json, '$.unitids_file')
         FROM latest_stage1_run),
        0
    ) != 1
      AND i.kept = 1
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
returned AS (
    SELECT sr.unitid, sr.search_result_id,
           MAX(COALESCE(s.run_id, first_search.run_id)) AS search_run_id
    FROM target_institutions t
    JOIN search_results sr ON sr.unitid = t.unitid
    JOIN search first_search ON first_search.search_id = sr.first_search_id
    LEFT JOIN search_result_snippet ss
        ON ss.search_result_id = sr.search_result_id
    LEFT JOIN search s ON s.search_id = ss.search_id
    GROUP BY sr.unitid, sr.search_result_id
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
    snippets.result_snippet,
    td.title_evidence_for_page_type,
    td.url_evidence_for_page_type,
    td.page_type,
    td.page_type_certainty,
    td.title_evidence_for_institution,
    td.url_evidence_for_institution,
    td.institution,
    td.institution_certainty,
    td.status,
    td.kept,
    td.exclusion_reason
FROM returned x
JOIN search_results sr ON sr.search_result_id = x.search_result_id
JOIN institutions i ON i.unitid = x.unitid
JOIN search_result_snippets snippets
    ON snippets.search_result_id = x.search_result_id
LEFT JOIN latest_stage2a lr ON lr.unitid = x.unitid
LEFT JOIN search_result_rule_decision rd
    ON rd.search_result_id = x.search_result_id AND rd.run_id = lr.run_id
LEFT JOIN latest_stage2b lt ON lt.unitid = x.unitid
LEFT JOIN triage_decision td
    ON td.search_result_id = x.search_result_id AND td.run_id = lt.run_id;

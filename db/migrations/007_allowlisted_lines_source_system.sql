-- 007_allowlisted_lines_source_system.sql
-- Expose source_system on allowlisted line views for multi-state filtering (appended at end).

CREATE OR REPLACE VIEW v_allowlisted_lines_all AS
SELECT
  rl.line_id,
  rl.version_id,
  vr.logical_report_id,
  vr.committee_ns_id,
  vr.agency_filing_id,
  rl.agency_item_id,
  rl.schedule,
  rl.tx_code,
  rl.tx_code_desc,
  rl.tx_date,
  rl.amount_cents,
  rl.direction,
  rl.is_subitem,
  rl.participant_role,
  rl.entity_kind,
  rl.participant_name,
  rl.participant_ns_committee_id,
  rl.targeted_candidate_ns_id,
  rl.targeted_candidate_name,
  rl.is_supported,
  rl.reported_employer,
  rl.reported_occupation,
  rl.city,
  rl.state,
  rl.zip_code,
  rl.purpose_description,
  rl.tender_type,
  rl.row_fingerprint,
  rl.source_system
FROM reported_lines rl
INNER JOIN v_report_versions_history vr
  ON vr.version_id = rl.version_id
WHERE NOT EXISTS (
  SELECT 1
  FROM suppressions s
  WHERE s.source_system = rl.source_system
    AND s.lifted_at IS NULL
    AND (
      (s.target_type = 'line' AND s.target_id = (rl.version_id || ':' || rl.schedule || ':' || rl.agency_item_id))
      OR (
        s.target_type = 'participant_mention'
        AND s.target_id = odp_participant_mention_key(rl.participant_name, rl.city, rl.state, rl.zip_code)
      )
    )
)
AND NOT EXISTS (
  SELECT 1
  FROM quarantined_items qi
  WHERE qi.source_system = rl.source_system
    AND qi.status = 'active'
    AND (
      (qi.scope = 'file' AND (qi.schedule IS NULL OR qi.schedule = rl.schedule))
      OR (qi.scope = 'filing' AND qi.agency_filing_id = vr.agency_filing_id)
    )
);

CREATE OR REPLACE VIEW v_allowlisted_lines AS
SELECT l.*
FROM v_allowlisted_lines_all l
INNER JOIN v_current_reports cr
  ON cr.version_id = l.version_id
WHERE cr.superseded_at IS NULL;

GRANT SELECT ON v_allowlisted_lines_all, v_allowlisted_lines TO odp_portal_ro;

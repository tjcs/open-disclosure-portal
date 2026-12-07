-- 008_search_tsv_allowlisted_views.sql
-- Expose allowlisted generated search_tsv columns (non-street fields only) on
-- v_allowlisted_lines_all, v_allowlisted_lines, and v_committee_profiles so
-- multi-state full-text search uses the GIN indexes at 2.45M+ row scale.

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
  rl.source_system,
  rl.search_tsv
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

CREATE OR REPLACE VIEW v_committee_profiles AS
WITH cur AS MATERIALIZED (
  SELECT * FROM v_current_reports
),
stats AS MATERIALIZED (
  SELECT
    committee_ns_id,
    count(*)::BIGINT AS report_count,
    bool_or(totals_withheld) AS any_withheld
  FROM cur
  GROUP BY committee_ns_id
)
SELECT DISTINCT ON (c.committee_ns_id)
  c.committee_ns_id,
  c.source_system,
  c.agency_filer_id,
  c.name,
  c.candidate_first_name,
  c.candidate_last_name,
  c.account_type_code,
  c.committee_type,
  c.office_sought,
  c.district_name,
  c.party,
  c.city,
  c.state,
  c.zip_code,
  c.organization_date,
  c.closed_date,
  c.is_active,
  c.official_url,
  cr.version_id AS latest_version_id,
  cr.logical_report_id AS latest_logical_report_id,
  cr.report_family AS latest_report_family,
  cr.period_start AS latest_period_start,
  cr.period_end AS latest_period_end,
  cr.agency_filed_at AS latest_agency_filed_at,
  cr.raised_cents,
  cr.spent_cents,
  cr.cash_on_hand_cents,
  cr.loans_cents,
  cr.debts_cents,
  COALESCE(cr.totals_withheld, st.any_withheld, FALSE) AS totals_withheld,
  cr.withheld_reason,
  cr.reconciliation_status,
  cr.reconciliation_gap_cents,
  cr.reconciliation_gap_class,
  cr.reconciliation_notes,
  COALESCE(cr.excluded_schedules, '{}'::TEXT[]) AS excluded_schedules,
  COALESCE(st.report_count, 0::BIGINT) AS report_count,
  c.search_tsv
FROM committees c
LEFT JOIN cur cr
  ON cr.committee_ns_id = c.committee_ns_id
 AND NOT cr.is_fast_notice
LEFT JOIN stats st
  ON st.committee_ns_id = c.committee_ns_id
WHERE NOT EXISTS (
  SELECT 1
  FROM suppressions s
  WHERE s.source_system = c.source_system
    AND s.lifted_at IS NULL
    AND s.target_type = 'committee'
    AND s.target_id = c.committee_ns_id
)
ORDER BY
  c.committee_ns_id,
  cr.period_end DESC NULLS LAST,
  cr.agency_filed_at DESC NULLS LAST,
  cr.first_seen_at DESC NULLS LAST;

GRANT SELECT ON v_allowlisted_lines_all, v_allowlisted_lines, v_committee_profiles TO odp_portal_ro;

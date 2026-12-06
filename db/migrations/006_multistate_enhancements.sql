-- 006_multistate_enhancements.sql
-- Multi-state view & index enhancements for State #2 (tx_tec) and future jurisdictions.

-- Multi-state lookup indexes
CREATE INDEX IF NOT EXISTS idx_committees_source_system
  ON committees (source_system, is_active);

CREATE INDEX IF NOT EXISTS idx_report_versions_source_release
  ON report_versions (source_system, release_id);

CREATE INDEX IF NOT EXISTS idx_reported_lines_targeted_ie_multistate
  ON reported_lines (tx_date DESC NULLS LAST, line_id DESC)
  WHERE schedule IN ('ie_misc', 'ie_direct') OR tx_code = '315';

-- Update v_targeted_ies to include Texas Direct Campaign Expenditures (ie_direct)
CREATE OR REPLACE VIEW v_targeted_ies AS
WITH ie_lines AS MATERIALIZED (
  SELECT
    rl.line_id,
    rl.version_id,
    rl.source_system,
    rl.agency_item_id,
    rl.schedule,
    rl.tx_date,
    rl.amount_cents,
    rl.tx_code,
    rl.participant_name,
    rl.city,
    rl.state,
    rl.zip_code,
    rl.targeted_candidate_ns_id,
    rl.targeted_candidate_name,
    rl.is_supported,
    rl.purpose_description
  FROM reported_lines rl
  WHERE rl.schedule IN ('ie_misc', 'ie_direct')
     OR rl.tx_code = '315'
)
SELECT
  rl.line_id,
  rl.version_id,
  cr.logical_report_id,
  cr.source_system,
  cr.committee_ns_id,
  cr.committee_name,
  cr.agency_filing_id,
  cr.agency_filed_at,
  rl.tx_date,
  rl.amount_cents,
  rl.tx_code,
  rl.participant_name,
  rl.city,
  rl.state,
  rl.zip_code,
  rl.targeted_candidate_ns_id,
  rl.targeted_candidate_name,
  rl.is_supported,
  rl.purpose_description,
  cr.official_url
FROM ie_lines rl
INNER JOIN v_current_reports cr
  ON cr.version_id = rl.version_id
WHERE cr.superseded_at IS NULL
  AND NOT EXISTS (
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
        OR (qi.scope = 'filing' AND qi.agency_filing_id = cr.agency_filing_id)
      )
  );

-- Extend v_watchlist_feed with source_system & agency_filer_id (appended at end for CREATE OR REPLACE compatibility)
CREATE OR REPLACE VIEW v_watchlist_feed AS
SELECT
  w.watchlist_id,
  w.committee_ns_id,
  w.watcher_label,
  w.notes,
  w.created_at AS added_at,
  cp.name AS committee_name,
  cp.committee_type,
  cp.office_sought,
  cp.city,
  cp.state,
  cp.zip_code,
  cp.official_url,
  cp.latest_version_id,
  cp.latest_agency_filed_at,
  cp.latest_report_family,
  cp.raised_cents,
  cp.spent_cents,
  cp.cash_on_hand_cents,
  cp.totals_withheld,
  cp.reconciliation_status,
  (
    SELECT count(*)::BIGINT
    FROM expected_filings ef
    WHERE ef.committee_ns_id = w.committee_ns_id
      AND ef.status = 'missing_overdue'
  ) AS open_missing_late_count,
  cp.source_system,
  cp.agency_filer_id
FROM watchlist w
INNER JOIN v_committee_profiles cp
  ON cp.committee_ns_id = w.committee_ns_id;

GRANT SELECT ON v_targeted_ies, v_watchlist_feed TO odp_portal_ro;

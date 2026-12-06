-- 005_indexes_and_roles.sql
-- Performance Indexes (GIN/trgm/bitemporal) and Least-Privilege Role Isolation (odp_portal_ro)

-- Search & trigram indexes
CREATE INDEX idx_committees_search_tsv ON committees USING GIN (search_tsv);
CREATE INDEX idx_committees_name_trgm ON committees USING GIN (name gin_trgm_ops);
CREATE INDEX idx_reported_lines_search_tsv ON reported_lines USING GIN (search_tsv);
CREATE INDEX idx_reported_lines_participant_trgm ON reported_lines USING GIN (participant_name gin_trgm_ops);

-- Bitemporal, reconciliation, and lookup indexes
CREATE INDEX idx_report_versions_bitemporal ON report_versions (logical_report_id, first_seen_at, superseded_at);
CREATE INDEX idx_report_versions_release ON report_versions (release_id);
CREATE INDEX idx_report_versions_superseded_release ON report_versions (superseded_by_release_id);
CREATE INDEX IF NOT EXISTS idx_report_versions_agency_filing ON report_versions (source_system, agency_filing_id);
CREATE INDEX IF NOT EXISTS idx_report_versions_prev_filing ON report_versions (source_system, previous_agency_filing_id) WHERE previous_agency_filing_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_report_versions_unresolved ON report_versions (source_system) WHERE version_status = 'unresolved';
CREATE INDEX IF NOT EXISTS idx_logical_reports_committee_family ON logical_reports (committee_ns_id, report_family);
CREATE INDEX IF NOT EXISTS idx_reported_lines_version_schedule ON reported_lines (version_id, schedule);
CREATE INDEX IF NOT EXISTS idx_reported_lines_targeted_ie ON reported_lines (tx_date DESC NULLS LAST, line_id DESC) WHERE schedule = 'ie_misc' OR tx_code = '315';
CREATE INDEX idx_reported_lines_participant_committee ON reported_lines (participant_ns_committee_id);
CREATE INDEX idx_reported_lines_targeted_candidate ON reported_lines (targeted_candidate_ns_id);
CREATE INDEX idx_suppressions_active ON suppressions (source_system, target_type, target_id) WHERE lifted_at IS NULL;
CREATE INDEX idx_quarantined_items_active ON quarantined_items (source_system, status) WHERE status = 'active';
CREATE INDEX idx_alert_outbox_status_created ON alert_outbox (status, created_at DESC);
CREATE INDEX idx_expected_filings_status_due ON expected_filings (source_system, status, due_at);

-- Least-privilege role isolation for odp_portal_ro
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'odp_portal_ro') THEN
    CREATE ROLE odp_portal_ro LOGIN PASSWORD 'odp_portal_ro_dev';
  END IF;
END
$$;

ALTER ROLE odp_portal_ro SET search_path = public;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;

GRANT USAGE ON SCHEMA public TO odp_portal_ro;

GRANT SELECT ON
  v_portal_status,
  v_quarantine_status,
  v_current_reports,
  v_report_versions_history,
  v_allowlisted_lines,
  v_allowlisted_lines_all,
  v_committee_profiles,
  v_missing_late_filers,
  v_new_committees,
  v_targeted_ies,
  v_watchlist_feed,
  v_corrections_log,
  v_digests_preview
TO odp_portal_ro;

GRANT EXECUTE ON FUNCTION v_reports_as_of(TIMESTAMPTZ) TO odp_portal_ro;
GRANT EXECUTE ON FUNCTION v_lines_as_of(TIMESTAMPTZ) TO odp_portal_ro;

GRANT SELECT, INSERT, UPDATE, DELETE ON watchlist TO odp_portal_ro;
GRANT USAGE, SELECT ON SEQUENCE watchlist_watchlist_id_seq TO odp_portal_ro;

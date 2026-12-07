-- 009_fast_views_and_indexes.sql
-- Inline v_current_reports (without per-lateral MATERIALIZED CTE overhead) and optimize
-- v_committee_profiles so BOTH single-committee lookups and broad multi-state searches
-- (e.g. q="committee" across 10k+ committees and 2.3M+ lines) stay sub-second.

CREATE INDEX IF NOT EXISTS idx_committees_agency_filer
  ON committees (agency_filer_id);

CREATE INDEX IF NOT EXISTS idx_logical_reports_committee_period
  ON logical_reports (committee_ns_id, is_fast_notice, period_end DESC NULLS LAST);

CREATE INDEX IF NOT EXISTS idx_reported_lines_targeted_ie_v2
  ON reported_lines (source_system, tx_date DESC NULLS LAST, line_id DESC)
  WHERE schedule IN ('ie_misc', 'ie_direct') OR tx_code = '315';

CREATE INDEX IF NOT EXISTS idx_report_versions_active_filed
  ON report_versions (source_system, agency_filed_at DESC NULLS LAST, first_seen_at DESC)
  WHERE NOT is_rolled_back AND superseded_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_report_versions_unresolved_lr
  ON report_versions (source_system, logical_report_id)
  WHERE version_status = 'unresolved' AND NOT is_rolled_back;

CREATE OR REPLACE VIEW v_current_reports AS
SELECT
  rv.version_id,
  rv.logical_report_id,
  rv.source_system,
  lr.committee_ns_id,
  c.name AS committee_name,
  c.committee_type,
  c.office_sought,
  c.district_name,
  c.city,
  c.state,
  c.zip_code,
  lr.report_family,
  lr.agency_report_type_id,
  lr.agency_report_type_desc,
  lr.is_fast_notice,
  lr.filing_year,
  lr.period_start,
  lr.period_end,
  lr.covered_by_report_id,
  rv.agency_filing_id,
  rv.agency_amendment_id,
  rv.previous_agency_filing_id,
  rv.version_status,
  rv.amendment_reason,
  rv.first_seen_at,
  NULL::TIMESTAMPTZ AS superseded_at,
  rv.release_id,
  rv.agency_filed_at,
  rv.tier,
  rv.is_verified,
  rv.beginning_balance_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE rv.raised_cents END AS raised_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE rv.spent_cents END AS spent_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE rv.cash_on_hand_cents END AS cash_on_hand_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE rv.loans_cents END AS loans_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE rv.debts_cents END AS debts_cents,
  rv.inkind_cents,
  rv.unitemized_raised_cents,
  rv.unitemized_spent_cents,
  rv.itemized_raised_sum_cents,
  rv.itemized_spent_sum_cents,
  rv.reconciliation_status,
  rv.reconciliation_gap_cents,
  rv.reconciliation_gap_class,
  rv.reconciliation_notes,
  rv.excluded_schedules,
  w.is_withheld AS totals_withheld,
  CASE
    WHEN w.is_withheld THEN 'Unresolved amendment lineage: conflicting or unlinked reports exist for this filing period.'
    ELSE NULL::TEXT
  END AS withheld_reason,
  rv.official_url
FROM report_versions rv
INNER JOIN release_watermarks rw
  ON rw.release_id = rv.release_id
INNER JOIN logical_reports lr
  ON lr.logical_report_id = rv.logical_report_id
INNER JOIN committees c
  ON c.committee_ns_id = lr.committee_ns_id
CROSS JOIN LATERAL (
  SELECT (
    rv.version_status = 'unresolved'
    OR EXISTS (
      SELECT 1
      FROM report_versions uv
      INNER JOIN release_watermarks urw
        ON urw.release_id = uv.release_id
      INNER JOIN logical_reports ulr
        ON ulr.logical_report_id = uv.logical_report_id
      WHERE uv.source_system = rv.source_system
        AND uv.version_status = 'unresolved'
        AND NOT uv.is_rolled_back
        AND urw.status = 'published'
        AND (
          uv.superseded_at IS NULL
          OR EXISTS (
            SELECT 1
            FROM release_watermarks urw_sup
            WHERE urw_sup.release_id = uv.superseded_by_release_id
              AND urw_sup.status IN ('rolled_back', 'staging')
          )
        )
        AND NOT EXISTS (
          SELECT 1
          FROM suppressions us
          WHERE us.source_system = uv.source_system
            AND us.lifted_at IS NULL
            AND (
              (us.target_type = 'committee' AND us.target_id = ulr.committee_ns_id)
              OR (us.target_type = 'logical_report' AND us.target_id = ulr.logical_report_id)
              OR (us.target_type = 'version' AND us.target_id = uv.version_id)
            )
        )
        AND NOT EXISTS (
          SELECT 1
          FROM quarantined_items uqi
          WHERE uqi.source_system = uv.source_system
            AND uqi.scope = 'filing'
            AND uqi.status = 'active'
            AND uqi.agency_filing_id = uv.agency_filing_id
        )
        AND (
          uv.logical_report_id = rv.logical_report_id
          OR (
            NOT lr.is_fast_notice
            AND NOT ulr.is_fast_notice
            AND ulr.committee_ns_id = lr.committee_ns_id
            AND ulr.report_family = lr.report_family
            AND lr.period_start IS NOT NULL
            AND lr.period_end IS NOT NULL
            AND ulr.period_start IS NOT NULL
            AND ulr.period_end IS NOT NULL
            AND ulr.period_start <= lr.period_end
            AND lr.period_start <= ulr.period_end
          )
        )
    )
  ) AS is_withheld
) w
WHERE rw.status = 'published'
  AND NOT rv.is_rolled_back
  AND (
    rv.superseded_at IS NULL
    OR EXISTS (
      SELECT 1
      FROM release_watermarks rw_sup
      WHERE rw_sup.release_id = rv.superseded_by_release_id
        AND rw_sup.status IN ('rolled_back', 'staging')
    )
  )
  AND NOT EXISTS (
    SELECT 1
    FROM suppressions s
    WHERE s.source_system = rv.source_system
      AND s.lifted_at IS NULL
      AND (
        (s.target_type = 'committee' AND s.target_id = lr.committee_ns_id)
        OR (s.target_type = 'logical_report' AND s.target_id = lr.logical_report_id)
        OR (s.target_type = 'version' AND s.target_id = rv.version_id)
      )
  )
  AND NOT EXISTS (
    SELECT 1
    FROM quarantined_items qi
    WHERE qi.source_system = rv.source_system
      AND qi.scope = 'filing'
      AND qi.status = 'active'
      AND qi.agency_filing_id = rv.agency_filing_id
  );

CREATE OR REPLACE VIEW v_committee_profiles AS
SELECT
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
LEFT JOIN LATERAL (
  SELECT
    r.version_id,
    r.logical_report_id,
    r.report_family,
    r.period_start,
    r.period_end,
    r.agency_filed_at,
    r.raised_cents,
    r.spent_cents,
    r.cash_on_hand_cents,
    r.loans_cents,
    r.debts_cents,
    r.totals_withheld,
    r.withheld_reason,
    r.reconciliation_status,
    r.reconciliation_gap_cents,
    r.reconciliation_gap_class,
    r.reconciliation_notes,
    r.excluded_schedules
  FROM v_current_reports r
  WHERE r.committee_ns_id = c.committee_ns_id
    AND NOT r.is_fast_notice
  ORDER BY
    r.period_end DESC NULLS LAST,
    r.agency_filed_at DESC NULLS LAST,
    r.first_seen_at DESC NULLS LAST
  LIMIT 1
) cr ON TRUE
LEFT JOIN LATERAL (
  SELECT
    count(*)::BIGINT AS report_count,
    bool_or(r2.totals_withheld) AS any_withheld
  FROM v_current_reports r2
  WHERE r2.committee_ns_id = c.committee_ns_id
) st ON TRUE
WHERE NOT EXISTS (
  SELECT 1
  FROM suppressions s
  WHERE s.source_system = c.source_system
    AND s.lifted_at IS NULL
    AND s.target_type = 'committee'
    AND s.target_id = c.committee_ns_id
);

CREATE OR REPLACE VIEW v_allowlisted_lines AS
SELECT
  rl.line_id,
  rl.version_id,
  cr.logical_report_id,
  cr.committee_ns_id,
  cr.agency_filing_id,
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
INNER JOIN v_current_reports cr
  ON cr.version_id = rl.version_id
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
      OR (qi.scope = 'filing' AND qi.agency_filing_id = cr.agency_filing_id)
    )
);

GRANT SELECT ON v_current_reports, v_committee_profiles, v_allowlisted_lines TO odp_portal_ro;

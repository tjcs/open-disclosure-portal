-- 010_full_cycle_scale_indexes.sql
-- Scale optimizations for 5-state 100% full-cycle volume (193k+ versions, 11.2M+ lines, 964k+ IEs):
-- 1. Partial descending indexes on report_versions matching v_current_reports WHERE NOT is_rolled_back
-- 2. Remove MATERIALIZED fence on v_targeted_ies + add exact partial indexes on (tx_date DESC, amount_cents DESC)
-- 3. Add committee/version-scoped point-in-time bitemporal functions so ?as_of= never scans 11M+ rows

CREATE INDEX IF NOT EXISTS idx_rv_not_rb_filed_desc
  ON report_versions (agency_filed_at DESC NULLS LAST, first_seen_at DESC, version_id DESC)
  WHERE NOT is_rolled_back;

CREATE INDEX IF NOT EXISTS idx_rv_not_rb_src_filed_desc
  ON report_versions (source_system, agency_filed_at DESC NULLS LAST, first_seen_at DESC, version_id DESC)
  WHERE NOT is_rolled_back;

CREATE INDEX IF NOT EXISTS idx_rl_targeted_ie_all_amt
  ON reported_lines (tx_date DESC NULLS LAST, amount_cents DESC, line_id DESC)
  WHERE schedule IN ('ie_misc', 'ie_direct') OR tx_code = '315';

CREATE INDEX IF NOT EXISTS idx_rl_targeted_ie_src_amt
  ON reported_lines (source_system, tx_date DESC NULLS LAST, amount_cents DESC, line_id DESC)
  WHERE schedule IN ('ie_misc', 'ie_direct') OR tx_code = '315';

-- Inline v_targeted_ies (drop MATERIALIZED CTE fence so LIMIT 50 stops after 50 index entries!)
CREATE OR REPLACE VIEW v_targeted_ies AS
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
FROM reported_lines rl
INNER JOIN v_current_reports cr
  ON cr.version_id = rl.version_id
WHERE (rl.schedule IN ('ie_misc', 'ie_direct') OR rl.tx_code = '315')
  AND cr.superseded_at IS NULL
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

-- Committee-scoped bitemporal as_of function (pushes committee_ns_id inside SECURITY DEFINER)
CREATE OR REPLACE FUNCTION v_reports_as_of_committee(
  p_as_of TIMESTAMPTZ,
  p_committee_ns_id TEXT
)
RETURNS TABLE (
  version_id                TEXT,
  logical_report_id         TEXT,
  source_system             TEXT,
  committee_ns_id           TEXT,
  committee_name            TEXT,
  committee_type            TEXT,
  office_sought             TEXT,
  district_name             TEXT,
  city                      TEXT,
  state                     TEXT,
  zip_code                  TEXT,
  report_family             TEXT,
  agency_report_type_id     TEXT,
  agency_report_type_desc   TEXT,
  is_fast_notice            BOOLEAN,
  filing_year               INTEGER,
  period_start              DATE,
  period_end                DATE,
  covered_by_report_id      TEXT,
  agency_filing_id          TEXT,
  agency_amendment_id       TEXT,
  previous_agency_filing_id TEXT,
  version_status            TEXT,
  amendment_reason          TEXT,
  first_seen_at             TIMESTAMPTZ,
  superseded_at             TIMESTAMPTZ,
  release_id                BIGINT,
  agency_filed_at           TIMESTAMPTZ,
  tier                      TEXT,
  is_verified               BOOLEAN,
  beginning_balance_cents   BIGINT,
  raised_cents              BIGINT,
  spent_cents               BIGINT,
  cash_on_hand_cents        BIGINT,
  loans_cents               BIGINT,
  debts_cents               BIGINT,
  inkind_cents              BIGINT,
  unitemized_raised_cents   BIGINT,
  unitemized_spent_cents    BIGINT,
  itemized_raised_sum_cents BIGINT,
  itemized_spent_sum_cents  BIGINT,
  reconciliation_status     TEXT,
  reconciliation_gap_cents  BIGINT,
  reconciliation_gap_class  TEXT,
  reconciliation_notes      TEXT,
  excluded_schedules        TEXT[],
  totals_withheld           BOOLEAN,
  withheld_reason           TEXT,
  official_url              TEXT
)
LANGUAGE SQL STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  WITH active_versions AS MATERIALIZED (
    SELECT
      rv.*,
      lr.committee_ns_id,
      lr.report_family,
      lr.agency_report_type_id,
      lr.agency_report_type_desc,
      lr.is_fast_notice,
      lr.filing_year,
      lr.period_start,
      lr.period_end,
      lr.covered_by_report_id,
      c.name AS committee_name,
      c.committee_type,
      c.office_sought,
      c.district_name,
      c.city,
      c.state,
      c.zip_code,
      CASE
        WHEN rv.superseded_at IS NOT NULL
             AND rv.superseded_at <= p_as_of
             AND NOT EXISTS (
               SELECT 1
               FROM release_watermarks rw_sup
               WHERE rw_sup.release_id = rv.superseded_by_release_id
                 AND rw_sup.status IN ('rolled_back', 'staging')
             )
          THEN rv.superseded_at
        ELSE NULL::TIMESTAMPTZ
      END AS effective_superseded_at
    FROM logical_reports lr
    INNER JOIN committees c
      ON c.committee_ns_id = lr.committee_ns_id
    INNER JOIN report_versions rv
      ON rv.logical_report_id = lr.logical_report_id
    INNER JOIN release_watermarks rw
      ON rw.release_id = rv.release_id
    WHERE lr.committee_ns_id = p_committee_ns_id
      AND rw.status = 'published'
      AND NOT rv.is_rolled_back
      AND rv.first_seen_at <= p_as_of
      AND (
        rv.superseded_at IS NULL
        OR rv.superseded_at > p_as_of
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
      )
  ),
  unresolved_versions AS MATERIALIZED (
    SELECT
      av.logical_report_id,
      av.is_fast_notice,
      av.source_system,
      av.committee_ns_id,
      av.report_family,
      av.period_start,
      av.period_end
    FROM active_versions av
    WHERE av.version_status = 'unresolved'
  )
  SELECT
    av.version_id,
    av.logical_report_id,
    av.source_system,
    av.committee_ns_id,
    av.committee_name,
    av.committee_type,
    av.office_sought,
    av.district_name,
    av.city,
    av.state,
    av.zip_code,
    av.report_family,
    av.agency_report_type_id,
    av.agency_report_type_desc,
    av.is_fast_notice,
    av.filing_year,
    av.period_start,
    av.period_end,
    av.covered_by_report_id,
    av.agency_filing_id,
    av.agency_amendment_id,
    av.previous_agency_filing_id,
    av.version_status,
    av.amendment_reason,
    av.first_seen_at,
    av.effective_superseded_at AS superseded_at,
    av.release_id,
    av.agency_filed_at,
    av.tier,
    av.is_verified,
    av.beginning_balance_cents,
    CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE av.raised_cents END AS raised_cents,
    CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE av.spent_cents END AS spent_cents,
    CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE av.cash_on_hand_cents END AS cash_on_hand_cents,
    CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE av.loans_cents END AS loans_cents,
    CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE av.debts_cents END AS debts_cents,
    av.inkind_cents,
    av.unitemized_raised_cents,
    av.unitemized_spent_cents,
    av.itemized_raised_sum_cents,
    av.itemized_spent_sum_cents,
    av.reconciliation_status,
    av.reconciliation_gap_cents,
    av.reconciliation_gap_class,
    av.reconciliation_notes,
    av.excluded_schedules,
    w.is_withheld AS totals_withheld,
    CASE
      WHEN w.is_withheld THEN 'Unresolved amendment lineage: conflicting or unlinked reports exist for this filing period.'
      ELSE NULL::TEXT
    END AS withheld_reason,
    av.official_url
  FROM active_versions av
  CROSS JOIN LATERAL (
    SELECT (
      av.version_status = 'unresolved'
      OR EXISTS (
        SELECT 1
        FROM unresolved_versions uv
        WHERE uv.logical_report_id = av.logical_report_id
           OR (
             NOT av.is_fast_notice
             AND NOT uv.is_fast_notice
             AND uv.source_system = av.source_system
             AND uv.committee_ns_id = av.committee_ns_id
             AND uv.report_family = av.report_family
             AND av.period_start IS NOT NULL
             AND av.period_end IS NOT NULL
             AND uv.period_start IS NOT NULL
             AND uv.period_end IS NOT NULL
             AND uv.period_start <= av.period_end
             AND av.period_start <= uv.period_end
           )
      )
    ) AS is_withheld
  ) w;
$$;

-- Version-scoped bitemporal as_of lines function (pushes version_id inside SECURITY DEFINER)
CREATE OR REPLACE FUNCTION v_lines_as_of_version(
  p_as_of TIMESTAMPTZ,
  p_version_id TEXT
)
RETURNS TABLE (
  line_id                     BIGINT,
  version_id                  TEXT,
  logical_report_id           TEXT,
  committee_ns_id             TEXT,
  agency_filing_id            TEXT,
  agency_item_id              TEXT,
  schedule                    TEXT,
  tx_code                     TEXT,
  tx_code_desc                TEXT,
  tx_date                     DATE,
  amount_cents                BIGINT,
  direction                   TEXT,
  is_subitem                  BOOLEAN,
  participant_role            TEXT,
  entity_kind                 TEXT,
  participant_name            TEXT,
  participant_ns_committee_id TEXT,
  targeted_candidate_ns_id    TEXT,
  targeted_candidate_name     TEXT,
  is_supported                BOOLEAN,
  reported_employer           TEXT,
  reported_occupation         TEXT,
  city                        TEXT,
  state                       TEXT,
  zip_code                    TEXT,
  purpose_description         TEXT,
  tender_type                 TEXT,
  row_fingerprint             TEXT
)
LANGUAGE SQL STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT
    rl.line_id,
    rl.version_id,
    lr.logical_report_id,
    lr.committee_ns_id,
    rv.agency_filing_id,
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
    rl.row_fingerprint
  FROM reported_lines rl
  INNER JOIN report_versions rv
    ON rv.version_id = rl.version_id
  INNER JOIN release_watermarks rw
    ON rw.release_id = rv.release_id
  INNER JOIN logical_reports lr
    ON lr.logical_report_id = rv.logical_report_id
  WHERE rl.version_id = p_version_id
    AND rw.status = 'published'
    AND NOT rv.is_rolled_back
    AND rv.first_seen_at <= p_as_of
    AND (
      rv.superseded_at IS NULL
      OR rv.superseded_at > p_as_of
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
      WHERE s.source_system = rl.source_system
        AND s.lifted_at IS NULL
        AND (
          (s.target_type = 'committee' AND s.target_id = lr.committee_ns_id)
          OR (s.target_type = 'logical_report' AND s.target_id = lr.logical_report_id)
          OR (s.target_type = 'version' AND s.target_id = rv.version_id)
          OR (s.target_type = 'line' AND s.target_id = (rl.version_id || ':' || rl.schedule || ':' || rl.agency_item_id))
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
          OR (qi.scope = 'filing' AND qi.agency_filing_id = rv.agency_filing_id)
        )
    );
$$;

GRANT SELECT ON v_targeted_ies TO odp_portal_ro;
GRANT EXECUTE ON FUNCTION v_reports_as_of_committee(TIMESTAMPTZ, TEXT) TO odp_portal_ro;
GRANT EXECUTE ON FUNCTION v_lines_as_of_version(TIMESTAMPTZ, TEXT) TO odp_portal_ro;

-- 004_layer4_governance_views.sql
-- Layer 4: Release Watermarks, Quarantine, Suppressions, Alerts, Watchlist, Expected Filings, Corrections, and Allowlisted Serving Views

CREATE TABLE release_watermarks (
  release_id           BIGSERIAL PRIMARY KEY,
  source_system        TEXT NOT NULL,
  tier                 TEXT NOT NULL CHECK (tier IN ('fast', 'verified')),
  status               TEXT NOT NULL CHECK (status IN ('staging', 'published', 'rolled_back')),
  source_data_through_at TIMESTAMPTZ NOT NULL,
  last_fetched_at      TIMESTAMPTZ NOT NULL,
  verified_at          TIMESTAMPTZ,
  rolled_back_at       TIMESTAMPTZ,
  rollback_reason      TEXT,
  batch_id             UUID REFERENCES ingestion_batches(batch_id),
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE report_versions
  ADD CONSTRAINT fk_report_versions_release
  FOREIGN KEY (release_id) REFERENCES release_watermarks(release_id);

ALTER TABLE report_versions
  ADD CONSTRAINT fk_report_versions_superseded_release
  FOREIGN KEY (superseded_by_release_id) REFERENCES release_watermarks(release_id);

CREATE TABLE quarantined_items (
  quarantine_id        BIGSERIAL PRIMARY KEY,
  source_system        TEXT NOT NULL,
  batch_id             UUID REFERENCES ingestion_batches(batch_id),
  scope                TEXT NOT NULL CHECK (scope IN ('file', 'filing')),
  file_role            TEXT,
  agency_filing_id     TEXT,
  schedule             TEXT,
  reason               TEXT NOT NULL,
  details              JSONB NOT NULL DEFAULT '{}'::jsonb,
  status               TEXT NOT NULL CHECK (status IN ('active', 'resolved')) DEFAULT 'active',
  last_good_verified_at TIMESTAMPTZ,
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  resolved_at          TIMESTAMPTZ
);

CREATE OR REPLACE FUNCTION odp_participant_mention_key(
  p_name TEXT, p_city TEXT, p_state TEXT, p_zip TEXT
) RETURNS TEXT LANGUAGE SQL IMMUTABLE AS $$
  SELECT lower(trim(coalesce(p_name, ''))) || '|' ||
         lower(trim(coalesce(p_city, ''))) || '|' ||
         upper(trim(coalesce(p_state, ''))) || '|' ||
         left(trim(coalesce(p_zip, '')), 5);
$$;

CREATE TABLE suppressions (
  suppression_id       BIGSERIAL PRIMARY KEY,
  source_system        TEXT NOT NULL,
  target_type          TEXT NOT NULL CHECK (
    target_type IN ('committee', 'logical_report', 'version', 'line', 'participant_mention')
  ),
  target_id            TEXT NOT NULL,
  reason_code          TEXT NOT NULL,
  statutory_basis      TEXT NOT NULL,
  notes                TEXT,
  created_by           TEXT NOT NULL,
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  lifted_at            TIMESTAMPTZ
);

CREATE TABLE alert_outbox (
  alert_id             BIGSERIAL PRIMARY KEY,
  source_system        TEXT NOT NULL,
  agency_filing_id     TEXT NOT NULL,
  agency_amendment_id  TEXT NOT NULL DEFAULT '',
  content_hash         TEXT NOT NULL,
  alert_kind           TEXT NOT NULL CHECK (
    alert_kind IN ('fast_filing', 'verified_digest', 'amendment', 'missing_late', 'new_committee', 'targeted_ie', 'correction', 'unresolved_internal')
  ),
  committee_ns_id      TEXT REFERENCES committees(committee_ns_id),
  version_id           TEXT REFERENCES report_versions(version_id),
  subject              TEXT NOT NULL,
  body_text            TEXT NOT NULL,
  body_html            TEXT NOT NULL,
  status               TEXT NOT NULL CHECK (status IN ('pending', 'previewed', 'sent', 'suppressed', 'retracted')) DEFAULT 'pending',
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  sent_at              TIMESTAMPTZ,
  UNIQUE (agency_filing_id, agency_amendment_id, content_hash)
);

CREATE TABLE watchlist (
  watchlist_id         BIGSERIAL PRIMARY KEY,
  committee_ns_id      TEXT NOT NULL REFERENCES committees(committee_ns_id) UNIQUE,
  watcher_label        TEXT NOT NULL DEFAULT 'Newsroom Pilot Desk',
  notes                TEXT,
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE expected_filings (
  expected_id          BIGSERIAL PRIMARY KEY,
  source_system        TEXT NOT NULL,
  committee_ns_id      TEXT NOT NULL REFERENCES committees(committee_ns_id),
  report_family        TEXT NOT NULL,
  filing_year          INTEGER NOT NULL,
  period_start         DATE,
  period_end           DATE,
  due_at               TIMESTAMPTZ NOT NULL,
  export_lag_grace_hours INTEGER NOT NULL DEFAULT 24,
  observed_logical_report_id TEXT REFERENCES logical_reports(logical_report_id),
  status               TEXT NOT NULL CHECK (status IN ('upcoming', 'filed_on_time', 'filed_late', 'missing_overdue')) DEFAULT 'upcoming',
  source_note          TEXT,
  UNIQUE (source_system, committee_ns_id, report_family, filing_year, due_at)
);

CREATE TABLE corrections_log (
  correction_id        BIGSERIAL PRIMARY KEY,
  published_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  severity             TEXT NOT NULL CHECK (severity IN ('minor', 'material_retraction', 'schema_incident')),
  affected_scope       TEXT NOT NULL,
  summary              TEXT NOT NULL,
  root_cause           TEXT NOT NULL,
  resolution           TEXT NOT NULL,
  response_sla_hours   INTEGER NOT NULL DEFAULT 24,
  related_alert_id     BIGINT REFERENCES alert_outbox(alert_id),
  status               TEXT NOT NULL CHECK (status IN ('open', 'corrected', 'retracted')) DEFAULT 'corrected'
);

-- =============================================================================
-- Allowlisted Serving Views & Bitemporal Functions
-- (NEVER expose raw_street_address; enforce active suppressions & quarantine)
-- =============================================================================

CREATE OR REPLACE VIEW v_portal_status AS
SELECT DISTINCT ON (rw.source_system)
  rw.source_system,
  rw.release_id,
  rw.tier,
  rw.source_data_through_at,
  rw.last_fetched_at,
  COALESCE(
    rw.verified_at,
    (
      SELECT max(rw2.verified_at)
      FROM release_watermarks rw2
      WHERE rw2.source_system = rw.source_system
        AND rw2.status = 'published'
        AND rw2.verified_at IS NOT NULL
    )
  ) AS verified_at,
  (
    SELECT count(*)::BIGINT
    FROM quarantined_items qi
    WHERE qi.source_system = rw.source_system
      AND qi.status = 'active'
  ) AS active_quarantine_count
FROM release_watermarks rw
WHERE rw.status = 'published'
ORDER BY rw.source_system, rw.release_id DESC;

CREATE OR REPLACE VIEW v_quarantine_status AS
SELECT
  qi.quarantine_id,
  qi.source_system,
  qi.scope,
  qi.file_role,
  qi.agency_filing_id,
  qi.schedule,
  qi.reason,
  qi.last_good_verified_at,
  qi.created_at
FROM quarantined_items qi
WHERE qi.status = 'active'
ORDER BY qi.created_at DESC, qi.quarantine_id DESC;

CREATE OR REPLACE FUNCTION v_reports_as_of(p_as_of TIMESTAMPTZ)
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
    FROM report_versions rv
    INNER JOIN release_watermarks rw
      ON rw.release_id = rv.release_id
    INNER JOIN logical_reports lr
      ON lr.logical_report_id = rv.logical_report_id
    INNER JOIN committees c
      ON c.committee_ns_id = lr.committee_ns_id
    WHERE rw.status = 'published'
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

CREATE OR REPLACE VIEW v_current_reports AS
SELECT * FROM v_reports_as_of(now());

CREATE OR REPLACE VIEW v_report_versions_history AS
WITH published_versions AS (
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
    (
      rv.superseded_at IS NULL
      OR EXISTS (
        SELECT 1
        FROM release_watermarks rw_sup
        WHERE rw_sup.release_id = rv.superseded_by_release_id
          AND rw_sup.status IN ('rolled_back', 'staging')
      )
    ) AS is_currently_active
  FROM report_versions rv
  INNER JOIN release_watermarks rw
    ON rw.release_id = rv.release_id
  INNER JOIN logical_reports lr
    ON lr.logical_report_id = rv.logical_report_id
  INNER JOIN committees c
    ON c.committee_ns_id = lr.committee_ns_id
  WHERE rw.status = 'published'
    AND NOT rv.is_rolled_back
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
unresolved_active_versions AS MATERIALIZED (
  SELECT
    rv.logical_report_id,
    lr.is_fast_notice,
    rv.source_system,
    lr.committee_ns_id,
    lr.report_family,
    lr.period_start,
    lr.period_end
  FROM report_versions rv
  INNER JOIN release_watermarks rw
    ON rw.release_id = rv.release_id
  INNER JOIN logical_reports lr
    ON lr.logical_report_id = rv.logical_report_id
  WHERE rw.status = 'published'
    AND NOT rv.is_rolled_back
    AND rv.version_status = 'unresolved'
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
    )
)
SELECT
  pv.version_id,
  pv.logical_report_id,
  pv.source_system,
  pv.committee_ns_id,
  pv.committee_name,
  pv.committee_type,
  pv.office_sought,
  pv.district_name,
  pv.city,
  pv.state,
  pv.zip_code,
  pv.report_family,
  pv.agency_report_type_id,
  pv.agency_report_type_desc,
  pv.is_fast_notice,
  pv.filing_year,
  pv.period_start,
  pv.period_end,
  pv.covered_by_report_id,
  pv.agency_filing_id,
  pv.agency_amendment_id,
  pv.previous_agency_filing_id,
  pv.version_status,
  pv.amendment_reason,
  pv.first_seen_at,
  CASE WHEN pv.is_currently_active THEN NULL::TIMESTAMPTZ ELSE pv.superseded_at END AS superseded_at,
  pv.release_id,
  pv.agency_filed_at,
  pv.tier,
  pv.is_verified,
  pv.beginning_balance_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE pv.raised_cents END AS raised_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE pv.spent_cents END AS spent_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE pv.cash_on_hand_cents END AS cash_on_hand_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE pv.loans_cents END AS loans_cents,
  CASE WHEN w.is_withheld THEN NULL::BIGINT ELSE pv.debts_cents END AS debts_cents,
  pv.inkind_cents,
  pv.unitemized_raised_cents,
  pv.unitemized_spent_cents,
  pv.itemized_raised_sum_cents,
  pv.itemized_spent_sum_cents,
  pv.reconciliation_status,
  pv.reconciliation_gap_cents,
  pv.reconciliation_gap_class,
  pv.reconciliation_notes,
  pv.excluded_schedules,
  w.is_withheld AS totals_withheld,
  CASE
    WHEN w.is_withheld THEN 'Unresolved amendment lineage: conflicting or unlinked reports exist for this filing period.'
    ELSE NULL::TEXT
  END AS withheld_reason,
  pv.official_url
FROM published_versions pv
CROSS JOIN LATERAL (
  SELECT (
    pv.version_status = 'unresolved'
    OR (
      pv.is_currently_active
      AND EXISTS (
        SELECT 1
        FROM unresolved_active_versions uv
        WHERE uv.logical_report_id = pv.logical_report_id
           OR (
             NOT pv.is_fast_notice
             AND NOT uv.is_fast_notice
             AND uv.source_system = pv.source_system
             AND uv.committee_ns_id = pv.committee_ns_id
             AND uv.report_family = pv.report_family
             AND pv.period_start IS NOT NULL
             AND pv.period_end IS NOT NULL
             AND uv.period_start IS NOT NULL
             AND uv.period_end IS NOT NULL
             AND uv.period_start <= pv.period_end
             AND pv.period_start <= uv.period_end
           )
      )
    )
  ) AS is_withheld
) w;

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
  rl.row_fingerprint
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

CREATE OR REPLACE FUNCTION v_lines_as_of(p_as_of TIMESTAMPTZ)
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
    rl.row_fingerprint
  FROM reported_lines rl
  INNER JOIN v_reports_as_of(p_as_of) vr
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
$$;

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
  COALESCE(st.report_count, 0::BIGINT) AS report_count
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

CREATE OR REPLACE VIEW v_missing_late_filers AS
SELECT
  ef.expected_id,
  ef.source_system,
  ef.committee_ns_id,
  c.name AS committee_name,
  c.committee_type,
  c.office_sought,
  c.district_name,
  c.city,
  c.state,
  c.zip_code,
  ef.report_family,
  ef.filing_year,
  ef.period_start,
  ef.period_end,
  ef.due_at,
  ef.export_lag_grace_hours,
  ef.status,
  ef.observed_logical_report_id,
  ef.source_note,
  c.official_url
FROM expected_filings ef
INNER JOIN committees c
  ON c.committee_ns_id = ef.committee_ns_id
WHERE NOT EXISTS (
  SELECT 1
  FROM suppressions s
  WHERE s.source_system = ef.source_system
    AND s.lifted_at IS NULL
    AND (
      (s.target_type = 'committee' AND s.target_id = ef.committee_ns_id)
      OR (
        ef.observed_logical_report_id IS NOT NULL
        AND s.target_type = 'logical_report'
        AND s.target_id = ef.observed_logical_report_id
      )
    )
);

CREATE OR REPLACE VIEW v_new_committees AS
SELECT
  c.committee_ns_id,
  c.source_system,
  c.agency_filer_id,
  c.name,
  c.committee_type,
  c.office_sought,
  c.district_name,
  c.party,
  c.city,
  c.state,
  c.zip_code,
  c.organization_date,
  c.first_seen_at,
  c.official_url
FROM committees c
WHERE c.organization_date >= (current_date - interval '30 days')
  AND NOT EXISTS (
    SELECT 1
    FROM suppressions s
    WHERE s.source_system = c.source_system
      AND s.lifted_at IS NULL
      AND s.target_type = 'committee'
      AND s.target_id = c.committee_ns_id
  );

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
  WHERE rl.schedule = 'ie_misc'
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
  ) AS open_missing_late_count
FROM watchlist w
INNER JOIN v_committee_profiles cp
  ON cp.committee_ns_id = w.committee_ns_id;

CREATE OR REPLACE VIEW v_corrections_log AS
SELECT
  cl.correction_id,
  cl.published_at,
  cl.severity,
  cl.affected_scope,
  cl.summary,
  cl.root_cause,
  cl.resolution,
  cl.response_sla_hours,
  cl.related_alert_id,
  cl.status
FROM corrections_log cl
ORDER BY cl.published_at DESC, cl.correction_id DESC;

CREATE OR REPLACE VIEW v_digests_preview AS
SELECT
  a.alert_id,
  a.source_system,
  a.agency_filing_id,
  a.agency_amendment_id,
  a.content_hash,
  a.alert_kind,
  a.committee_ns_id,
  c.name AS committee_name,
  a.version_id,
  a.subject,
  a.body_text,
  a.body_html,
  a.status,
  a.created_at,
  a.sent_at
FROM alert_outbox a
LEFT JOIN committees c
  ON c.committee_ns_id = a.committee_ns_id
LEFT JOIN report_versions rv
  ON rv.version_id = a.version_id
WHERE a.status <> 'suppressed'
  AND a.alert_kind <> 'unresolved_internal'
  AND NOT EXISTS (
    SELECT 1
    FROM suppressions s
    WHERE s.source_system = a.source_system
      AND s.lifted_at IS NULL
      AND (
        (a.committee_ns_id IS NOT NULL AND s.target_type = 'committee' AND s.target_id = a.committee_ns_id)
        OR (a.version_id IS NOT NULL AND s.target_type = 'version' AND s.target_id = a.version_id)
        OR (rv.logical_report_id IS NOT NULL AND s.target_type = 'logical_report' AND s.target_id = rv.logical_report_id)
      )
  )
ORDER BY a.created_at DESC, a.alert_id DESC;

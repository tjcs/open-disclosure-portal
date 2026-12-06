-- 002_layer2_reports_bitemporal.sql
-- Layer 2: Committees, Logical Reports, and Bitemporal Report Versions

CREATE TABLE committees (
  committee_ns_id    TEXT PRIMARY KEY,
  source_system      TEXT NOT NULL,
  agency_filer_id    TEXT NOT NULL,
  name               TEXT NOT NULL,
  candidate_first_name TEXT,
  candidate_last_name  TEXT,
  account_type_code  TEXT,
  committee_type     TEXT NOT NULL,
  office_sought      TEXT,
  district_name      TEXT,
  party              TEXT,
  city               TEXT,
  state              TEXT,
  zip_code           TEXT,
  raw_street_address TEXT,
  organization_date  DATE,
  closed_date        DATE,
  is_active          BOOLEAN NOT NULL DEFAULT TRUE,
  related_candidate_ns_id TEXT,
  first_seen_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  official_url       TEXT NOT NULL,
  search_tsv         tsvector GENERATED ALWAYS AS (
    to_tsvector('english',
      coalesce(name, '') || ' ' ||
      coalesce(candidate_first_name, '') || ' ' ||
      coalesce(candidate_last_name, '') || ' ' ||
      coalesce(office_sought, '') || ' ' ||
      coalesce(district_name, '') || ' ' ||
      coalesce(city, '') || ' ' ||
      coalesce(agency_filer_id, '')
    )
  ) STORED,
  UNIQUE (source_system, agency_filer_id)
);

CREATE TABLE logical_reports (
  logical_report_id    TEXT PRIMARY KEY,
  source_system        TEXT NOT NULL,
  committee_ns_id      TEXT NOT NULL REFERENCES committees(committee_ns_id),
  filer_ns_id          TEXT REFERENCES committees(committee_ns_id),
  report_family        TEXT NOT NULL,
  agency_report_type_id TEXT NOT NULL,
  agency_report_type_desc TEXT NOT NULL,
  is_fast_notice       BOOLEAN NOT NULL DEFAULT FALSE,
  filing_year          INTEGER NOT NULL,
  period_start         DATE,
  period_end           DATE,
  covered_by_report_id TEXT REFERENCES logical_reports(logical_report_id),
  coverage_marked_at   TIMESTAMPTZ,
  created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE report_versions (
  version_id           TEXT PRIMARY KEY,
  logical_report_id    TEXT NOT NULL REFERENCES logical_reports(logical_report_id),
  source_evidence_id   TEXT NOT NULL REFERENCES source_evidence(source_evidence_id),
  source_system        TEXT NOT NULL,
  agency_filing_id     TEXT NOT NULL,
  agency_amendment_id  TEXT NOT NULL DEFAULT '',
  previous_agency_filing_id TEXT,
  version_status       TEXT NOT NULL CHECK (
    version_status IN ('original', 'full_replacement', 'delta_amendment', 'withdrawal', 'unresolved')
  ),
  amendment_reason     TEXT,
  first_seen_at        TIMESTAMPTZ NOT NULL,
  superseded_at        TIMESTAMPTZ,
  superseded_by_release_id BIGINT,
  release_id           BIGINT NOT NULL,
  is_rolled_back       BOOLEAN NOT NULL DEFAULT FALSE,
  agency_filed_at      TIMESTAMPTZ,
  tier                 TEXT NOT NULL CHECK (tier IN ('fast', 'verified')),
  is_verified          BOOLEAN NOT NULL DEFAULT FALSE,
  beginning_balance_cents BIGINT,
  raised_cents            BIGINT NOT NULL DEFAULT 0,
  spent_cents             BIGINT NOT NULL DEFAULT 0,
  cash_on_hand_cents      BIGINT,
  loans_cents             BIGINT NOT NULL DEFAULT 0,
  debts_cents             BIGINT NOT NULL DEFAULT 0,
  inkind_cents            BIGINT NOT NULL DEFAULT 0,
  unitemized_raised_cents BIGINT NOT NULL DEFAULT 0,
  unitemized_spent_cents  BIGINT NOT NULL DEFAULT 0,
  itemized_raised_sum_cents BIGINT NOT NULL DEFAULT 0,
  itemized_spent_sum_cents  BIGINT NOT NULL DEFAULT 0,
  reconciliation_status  TEXT NOT NULL CHECK (
    reconciliation_status IN ('matched', 'classified_gap', 'pending_verification', 'unresolved_withheld', 'quarantined')
  ),
  reconciliation_gap_cents BIGINT NOT NULL DEFAULT 0,
  reconciliation_gap_class TEXT CHECK (
    reconciliation_gap_class IN ('none', 'unitemized', 'filer_arithmetic', 'out_of_scope_schedule', 'our_bug')
  ),
  reconciliation_notes   TEXT,
  excluded_schedules     TEXT[] NOT NULL DEFAULT '{}',
  content_hash           TEXT NOT NULL,
  official_url           TEXT NOT NULL,
  CHECK (superseded_at IS NULL OR superseded_at >= first_seen_at)
);

CREATE UNIQUE INDEX uq_report_versions_active_filing
  ON report_versions (source_system, agency_filing_id, agency_amendment_id)
  WHERE NOT is_rolled_back;

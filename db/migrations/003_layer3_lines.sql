-- 003_layer3_lines.sql
-- Layer 3: Reported Line Items (Integer Cents, Explicit Roles, Isolated Raw PII)

CREATE TABLE reported_lines (
  line_id              BIGSERIAL PRIMARY KEY,
  version_id           TEXT NOT NULL REFERENCES report_versions(version_id) ON DELETE CASCADE,
  source_evidence_id   TEXT NOT NULL REFERENCES source_evidence(source_evidence_id),
  source_system        TEXT NOT NULL,
  agency_item_id       TEXT NOT NULL,
  schedule             TEXT NOT NULL,
  tx_code              TEXT NOT NULL,
  tx_code_desc         TEXT NOT NULL,
  tx_date              DATE,
  amount_cents         BIGINT NOT NULL,
  direction            TEXT NOT NULL CHECK (direction IN ('in', 'out', 'info')),
  is_subitem           BOOLEAN NOT NULL DEFAULT FALSE,
  is_excluded_from_cover BOOLEAN NOT NULL DEFAULT FALSE,
  participant_role     TEXT NOT NULL CHECK (
    participant_role IN (
      'contributor', 'payee', 'lender', 'reimbursee',
      'intermediary', 'targeted_candidate', 'ballot_question',
      'filer_bank', 'other'
    )
  ),
  entity_kind          TEXT NOT NULL CHECK (entity_kind IN ('individual', 'committee', 'organization', 'unknown')),
  participant_name     TEXT NOT NULL,
  participant_first_name TEXT,
  participant_last_name  TEXT,
  participant_ns_committee_id TEXT,
  targeted_candidate_ns_id TEXT,
  targeted_candidate_name TEXT,
  is_supported         BOOLEAN,
  reported_employer    TEXT,
  reported_occupation  TEXT,
  city                 TEXT,
  state                TEXT,
  zip_code             TEXT,
  raw_street_address   TEXT,
  purpose_description  TEXT,
  tender_type          TEXT,
  row_fingerprint      TEXT NOT NULL,
  search_tsv           tsvector GENERATED ALWAYS AS (
    to_tsvector('english',
      coalesce(participant_name, '') || ' ' ||
      coalesce(targeted_candidate_name, '') || ' ' ||
      coalesce(reported_employer, '') || ' ' ||
      coalesce(city, '') || ' ' ||
      coalesce(purpose_description, '')
    )
  ) STORED,
  UNIQUE (version_id, agency_item_id, schedule)
);

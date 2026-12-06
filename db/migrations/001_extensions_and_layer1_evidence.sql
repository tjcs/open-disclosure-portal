-- 001_extensions_and_layer1_evidence.sql
-- Layer 1: Extensions, Ingestion Batches, Source Evidence, Migration Crosswalks, and Immutable Tombstone Audit Log

CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE ingestion_batches (
  batch_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  source_system     TEXT NOT NULL,
  tier              TEXT NOT NULL CHECK (tier IN ('fast', 'verified')),
  started_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at      TIMESTAMPTZ,
  status            TEXT NOT NULL CHECK (status IN ('running', 'committed', 'partial_quarantine', 'failed')),
  parser_version    TEXT NOT NULL,
  mapping_version   TEXT NOT NULL,
  notes             TEXT
);

CREATE TABLE source_evidence (
  source_evidence_id TEXT PRIMARY KEY,
  source_system      TEXT NOT NULL,
  dataset_name       TEXT NOT NULL,
  system_era         TEXT NOT NULL DEFAULT 'ocpf2',
  batch_id           UUID NOT NULL REFERENCES ingestion_batches(batch_id),
  file_sha256        TEXT NOT NULL,
  parser_version     TEXT NOT NULL,
  mapping_version    TEXT NOT NULL,
  row_locator        TEXT NOT NULL,
  official_ns_id     TEXT NOT NULL,
  raw_archive_uri    TEXT,
  observed_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
  tombstoned_at      TIMESTAMPTZ
);

CREATE TABLE migration_crosswalks (
  crosswalk_id       BIGSERIAL PRIMARY KEY,
  source_system      TEXT NOT NULL,
  legacy_ns_id       TEXT NOT NULL,
  canonical_ns_id    TEXT NOT NULL,
  reason             TEXT NOT NULL,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (source_system, legacy_ns_id)
);

CREATE TABLE tombstone_audit_log (
  tombstone_id       BIGSERIAL PRIMARY KEY,
  source_evidence_id TEXT NOT NULL REFERENCES source_evidence(source_evidence_id),
  suppression_id     BIGINT,
  action             TEXT NOT NULL CHECK (action IN ('tombstone', 'purge_raw_file')),
  reason             TEXT NOT NULL,
  statutory_basis    TEXT,
  actor              TEXT NOT NULL,
  occurred_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION prevent_tombstone_audit_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'tombstone_audit_log is append-only: % is forbidden', TG_OP;
END;
$$;

CREATE TRIGGER trg_tombstone_audit_append_only
  BEFORE UPDATE OR DELETE ON tombstone_audit_log
  FOR EACH ROW EXECUTE FUNCTION prevent_tombstone_audit_mutation();

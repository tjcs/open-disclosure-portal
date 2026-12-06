# Open Disclosure Portal v3.0 — System Architecture

## 1. Design Goals & Swappable State Boundary

Open Disclosure Portal v3.0 separates **state-specific data acquisition and parsing** (`adapters/`) from the **state-agnostic bitemporal core, reconciliation engine, and portal** (`src/odp/` + `db/` + `web/`).

- **Pluggable `StateAdapter` (`adapters/base.py`):** Every jurisdiction implements a uniform interface (`fetch_recent_index`, `fetch_filing_detail`, `fetch_bulk_manifest`, `download_bulk_archive`, `validate_file_schema`, `parse_reports_and_lines`, `expected_filing_calendar`, `official_filing_url`, `official_committee_url`, `coverage_exclusions`).
- **Pilot Adapter (`adapters/ma_ocpf/`):** Implements MA OCPF Fast Tier (`api.ocpf.us`) and Verified Tier (`ocpf2.blob.core.windows.net/downloads/`).
- **Adding State #2 (e.g. `adapters/ny_nysboe/`):** Requires implementing `StateAdapter` without changing Postgres tables, reconciliation/suppression views, digest generation, or Next.js routes.

---

## 2. Four-Layer PostgreSQL 18 Bitemporal Schema (`db/migrations/`)

All monetary values are stored as integer cents (`BIGINT *_cents`), all timestamps as `TIMESTAMPTZ`, and all entity/filing identifiers are namespaced by `source_system` (e.g. `ma_ocpf:filer:76219`, `ma_ocpf:report:1056204`).

### Layer 1: Evidence & Provenance (`001_extensions_and_layer1_evidence.sql`)
- `ingestion_batches`: Tracks `fast`/`verified` runs, `parser_version`, `mapping_version`, and outcome (`running`, `committed`, `partial_quarantine`, `failed`).
- `source_evidence`: Records every downloaded file or API payload with `file_sha256`, `row_locator`, `official_ns_id`, `raw_archive_uri`, and optional `tombstoned_at`.
- `migration_crosswalks`: Maps legacy agency IDs (such as NY `FILER_PREVIOUS_ID`) to canonical namespaced IDs.
- `tombstone_audit_log`: Append-only audit table protected by `trg_tombstone_audit_append_only` (`BEFORE UPDATE OR DELETE` trigger raising an exception).

### Layer 2: Committees, Logical Reports & Bitemporal Versions (`002_layer2_reports_bitemporal.sql`)
- `committees`: Stores canonical filer profiles, city/state/ZIP allowlisted fields, `raw_street_address` (restricted), and `search_tsv` GIN index.
- `logical_reports`: Stable logical filing identity grouping originals and amendments, plus `covered_by_report_id` / `coverage_marked_at` for the **Notice Coverage Rule**.
- `report_versions`: Bitemporal versions (`first_seen_at`, `superseded_at`, `release_id`, `superseded_by_release_id`, `is_rolled_back`) with cover-sheet summary columns (`beginning_balance_cents`, `raised_cents`, `spent_cents`, `cash_on_hand_cents`, `loans_cents`, `debts_cents`, `inkind_cents`, `unitemized_*_cents`) and reconciliation classification (`reconciliation_status`, `reconciliation_gap_cents`, `reconciliation_gap_class`).
- Partial unique index `uq_report_versions_active_filing` on `(source_system, agency_filing_id, agency_amendment_id) WHERE NOT is_rolled_back` ensures rollback safety while preserving idempotency.

### Layer 3: Reported Line Items (`003_layer3_lines.sql`)
- `reported_lines`: Normalized itemized records with integer `amount_cents`, `direction` (`in`/`out`/`info`), `is_subitem`, `is_excluded_from_cover`, explicit `participant_role` and `entity_kind`, optional `participant_ns_committee_id` / `targeted_candidate_ns_id`, deterministic `row_fingerprint` (SHA-256 for set diffing when agencies regenerate `Item_ID`s on amendments), and isolated `raw_street_address`.

### Layer 4: Governance, Quarantine, Suppressions & Allowlisted Views (`004_layer4_governance_views.sql`, `005_indexes_and_roles.sql`)
- `release_watermarks`: Transactional release publishing (`staging` -> `published` -> `rolled_back`) powering `StatusBar` (`source_data_through_at`, `last_fetched_at`, `verified_at`).
- `quarantined_items`: Per-file (`scope = 'file'`) and per-filing (`scope = 'filing'`) fail-closed quarantine records that withhold only broken schedules/filings while keeping unaffected schedules live.
- `suppressions`: Statutory redactions targeting `committee`, `logical_report`, `version`, `line`, or `participant_mention` (`odp_participant_mention_key(...)`). Lives outside `release_watermarks`, so suppressions **survive release rollbacks** and filter **both** current and historical `as_of` views.
- `alert_outbox`, `watchlist`, `expected_filings`, `corrections_log`: Deduplicated alerting (`UNIQUE (agency_filing_id, agency_amendment_id, content_hash)`), newsroom watchlist, missing/late tracking, and public corrections log.

---

## 3. Serving Isolation & Core Invariants

1. **Least-Privilege Portal Role (`odp_portal_ro`):** Next.js (`web/`) connects exclusively as `odp_portal_ro`, which has `SELECT` only on `v_*` views, `EXECUTE` on `v_reports_as_of(TIMESTAMPTZ)` and `v_lines_as_of(TIMESTAMPTZ)` (`SECURITY DEFINER SET search_path = public, pg_temp`), and CRUD on `watchlist`. Direct `SELECT` on `committees`, `reported_lines`, `report_versions`, `logical_reports`, and `source_evidence` is denied.
2. **Cover-Sheet-First Reconciliation (`our_bug = 0`):** Discrepancies are classified strictly in precedence `our_bug > filer_arithmetic > out_of_scope_schedule > unitemized > none`.
3. **Unresolved Lineage Withholding:** Conflicting or unlinked non-notice reports for an overlapping period mark `version_status = 'unresolved'`, mask cover totals to `NULL` (`totals_withheld = TRUE`) in all `v_*` views and `v_committee_profiles`, and suppress outbound reporter emails.
4. **Notice Coverage Rule:** Fast-tier notices (`is_fast_notice = TRUE`) never merge into periodic totals via fuzzy row matching; they are linked explicitly via `covered_by_report_id` once a verified periodic report covers their effective date.

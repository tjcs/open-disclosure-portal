# Privacy Allowlist & Statutory Suppression Policy

## 1. Zero Residential Street Address Guarantee

Open Disclosure Portal v3.0 **never exposes individual residential street addresses** in public web views, search indexes, API endpoints, newsroom email digests, or CSV exports.

### 1.1 Database Enforcement
- Raw agency street address strings (e.g. OCPF `Street_Address`, `Candidate Street Address`, `Comm Street Address`) are stored only in `committees.raw_street_address` and `reported_lines.raw_street_address` for internal ingestion/reconciliation provenance.
- `committees.search_tsv` and `reported_lines.search_tsv` index **only** allowlisted fields (`name`, `participant_name`, `targeted_candidate_name`, `reported_employer`, `city`, `office_sought`, `district_name`, `purpose_description`). `raw_street_address` is excluded from all `GIN` full-text and `pg_trgm` indexes.
- Every Layer 4 serving view and table function (`v_reports_as_of`, `v_current_reports`, `v_report_versions_history`, `v_allowlisted_lines`, `v_allowlisted_lines_all`, `v_lines_as_of`, `v_committee_profiles`, `v_missing_late_filers`, `v_new_committees`, `v_targeted_ies`, `v_watchlist_feed`, `v_digests_preview`) projects **only `city`, `state`, and `zip_code`**.
- The portal database role (`odp_portal_ro`) has **zero `SELECT` privilege** on `committees`, `reported_lines`, `report_versions`, `logical_reports`, or `source_evidence`.

### 1.2 Application & CSV Export Enforcement
- `/api/export` queries only `v_allowlisted_lines` / `v_allowlisted_lines_all` via `odp_portal_ro`, serializing RFC-4180 CSV with allowlisted columns (`city`, `state`, `zip_code`) and formula-injection prefix sanitization (`=`, `+`, `-`, `@`, `\t`, `\r`).
- Digest templates (`src/odp/digests.py` and `/digests`) include only committee/participant names, amounts, dates, city/state, neutral `"as reported by the filer"` attribution, and official agency URLs.

---

## 2. Field Allowlist Contract (`v_*` Serving Layer)

| Entity | Exposed Fields (Allowlisted) | Restricted / Excluded Fields |
| :--- | :--- | :--- |
| **Committees (`v_committee_profiles`, `v_new_committees`)** | `committee_ns_id`, `agency_filer_id`, `name`, `candidate_first_name`, `candidate_last_name`, `account_type_code`, `committee_type`, `office_sought`, `district_name`, `party`, `city`, `state`, `zip_code`, `organization_date`, `closed_date`, `is_active`, `official_url`, cover totals & reconciliation status | `raw_street_address`, treasurer/chair home addresses, internal `source_evidence` locators |
| **Reports (`v_current_reports`, `v_reports_as_of`, `v_report_versions_history`)** | `version_id`, `logical_report_id`, `committee_ns_id`, `committee_name`, `city`, `state`, `zip_code`, `report_family`, `filing_year`, `period_start`, `period_end`, `agency_filing_id`, `version_status`, `amendment_reason`, cover totals (masked to `NULL` if `totals_withheld`), reconciliation metadata, `official_url` | `raw_street_address`, internal `content_hash` |
| **Line Items (`v_allowlisted_lines`, `v_allowlisted_lines_all`, `v_lines_as_of`, `v_targeted_ies`)** | `line_id`, `version_id`, `logical_report_id`, `committee_ns_id`, `agency_filing_id`, `agency_item_id`, `schedule`, `tx_code`, `tx_code_desc`, `tx_date`, `amount_cents`, `direction`, `is_subitem`, `participant_role`, `entity_kind`, `participant_name`, `participant_ns_committee_id`, `targeted_candidate_ns_id`, `targeted_candidate_name`, `is_supported`, `reported_employer`, `reported_occupation`, `city`, `state`, `zip_code`, `purpose_description`, `tender_type`, `row_fingerprint` | `raw_street_address` |

---

## 3. Statutory Suppression & Immutable Tombstone Policy

1. **Supported Suppression Scopes (`suppressions.target_type`):**
   - `committee` -> `committee_ns_id`
   - `logical_report` -> `logical_report_id`
   - `version` -> `version_id`
   - `line` -> `version_id || ':' || schedule || ':' || agency_item_id`
   - `participant_mention` -> `odp_participant_mention_key(participant_name, city, state, zip_code)` (case/whitespace-normalized with 5-digit ZIP prefix)
2. **Reproducibility Yields to Statutory Suppression:**
   - All active suppressions (`lifted_at IS NULL`) are enforced inside **both** current views (`v_current_reports`, `v_allowlisted_lines`, `v_committee_profiles`, `v_digests_preview`) **and** historical time-travel functions (`v_reports_as_of(TIMESTAMPTZ)`, `v_lines_as_of(TIMESTAMPTZ)`).
   - Because `suppressions` sits outside `release_watermarks`, rolling back a release never un-suppresses a redacted record.
3. **Immutable Audit Trail (`tombstone_audit_log`):**
   - Any statutory redaction (`tombstone`) or raw archive purge (`purge_raw_file`) appends an immutable record to `tombstone_audit_log` with `statutory_basis`, `reason`, and `actor`.
   - Database trigger `trg_tombstone_audit_append_only` rejects all `UPDATE` and `DELETE` operations on `tombstone_audit_log`.
4. **Corrections & Takedown SLA:**
   - Redaction and correction requests are logged in `corrections_log` (`v_corrections_log` / `/corrections`) with a `24`-hour response SLA (`response_sla_hours = 24`).

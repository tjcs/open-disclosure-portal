# Open Disclosure Portal (v3.0 Reference MVP)

**Dual-Use Reference Public Disclosure Portal & Newsroom Filing Tracker** — loaded with live Massachusetts OCPF 2026 campaign finance filings and architected cleanly behind a pluggable `StateAdapter` boundary so any state agency's native filing stream or State #2 (e.g., NY NYSBOE) can be added without rewriting the bitemporal Postgres core, reconciliation engine, or Next.js portal.

---

## Key Guarantees

- **Cover-Sheet-First Reconciliation (`our_bug = 0`):** Cover-sheet totals (`Raised`, `Spent`, `Cash on Hand`, `Loans`, `Debts`) are authoritative. Every cover-vs-itemized discrepancy is deterministically classified (`unitemized`, `out_of_scope_schedule`, `filer_arithmetic`, `our_bug = 0`), and fast-tier notices link explicitly via `covered_by_report_id` without fuzzy row deduplication.
- **Bitemporal Lineage & Amendment Preservation:** Superseded originals excluded from OCPF nightly bulk archives (such as `1048407 -> 1056204`) are preserved via bitemporal `report_versions` (`first_seen_at`, `superseded_at`, `release_id`, `is_rolled_back`) and API backfill. Conflicting periods enter `unresolved` status, withholding combined headline totals and suppressing automated alerts.
- **Zero Residential Street Addresses:** Individual street addresses are isolated in restricted columns (`raw_street_address`) and excluded from every Layer 4 `v_*` view, the `odp_portal_ro` database role, full-text/`pg_trgm` indexes, newsroom digests, and RFC-4180 CSV exports (**city, state, and ZIP only**).
- **Statutory Suppression Surviving `as_of` & Rollback:** Active `suppressions` filter both current views and historical `v_reports_as_of` / `v_lines_as_of` queries, persist across `release_watermarks` rollbacks, and record immutable entries in `tombstone_audit_log`.
- **Strict Editorial Neutrality & WCAG 2.1 AA:** No rankings, scores, or editorializing; every figure is labeled *"as reported by the filer"* with a direct official agency source link.

---

## Architecture Overview

```text
+-------------------------------------------------------------------------+
|                    Pluggable StateAdapter Boundary                      |
|                        adapters/base.py (ABC)                           |
|   fetch_recent_index() · fetch_filing_detail() · fetch_bulk_manifest()  |
|   validate_file_schema() · parse_reports_and_lines() · calendar()       |
+------------------------------------+------------------------------------+
                                     |
          +--------------------------+--------------------------+
          |                                                     |
+---------v-------------------+                     +-----------v---------------+
| adapters/ma_ocpf/ (Pilot)   |                     | Future State #2 / Native  |
| - Fast Tier: api.ocpf.us    |                     | Agency Stream             |
| - Verified: Azure Blob ZIPs |                     | (e.g. adapters/ny_nysboe) |
+---------+-------------------+                     +---------------------------+
          |
          v  Transactional release_id watermarks + per-file/filing quarantine
+-------------------------------------------------------------------------+
|                 4-Layer PostgreSQL 18 Bitemporal Core                   |
|                                                                         |
|  Layer 1: ingestion_batches, source_evidence, tombstone_audit_log       |
|  Layer 2: committees, logical_reports, report_versions (bitemporal)     |
|  Layer 3: reported_lines (BIGINT cents, row_fingerprint, restricted PII)|
|  Layer 4: release_watermarks, quarantined_items, suppressions,          |
|           alert_outbox, watchlist, expected_filings, corrections_log    |
|           + Allowlisted Views (v_*) & v_*_as_of(TIMESTAMPTZ)            |
+------------------------------------+------------------------------------+
                                     |
                                     |  odp_portal_ro (views + watchlist ONLY;
                                     |  no SELECT on raw tables or street addrs)
                                     v
+-------------------------------------------------------------------------+
|            Next.js + TypeScript Portal (web/, WCAG 2.1 AA)              |
|  /  ·  /committees/[id]  ·  /filings/[id]/diff  ·  /watchlist           |
|  /digests  ·  /about/disclosure  ·  /corrections  ·  /api/export        |
+-------------------------------------------------------------------------+
```

---

## Local Setup & Quickstart

### Prerequisites
- **Python 3.13+** (`uv` virtualenv at `.venv/`)
- **Node.js 22+ / npm**
- **PostgreSQL 18** (Homebrew `postgresql@18` via `./scripts/pg_local.sh`, or Docker via `docker-compose.yml`)

### 1. Python Virtualenv & Environment Configuration
```bash
uv venv --python 3.13 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
cp .env.example .env
```
Default local connection strings in `.env.example` target port `55432`:
- `DATABASE_ADMIN_URL=postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/open_disclosure_portal`
- `DATABASE_PORTAL_URL=postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/open_disclosure_portal`

### 2. Provision PostgreSQL 18 & Run Migrations

**Option A — Local Homebrew PostgreSQL 18 (default):**
```bash
./scripts/pg_local.sh start
.venv/bin/python -m db.migrate
```

**Option B — Docker Compose:**
```bash
docker compose up -d postgres
.venv/bin/python -m db.migrate
```
*(Wait until `odp-postgres` passes its `pg_isready` healthcheck; `db.migrate` is idempotent and ensures roles, extensions, tables, views, and indexes are up to date.)*

### 3. Live MA OCPF Ingestion, Detectors & Reconciliation
```bash
# Verified Tier: download & ingest full 2026 MA OCPF bulk archives + API amendment backfill
.venv/bin/python -m odp.cli ingest-ma --year 2026 --backfill-amendments 25

# Fast Tier: poll api.ocpf.us/reports/log for latest filings ("line-item verification pending")
.venv/bin/python -m odp.cli poll-ma-fast --limit 200

# Run detectors (missing/late filers with 24h export-lag grace, new committees, targeted IEs)
.venv/bin/python -m odp.cli run-detectors --year 2026

# Generate dry-run neutral HTML or plain-text digest preview (no outbound email sent)
.venv/bin/python -m odp.cli preview-digest --format text --limit 20

# Verify cover-sheet reconciliation invariants (exits non-zero if our_bug_count > 0)
.venv/bin/python -m odp.cli verify-reconciliation
```

### 4. Start the Next.js Portal
```bash
cd web
npm install
npx playwright install chromium-headless-shell   # one-time setup for strictly headless E2E
npm run dev                                    # dev server at http://127.0.0.1:3100
```
For production mode:
```bash
cd web
npm run build && npm run start
```

### 5. Run Full End-to-End Verification
`scripts/verify_all.sh` starts Postgres 18, runs idempotent migrations, executes the full `pytest` suite, enforces `our_bug_count == 0` via `verify-reconciliation`, runs `tsc --noEmit` + `next build`, and runs strictly headless Playwright E2E + WCAG checks:
```bash
./scripts/verify_all.sh
```

---

## Real MA OCPF 2026 Live Ingestion & Verification Results

Verified against live Massachusetts OCPF 2026 bulk datasets (`ocpf-2026-reports.zip`, `ocpf-filers.zip`, `independent-spending-report-data.zip`) and `api.ocpf.us` backfill:

- **Ingested Live Database Footprint (`open_disclosure_portal`):**
  - `10,335` committees
  - `42,114` active published report versions (`42,140` total versions including preserved superseded originals such as `1048407`)
  - `553,633` normalized itemized lines (`reported_lines`)
  - `1,011` targeted independent expenditures, `6,137` expected filing calendar records, `20` newly organized committees (30-day window), and `3,306` deduplicated dry-run digest alerts
- **Reconciliation Breakdown (`.venv/bin/python -m odp.cli verify-reconciliation`, auditing all `42,140` published versions — active + superseded):**
  - `total_active_versions`: **`42,114`**
  - `total_published_versions`: **`42,140`**
  - `our_bug_count`: **`0`** (`our_bug_version_ids: []`)
  - By status: `matched`: `39,928` | `classified_gap`: `2,125` | `pending_verification` (Fast Tier): `86` | `quarantined`: `1` (upstream OCPF export contradiction `1049677`)
  - By gap class: `none`: `39,928` | `unitemized`: `1,198` | `out_of_scope_schedule`: `927` | `none_null` (Fast Tier + quarantined): `87`
- **Automated Test Suites (`./scripts/verify_all.sh`):**
  - **`pytest -v`:** **`33 passed in 12.86s`** (including `tests/test_challenger_regressions.py` and the 3 new regression tests alongside notice-to-periodic coverage, unitemized/out-of-scope/`filer_arithmetic` classification, sub-cent `DECIMAL(19,4)` tolerance, `unresolved` lineage withholding, per-file/per-filing quarantine, alert deduplication, `as_of` & rollback-safe statutory suppressions, immutable `tombstone_audit_log`, `odp_portal_ro` role isolation, and live 2026 bulk verification).
  - **Playwright E2E (`chromium-headless`, strictly `headless: true`):** **`6 passed in 15.0s`** (verifying `/api/health`, `/` StatusBar & search, `/committees/[id]` cover-sheet summary + watchlist toggle + CSV export + `?as_of=`, `/filings/[id]/diff` cover delta & heuristic pairing labels, `/watchlist`, `/digests`, `/about/disclosure`, `/corrections`, zero residential street addresses, and WCAG 2.1 AA landmarks/headings/captions/mobile overflow).

---

## Demo Walkthroughs

### A. Newsroom / Data Desk Walkthrough

1. **Global Search & Freshness Bar (`/`):**
   - Open `http://127.0.0.1:3100/`.
   - Inspect the `StatusBar` showing `source_data_through_at`, `last_fetched_at`, `verified_at`, and active quarantine count.
   - Search `"Hanover"` (powered by Postgres `pg_trgm` + full-text `tsvector` over allowlisted columns only) to inspect matching committees, filings, and allowlisted participants.
2. **Cover-Sheet-First Committee Profile & Watchlist (`/committees/ma_ocpf:filer:76219`):**
   - Click **Hanover REPTC** (`CPF #76219`).
   - Review the **Cover-Sheet Summary** (`Raised`, `Spent`, `Cash on Hand`, `Loans`, `Debts / Liabilities`)—every figure labeled *"as reported by the filer"* alongside its reconciliation badge and direct **Official OCPF Committee Record** link.
   - Click **Watch Committee** (`aria-pressed` toggle backed by `/api/watchlist`).
   - Optionally enter an ISO timestamp in **Point-in-time query (`?as_of=`)** to inspect historical state via `v_reports_as_of` / `v_lines_as_of`.
3. **Missing/Late Filers, New Committees & Targeted IEs (`/watchlist`):**
   - Navigate to **Watchlist & Trackers** (`/watchlist`).
   - Inspect **Watched Committees**, **Missing & Late Expected Filings** (evaluated against official deadlines with a **24-hour export-lag grace window** before flagging `missing_overdue`), **New Committee Registrations** (past 30 days), and **Targeted Independent Expenditures** (explicit `[SUPPORT]` / `[OPPOSE]` position badges).
4. **Amendment Diff (`1048407 -> 1056204` at `/filings/ma_ocpf:report:1056204/diff`):**
   - Open the **Amendment Diff** view for `Hanover REPTC` filing `#1056204` (amending `#1048407`, which OCPF's bulk `reports.txt` omits but our API backfill preserved).
   - Inspect the **Authoritative Cover-Sheet Summary** delta (**Spent `-$100.00`**, **Ending Cash `+$100.00`**), filer amendment reason (`"Check #194 to Oliver campaign was returned undeliverable by USPS"`), deterministic `row_fingerprint` comparison showing `11` unchanged lines (`Item_ID`s regenerated by OCPF) and `1` removed expenditure (`Oliver Committee $100.00`), plus heuristic pairing badges where applicable.
5. **Dry-Run Neutral Digest Preview (`/digests`):**
   - Navigate to **Digests** (`/digests`) to inspect deduplicated alerts (`UNIQUE (agency_filing_id, agency_amendment_id, content_hash)`), toggle between **HTML Preview** and **Plain-Text Preview**, and confirm neutral *"as reported by the filer"* phrasing with direct OCPF source links.
6. **Allowlisted CSV Export (`/api/export`):**
   - Click **Export Allowlisted CSV** on any committee profile or diff page.
   - Confirm the downloaded CSV contains `city,state,zip_code` (never `raw_street_address`) and sanitizes spreadsheet formula prefixes (`=`, `+`, `-`, `@`, `\t`, `\r`).

### B. State Agency Walkthrough

1. **Swappable Ingestion Boundary (`adapters/base.py`):**
   - Review `StateAdapter` in `adapters/base.py` and the MA pilot implementation in `adapters/ma_ocpf/`. Replacing HTTP/ZIP polling with an agency's internal native stream—or onboarding State #2 (`adapters/ny_nysboe/`)—requires implementing only `StateAdapter` without changing the Postgres schema, views, or Next.js portal.
2. **Cover-Sheet-First Reconciliation & Notice Coverage Rule (`src/odp/reconciliation.py`):**
   - Verify `.venv/bin/python -m odp.cli verify-reconciliation` reports `our_bug_count = 0` across all `42,140` published versions (`42,114` active + superseded originals).
   - Fast-tier notices (`is_fast_notice = TRUE`) are never fuzzy-merged into periodic totals; they are linked explicitly via `covered_by_report_id` once a verified periodic report covers their date range.
3. **`unresolved` Lineage Withholding:**
   - When overlapping non-notice filings lack a clear replacement pointer, `version_status = 'unresolved'` causes Layer 4 views (`v_current_reports`, `v_reports_as_of`, `v_committee_profiles`) to mask combined totals to `NULL` (`totals_withheld = TRUE`) and suppress outbound reporter emails while still linking both official agency filings.
4. **Per-File / Per-Filing Quarantine (`quarantined_items`):**
   - Fail-closed header validation (`adapters/ma_ocpf/schemas.py`) isolates a broken schedule or malformed filing in `quarantined_items`, surfacing a `StatusBar` quarantine banner while keeping unaffected schedules live.
5. **Statutory Suppression Surviving `as_of` & Rollback (`src/odp/suppression.py`):**
   - Trigger a statutory redaction via CLI:
     ```bash
     .venv/bin/python -m odp.cli add-suppression \
       --target-type participant_mention \
       --target-id "jane doe|boston|MA|02108" \
       --reason-code acp_address_confidentiality \
       --statutory-basis "MGL c. 9A" \
       --created-by agency_compliance_officer
     ```
   - Verify the record disappears from both current views and `?as_of=` historical queries, remains suppressed even after `.venv/bin/python -m odp.cli rollback-release --release-id <id> --reason "..."`, and records an immutable row in `tombstone_audit_log`.
6. **WCAG 2.1 AA, Neutrality & Public Corrections Log (`/about/disclosure`, `/corrections`):**
   - Inspect `/about/disclosure` (operator, 60-day sunset plan, neutrality policy, coverage exclusions) and `/corrections` (24-hour correction SLA and public retraction log).

---

## Documentation & Spike Deliverables

- **[`docs/spike-decision-sheet.md`](docs/spike-decision-sheet.md)** — Live-probed 7-criterion MA OCPF vs. NY NYSBOE comparison, full 2026 scope decision, and structured sign-off placeholders (multi-day cadence, legal counsel, newsroom partners).
- **[`docs/spike-benchmark-notes.md`](docs/spike-benchmark-notes.md)** — Live endpoint probes, TSV/CSV inventories (including NY v1.0.0.32 Nov 19, 2026 headers), `1048407 -> 1056204` reconciliation walkthrough, 2026 bulk accounting rules, and 3-tool benchmark rubric.
- **[`docs/architecture.md`](docs/architecture.md)** — Swappable `StateAdapter` boundary, 4-layer bitemporal Postgres schema, and `odp_portal_ro` isolation guarantees.
- **[`docs/privacy-allowlist.md`](docs/privacy-allowlist.md)** — Field allowlist contract, zero-street-address enforcement, and statutory suppression / immutable tombstone policy.

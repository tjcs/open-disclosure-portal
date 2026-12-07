# Open Disclosure Portal (v3.0 — Multi-State Production Portal)

**Live Public Portal:** **[https://disclosure.onconcourse.com](https://disclosure.onconcourse.com)** *(also aliased at `https://open-disclosure-portal.vercel.app`)*  
**Source Repository:** **[https://github.com/tjcs/open-disclosure-portal](https://github.com/tjcs/open-disclosure-portal)**

**Dual-Use Reference Public Disclosure Portal & Newsroom Filing Tracker** — deployed live on **Vercel + Neon PostgreSQL 18 + GitHub Actions** with auto-updating **Massachusetts OCPF (`ma_ocpf`)** and **Texas Ethics Commission (`tx_tec`)** 2026 campaign finance filings, architected cleanly behind a pluggable `StateAdapter` boundary so any state agency's native filing stream or additional states can be added without rewriting the bitemporal Postgres core, reconciliation engine, or Next.js portal.

---

## Live Production Deployment & Automation

| Component | Production Service | Details |
| :--- | :--- | :--- |
| **Public Web Portal** | **Vercel** (`https://disclosure.onconcourse.com`) | Next.js 15 + TypeScript, WCAG 2.1 AA, public access (no login gate), connects strictly via least-privilege `odp_portal_ro` pooled role (`DATABASE_PORTAL_URL`). |
| **Database** | **Neon PostgreSQL 18** (`aws-us-east-1`, `iad1`) | 4-layer bitemporal schema (`001`–`008`), `pg_trgm` + GIN `search_tsv` indexes, `odp_portal_ro` role restricted to allowlisted `v_*` views and `watchlist` only. |
| **Scheduled Ingestion** | **GitHub Actions** (`.github/workflows/scheduled-ingest.yml`) | **Every 30 min:** MA OCPF Fast-Tier poll (`api.ocpf.us`). **Nightly 12:15 UTC:** Verified-Tier sync for MA OCPF + TX TEC, newsroom detectors, `verify-reconciliation` (`our_bug = 0` gate with `set -euo pipefail`), and 30-day cadence audit artifacts. |
| **Continuous Integration** | **GitHub Actions** (`.github/workflows/ci.yml`) | Runs Postgres 18 migrations, full `pytest` suite (`37` tests), Next.js `tsc --noEmit`, and production `next build` on every push and PR. |

---

## Key Guarantees

- **Cover-Sheet-First Reconciliation (`our_bug = 0` Across Both States):** Cover-sheet totals (`Raised`, `Spent`, `Cash on Hand`, `Loans`, `Debts`) are authoritative. Every cover-vs-itemized discrepancy is deterministically classified (`unitemized`, `out_of_scope_schedule`, `filer_arithmetic`, `our_bug = 0`), and fast-tier notices link explicitly via `covered_by_report_id` without fuzzy row deduplication.
- **Bitemporal Lineage & Amendment Preservation:** Superseded originals — whether recovered via OCPF API backfill (`1048407 -> 1056204`) or preserved chronologically from TEC `infoOnlyFlag = 'Y' -> 'N'` / `COR*` chains (`101055635 -> 101064425`, `101070390 -> 101073060`) — are stored with `first_seen_at`, `superseded_at`, `release_id`, and `is_rolled_back`. Conflicting unlinked overlapping periods enter `unresolved` status, withholding combined headline totals and suppressing automated reporter emails.
- **Zero Residential Street Addresses:** Individual street addresses are isolated in restricted columns (`raw_street_address`) and excluded from every Layer 4 `v_*` view, the `odp_portal_ro` database role, full-text/`pg_trgm` indexes (`search_tsv`), newsroom digests, and RFC-4180 CSV exports (**city, state, and ZIP only**).
- **Statutory Suppression Surviving `as_of` & Rollback:** Active `suppressions` filter both current views and historical `v_reports_as_of` / `v_lines_as_of` queries, persist across `release_watermarks` rollbacks, and record immutable entries in `tombstone_audit_log`.
- **Strict Editorial Neutrality & WCAG 2.1 AA:** No rankings, scores, or editorializing; every figure is labeled *"as reported by the filer"* with a direct official state agency source link.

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
| adapters/ma_ocpf/ (State 1) |                     | adapters/tx_tec/ (State 2)|
| - Fast Tier: api.ocpf.us    |                     | - Verified: TEC_CF_CSV.zip|
| - Verified: Azure Blob ZIPs |                     | - Inline COR* lineage,    |
| - API amendment backfill    |                     |   cand.csv DCE IEs, F2/F4 |
+---------+-------------------+                     +-----------+---------------+
          |                                                     |
          +--------------------------+--------------------------+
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
|  /  ·  /?source=ma_ocpf|tx_tec  ·  /committees/[id]  ·  /filings/[id]/  |
|  diff  ·  /watchlist  ·  /digests  ·  /about/disclosure  ·  /corrections|
+-------------------------------------------------------------------------+
```

---

## Live Multi-State Verification Results (Neon Postgres 18 + Vercel)

Verified against live **Massachusetts OCPF** 2026 datasets (`ocpf-2026-reports.zip`, `ocpf-filers.zip`, `independent-spending-report-data.zip`, `api.ocpf.us`) and **Texas Ethics Commission** 2026 bulk exports (`TEC_CF_CSV.zip`):

| Metric | Massachusetts (`ma_ocpf`) | Texas (`tx_tec`) | Combined Live Production |
| :--- | ---: | ---: | ---: |
| **Committees** | `10,335` | `1,198` | **`11,533`** |
| **Logical Reports** | `42,115` | `1,578` | **`43,693`** |
| **Published Report Versions (active + superseded)** | `42,141` | `2,000` | **`44,141`** |
| **Normalized Itemized Lines (`reported_lines`)** | `553,637` | `1,902,628` | **`2,456,265`** |
| **Expected Filing Calendar Entries** | `6,137` | `750` | **`6,887`** |
| **Targeted Independent Expenditures (`v_targeted_ies`)** | `1,011` | `5,042` | **`6,053`** |
| **New Committees (30-day window)** | `20` | `13` | **`33`** |
| **Covered Fast Notices (`covered_by_report_id`)** | `23,172` | `3` | **`23,175`** |
| **Deduplicated Digest Alerts (`alert_outbox`)** | `3,307` | `5,389` | **`8,696`** |
| **Reconciliation `our_bug_count`** | **`0`** | **`0`** | **`0`** |

- **Production Reconciliation Breakdown (`odp.cli verify-reconciliation` across all `44,141` published versions):**
  - **MA OCPF (`42,141`):** `matched: 39,928` | `classified_gap (unitemized): 1,198` | `classified_gap (out_of_scope_schedule): 927` | `pending_verification (Fast Tier): 87` | `quarantined: 1` (`1049677` upstream export contradiction) | **`our_bug_count: 0`**.
  - **TX TEC (`2,000` high-impact balanced production slice):** `matched: 1,565` | `classified_gap (unitemized): 417` | `classified_gap (filer_arithmetic): 1` (`101070390 -> 101073060`) | `unresolved_withheld: 17` | **`our_bug_count: 0`**.
  - **Full-Cycle TX TEC Local Audit (all `18,764` 2026 filings / `4,481,394` line items):** `matched: 15,432` | `unitemized: 3,269` | `out_of_scope_schedule: 58` (`KEYED` paper + `LEG` caucus) | `filer_arithmetic: 1` | `quarantined: 4` | **`our_bug_count: 0`** (see [`docs/tx-tec-adapter-notes.md`](docs/tx-tec-adapter-notes.md)).
- **Automated Test Suites:**
  - **`pytest -v`:** **`37 passed`** (bitemporal lineage, MA + TX adapters & real-data reconciliation edge cases, `unresolved` withholding, per-file/per-filing quarantine, alert deduplication, `as_of` & rollback-safe statutory suppressions, immutable `tombstone_audit_log`, `odp_portal_ro` role isolation, detectors).
  - **Playwright E2E (`chromium-headless`, strictly `headless: true`) against live `https://open-disclosure-portal.vercel.app`:** **`7 passed in 44.2s`** (health, balanced MA+TX live feed & mobile 375px overflow, GIN-indexed global search across 2.45M lines, committee profile + watchlist toggle + CSV export + `?as_of=`, amendment diff, `/watchlist` + `/digests` + `/about/disclosure` + `/corrections`, multi-state `/?source=ma_ocpf` & `/?source=tx_tec`, WCAG 2.1 AA, zero residential street addresses).

---

## Local Setup & Quickstart

### Prerequisites
- **Python 3.13+** (`uv` virtualenv at `.venv/`)
- **Node.js 22+ / npm**
- **PostgreSQL 18** (Homebrew `postgresql@18` via `./scripts/pg_local.sh`, Docker via `docker-compose.yml`, or Neon Postgres 18)

### 1. Python Virtualenv & Environment Configuration
```bash
uv venv --python 3.13 .venv && uv pip install --python .venv/bin/python -e ".[dev]"
cp .env.example .env
```
Default local connection strings in `.env.example` target port `55432`:
- `DATABASE_ADMIN_URL=postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/open_disclosure_portal`
- `DATABASE_PORTAL_URL=postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/open_disclosure_portal`

### 2. Provision PostgreSQL 18 & Run Migrations
```bash
./scripts/pg_local.sh start        # or: docker compose up -d postgres
.venv/bin/python -m db.migrate     # applies 001..008 idempotently + odp_portal_ro grants
```

### 3. Live Multi-State Ingestion, Detectors & Reconciliation
```bash
# Massachusetts OCPF (Verified Tier + API amendment backfill + Fast Tier poll)
.venv/bin/python -m odp.cli ingest --source ma_ocpf --year 2026 --backfill-amendments 25
.venv/bin/python -m odp.cli poll-fast --source ma_ocpf --limit 200
.venv/bin/python -m odp.cli run-detectors --source ma_ocpf --year 2026

# Texas Ethics Commission (Verified Tier + detectors)
.venv/bin/python -m odp.cli ingest --source tx_tec --year 2026 --backfill-amendments 0 --limit-reports 2000
.venv/bin/python -m odp.cli run-detectors --source tx_tec --year 2026

# Dry-run neutral digest preview & cross-state reconciliation audit (exits non-zero if our_bug_count > 0)
.venv/bin/python -m odp.cli preview-digest --format text --limit 20
.venv/bin/python -m odp.cli verify-reconciliation
```

### 4. Start or Verify the Next.js Portal
```bash
cd web
npm install
npx playwright install chromium-headless-shell   # strictly headless E2E binary
npm run dev                                      # local dev at http://127.0.0.1:3100

# Run strictly headless Playwright E2E against live production:
PLAYWRIGHT_BASE_URL=https://open-disclosure-portal.vercel.app PLAYWRIGHT_SKIP_WEBSERVER=1 npx playwright test
```

---

## Live Demo Walkthroughs

### A. Newsroom / Data Desk Walkthrough (Live on `https://disclosure.onconcourse.com`)

1. **Multi-State Feed, Status Bar & Global Search (`/`):**
   - Inspect the `StatusBar` displaying independent freshness watermarks (`source_data_through_at`, `last_fetched_at`, `verified_at`, active quarantine counts) for both **MA · OCPF** and **TX · TEC**.
   - Switch tabs between **All States**, **Massachusetts (OCPF)** (`/?source=ma_ocpf`), and **Texas (TEC)** (`/?source=tx_tec`), or run GIN-indexed full-text/trigram search (`"Hanover"`, `"Patrick"`, etc.) over allowlisted columns only.
2. **Cover-Sheet-First Committee Profiles (`/committees/[id]`):**
   - **Massachusetts:** [Hanover REPTC](https://disclosure.onconcourse.com/committees/ma_ocpf%3Afiler%3A76219) (`CPF #76219`)
   - **Texas:** [Texans for Dan Patrick](https://disclosure.onconcourse.com/committees/tx_tec%3Afiler%3A00064090) (`TEC Filer #00064090`)
   - Inspect cover-sheet totals labeled *"as reported by the filer"*, reconciliation badge, watchlist toggle (`aria-pressed`), direct official agency link, allowlisted CSV export, and historical `?as_of=` point-in-time query.
3. **Bitemporal Amendment Diffs (`/filings/[id]/diff`):**
   - **Massachusetts (`1048407 -> 1056204`):** [Hanover REPTC Amendment Diff](https://disclosure.onconcourse.com/filings/ma_ocpf%3Areport%3A1056204/diff) — API-backfilled original vs. replacement (`Spent -$100.00`, `Ending Cash +$100.00`, `row_fingerprint` comparison across regenerated `Item_ID`s).
   - **Texas (`101055635 -> 101064425`):** [Texans for Dan Patrick Amendment Diff](https://disclosure.onconcourse.com/filings/tx_tec%3Areport%3A101064425/diff) — chronological `infoOnlyFlag = 'Y' -> 'N'` correction diff.
   - **Texas Filer Arithmetic Correction (`101070390 -> 101073060`):** [Richard E. Pena Raymond Diff](https://disclosure.onconcourse.com/filings/tx_tec%3Areport%3A101073060/diff) — next-day correction affidavit reducing cover spent by `-$2,979.68` to match itemized + unitemized lines.
4. **Watchlist, Missing/Late Filers, New Committees & Targeted IEs (`/watchlist`):**
   - Filter across MA and TX to inspect watched committees, official deadline tracking with 24-hour export-lag grace window, newly organized committees (30-day window), and `6,053` targeted independent expenditures with explicit `[SUPPORT]` / `[OPPOSE]` badges.
5. **Dry-Run Neutral Digests (`/digests`) & Allowlisted CSV Export (`/api/export`):**
   - Toggle HTML and plain-text dry-run alert previews deduplicated on `(agency_filing_id, agency_amendment_id, content_hash)`, and download RFC-4180 formula-sanitized CSVs containing `city,state,zip_code` only.

### B. State Agency Walkthrough

1. **Proven Swappable Ingestion Boundary (`adapters/base.py`):** Compare `adapters/ma_ocpf/` and `adapters/tx_tec/` — two fundamentally different state agencies running side-by-side on the exact same bitemporal Postgres schema, reconciliation engine, and portal UI.
2. **Cover-Sheet Reconciliation & Notice Coverage Rule (`src/odp/reconciliation.py`):** `verify-reconciliation` enforces `our_bug_count = 0` in CI and every scheduled ingestion run (`set -euo pipefail`); fast-tier notices link via `covered_by_report_id` without fuzzy row deduplication.
3. **`unresolved` Lineage Withholding & Per-Filing Quarantine:** Live examples visible in production (`17` overlapping TX period reports withheld with `totals_withheld = TRUE`; `1` MA upstream contradiction `1049677` isolated in `quarantined_items`).
4. **Statutory Suppression Surviving `as_of` & Rollback (`src/odp/suppression.py`):** Redactions via `odp.cli add-suppression` immediately filter both current and `?as_of=` views, survive `odp.cli rollback-release`, and record immutable entries in `tombstone_audit_log`.
5. **WCAG 2.1 AA, Neutrality & Corrections SLA (`/about/disclosure`, `/corrections`):** Public operator/funding/sunset disclosures, multi-state coverage exclusions, and 24-hour correction policy.

---

## Documentation & Spike Deliverables

- **[`docs/spike-decision-sheet.md`](docs/spike-decision-sheet.md)** — Live-probed 7-criterion MA OCPF vs. NY NYSBOE comparison, full 2026 scope decision, and structured pre-launch sign-off placeholders.
- **[`docs/spike-benchmark-notes.md`](docs/spike-benchmark-notes.md)** — Live endpoint probes, TSV/CSV inventories (including NY v1.0.0.32 Nov 19, 2026 headers), `1048407 -> 1056204` reconciliation walkthrough, and 3-tool benchmark rubric.
- **[`docs/tx-tec-adapter-notes.md`](docs/tx-tec-adapter-notes.md)** — State #2 live integration notes for Texas Ethics Commission (`tx_tec`), 5 statutory accounting rules, and full 18,764-filing / 4.48M-line `our_bug = 0` reconciliation audit.
- **[`docs/architecture.md`](docs/architecture.md)** — Swappable `StateAdapter` boundary, 4-layer bitemporal Postgres schema, and `odp_portal_ro` isolation guarantees.
- **[`docs/privacy-allowlist.md`](docs/privacy-allowlist.md)** — Field allowlist contract, zero-street-address enforcement, and statutory suppression / immutable tombstone policy.

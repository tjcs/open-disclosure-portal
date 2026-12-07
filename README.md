# Open Disclosure Portal (v3.0 — 4-State Production Portal)

**Live Public Portal:** **[https://disclosure.onconcourse.com](https://disclosure.onconcourse.com)** *(also aliased at `https://open-disclosure-portal.vercel.app`)*  
**Source Repository:** **[https://github.com/tjcs/open-disclosure-portal](https://github.com/tjcs/open-disclosure-portal)**

**Dual-Use Reference Public Disclosure Portal & Newsroom Filing Tracker** — deployed live on **Vercel + Neon PostgreSQL 18 + GitHub Actions** with auto-updating 2026 campaign finance filings across **4 states**:
1. **Massachusetts OCPF (`ma_ocpf`)** — Fast Tier API + Nightly Azure Blob ZIPs + API amendment backfill
2. **Texas Ethics Commission (`tx_tec`)** — Nightly `TEC_CF_CSV.zip` + inline `COR*` lineage + `cand.csv` DCE IEs
3. **Washington PDC (`wa_pdc`)** — Live Socrata SODA v2 Fast Tier + Verified Tier (`3h9x-7bvm`, `7qr9-q2c9`, `kv7h-kjye`, `tijg-9zyp`, `67cp-h962`)
4. **California SOS CAL-ACCESS (`ca_calaccess`)** — Daily `dbwebexport.zip` zero-unpack byte-prefix stream filtering (Form 460, 496, 497, 410)

Architected cleanly behind a pluggable `StateAdapter` boundary so any state agency's native filing stream or additional states can be added without rewriting the bitemporal Postgres core, reconciliation engine, or Next.js portal.

---

## Live Production Deployment & Automation

| Component | Production Service | Details |
| :--- | :--- | :--- |
| **Public Web Portal** | **Vercel** (`https://disclosure.onconcourse.com`) | Next.js 15 + TypeScript, WCAG 2.1 AA, public access (no login gate), connects strictly via least-privilege `odp_portal_ro` pooled role (`DATABASE_PORTAL_URL`). |
| **Database** | **Neon PostgreSQL 18** (`aws-us-east-1`, `iad1`) | 4-layer bitemporal schema (`001`–`009`), inline indexed `LATERAL` views, `pg_trgm` + GIN `search_tsv` indexes, `odp_portal_ro` role restricted to allowlisted `v_*` views and `watchlist` only. |
| **Scheduled Ingestion** | **GitHub Actions** (`.github/workflows/scheduled-ingest.yml`) | **Every 30 min:** Fast-Tier recent-filings polls for **MA OCPF** + **WA PDC**. **Nightly 12:15 UTC:** Verified-Tier sync across **all 4 states (`MA`, `TX`, `WA`, `CA`)**, batched newsroom detectors, `verify-reconciliation` (`our_bug = 0` gate with `set -euo pipefail`), and 30-day cadence audit artifacts. |
| **Continuous Integration** | **GitHub Actions** (`.github/workflows/ci.yml`) | Runs Postgres 18 migrations (`001`–`009`), full `pytest` suite (`44` tests), Next.js `tsc --noEmit`, and production `next build` on every push and PR. |

---

## Key Guarantees

- **Cover-Sheet-First Reconciliation (`our_bug = 0` Across All 4 States):** Cover-sheet totals (`Raised`, `Spent`, `Cash on Hand`, `Loans`, `Debts`) are authoritative. Every cover-vs-itemized discrepancy is deterministically classified (`unitemized`, `out_of_scope_schedule`, `filer_arithmetic`, `our_bug = 0`), and fast-tier notices link explicitly via `covered_by_report_id` without fuzzy row deduplication.
- **Bitemporal Lineage & Amendment Preservation:** Superseded originals — whether recovered via OCPF API backfill (`1048407 -> 1056204`), TEC `infoOnlyFlag = 'Y' -> 'N'` / `COR*` chains (`101055635 -> 101064425`), WA `amends_report` chains (`110401908 -> 110402554`), or CA `AMEND_ID 0 -> 1+` chains (`3215978 -> 3215978-A1`) — are stored with `first_seen_at`, `superseded_at`, `release_id`, and `is_rolled_back`. Conflicting unlinked overlapping periods enter `unresolved` status, withholding combined headline totals and suppressing automated reporter emails.
- **Zero Residential Street Addresses:** Individual street addresses are isolated in restricted columns (`raw_street_address`) and excluded from every Layer 4 `v_*` view, the `odp_portal_ro` database role, full-text/`pg_trgm` indexes (`search_tsv`), newsroom digests, and RFC-4180 CSV exports (**city, state, and ZIP only**).
- **Statutory Suppression Surviving `as_of` & Rollback:** Active `suppressions` filter both current views and historical `v_reports_as_of` / `v_lines_as_of` queries, persist across `release_watermarks` rollbacks, and record immutable entries in `tombstone_audit_log`.
- **Strict Editorial Neutrality & WCAG 2.1 AA:** No rankings, scores, or editorializing; every figure is labeled *"as reported by the filer"* with a direct official state agency source link.

---

## Architecture Overview

```text
+---------------------------------------------------------------------------------+
|                         Pluggable StateAdapter Boundary                         |
|                             adapters/base.py (ABC)                              |
|     fetch_recent_index() · fetch_filing_detail() · fetch_bulk_manifest()        |
|     validate_file_schema() · parse_reports_and_lines() · calendar()             |
+----------------------------------------+----------------------------------------+
                                         |
     +------------------+----------------+----------------+------------------+
     |                  |                                 |                  |
+----v-----+       +----v-----+                      +----v-----+       +----v------+
| ma_ocpf  |       |  tx_tec  |                      |  wa_pdc  |       |ca_calaccess
| MA OCPF  |       |  TX TEC  |                      |  WA PDC  |       | CA SOS    |
| API+ZIPs |       | TEC ZIP  |                      | Socrata  |       | StreamZIP |
| Fast+Ver |       | Verified |                      | Fast+Ver |       | Verified  |
+----+-----+       +----+-----+                      +----+-----+       +----+------+
     |                  |                                 |                  |
     +------------------+----------------+----------------+------------------+
                                         |
          v  Transactional release_id watermarks + per-file/filing quarantine
+---------------------------------------------------------------------------------+
|                      4-Layer PostgreSQL 18 Bitemporal Core                      |
|                                                                                 |
|  Layer 1: ingestion_batches, source_evidence, tombstone_audit_log               |
|  Layer 2: committees, logical_reports, report_versions (bitemporal)             |
|  Layer 3: reported_lines (BIGINT cents, row_fingerprint, restricted PII)        |
|  Layer 4: release_watermarks, quarantined_items, suppressions,                  |
|           alert_outbox, watchlist, expected_filings, corrections_log            |
|           + Allowlisted Views (v_*) & v_*_as_of(TIMESTAMPTZ)                    |
+----------------------------------------+----------------------------------------+
                                         |
                                         |  odp_portal_ro (views + watchlist ONLY;
                                         |  no SELECT on raw tables or street addrs)
                                         v
+---------------------------------------------------------------------------------+
|                  Next.js + TypeScript Portal (web/, WCAG 2.1 AA)                |
|   /  ·  /?source=ma_ocpf|tx_tec|wa_pdc|ca_calaccess  ·  /committees/[id]        |
|   /filings/[id]/diff · /watchlist · /digests · /about/disclosure · /corrections |
+---------------------------------------------------------------------------------+
```

---

## Live 4-State Verification Results (Neon Postgres 18 + Vercel)

Verified live across **Massachusetts OCPF**, **Texas Ethics Commission**, **Washington PDC**, and **California SOS CAL-ACCESS** 2026 filings:

| Metric | MA (`ma_ocpf`) | TX (`tx_tec`) | WA (`wa_pdc`) | CA (`ca_calaccess`) | Combined Live |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **Committees** | `10,335` | `1,198` | `2,734` | `1,200` | **`15,467`** |
| **Logical Reports** | `42,123` | `1,578` | `1,208` | `941` | **`45,850`** |
| **Published Versions (active + superseded)** | `42,149` | `2,000` | `1,527` | `1,500` | **`47,176`** |
| **Active Allowlisted Lines (`v_allowlisted_lines`)** | `553,557` | `1,607,853` | `6,809` | `132,404` | **`2,300,623`** |
| **Expected Filing Calendar Entries** | `6,137` | `750` | `1,000` | `750` | **`8,637`** |
| **Targeted Independent Expenditures (`v_targeted_ies`)** | `1,011` | `5,042` | `259` | `9,990` | **`16,302`** |
| **Covered Fast Notices (`covered_by_report_id`)** | `23,179` | `3` | `235` | `33` | **`23,450`** |
| **Active Amended Filings** | `2,236` | `378` | `303` | `386` | **`3,303`** |
| **Reconciliation `our_bug_count`** | **`0`** | **`0`** | **`0`** | **`0`** | **`0`** |

- **Production Reconciliation Breakdown (`odp.cli verify-reconciliation` across all `47,176` published versions):**
  - **MA OCPF (`42,149`):** `matched: 39,928` | `unitemized: 1,198` | `out_of_scope_schedule: 927` | `pending_verification (Fast Tier): 95` | `quarantined: 1` (`1049677` upstream export contradiction) | **`our_bug_count: 0`**.
  - **TX TEC (`2,000` balanced production slice; full 2026 cycle of `18,764` filings / `4,481,394` lines also audited at `our_bug = 0`):** `matched: 1,565` | `unitemized: 417` | `filer_arithmetic: 1` (`101070390 -> 101073060`) | `unresolved_withheld: 17` | **`our_bug_count: 0`**.
  - **WA PDC (`1,527`):** `matched: 717` | `out_of_scope_schedule: 715` (C-4 cash receipts itemized on C-3, Line 11.1 credit offset, Socrata omitted `D-PYMT` & superseded lines) | `pending_verification (Fast Tier): 95` | **`our_bug_count: 0`**.
  - **CA CAL-ACCESS (`1,500` balanced production slice; all `12,364` 2026 F460s audited locally):** `matched: 688` | `unitemized: 811` | `filer_arithmetic: 1` | **`our_bug_count: 0`**.
- **Automated Test Suites & Live Benchmarks:**
  - **`pytest -v`:** **`44 passed`** (all 4 state adapters, bitemporal lineage, reconciliation edge cases, negative anti-masking guards, `unresolved` withholding, per-file/per-filing quarantine, alert deduplication, `as_of` & rollback-safe statutory suppressions, immutable `tombstone_audit_log`, `odp_portal_ro` role isolation, batched detectors).
  - **Playwright E2E (`chromium-headless`, strictly `headless: true`) against live `https://disclosure.onconcourse.com`:** **`7 passed in 27.9s`** (health `245ms`, 4-state home feed `873ms`, GIN-indexed global search `2.0s`, committee profile + watchlist + CSV + `?as_of=`, amendment diff `996ms`, `/watchlist` + `/digests` + `/about/disclosure` + `/corrections` `3.1s`, all 4 jurisdiction filter tabs + `/api/search` `2.0s`, WCAG 2.1 AA, zero residential street addresses).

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
.venv/bin/python -m db.migrate     # applies 001..009 idempotently + odp_portal_ro grants
```

### 3. Live 4-State Ingestion, Detectors & Reconciliation
```bash
# Massachusetts OCPF (Verified Tier + API amendment backfill + Fast Tier poll)
.venv/bin/python -m odp.cli ingest --source ma_ocpf --year 2026 --backfill-amendments 25
.venv/bin/python -m odp.cli poll-fast --source ma_ocpf --limit 200
.venv/bin/python -m odp.cli run-detectors --source ma_ocpf --year 2026

# Texas Ethics Commission (Verified Tier + detectors)
.venv/bin/python -m odp.cli ingest --source tx_tec --year 2026 --backfill-amendments 0 --limit-reports 2000
.venv/bin/python -m odp.cli run-detectors --source tx_tec --year 2026

# Washington PDC (Verified Tier + Fast Tier poll + detectors)
.venv/bin/python -m odp.cli ingest --source wa_pdc --year 2026 --backfill-amendments 10 --limit-reports 1500
.venv/bin/python -m odp.cli poll-fast --source wa_pdc --limit 100
.venv/bin/python -m odp.cli run-detectors --source wa_pdc --year 2026

# California SOS CAL-ACCESS (Verified Tier streaming ZIP + detectors)
.venv/bin/python -m odp.cli ingest --source ca_calaccess --year 2026 --backfill-amendments 0 --limit-reports 1500
.venv/bin/python -m odp.cli run-detectors --source ca_calaccess --year 2026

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
PLAYWRIGHT_BASE_URL=https://disclosure.onconcourse.com PLAYWRIGHT_SKIP_WEBSERVER=1 npx playwright test
```

---

## Live Demo Walkthroughs

### A. Newsroom / Data Desk Walkthrough (Live on `https://disclosure.onconcourse.com`)

1. **4-State Feed, Status Bar & Global Search (`/`):**
   - Inspect the `StatusBar` displaying independent freshness watermarks (`source_data_through_at`, `last_fetched_at`, `verified_at`, active quarantine counts) for **MA · OCPF**, **TX · TEC**, **WA · PDC**, and **CA · CAL-ACCESS**.
   - Filter between **All States**, **Massachusetts** (`/?source=ma_ocpf`), **Texas** (`/?source=tx_tec`), **Washington** (`/?source=wa_pdc`), and **California** (`/?source=ca_calaccess`), or run sub-second GIN-indexed full-text/trigram search (`"Hanover"`, `"Patrick"`, `"Steyer"`, `"Evergreen"`, etc.) over allowlisted columns only.
2. **Cover-Sheet-First Committee Profiles (`/committees/[id]`):**
   - **Massachusetts:** [Hanover REPTC](https://disclosure.onconcourse.com/committees/ma_ocpf%3Afiler%3A76219) (`CPF #76219`)
   - **Texas:** [Texans for Dan Patrick](https://disclosure.onconcourse.com/committees/tx_tec%3Afiler%3A00064090) (`TEC Filer #00064090`)
   - **Washington:** [No on 645](https://disclosure.onconcourse.com/committees/wa_pdc%3Acommittee%3A42211) (`PDC Committee #42211`)
   - **California:** [Building a Better California](https://disclosure.onconcourse.com/committees/ca_calaccess%3Afiler%3A1486767) (`CA Filer #1486767`)
   - Inspect cover-sheet totals labeled *"as reported by the filer"*, reconciliation badge, watchlist toggle (`aria-pressed`), direct official agency link, allowlisted CSV export, and historical `?as_of=` point-in-time query.
3. **Bitemporal Amendment Diffs (`/filings/[id]/diff`):**
   - **Massachusetts (`1048407 -> 1056204`):** [Hanover REPTC Amendment Diff](https://disclosure.onconcourse.com/filings/ma_ocpf%3Areport%3A1056204/diff) — API-backfilled original vs. replacement (`Spent -$100.00`, `Ending Cash +$100.00`).
   - **Texas (`101055635 -> 101064425`):** [Texans for Dan Patrick Amendment Diff](https://disclosure.onconcourse.com/filings/tx_tec%3Areport%3A101064425/diff) — chronological `infoOnlyFlag = 'Y' -> 'N'` correction diff.
   - **Washington (`110401908 -> 110402554`):** [No on 645 Amendment Diff](https://disclosure.onconcourse.com/filings/wa_pdc%3Areport%3A110402554/diff) — Socrata `amends_report` cover-sheet delta.
   - **California (`3215978 -> 3215978-A1`):** [Building a Better California Amendment Diff](https://disclosure.onconcourse.com/filings/ca_calaccess%3Areport%3A3215978-A1/diff) — Form 460 `AMEND_ID 0 -> 1` full cover & itemized diff.
4. **Watchlist, Missing/Late Filers, New Committees & Targeted IEs (`/watchlist`):**
   - Filter across MA, TX, WA, and CA to inspect watched committees, official deadline tracking with 24-hour export-lag grace window, newly organized committees (30-day window), and `16,302` targeted independent expenditures with explicit `[SUPPORT]` / `[OPPOSE]` badges.
5. **Dry-Run Neutral Digests (`/digests`) & Allowlisted CSV Export (`/api/export`):**
   - Toggle HTML and plain-text dry-run alert previews deduplicated on `(agency_filing_id, agency_amendment_id, content_hash)`, and download RFC-4180 formula-sanitized CSVs containing `city,state,zip_code` only.

### B. State Agency Walkthrough

1. **Proven Swappable Ingestion Boundary (`adapters/base.py`):** Compare `adapters/ma_ocpf/`, `adapters/tx_tec/`, `adapters/wa_pdc/`, and `adapters/ca_calaccess/` — four distinct agency formats (REST+Azure ZIP, nightly CSV ZIP, live Socrata SODA API, and 1.6 GB streaming TSV ZIP) running side-by-side on the exact same bitemporal Postgres core and portal UI.
2. **Cover-Sheet Reconciliation & Notice Coverage Rule (`src/odp/reconciliation.py`):** `verify-reconciliation` enforces `our_bug_count = 0` in CI and every scheduled ingestion run (`set -euo pipefail`); fast-tier notices (`MA` deposits, `TX` special-session/telegram, `WA` C-3 deposits, `CA` Form 497 notices) link via `covered_by_report_id` without fuzzy row deduplication.
3. **`unresolved` Lineage Withholding & Per-Filing Quarantine:** Live examples visible in production (`17` overlapping TX period reports withheld with `totals_withheld = TRUE`; `1` MA upstream contradiction `1049677` isolated in `quarantined_items`).
4. **Statutory Suppression Surviving `as_of` & Rollback (`src/odp/suppression.py`):** Redactions via `odp.cli add-suppression` immediately filter both current and `?as_of=` views, survive `odp.cli rollback-release`, and record immutable entries in `tombstone_audit_log`.
5. **WCAG 2.1 AA, Neutrality & Corrections SLA (`/about/disclosure`, `/corrections`):** Public operator/funding/sunset disclosures, 4-state coverage exclusions, and 24-hour correction policy.

---

## Documentation & Spike Deliverables

- **[`docs/spike-decision-sheet.md`](docs/spike-decision-sheet.md)** — Live-probed 7-criterion MA OCPF vs. NY NYSBOE comparison, full 2026 scope decision, and structured pre-launch sign-off placeholders.
- **[`docs/spike-benchmark-notes.md`](docs/spike-benchmark-notes.md)** — Live endpoint probes, TSV/CSV inventories (including NY v1.0.0.32 Nov 19, 2026 headers), `1048407 -> 1056204` reconciliation walkthrough, and 3-tool benchmark rubric.
- **[`docs/tx-tec-adapter-notes.md`](docs/tx-tec-adapter-notes.md)** — State #2 live integration notes for Texas Ethics Commission (`tx_tec`), 5 statutory accounting rules, and full 18,764-filing / 4.48M-line `our_bug = 0` reconciliation audit.
- **[`docs/wa-pdc-and-ca-calaccess-notes.md`](docs/wa-pdc-and-ca-calaccess-notes.md)** — State #3 (Washington PDC) & State #4 (California SOS CAL-ACCESS) live integration notes, Socrata & Form 460/496/497 reconciliation rules, and migration `009` + batched detector performance gains.
- **[`docs/architecture.md`](docs/architecture.md)** — Swappable `StateAdapter` boundary, 4-layer bitemporal Postgres schema, and `odp_portal_ro` isolation guarantees.
- **[`docs/privacy-allowlist.md`](docs/privacy-allowlist.md)** — Field allowlist contract, zero-street-address enforcement, and statutory suppression / immutable tombstone policy.

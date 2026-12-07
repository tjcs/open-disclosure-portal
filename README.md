# Open Disclosure Portal (v3.0 — 5-State Full-Cycle Production Portal)

**Live Public Portal:** **[https://disclosure.onconcourse.com](https://disclosure.onconcourse.com)** *(also aliased at `https://open-disclosure-portal.vercel.app`)*  
**Source Repository:** **[https://github.com/tjcs/open-disclosure-portal](https://github.com/tjcs/open-disclosure-portal)**

**Dual-Use Reference Public Disclosure Portal & Newsroom Filing Tracker** — deployed live on **Vercel + Neon PostgreSQL 18 Scale + GitHub Actions** with **100% full 2026 cycles** across **5 states** (`193,501` versions / `11.18M` lines / `our_bug = 0`):
1. **Massachusetts OCPF (`ma_ocpf`)** — Fast Tier API + Nightly Azure Blob ZIPs + API amendment backfill
2. **Texas Ethics Commission (`tx_tec`)** — Nightly `TEC_CF_CSV.zip` + inline `COR*` lineage + `cand.csv` DCE IEs
3. **Washington PDC (`wa_pdc`)** — Live Socrata SODA Fast Tier + streaming CSV Verified Tier (`3h9x-7bvm`, `7qr9-q2c9`, `kv7h-kjye`, `tijg-9zyp`, `67cp-h962`, `d2ig-r3q4` loans) + `/public/service/reports/{id}/userdata` superseded-line-item restoration (`<= 1 req/s`)
4. **California SOS CAL-ACCESS (`ca_calaccess`)** — Daily `dbwebexport.zip` zero-unpack streaming TSV extraction (Form 460, 496, 497, 410)
5. **New York NYSBOE (`ny_nysboe`)** — Official unauthenticated NY State Open Data Socrata APIs (`data.ny.gov`: `7x2g-h32p` filers + `e9ss-239a` Schedules `A`–`U`, including PCFB `S`/`T`/`U` and Schedule `R` Support/Oppose allocations)

Architected cleanly behind a pluggable `StateAdapter` boundary so any state agency's native filing stream or additional states can be added without rewriting the bitemporal Postgres core, reconciliation engine, or Next.js portal.

---

## Live Production Deployment & Automation

| Component | Production Service | Details |
| :--- | :--- | :--- |
| **Public Web Portal** | **Vercel** (`https://disclosure.onconcourse.com`) | Next.js 15 + TypeScript, WCAG 2.1 AA, public access (no login gate; see [`docs/v2-email-otp-gate-plan.md`](docs/v2-email-otp-gate-plan.md) for v2), connects strictly via least-privilege `odp_portal_ro` pooled role (`DATABASE_PORTAL_URL`). |
| **Database** | **Neon PostgreSQL 18 Scale** (`aws-us-east-1`, `iad1`, `8.6 GB`) | 4-layer bitemporal schema (`001`–`010`), inline indexed `LATERAL` views, committee/version-scoped `as_of` functions, `pg_trgm` + GIN `search_tsv` indexes, `odp_portal_ro` role restricted to allowlisted `v_*` views and `watchlist` only. |
| **Scheduled Ingestion** | **GitHub Actions** (`.github/workflows/scheduled-ingest.yml`) | **Every 30 min:** Fast-Tier recent-filings polls for **MA OCPF**, **WA PDC**, and **NY NYSBOE**. **Nightly 12:15 UTC:** Full-cycle Verified-Tier sync across **all 5 states (`MA`, `TX`, `WA`, `CA`, `NY`)**, cached WA `userdata` backfill (`actions/cache@v4`), batched detectors, `verify-reconciliation` (`our_bug = 0` gate with `set -euo pipefail`), and 30-day audit artifacts. |
| **Continuous Integration** | **GitHub Actions** (`.github/workflows/ci.yml`) | Runs Postgres 18 migrations (`001`–`010`), full `pytest` suite (`51` tests), Next.js `tsc --noEmit`, and production `next build` on every push and PR. |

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

## Live 5-State Full-Cycle Verification Results (Neon Scale + Vercel)

Verified live across **100% of the 2026 cycle** for **Massachusetts OCPF**, **Texas TEC**, **Washington PDC**, **California SOS CAL-ACCESS**, and **New York NYSBOE** (`8.6 GB` on Neon Scale):

| Metric | MA (`ma_ocpf`) | TX (`tx_tec`) | WA (`wa_pdc`) | CA (`ca_calaccess`) | NY (`ny_nysboe`) | Combined Live |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Committees** | `10,335` | `4,808` | `2,778` | `4,550` | `12,317` | **`34,788`** |
| **Logical Reports** | `42,151` | `17,914` | `60,328` | `47,745` | `15,695` | **`183,833`** |
| **Published Versions (active + superseded)** | `42,205` | `18,776` | `64,922` | `51,903` | `15,695` | **`193,501`** |
| **Total Lines (`reported_lines`)** | `554,057` | `4,481,648` | `289,070` | `4,526,726` | `1,327,011` | **`11,178,512`** |
| **Active Lines (`v_allowlisted_lines`)** | `553,719` | `4,116,146` | `284,441` | `3,654,077` | `1,327,011` | **`9,935,394`** |
| **Expected Filing Calendar Entries** | `6,137` | `12,774` | `5,736` | `13,506` | `35,508` | **`73,661`** |
| **Targeted Independent Expenditures (`v_targeted_ies`)** | `1,011` | `11,968` | `1,882` | `947,079` | `2,642` | **`964,582`** |
| **Covered Fast Notices (`covered_by_report_id`)** | `23,206` | `460` | `44,424` | `27,370` | `0` | **`95,460`** |
| **Active Amended Filings** | `2,239` | `771` | `3,564` | `3,499` | `3,445` | **`13,518`** |
| **Reconciliation `our_bug_count`** | **`0`** | **`0`** | **`0`** | **`0`** | **`0`** | **`0`** |

- **Automated Test Suites & Live Benchmarks (at `11.18M` lines):**
  - **`pytest -v`:** **`51 passed`** (all 5 state adapters including WA `110404964 -> 110404965` `userdata` chain, `d2ig-r3q4` cash loans, `creditor_key` credit expenses, `:mini` exclusion, and NY `A`–`U` + `O`/`R` + `N -> Y` lineage, plus bitemporal suppression, quarantine, and `odp_portal_ro` role isolation).
  - **Playwright E2E (`chromium-headless`, strictly `headless: true`) against live `https://disclosure.onconcourse.com`:** **`7 passed in 1.1m`** across all 5 states (`MA`, `TX`, `WA`, `CA`, `NY`), WCAG 2.1 AA, zero residential street addresses, `?as_of=` point-in-time queries, `/watchlist` over `964,582` IEs, and `/api/search?q=committee` across all 5 states.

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

### 3. Live 5-State Full-Cycle Ingestion, Detectors & Reconciliation
```bash
# Massachusetts OCPF (Verified Tier + API amendment backfill + Fast Tier poll)
.venv/bin/python -m odp.cli ingest --source ma_ocpf --year 2026 --backfill-amendments 25
.venv/bin/python -m odp.cli poll-fast --source ma_ocpf --limit 200
.venv/bin/python -m odp.cli run-detectors --source ma_ocpf --year 2026

# Texas Ethics Commission (Full 2026 Verified Tier + detectors)
.venv/bin/python -m odp.cli ingest --source tx_tec --year 2026 --backfill-amendments 0
.venv/bin/python -m odp.cli run-detectors --source tx_tec --year 2026

# Washington PDC (Full 2026 Verified Tier + userdata recovery + Fast Tier poll + detectors)
.venv/bin/python -m odp.cli ingest --source wa_pdc --year 2026 --backfill-amendments 10
.venv/bin/python -m odp.cli poll-fast --source wa_pdc --limit 100
.venv/bin/python -m odp.cli run-detectors --source wa_pdc --year 2026

# California SOS CAL-ACCESS (Full 2026 Verified Tier streaming ZIP + detectors)
.venv/bin/python -m odp.cli ingest --source ca_calaccess --year 2026 --backfill-amendments 0
.venv/bin/python -m odp.cli run-detectors --source ca_calaccess --year 2026

# New York NYSBOE (Full 2026 Verified Tier via data.ny.gov + Fast Tier poll + detectors)
.venv/bin/python -m odp.cli ingest --source ny_nysboe --year 2026 --backfill-amendments 0
.venv/bin/python -m odp.cli poll-fast --source ny_nysboe --limit 100
.venv/bin/python -m odp.cli run-detectors --source ny_nysboe --year 2026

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
- **[`docs/wa-pdc-and-ca-calaccess-notes.md`](docs/wa-pdc-and-ca-calaccess-notes.md)** — State #3 (Washington PDC + `userdata` superseded-line-item restoration + `d2ig-r3q4` loans) & State #4 (California SOS CAL-ACCESS) full-cycle integration notes and Migrations `009`/`010` scale optimizations.
- **[`docs/ny-nysboe-adapter-notes.md`](docs/ny-nysboe-adapter-notes.md)** — State #5 (New York NYSBOE via `data.ny.gov` `7x2g-h32p` & `e9ss-239a`) full-cycle integration notes and Schedules `A`–`U` accounting rules.
- **[`docs/v2-email-otp-gate-plan.md`](docs/v2-email-otp-gate-plan.md)** — Deferred v2 architecture plan for optional email one-time code (OTP) gating on `disclosure.onconcourse.com`.
- **[`AGENTS.md`](AGENTS.md)** — Standing Neon Scale full-cycle ingestion policy and operational guardrails.
- **[`docs/architecture.md`](docs/architecture.md)** — Swappable `StateAdapter` boundary, 4-layer bitemporal Postgres schema, and `odp_portal_ro` isolation guarantees.
- **[`docs/privacy-allowlist.md`](docs/privacy-allowlist.md)** — Field allowlist contract, zero-street-address enforcement, and statutory suppression / immutable tombstone policy.

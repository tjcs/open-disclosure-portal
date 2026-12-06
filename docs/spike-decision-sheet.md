# R1 Live Data Spike Decision Sheet — Massachusetts (OCPF) vs. New York (NYSBOE)

**Probe Date:** December 6, 2026  
**Target Pilot:** Reference Public Disclosure Portal & Newsroom Filing Tracker (v3.0)  
**Pilot State Recommendation:** **Massachusetts (`ma_ocpf`)**  
**2026 Ingestion Scope Decision:** **Full 2026 current-cycle dataset** (`ocpf-2026-reports.zip`: `19.70 MB` compressed / `98.46 MB` uncompressed; `41,940` reports, `552,726` line items — locally ingestible in seconds via Postgres `COPY`/batch upserts).

---

## 1. Seven-Criterion Live-Probed Comparison

| Criterion | Massachusetts — OCPF (`ma_ocpf`) | New York — NYSBOE (`ny_nysboe`) |
| :--- | :--- | :--- |
| **1. Access Terms & Anti-Bot Posture** | **Open.** `https://www.ocpf.us/robots.txt` (`Disallow:` empty) and `https://api.ocpf.us/robots.txt` (`Allow: /`) permit automated access. No API key or authentication required on `api.ocpf.us` or `ocpf2.blob.core.windows.net/downloads/`. Polite `User-Agent` returned `HTTP 200` on all endpoints. | **Cloudflare-Gated.** Automated HTTP clients (`curl` / `httpx` with identifying `User-Agent`) receive `HTTP 403` (`server: cloudflare`, `cf-mitigated: challenge`) on `publicreporting.elections.ny.gov` and `elections.ny.gov`. A strictly headless Chromium browser (`headless=True`) passed the challenge (`HTTP 200`), but programmatic 10–15 min polling without an agency-sanctioned bypass/mirror carries operational fragility. |
| **2. Machine-Readable Endpoints & Freshness** | **Two-tier native architecture:**<br>- **Fast Tier REST/OpenAPI:** `https://api.ocpf.us` (`/swagger/v1/swagger.json`, **50 paths**), including `/reports/log`, `/report/{id}`, `/report/diffs/{id}`, `/filingDeadlines`, `/legal/nonfilers`, `/filers/recentlyOrganized/{C,P,B,S,N}`, `/miscreports/iepacs/reports/{year}`.<br>- **Verified Tier Bulk (Azure Blob):** `ocpf2.blob.core.windows.net/downloads/` updated nightly (~03:30 AM ET; observed `Last-Modified: Sun, 06 Dec 2026 08:31:07 GMT`). | **Web-form ZIP downloads only (no public REST log API):** `https://publicreporting.elections.ny.gov/DownloadCampaignFinanceData/DownloadCampaignFinanceData` serves ZIPs via ASP.NET MVC dropdowns (`DownloadZipFile`). Electronically filed reports appear same-day in search, while bulk exports have no documented OpenAPI index for sub-15-minute Fast Tier polling. |
| **3. Observed File Sizes & Row Counts** | - `ocpf-2026-reports.zip`: **`19,698,622` bytes** (`19.70 MB` compressed) / **`98,463,657` bytes** (`93.90 MiB` uncompressed; downloaded in `1.69s`): `reports.txt` (`41,941` lines / `41,940` reports, `13.83 MB`, 46 named TSV cols + trailing tab), `report-items.txt` (`552,727` lines / `552,726` items, `84.62 MB`, 21 named TSV cols + trailing tab), `readme.txt` (`248` lines).<br>- `ocpf-2025-reports.zip`: `21,253,393` bytes.<br>- `ocpf-filers.zip`: `1,024,314` bytes (`4.40 MB` uncompressed; `all_filers.txt` `10,214` lines).<br>- `independent-spending-report-data.zip`: `295,296` bytes (`2.64 MB` uncompressed; `misc-reports.txt` `2,991` lines, `misc-report-items.txt` `14,063` lines).<br>- `ocpf_data_dictionary.pdf`: `126,428` bytes (`Last-Modified: Thu, 26 Mar 2026`). | - `commcand.zip`: **`2,780,254` bytes** (`COMMCAND.CSV`: `11,620,853` bytes uncompressed, **`65,017` rows**, headerless CSV + `FileFormatReferenceFiler.pdf` `151,180` bytes).<br>- `2026gen.zip` (2026 General election disclosure export only): **`26,793,979` bytes** (`26.79 MB` compressed; downloaded in `44.46s` via headless Playwright) / **`207,055,686` bytes** (`207.06 MB` uncompressed CSV, **`430,090` lines** incl. 64-col header + `FileFormatReference.pdf` `778,330` bytes).<br>- Seven additional 2026 filing-period archives (`January Periodic`, `July Periodic`, `March Periodic`, `Off Cycle`, `Primary`, `Special`) plus 8 split candidate/committee ZIPs. |
| **4. Schema Versioning & Stability** | Named TSV headers + `readme.txt` + `ocpf_data_dictionary.pdf` + OpenAPI `/swagger/v1/swagger.json`. Trailing-tab convention across all TSVs. **`reports.txt` excludes superseded originals** (e.g. `1048407` absent once `1056204` is filed), requiring bitemporal snapshot capture + `/report/{previousReportId}` API backfill. | **Version `1.0.0.32` (Nov 19, 2026):** Updated Campaign Finance Bulk Download data dictionaries, added 64-column CSV headers (`R_IS_QUALIFIED_EXPENSE`, `FILING_TRANS_ID` at tail), and added Public Funds Received & Qualified Campaign Expenditures search. Note: `COMMCAND.CSV` remains headerless (`17` positional columns), and legacy `A`/`C` filer IDs require crosswalks (`FILER_PREVIOUS_ID`). |
| **5. Cover-Sheet Reconciliation & Amendment Lineage** | **Direct cover-sheet totals available on every report:** `Start_Balance`, `Receipts_Total`, `Expenditures_Total`, `End_Balance`, `*_Unitemized_Total`, `*_Itemized_Total`, `Liabilities_Itemized_Total`, plus `Is_Amendment` and `Amendment_To_Report_ID`. Live pair `1048407 -> 1056204` reconciled to **`$0.00` (`our_bug = 0`)**. Bulk 2026 audit classifies all differences into `unitemized`, `out_of_scope_schedule` (`212`, `305`, `220`/`320`, sub-items `351–956`, loans `517–520`), or `filer_arithmetic`. | **Line-item centric CSVs without standalone cover-sheet balance tables** in the flat transaction dump; requires aggregating schedules (`A`–`R`), `R_AMEND`, `T3_TRID`/`TRAN_ID`/`FILING_TRANS_ID`, and liability balances while reconciling against web UI summaries. |
| **6. Coverage Exclusions (Must Display in Portal)** | 1. **Superseded reports excluded from bulk `reports.txt`** (must preserve via bitemporal snapshots + API backfill).<br>2. **Depository vs. Year-End schedules:** Depository committees file bank-reported monthly schedules + deposit notices (`Report_Type_ID = 60`, `61`, `64`); Year-End (`24`) and Pre/Post-Election (`51`) committees follow periodic schedules.<br>3. **Sub-item & refund accounting:** Subvendor (`351–354`, `951–956`) and deposit-refund adjustments (`212`, `305`) do not add linearly to cover totals.<br>4. Municipal committees under threshold or non-MA federal/PAC filings outside MGL c. 55. | 1. **Bulk CSVs explicitly exclude *"No Activity"*, *"In-Lieu-of"*, and *"Notice of Non-Participation"* filings.**<br>2. **NYC municipal races** (Mayor, Public Advocate, Comptroller, Borough President, City Council) are governed separately by **NYC CFB (`nyccfb.info`)**.<br>3. **NY State Public Campaign Finance Board (`pcfb.ny.gov`)** matching-fund filings require explicit scoping.<br>4. Pre-July 1999 records exist only in archives/paper storage. |
| **7. Upcoming Filing Deadline Density (Jan–Feb 2027)** | **High newsroom cadence:** Official `2026 Year-End` (`01-2026-YE`, due `1/20/2027` per `api.ocpf.us/filingDeadlines`) **plus** continuous monthly depository bank reports and 3-day/72-hour deposit notices across Jan–Feb 2027. | **Clustered cadence:** Single `January Periodic` (`1/15/2027`), followed by a relatively quiet period for state committees until spring pre-primary filings. |

---

## 2. Pilot Recommendation & Scope Decision

1. **Selected Pilot State:** **Massachusetts OCPF (`ma_ocpf`)**.
   - **Why:** Open unauthenticated REST + nightly bulk Azure Blob downloads (`1.69s` download for full 2026 cycle), explicit `Is_Amendment` / `Amendment_To_Report_ID` pointers, native cover-sheet totals enabling exact `our_bug = 0` verification, continuous Jan–Feb 2027 depository + Year-End newsroom activity, and zero Cloudflare anti-bot friction.
   - **Swappable Architecture Readiness:** All state-specific HTTP, schema validation, and TSV parsing logic is isolated behind `adapters/base.py` (`StateAdapter`), allowing NY NYSBOE (`ny_nysboe`) to be added as State #2 once an agency bulk mirror / Cloudflare clearance is arranged.
2. **2026 Data Scope:** **Full 2026 current-cycle dataset** (`41,940` reports, `552,726` items, `10,213` filer rows, `2,990` misc/IE reports).
3. **Privacy & Editorial Guardrails:** Individual residential street addresses (`Street_Address`, `Candidate Street Address`) are stripped/isolated in restricted storage (`raw_street_address`) and excluded from every `v_*` serving view, `odp_portal_ro` role, search index, digest, and CSV export (city, state, and ZIP only).

---

## 3. Structured Pre-Launch Sign-Off Placeholders

### 3.1 Multi-Day Cadence Observation Log (Days 1–5) — `[PENDING MULTI-DAY SIGN-OFF]`
*Goal: Confirm nightly Azure Blob ~03:30 AM ET update reliability, SHA-256 delta rate, and Fast Tier API lag over 3–5 consecutive days before general newsroom pilot launch.*

| Day | Observed Date (UTC) | `ocpf-2026-reports.zip` `Last-Modified` | SHA-256 | Compressed Bytes | `reports.txt` Rows | Fast Tier Lag vs. Bulk | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Day 1 (Baseline)** | `2026-12-06` | `Sun, 06 Dec 2026 08:31:07 GMT` | *(recorded at ingest)* | `19,698,622` | `41,940` | Same-day on `api.ocpf.us` | Captured |
| **Day 2** | `2026-12-07` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING MULTI-DAY SIGN-OFF]` |
| **Day 3** | `2026-12-08` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING MULTI-DAY SIGN-OFF]` |
| **Day 4** | `2026-12-09` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING MULTI-DAY SIGN-OFF]` |
| **Day 5** | `2026-12-10` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING]` | `[PENDING MULTI-DAY SIGN-OFF]` |

### 3.2 Legal Counsel Reuse & Conflict Clearance — `[PENDING COUNSEL SIGN-OFF]`
- **Statutory Data Reuse Review (MGL c. 55 & 970 CMR):** Confirm public-record redistribution terms, attribution text (`"as reported by the filer"` + direct OCPF link), and statutory suppression / ACP (Address Confidentiality Program) takedown workflow (`24h` SLA).
  - Counsel Reviewer: `[PENDING COUNSEL SIGN-OFF]`
  - Date / Memo Ref: `[PENDING COUNSEL SIGN-OFF]`
- **Internal Agency-Client Conflict Clearance:** Confirm no conflict of interest with state/local election agency engagements or candidate/committee clients, and approve `/about/disclosure` public disclosure copy.
  - Ethics / Compliance Officer: `[PENDING COUNSEL SIGN-OFF]`
  - Date / Clearance ID: `[PENDING COUNSEL SIGN-OFF]`

### 3.3 Newsroom Partner Commitments (Target: 2 Desks, 6 Pilot Users) — `[PENDING NEWSROOM SIGN-OFF]`
- **Partner Desk #1 (Statehouse / Metro Investigative Desk):**
  - Newsroom Organization: `[PENDING NEWSROOM SIGN-OFF]`
  - Named Pilot Users (3): `[User 1]`, `[User 2]`, `[User 3]` — `[PENDING NEWSROOM SIGN-OFF]`
  - Watchlist & Digest Cadence Sign-Off: `[PENDING NEWSROOM SIGN-OFF]`
- **Partner Desk #2 (Regional / Accountability Data Desk):**
  - Newsroom Organization: `[PENDING NEWSROOM SIGN-OFF]`
  - Named Pilot Users (3): `[User 4]`, `[User 5]`, `[User 6]` — `[PENDING NEWSROOM SIGN-OFF]`
  - Watchlist & Digest Cadence Sign-Off: `[PENDING NEWSROOM SIGN-OFF]`

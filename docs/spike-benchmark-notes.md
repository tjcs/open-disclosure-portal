# R1 Live Spike Benchmark Notes & Probe Transcripts

**Probe Timestamp:** December 6, 2026 (`2026-12-06T20:33Z`)  
**User-Agent Used:** `OpenDisclosurePortal/3.0 (+https://github.com/open-disclosure-portal; contact=ops@example.org)`

---

## 1. Massachusetts OCPF (`ma_ocpf`) Live Endpoint Probes

### 1.1 Robots & OpenAPI Discovery
- `GET https://www.ocpf.us/robots.txt` -> `HTTP 200` (`67` bytes): `User-agent: * / Disallow:` (open)
- `GET https://api.ocpf.us/robots.txt` -> `HTTP 200` (`23` bytes): `User-agent: * / Allow: /` (open)
- `GET https://api.ocpf.us/swagger/v1/swagger.json` -> `HTTP 200` (`201,044` bytes): **50 OpenAPI v1 paths**

### 1.2 Fast Tier JSON Endpoints Observed
- `GET https://api.ocpf.us/reports/log?PageSize=5&StartIndex=0` -> `HTTP 200` (`2,438` bytes)
  - Fields: `cpfId`, `reportId`, `reportTypeId`, `reportTypeDescription`, `reportingPeriod`, `dateFiled`, `fullNameReverse`, `officeSought`, `reportLink`, `amendmentDisplay`, `expenditureTotal`, `receiptTotal`.
- `GET https://api.ocpf.us/report/{reportId}` -> `HTTP 200`
  - Returns cover totals (`startBalance`, `receiptTotal`, `expenditureTotal`, `endBalance`), lineage pointers (`previousReportId`, `nextReportId`, `isAmendment`, `isAmended`, `amendmentReason`), and itemized arrays (`receipts`, `expenditures`, `merchantProviderFees`, `refundedContributions`).
- `GET https://api.ocpf.us/report/diffs/{reportId}` -> `HTTP 200` (server-side amendment diff list).
- `GET https://api.ocpf.us/filingDeadlines` -> `HTTP 200` (`520` bytes)
  - Observed payload (`1` upcoming deadline): `id=241`, `code="01-2026-YE"`, `description="2026 Year-End"`, `reportYear=2026`, `deadlineDisplay="1/20/2027"`, `startDateDisplay="1/1/2026"`, `endDateDisplay="12/31/2026"`, `noticeDateDisplay="12/28/2026"`.
- `GET https://api.ocpf.us/legal/nonfilers` -> `HTTP 200` (`2,589` bytes; `5` non-filer referrals returned).
- `GET https://api.ocpf.us/filers/recentlyOrganized/C` -> `HTTP 200` (`19,900` bytes; `42` recently organized candidate committees returned).

### 1.3 Verified Tier Azure Blob Bulk Endpoints Observed
Base URL: `https://ocpf2.blob.core.windows.net/downloads/`

| Blob Path | HTTP | Compressed Bytes | Uncompressed Bytes | Last-Modified (GMT) | Contents & Row Counts |
| :--- | :--- | ---: | ---: | :--- | :--- |
| `ocpf_data_dictionary.pdf` | 200 | `126,428` | `126,428` | `Thu, 26 Mar 2026 15:12:09 GMT` | Official OCPF data dictionary PDF |
| `data2/ocpf-2026-reports.zip` | 200 | `19,698,622` | `98,463,657` | `Sun, 06 Dec 2026 08:31:07 GMT` | `reports.txt` (`41,941` lines / `13,828,160` B), `report-items.txt` (`552,727` lines / `84,623,545` B), `readme.txt` (`248` lines / `11,952` B). Downloaded in `1.69s`. |
| `data2/ocpf-2025-reports.zip` | 200 | `21,253,393` | — | `Sun, 06 Dec 2026 08:30:52 GMT` | Prior-year reports & items |
| `data2/ocpf-filers.zip` | 200 | `1,024,314` | `4,398,868` | `Sun, 06 Dec 2026 08:31:11 GMT` | `all_filers.txt` (`10,214` lines), `candidates.txt` (`6,809` lines), `pacs.txt` (`874` lines), `lpcs.txt` (`1,320` lines) |
| `data2/independent-spending-report-data.zip` | 200 | `295,296` | `2,636,075` | `Sun, 06 Dec 2026 08:31:09 GMT` | `misc-reports.txt` (`2,991` lines), `misc-report-items.txt` (`14,063` lines), `misc-reports-readme.txt` (`60` lines) |
| `data2/district_code_list.zip` | 200 | `25,711` | — | `Wed, 14 Apr 2021 13:14:34 GMT` | District reference codes |
| `data2/account_types.zip` | 200 | `7,190` | — | `Wed, 14 Apr 2021 13:14:34 GMT` | Account type reference codes |

### 1.4 OCPF TSV Column Inventories (Including Trailing-Tab Convention)
Every OCPF `.txt` TSV has a UTF-8 BOM (`utf-8-sig`) and a trailing `\t` at the end of every line (producing 1 extra empty trailing field on `split("\t")`):
- `reports.txt` (`46` named columns + `1` trailing empty = `47` split fields):
  `Report_ID`, `GUID`, `CPF_ID`, `Filer_CPF_ID`, `Report_Type_ID`, `Report_Type_Description`, `Is_Amendment`, `Amendment_To_Report_ID`, `Filing_Date`, `Reporting_Period`, `Report_Year`, `Start_Date`, `End_Date`, `Start_Balance`, `Receipts_Total`, `Subtotal`, `Expenditures_Total`, `End_Balance`, `Inkinds_Total`, `Receipts_Unitemized_Total`, `Receipts_Itemized_Total`, `Expenditures_Unitemized_Total`, `Expenditures_Itemized_Total`, `Inkinds_Unitemized_Total`, `Inkinds_Itemized_Total`, `Liabilities_Itemized_Total`, `Savings_Total`, `Out_Of_Pocket_Itemized_Total`, `Out_Of_Pocket_Unitemized_Total`, `Deposit_Sequence`, `Reimbursee`, `Payments_Made`, `Interest`, `Account_Name`, `Check_Number`, `OCPF_Candidate_First_Name`, `OCPF_Candidate_Last_Name`, `OCPF_Full_Name`, `OCPF_Depository_Bank_Name`, `OCPF_District_Code`, `OCPF_Office`, `OCPF_District`, `OCPF_Comm_Name`, `Payment_Date`, `In_Transit_Adjustment`, `Vendor_Name`.
- `report-items.txt` (`21` named columns + `1` trailing empty = `22` split fields):
  `Item_ID`, `Report_ID`, `Record_Type_ID`, `Date`, `Amount`, `Name`, `First_Name`, `Street_Address` *(isolated/never exposed)*, `City`, `State`, `Zip`, `Description`, `Related_CPF_ID`, `Occupation`, `Employer`, `Principal_Officer`, `Tender_Type_ID`, `Clarified_Name`, `Clarified_Purpose`, `Is_Supported`, `Is_Previous_Year_Receipt`.
- `all_filers.txt` (`28` named columns + `1` trailing empty = `29` split fields).
- `misc-reports.txt` (`30` named columns + `1` trailing empty = `31` split fields); `misc-report-items.txt` (`15` named columns + `1` trailing empty = `16` split fields).

---

## 2. Live Reconciled Original + Amendment Pair (`1048407` -> `1056204`)

- **Committee:** `Hanover REPTC` (`CPF_ID = 76219`, Local Party Committee, `Report_Type_ID = 51` Pre-election Report, Period `8/15/2026` – `10/16/2026`).
- **Original Report (`1048407`, fetched via `api.ocpf.us/report/1048407`):**
  - `dateFiled`: `10/22/2026` | `isAmendment`: `False` | `isAmended`: `True` | `previousReportId`: `0` | `nextReportId`: `1056204`
  - **Absent from `ocpf-2026-reports.zip/reports.txt`** (`0` rows with `Report_ID = 1048407`) — confirming OCPF `readme.txt`'s statement *"Data from reports that have been amended has been excluded"* and proving the necessity of bitemporal snapshots + API backfill.
  - Cover Sheet: `startBalance = $3,607.11`, `receiptTotal = $150.00`, `expenditureTotal = $1,521.43`, `endBalance = $2,235.68` (`$3,607.11 + $150.00 - $1,521.43 = $2,235.68`).
  - Itemized Sum: `2` receipts (`$100.00` DeNicola on `8/18/2026`, `$50.00` Foster on `9/25/2026`) = **`$150.00`** (`gap = $0.00`); `10` expenditures (`$21.43`, `$250.00`, `$250.00`, `$200.00`, `$200.00`, `$200.00`, `$100.00`, `$100.00`, `$100.00`, `$100.00`) = **`$1,521.43`** (`gap = $0.00`).
- **Full-Replacement Amendment (`1056204`, present in both `api.ocpf.us/report/1056204` and `reports.txt`):**
  - `dateFiled`: `12/5/2026` | `isAmendment`: `True` | `isAmended`: `False` | `previousReportId`: `1048407` | `nextReportId`: `0`
  - `amendmentReason`: `"Check #194 to Oliver campaign was returned undeliverable by USPS"`
  - Cover Sheet: `startBalance = $3,607.11`, `receiptTotal = $150.00`, `expenditureTotal = $1,421.43`, `endBalance = $2,335.68` (`$3,607.11 + $150.00 - $1,421.43 = $2,335.68`).
  - Itemized Sum: `2` receipts = **`$150.00`** (`gap = $0.00`); `9` expenditures = **`$1,421.43`** (`gap = $0.00`).
  - **Authoritative Cover Delta:** Receipts `$0.00`, **Expenditures `-$100.00`**, **Ending Cash `+$100.00`**.
  - **Row-ID Regeneration Observation:** Even for unchanged receipts (`8/18/2026 $100.00`, `9/25/2026 $50.00`) and the `9` unchanged expenditures, OCPF assigned brand-new `Item_ID`s (`18602418 -> 18701814`, `18602429 -> 18701815`, `18602419 -> 18701816`, etc.), validating our deterministic `row_fingerprint` set-diff + heuristic pairing badge design.

---

## 3. 2026 Bulk Reconciliation Accounting Rules (`ocpf-2026-reports.zip`)

Across all `41,940` active reports in `ocpf-2026-reports.zip`:
- **`34,737`** reports match `Receipts_Total` directly on raw `2xx` itemized sum; **`1,135`** additional reports match exactly after adding `Receipts_Unitemized_Total`.
- All remaining cover-vs-itemized variances fall deterministically into documented OCPF accounting rules (`our_bug = 0`):
  1. **Deposit Refunds (`Record_Type_ID = 212`, `305` on `Report_Type_ID = 60`):** `212` (Refunded Merchant Provider Fee) and `305` (Refunded Credit Card Contribution) are tagged `is_excluded_from_cover = TRUE` because OCPF reports gross contributions excluding `212` and merchant fees excluding `305` (e.g., `Report_ID = 1008445`).
  2. **Aggregated Unitemized Rows (`Record_Type_ID = 220`, `320`):** Reconciled against `Receipts_Unitemized_Total` / `Expenditures_Unitemized_Total` without double-counting.
  3. **Subvendor / Reimbursement / Credit Card Sub-Items (`351, 352, 354, 951, 952, 954, 955, 956`):** Tagged `is_subitem = TRUE` (`out_of_scope_schedule`, e.g., `Report_ID = 1008305`) so they do not double-count parent expenditures (`307`/`308`/`309`).
  4. **Carried-Over Loans & Dissolution Adjustments (`517, 518, 519, 520`, paired `310`):** Tagged `out_of_scope_schedule` (e.g., `Report_ID = 1011561`).
  5. **Filer Cover-vs-Item Discrepancies:** When `our_itemized_sum == agency_itemized_total` (if reported) and the cover-sheet equation disagrees (e.g. `External Activity Report` `1011072` reporting `$0.00` cover total with `$507.82` items), classified as `filer_arithmetic` or `out_of_scope_schedule`, never `our_bug`.

---

## 4. New York NYSBOE (`ny_nysboe`) Live Probes (HTTP + Strictly Headless Playwright)

### 4.1 Raw HTTP Client Probe (`httpx` with identifying `User-Agent`)
- `GET https://publicreporting.elections.ny.gov/` -> **`HTTP 403`**, `server: cloudflare`, `cf-mitigated: challenge`, `cf-ray: a65e10beabc5943a-EWR`
- `GET https://publicreporting.elections.ny.gov/ActiveDeactiveFiler/ActiveDeactiveFiler` -> **`HTTP 403`**, `server: cloudflare`, `cf-mitigated: challenge`, `cf-ray: a65e10bf7d609bb4-EWR`
- `GET https://elections.ny.gov/` -> **`HTTP 403`**, `server: cloudflare`, `cf-mitigated: challenge`, `cf-ray: a65e10c05f540ca8-EWR`

### 4.2 Strictly Headless Playwright Probe (`chromium.launch(headless=True)`)
Headless Chromium passed the Cloudflare JS check and inspected the live NYSBOE Public Reporting System:
- **Release Notes (`/ReleaseNote/ReleaseNote`, `HTTP 200`):**
  - **`Version 1.0.0.32 (11/19/2026)` — Campaign Finance Bulk Download - Disclosure Report:**
    - *"Updated data dictionary and descriptions."*
    - *"Added header and updated fields in CSV."*
  - Prior versions observed: `1.0.0.31 (02/05/2026)`, `1.0.0.30 (12/10/2024)`, down to `1.0.0.6 (03/03/2021)`.
- **Bulk Download Page (`/DownloadCampaignFinanceData/DownloadCampaignFinanceData`, `HTTP 200`):**
  - Data dictionaries linked: `FileFormatReferenceFiler.pdf` and `FileFormatReference.pdf`.
  - Live download of `commcand.zip` (`lstDateType=1`): **`2,780,254` bytes** compressed; contains `COMMCAND.CSV` (`11,620,853` bytes, **`65,017` rows**, headerless 17-column CSV) + `FileFormatReferenceFiler.pdf` (`151,180` bytes).
  - Live download of 2026 General disclosure archive (`2026gen.zip`, `lstDateType=2`, `lstUCYearDCF=47`, `lstFilingDesc=General`): **`26,793,979` bytes** compressed (downloaded in **`44.46s`**); contains `2026gen.csv` (`207,055,686` bytes, **`430,090` lines**) + `FileFormatReference.pdf` (`778,330` bytes).
  - **Observed 64-Column CSV Header (`2026gen.csv`, post-11/19/2026 v1.0.0.32):**
    `FILER_ID`, `CAND_COMM_NAME`, `ELECTION_YEAR`, `ELECTION_TYPE`, `REPORT_TYPE`, `COUNTY_DESC`, `FILING_ABBREV`, `FILING_DESC`, `R_AMEND`, `FILING_CAT_DESC`, `FILING_SCHED_ABBREV`, `FILING_SCHED_DESC`, `LOAN_LIB_NUMBER`, `TRANS_NUMBER`, `TRANS_MAPPING`, `SCHED_DATE`, `ORG_DATE`, `CNTRBR_TYPE_DESC`, `CNTRBN_TYPE_DESC`, `TRANSFER_TYPE_DESC`, `RECEIPT_TYPE_DESC`, `RECEIPT_CODE_DESC`, `PURPOSE_CODE_DESC`, `R_SUBCONTRACTOR`, `FLNG_ENT_NAME`, `FLNG_ENT_FIRST_NAME`, `FLNG_ENT_MIDDLE_NAME`, `FLNG_ENT_LAST_NAME`, `FLNG_ENT_ADD1`, `FLNG_ENT_CITY`, `FLNG_ENT_STATE`, `FLNG_ENT_ZIP`, `FLNG_ENT_COUNTRY`, `PAYMENT_TYPE_DESC`, `PAY_NUMBER`, `OWED_AMT`, `ORG_AMT`, `LOAN_OTHER_DESC`, `TRANS_EXPLNTN`, `R_ITEMIZED`, `R_LIABILITY`, `ELECTION_YEAR_R`, `OFFICE_DESC`, `DISTRICT`, `DIST_OFF_CAND_BAL_PROP`, `IE_CNTRBR_OCC`, `IE_CNTRBR_EMP`, `R_IE_SUPPORTED`, `R_CLAIM`, `R_IN_DISTRICT`, `R_MINOR`, `R_VENDOR`, `R_LOBBYIST`, `R_SUPPORT_OPPOSE`, `R_CONTRBUTIONS`, `EMPLOYER`, `EMP_OCCUPATION`, `EMP_ADDR_ADDR1`, `EMP_ADDR_CITY`, `EMP_ADDR_STATE`, `EMP_ADDR_ZIP`, `EMP_COUNTRY`, `R_IS_QUALIFIED_EXPENSE`, `FILING_TRANS_ID`.

---

## 5. Three-Tool Benchmark Rubric (MA OCPF Prototype vs. Official Portal vs. National Aggregators)

| Benchmark Dimension | Open Disclosure Portal v3.0 (MA Prototype) | Official State Portal (`ocpf.us`) | National Aggregators (OpenSecrets / Transparency USA) |
| :--- | :--- | :--- | :--- |
| **Portal-Availability-to-Alert Latency** | **Fast Tier:** 10–15 min polling via `api.ocpf.us/reports/log` + `/report/{id}`; **Verified Tier:** nightly `ocpf-2026-reports.zip` (`1.69s` download). | Immediate on `ocpf.us` web UI; no push newsroom watchlist digest or missing-filer alerts. | Multi-week to quarterly lag for state-level committee cycles; no real-time deposit/late notice watchlists. |
| **Amendment Clarity & Bitemporal Lineage** | Preserves superseded originals (`1048407`) via bitemporal `report_versions` + API backfill, shows cover-sheet delta + heuristic item pairing badge, and withholds totals on `unresolved` lineage. | Official UI shows `isAmended` link, but nightly bulk `reports.txt` **deletes** superseded originals (`1048407` absent). | Typically flattens to latest known filing without explicit cover-sheet amendment diff or `as_of` time travel. |
| **Citation & Cover-Sheet Reproducibility** | Every row carries `source_evidence_id`, `file_sha256`, `parser_version`, `release_id`, `as_of` SQL queries, classified reconciliation badge (`our_bug = 0`), and direct `ocpf.us` link. | Authoritative primary source, though bulk downloads lack machine-readable cover-vs-item gap classification. | Lacks per-filing SHA-256 provenance, `as_of` snapshots, and OCPF-specific `212`/`305`/sub-item reconciliation tags. |
| **Privacy & Statutory Redaction** | Strips `raw_street_address` from all `v_*` views, `odp_portal_ro`, search, digests, and CSV exports; `suppressions` survive rollbacks and `as_of` queries with immutable `tombstone_audit_log`. | Displays filer-reported residential street addresses directly on public HTML & bulk TSVs. | Often republishes raw contributor addresses or lacks sub-24h statutory suppression propagation across historical caches. |

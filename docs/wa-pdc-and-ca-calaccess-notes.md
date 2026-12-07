# Washington PDC (`wa_pdc`) & California SOS CAL-ACCESS (`ca_calaccess`) Adapter Notes

**Live Public Portal:** **[https://disclosure.onconcourse.com](https://disclosure.onconcourse.com)**  
**Audit Date:** December 7, 2026  
**Reconciliation Invariant:** `our_bug_count = 0` across all **193,501** published versions (100% full 2026 cycles) across all **5** live states (`ma_ocpf`, `tx_tec`, `wa_pdc`, `ca_calaccess`, `ny_nysboe`).

---

## 1. State #3 — Washington Public Disclosure Commission (`wa_pdc`)

### Architecture & Endpoints (Live Socrata SODA v2 — Unauthenticated)
Washington PDC proves a **third distinct ingestion architecture** on top of `StateAdapter` — supporting **both Fast Tier (30-min polling) and Verified Tier** over unauthenticated Socrata open data APIs (`https://data.wa.gov/resource/{id}.json`), updated within minutes of filing:

| Role | Socrata Dataset ID | Contents | Privacy Isolation |
| :--- | :--- | :--- | :--- |
| `committees` | `3h9x-7bvm` | Campaign Finance Summary (`committee_id`, `filer_id`, `filer_name`, `office`, `party`, `jurisdiction`, `receipt_date`, `url`) | `committee_address` isolated to `raw_street_address`; `committee_state` normalized to 2-letter USPS code |
| `reports` | `7qr9-q2c9` | Campaign Finance Reporting History (`C3`, `C4`, `C6`, `amends_report`, `amended_by_report`, authoritative cover-sheet `metadata` JSON) | No street fields |
| `contribs` | `kv7h-kjye` | Itemized Contributions (`C3` cash/small/loan receipts + `C4` Schedule `B.1` in-kind receipts) | `contributor_address` isolated to `raw_street_address` |
| `expend` | `tijg-9zyp` | Itemized Expenditures (`A/GT50`, `A/LE50`, `B.1`, plus excluded `L.2`/`C.1`/`C.2`/`C.3` offsets) | `recipient_address` isolated to `raw_street_address` |
| `ies` | `67cp-h962` | Form C-6 Independent Expenditures (`C6.2` vendor expenditures, `C6.3` targeted candidates/measures with `For`/`Against`, `C6.5` funding sources) | `vendor_address` / `sponsor_address` isolated to `raw_street_address`; `7qr9-q2c9` `"C6-"` prefix stripped when joining `67cp-h962` |
| `loans` | `d2ig-r3q4` | Loans to Candidates and Political Committees (`L.1` Cash Loans Received merged into C-3 receipts) | `lenders_address` isolated to `raw_street_address` |
| `userdata` | `my.pdc.wa.gov/public/service/reports/{id}/userdata` | Official version-specific JSON (`user_data`, `metadata.sums`, `version`, `categorylist`) preserving superseded C-3/C-4 line items & `D-PYMT`/`creditor_key` details (`<= 1 req/s`, disk-cached, permitted by `robots.txt` `/public/`) | `contacts[].address` isolated strictly to `raw_street_address` |

### Exact WA PDC Reconciliation Math (Verified `our_bug = 0`)
1. **Form C-3 Bank Deposit Fast Notices (`is_fast_notice = TRUE`, `report_family = "deposit_notice"`):**
   - Authoritative cover `raised_cents` = `metadata.sums.(itemized_contributions + small + personal + anonymous + loans + misc_auction)`.
   - Reconciles `kv7h-kjye` exact to the penny (**100/100** on live probe). Automatically linked to covering Form C-4 periodic reports via SQL Notice Coverage Rule (`covered_by_report_id` — **235** live notices linked in production).
2. **Form C-4 Periodic Summary Reports (`is_fast_notice = FALSE`):**
   - `raised_cents` = `metadata.sums.receipts.total_receipts.amount` (`cash_receipts` [Line 2, itemized on separate `C3` reports] + `inkind_receipts` [Line 3, itemized on `C4` via `B.1`]).
   - **Exact Guard (`wa_c3_cash_deposits`):** Tagged ONLY when `cash_receipts != 0` AND parsed `B.1` in-kind receipts match `inkind_receipts` to the exact penny (250/250 exact on live probe). Any bug in `B.1` parsing still triggers `our_bug`.
   - `spent_cents` = `metadata.sums.expenditures.total_expenditures.amount` (`cash_expenditures` [Line 11] + `inkind_expenditures` [Line 12]).
   - **Schedule L/C Offset Exclusions:** `origin IN ('L.2', 'C.1', 'C.2', 'C.3')` negative loan-repayment/correction rows are marked `is_excluded_from_cover = TRUE`.
   - **Exact Credit Expenditure Guard (`wa_credit_expenditures`):** Line 11.1 `credit_expenditures` exported as `A/GT50` rows in `tijg-9zyp` are classified ONLY when `spent_diff == -credit_expenditures` to the exact penny.
   - **Exact Debt Payment Guard (`wa_debt_payments_omitted_by_socrata`):** PDC intentionally omits Schedule B debt payment rows (`D-PYMT`) from `tijg-9zyp` to prevent double counting against debt table `3r6b-hsaa`. Deterministically detected with 100% precision/recall (`0` false positives across 250 audited C4s) because `gt50_count < (cash_expenditures.count + credit_expenditures.count)`.
   - **Superseded History & `userdata` Restoration:** Because `kv7h-kjye` and `tijg-9zyp` purge most line items once a report is amended, `WaPdcHttpClient.fetch_report_userdata()` fetches `https://my.pdc.wa.gov/public/service/reports/{id}/userdata` (strictly `<= 1 req/s`, honest `User-Agent`, cached on disk and across daily GitHub Actions runs via `actions/cache@v4`) to rebuild superseded C-3/C-4 line items (including `expenses`, `non_itemized_cash_expenses`, `contributions_inkind`, `misc_receipts` as `C3-DEP` subitems, `loans`, and `creditor_key` credit expenses) as well as resolve the ~269 active full-cycle `D-PYMT`/credit/legacy-small discrepancies to exact `matched` status. `wa_superseded_lines_omitted_by_socrata` fires only as fallback for older superseded reports not yet fetched in the rolling daily cache.
   - **Mini-Reporting Exclusion & Release Notice:** Committees with `reporting_option = 'mini'` (`RCW 29B.25.020`) are tagged `:mini` and excluded from `expected_filing_calendar`. PDC Condition of Release (`RCW 42.56.070(9); AGO 1975 No. 15`) is disclosed in adapter metadata and `/about/disclosure`.
3. **Form C-6 Independent Expenditures (`report_family = "ie_misc"`):**
   - `C6.2` vendor rows emit `schedule = 'expenditures'` (reconciling cover `spent_cents`), while `C6.3` identified-entity splits emit `schedule = 'ie_direct'`, `is_subitem = TRUE`, `is_excluded_from_cover = TRUE`, `is_supported = (for_or_against == 'For')` — feeding `v_targeted_ies` without double counting.

### Live Full-2026 Production Metrics (`wa_pdc` on Neon Scale)
- **Committees:** `2,778` | **Logical Reports:** `60,328` | **Published Versions:** `64,922` (`60,328` active, `4,594` superseded, `3,564` active amendments)
- **Total Lines:** `289,070` (`284,441` active) | **Expected Filings:** `5,736` (excluding `:mini` reporters) | **Targeted IEs:** `1,882` | **Covered C-3 Notices:** `44,424`
- **Superseded Line-Item Recovery (`userdata`):** `425` superseded versions already cleared of `wa_superseded_lines_omitted_by_socrata` (`240` with non-zero restored lines + `185` zero-expense filings), growing by `200/day` via cached nightly runs; live chain `110404964 -> 110404965` (`+$0.10` misc receipt; cash on hand `$1,495.65 -> $1,495.75`) verified in both unit tests and live Neon!
- **Reconciliation (`64,922` versions):** `matched: 51,617` | `out_of_scope_schedule: 13,121` | `pending_verification (Fast Tier): 179` | `unresolved_withheld: 2` | `quarantined: 1` | **`our_bug_count = 0`**
- **Fast Tier Cadence:** Runs every 30 minutes ordered by `:updated_at DESC, report_number DESC` alongside MA OCPF and NY NYSBOE.
- **Live Examples:**
  - Committee Profile: [No on 645](https://disclosure.onconcourse.com/committees/wa_pdc%3Acommittee%3A42211)
  - Amendment Diff (userdata restored): [Donnell "Tank" Tanksley (`110404964 -> 110404965`)](https://disclosure.onconcourse.com/filings/wa_pdc%3Areport%3A110404965/diff)
  - Amendment Diff: [No on 645 (`110401908 -> 110402554`)](https://disclosure.onconcourse.com/filings/wa_pdc%3Areport%3A110402554/diff)

---

## 2. State #4 — California Secretary of State CAL-ACCESS (`ca_calaccess`)

### Architecture & Streaming Low-Memory Extraction
- **Official Bulk Endpoint:** `https://campaignfinance.cdn.sos.ca.gov/dbwebexport.zip` (`1.61 GB` compressed, updated daily ~10:04 UTC; ETag / `Last-Modified` sidecar cached).
- **Official Source URLs (verified HTTP 200):**
  - Committee Profile: `https://cal-access.sos.ca.gov/Campaign/Committees/Detail.aspx?id={filer_id}`
  - Filing Detail: `https://cal-access.sos.ca.gov/Campaign/Filings/Detail.aspx?id={filing_id}`
- **Zero-Unpack Byte-Prefix Stream Filtering (`adapters/ca_calaccess/client.py`):**
  - `RCPT_CD.TSV` (`3.89 GB` uncompressed) and `EXPN_CD.TSV` (`3.16 GB` uncompressed) are **never** extracted wholesale to disk.
  - Pass 1 scans `CVR_CAMPAIGN_DISCLOSURE_CD.TSV` + `SMRY_CD.TSV` to rank 2026 filings by financial volume across a balanced budget (~35% Form 460 `AMEND_ID 0 -> 1+` chains, ~45% top Form 460 periodic statements, ~10% Form 496 24-hr IEs, ~10% Form 497 24-hr notices split across covered + recent uncovered windows).
  - For bounded runs (`--limit-reports 1500`), a fast byte-prefix pass excludes ~48 national mega-conduit filings (`>3,000` lines each; single filings up to 929,877 lines) so every selected filing is ingested with **100% complete line items** while keeping Neon lean (~132K active lines, 2m16s end-to-end download + stream-filter + publish).
  - Pass 2 stream-filters all 9 tables (`CVR`, `SMRY`, `RCPT`, `EXPN`, `S496`, `S497`, `LOAN`, `DEBT`, `CVR_SO`) directly from the ZIP stream into compact TSVs (`latin-1` encoding).

### Exact Form 460, 496 & 497 Reconciliation Math (Audited Across ALL 12,364 2026 F460s!)
Full-state offline audit across all **12,364** real 2026 California Form 460 versions in `dbwebexport.zip`:
- **Raised (`12,362 / 12,364` exact = 99.984%):** `SMRY('F460','1') + SMRY('F460','4') + SMRY('F460','14')` = Schedule `A` (Monetary) + Schedule `C` (Nonmonetary) + Schedule `I` (Misc Cash Increases), with explicit `agency_itemized_raised_cents = A1 + C1 + I1` and `unitemized_raised_cents = A2 + C2 + I2`.
- **Spent (`12,361 / 12,364` exact/classified = 99.976%):** `SMRY('F460','6')` (Payments Made) = Schedule `E`, with explicit `agency_itemized_spent_cents = E1` and `unitemized_spent_cents = E2` enabling strict `filer_arithmetic` detection.
- **Subitems & Memos (Zero Double-Counting):**
  - `MEMO_CODE = 'X'` rows -> `is_subitem = TRUE, is_excluded_from_cover = TRUE`.
  - Schedule `G` (agent/subvendor payments) -> `is_subitem = TRUE, is_excluded_from_cover = TRUE`.
  - Schedule `D` (support/oppose candidate or ballot measure) -> `schedule = 'ie_direct', is_subitem = TRUE, is_excluded_from_cover = TRUE` (feeds `v_targeted_ies` without double-counting Schedule E).
- **3 Narrow Real-World California Edge Cases Identified Out of 12,364 F460s (0.024%):**
  1. Sponsored PAC admin-cost Schedule C memo rows omitted from F460 Line 4 (`3107592`): excluded ONLY when `F4 == 0 and C1 == 0 and C2 == 0 and parsed_A == A1`.
  2. Federal PAC FPPC Reg 18421.8 lump-sum disclosures (`3214772`): classified `ca_federal_pac_lump_sum` ONLY when explicit FEC/Federal Line 2 note is present and `A1 == 0, A2 == F1` (or `E1 == 0, E2 == F6`).
  3. Upstream CAL-ACCESS `$0.12` Schedule E sum contradiction (`3176795/0`, `3176795/1`): isolated cleanly via per-filing quarantine.
- **Form 496 (24-Hr Independent Expenditures):** Standalone `S496_CD` rows emit `schedule = 'ie_direct'`, `tx_code = 'F496'`, `is_subitem = FALSE`, `is_supported = (SUP_OPP_CD == 'S')` — matching cover `spent_cents` to the penny and feeding `v_targeted_ies`.
- **Form 497 (24-Hr Contribution Notices):** `S497_CD` (`F497P1` received / `F497P2` made) marked `is_fast_notice = TRUE` and automatically linked to covering Form 460 periodic reports via Notice Coverage Rule (`covered_by_report_id` — **33** live notices linked in production).
- **Bitemporal Lineage Keying:** `AMEND_ID = 0` uses `agency_filing_id = FILING_ID`; amendments use `f"{FILING_ID}-A{AMEND_ID}"` with `previous_agency_filing_id` linking to the prior version and `AMENDEXP_1..3` captured in `amendment_reason`.
- **Privacy:** CAL-ACCESS disclosure tables omit street addresses natively; Form 410 `CVR_SO_CD.TSV` `BANK_ADR1`/`BANK_ADR2` fields are isolated in `raw_street_address` and never exposed in views or exports.

### Live Full-2026 Production Metrics (`ca_calaccess` on Neon Scale)
- **Committees:** `4,550` (100% of 2026 active filers + newly organized Form 410 committees) | **Logical Reports:** `47,745` | **Published Versions:** `51,903` (`12,722` F460 + `35,017` F497 + `4,164` F496; `4,158` superseded, `3,499` active amendments)
- **Total Lines:** `4,526,726` (`3,654,077` active) | **Expected Filings:** `13,506` | **Targeted IEs:** `947,079` | **Covered F497 Notices:** `27,370`
- **Reconciliation (`51,903` versions):** `matched: 44,135` | `unitemized: 7,740` | `filer_arithmetic: 4` | `out_of_scope_schedule: 3` | `unresolved_withheld: 38` | `quarantined: 2` (`3176795`, `3176795-A1`) | **`our_bug_count = 0`**
- **Live Examples:**
  - Committee Profile: [Building a Better California](https://disclosure.onconcourse.com/committees/ca_calaccess%3Afiler%3A1486767) (`$175.7M` raised)
  - Amendment Diff: [Building a Better California (`3215978 -> 3215978-A1`)](https://disclosure.onconcourse.com/filings/ca_calaccess%3Areport%3A3215978-A1/diff)

---

## 3. Production Performance Optimizations (Migrations `008`, `009`, `010` + `COPY` Streaming)
- **BulkLineageIndex + PostgreSQL `COPY` (`src/odp/lineage.py`, `src/odp/ingestion.py`):** Streams multi-million-row full-cycle state archives (`4.53M` CA, `4.48M` TX, `1.33M` NY) in chunked `iter_parsed_batches()` batches directly into Neon Scale with NUL-byte sanitization and constant low RAM.
- **Migration `009_fast_views_and_indexes.sql` & `010_full_cycle_scale_indexes.sql`:** Inlined `v_current_reports` and `v_targeted_ies` (removing `MATERIALIZED` full-scan fences), added partial descending indexes matching `WHERE NOT is_rolled_back` and `(tx_date DESC, amount_cents DESC)`, and added committee/version-scoped point-in-time functions (`v_reports_as_of_committee`, `v_lines_as_of_version`). Result at **11.2M rows / 964k targeted IEs**: home feed `8.9s -> 0.76s`, `/watchlist` `>60s -> 0.86s`, `?as_of=` `>60s -> 0.83s`, and broad `q=committee` search `>40s -> 1.4s` (cold WAN).
- **Batched Alert Outbox (`enqueue_alerts_batch`) & `alert_limit=2000` IE cap:** Keeps CA's `947,079`-IE detector run at `38.6s` on Neon Scale.

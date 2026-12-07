# Washington PDC (`wa_pdc`) & California SOS CAL-ACCESS (`ca_calaccess`) Adapter Notes

**Live Public Portal:** **[https://disclosure.onconcourse.com](https://disclosure.onconcourse.com)**  
**Audit Date:** December 6, 2026  
**Reconciliation Invariant:** `our_bug_count = 0` across all **47,176** published versions across all **4** live states (`ma_ocpf`, `tx_tec`, `wa_pdc`, `ca_calaccess`).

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
   - **Superseded History (`wa_superseded_lines_omitted_by_socrata`):** Socrata omits line items for superseded versions (`amended_by_report IS NOT NULL`) while `7qr9-q2c9` preserves exact original cover-sheet totals, enabling full cover-sheet amendment diffs (`amends_report` chains sorted chronologically by chain depth).
3. **Form C-6 Independent Expenditures (`report_family = "ie_misc"`):**
   - `C6.2` vendor rows emit `schedule = 'expenditures'` (reconciling cover `spent_cents`), while `C6.3` identified-entity splits emit `schedule = 'ie_direct'`, `is_subitem = TRUE`, `is_excluded_from_cover = TRUE`, `is_supported = (for_or_against == 'For')` — feeding `v_targeted_ies` without double counting.

### Live Production Metrics (`wa_pdc` on Neon Postgres 18)
- **Committees:** `2,734` | **Logical Reports:** `1,208` | **Published Versions:** `1,527` (`1,208` active, `303` active amendments)
- **Active Lines:** `6,809` | **Expected Filings:** `1,000` | **Targeted IEs:** `259` | **Covered C-3 Notices:** `235`
- **Reconciliation (`1,527` versions):** `matched (none): 717` | `out_of_scope_schedule: 715` | `pending_verification (Fast Tier): 95` | **`our_bug_count = 0`**
- **Fast Tier Cadence:** Runs every 30 minutes alongside MA OCPF (`~0.2s` via O(1) stub cache in `fetch_recent_index` -> `fetch_filing_detail`).
- **Live Examples:**
  - Committee Profile: [No on 645](https://disclosure.onconcourse.com/committees/wa_pdc%3Acommittee%3A42211)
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

### Live Production Metrics (`ca_calaccess` on Neon Postgres 18)
- **Committees:** `1,200` (including `36` newly registered 2026 committees from Form 410) | **Logical Reports:** `941` | **Published Versions:** `1,500` (`941` active, `386` active amendments)
- **Active Lines:** `132,404` | **Expected Filings:** `750` | **Targeted IEs:** `9,990` | **Covered F497 Notices:** `33`
- **Reconciliation (`1,500` versions):** `matched (none): 688` | `unitemized: 811` | `filer_arithmetic: 1` | **`our_bug_count = 0`**
- **Live Examples:**
  - Committee Profile: [Building a Better California](https://disclosure.onconcourse.com/committees/ca_calaccess%3Afiler%3A1486767) (`$175.7M` raised)
  - Amendment Diff: [Building a Better California (`3215978 -> 3215978-A1`)](https://disclosure.onconcourse.com/filings/ca_calaccess%3Areport%3A3215978-A1/diff)

---

## 3. Production Performance Optimizations (Migrations `008` & `009` + Batched Detectors)
- **Migration `009_fast_views_and_indexes.sql`:** Replaced the `SECURITY DEFINER` `v_reports_as_of(now())` fence on `v_current_reports` and `MATERIALIZED` full-scan CTEs on `v_committee_profiles` with inlineable indexed `LATERAL` views + partial targeted-IE and active-filing indexes. Result: live Neon committee profiles dropped from **9.5s -> 0.22s** (**42x speedup**), and multi-state global search across 2.3M active lines dropped from **27.9s -> 2.9s** (**10x speedup**).
- **Batched Alert Outbox (`enqueue_alerts_batch`):** Upgraded `detect_missing_late_filers`, `detect_new_committees`, and `detect_targeted_ies` from per-row WAN round-trips to batched `executemany` + single suppression prefetch, cutting California's 9,990-IE detector run on Neon from **>18 minutes -> 18.5 seconds** (**60x speedup**).

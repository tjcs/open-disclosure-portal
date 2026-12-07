# New York State Board of Elections (`ny_nysboe`) Adapter Notes

**Live Public Portal:** **[https://disclosure.onconcourse.com/?source=ny_nysboe](https://disclosure.onconcourse.com/?source=ny_nysboe)**  
**Audit Date:** December 7, 2026  
**Reconciliation Invariant:** `our_bug_count = 0` across **100% of the 2026 NY cycle** (`15,695` published versions / `1,327,011` lines).

---

## 1. Official Unauthenticated Source Architecture (`data.ny.gov`)

NYSBOE's interactive web portal (`publicreporting.elections.ny.gov`) sits behind a Cloudflare anti-bot challenge. Rather than scraping or bypassing that front end, `adapters/ny_nysboe/` ingests directly from New York State's official **unauthenticated Socrata Open Data APIs (`https://data.ny.gov/resource/{id}.csv`)**, updated daily by NYSBOE:

| Role | Socrata Dataset ID | Contents | Privacy Isolation |
| :--- | :--- | :--- | :--- |
| `filers` | `7x2g-h32p` | NYSBOE Campaign Finance Filers (`filer_id`, `filer_name`, `filer_status`, `compliance_type_desc`, `committee_type_desc`, `office_desc`, `district`, `county_desc`, `city`, `state`, `zipcode`) | `address` isolated strictly to `raw_street_address`; inactive pre-2026 terminated committees with zero 2026 disclosures are excluded |
| `disclosures` | `e9ss-239a` | NYSBOE Campaign Finance Disclosure Reports (64-column v1.0.0.32 schema across Schedules `A`–`U`, including `r_amend`, `r_itemized='N'` unitemized summary rows, `r_ie_supported`, and Schedule `R` `r_support_oppose`) | Both `flng_ent_add1` and `emp_addr_addr1` isolated strictly to `raw_street_address`; never exposed in views, `search_tsv`, digests, or CSV exports |

### Streaming Low-Memory Pipeline (`iter_ny_nysboe_parsed_batches`)
- `NyNysboeHttpClient.stream_csv_to_file()` streams the full 2026 `e9ss-239a.csv` export (`~554 MB`, `1,327,011` rows) directly to disk in 64 KB chunks without deep `$offset` pagination or server-side sorting.
- For full-cycle exports (`> 12 MB`), `iter_ny_nysboe_parsed_batches()` hash-partitions `disclosures.csv` by `filer_id` across 16 temporary on-disk buckets so peak memory stays under ~120 MB while keeping each committee's full report set intact, then streams `ParsedBatch` chunks into PostgreSQL `COPY`.
- **Fast Tier (`poll-fast --source ny_nysboe`):** Polls `e9ss-239a.json` ordered by `:updated_at DESC, filing_trans_id DESC` every 30 minutes alongside MA OCPF and WA PDC.

---

## 2. Schedule Accounting & Reconciliation Rules (Schedules `A`–`U`)

NYSBOE Open Data (`e9ss-239a`) publishes all itemized and unitemized (`r_itemized = 'N'`) schedule transactions without a separate cover-sheet totals table. Period totals are deterministically derived from Schedules `A`–`U`, and `cash_on_hand_cents` is intentionally left `NULL` rather than estimated:

| Schedule(s) | NYSBOE Description | Canonical ODP Mapping | Included in Period Totals? |
| :--- | :--- | :--- | :--- |
| `A`, `B`, `C`, `E`, `G`, `L`, `P`, `S` | Monetary Contributions (Ind/Corp/Other), Other Receipts, Transfers In, Expenditure Refunds, Housekeeping Receipts, **PCFB Public Matching Funds (`S`)** | `schedule='receipts'`, `direction='in'` | **Yes** (`raised_cents`; `r_itemized='N'` also tracked in `unitemized_raised_cents`) |
| `D` | In-Kind (Non-Monetary) Contributions Received | `schedule='inkind'`, `direction='in'` | **Yes** (`raised_cents` & `inkind_cents`) |
| `F`, `H`, `M`, `Q`, `T`, `U` | Expenditures/Payments (`F`; tagged `tx_code='F-IE'` when `r_ie_supported='Y'`), Transfers Out, Contribution Refunds, Housekeeping Expenses, **PCFB Qualified Expenditures (`T`) & Repayments (`U`)** | `schedule='expenditures'`, `direction='out'` | **Yes** (`spent_cents`; `r_itemized='N'` also tracked in `unitemized_spent_cents`) |
| `I`, `J` | Loans Received (`I`), Loan Repayments (`J`) | `schedule='loans'`, `is_excluded_from_cover=TRUE` | Excluded from operating totals (`I` tracked in `loans_cents`) |
| `K`, `N` | Liabilities/Loans Forgiven (`K`), Outstanding Liabilities/Loans (`N`, uses `owed_amt`) | `schedule='debts'`, `is_excluded_from_cover=TRUE` | Excluded from operating totals (`N` tracked in `debts_cents`) |
| `O` | LLCs / Partnership / Subcontractor Attribution | `schedule='subvendor'`, `is_subitem=TRUE`, `is_excluded_from_cover=TRUE` | **Subitem** — never double-counted |
| `R` | Expense Allocation Among Candidates (`r_support_oppose = 'S'/'O'`) | `schedule='ie_direct'`, `is_subitem=TRUE`, `is_excluded_from_cover=TRUE`, `is_supported=(r_support_oppose=='S')` | **Subitem** — feeds `v_targeted_ies` (Support/Oppose) without double-counting parent Schedule `F` |

### Bitemporal Lineage & Statutory Non-Overlapping Windows
- Each filing is keyed canonically on `(filer_id, election_year, election_type, report_type, filing_abbrev)` with `agency_amendment_id = 'N'` (original) or `'Y'` (amended). When a previously ingested original (`:N`) is later amended (`:Y`), `BulkLineageIndex` automatically supersedes `:N` under the same `logical_report_id` and surfaces the amendment diff.
- Reporting windows (`period_start`, `period_end`) follow NY Election Law § 14-108 non-overlapping statutory windows (`J` Jan Periodic, `K` Jul Periodic, `M` Mar Periodic, `A`/`B` Pre-Primary, `D`/`E` Pre-General, `F` Post-General, `G`/`H`/`I` Special, `L` Off-Cycle) so backdated transaction dates do not trigger false period-overlap conflicts.

---

## 3. Live 100% 2026 Cycle Metrics (`ny_nysboe` on Neon Scale)

- **Committees:** `12,317` (all active NY filers + any recently terminated committee with 2026 filings)
- **Published Versions:** `15,695` (`15,677` `matched`, `18` `unresolved_withheld` overlapping village/state reports)
- **Total Lines:** `1,327,011` (`100%` of 2026 `e9ss-239a` rows)
- **Targeted Independent Expenditures (`v_targeted_ies`, Schedule `R`):** `2,642`
- **Expected Filing Calendar (`expected_filings`):** `27,471` (NY Elec. Law § 14-108 Jan 15 & Jul 15 Periodic deadlines)
- **Reconciliation `our_bug_count`:** **`0`**
- **Ingest Runtime to Neon Scale:** `157.8s` (`2m38s` via chunked `COPY`) + `11.9s` detectors.

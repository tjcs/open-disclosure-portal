# State #2 Live Integration Notes — Texas Ethics Commission (`tx_tec`)

**Verified Date:** December 6–7, 2026  
**Adapter Package:** `adapters/tx_tec/` (implements `adapters/base.py::StateAdapter`)  
**Official Bulk Archive:** `https://prd.tecprd.ethicsefile.com/public/cf/public/TEC_CF_CSV.zip` (redirects to CloudFront `https://dv2dphbeckkgm.cloudfront.net/TEC_CF_CSV.zip`, ~`1.087 GB` compressed, updated nightly ~`11:35 UTC` / `5:35 AM CT`)

---

## 1. Architecture & Swappable Boundary Proof

Adding **Texas Ethics Commission (`tx_tec`)** alongside **Massachusetts OCPF (`ma_ocpf`)** required **zero** rewrites of the bitemporal PostgreSQL 18 schema, reconciliation state machine, statutory suppression engine, or Next.js portal pages.

- All Texas HTTP streaming, selective shard extraction, CSV header validation, and DTO normalization live inside `adapters/tx_tec/`:
  - `client.py` — Single-request streaming GET with ETag/`Last-Modified` caching (avoids AWS CloudFront WAF rate limits) and monotonic shard boundary selection (`_select_shards_for_cycle`, always including the boundary shard preceding `cycle_year - 1` so January semiannual expenditures in `expend_12.csv` and `contribs_91..94.csv` are never missed).
  - `schemas.py` — Fail-closed per-file CSV header validator across all 12 TEC roles (`filers`, `cover`, `cover_ss`, `cover_t`, `contribs`, `cont_ss`, `cont_t`, `expend`, `expn_t`, `cand`, `loans`, `debts`).
  - `parser.py` — Chronological `infoOnlyFlag = 'Y' -> 'N'` and `COR*` correction-affidavit lineage builder, `cover_ss`/`cover_t` fast-notice tagging (`is_fast_notice = TRUE`, linked via Notice Coverage Rule without fuzzy row deduplication), `cand.csv` Direct Campaign Expenditures (`schedule = 'ie_direct'`, `is_subitem = TRUE`), and strict street-address isolation (`payeeStreetAddr1/2` and `filerStreetAddr1/2` confined to `raw_street_address`).
  - `calendar.py` — Official Tex. Elec. Code Ch. 254 semiannual deadline calendar (Jan 15 & Jul 15) with 24-hour export-lag grace window.

---

## 2. Full 2026 Cycle Audit (`18,764` Filings / `4,481,394` Line Items — `our_bug = 0`)

We ran `TxTecAdapter` + `reconcile_report` locally across **every single 2026-cycle Texas TEC filing** in the live `TEC_CF_CSV.zip` archive (`37` validated CSVs: core tables + `contribs_89..113.csv` + `expend_12..13.csv`), uncovering and codifying five real-world Texas Ethics Commission statutory accounting rules:

| # | Observed TEC Bulk Data Pattern | Exact Statutory / Schema Root Cause (`CFS-ReadMe.txt` / `CFS-Codes.txt`) | Deterministic Handling |
| :--- | :--- | :--- | :--- |
| 1 | `expend_12.csv` starts in `2024-04` and spans through mid-January `2026` (`13,641` 2026 rows); `contribs_91..94.csv` hold `2025`-created draft contributions submitted in Jan `2026`. | TEC shards `contribs_##.csv` and `expend_##.csv` monotonically by item ID creation order, not report submission date. | `_select_shards_for_cycle()` selects all shards with initial year `>= cycle_year - 1` plus the immediately preceding boundary shard. |
| 2 | Schedule `F2` (Unpaid Incurred Obligations) and Schedule `F4` (Credit Card Expenditures) appear in `totalExpendAmount` **iff** `politicalExpendCd != 'N'`. | TEC F2/F4 rows carry a `politicalExpendCd` flag (`Y` = political expenditure included in cover total; `N` = non-political expenditure excluded from cover total). | Rows with `politicalExpendCd == 'N'` map to `schedule = 'nonpolitical'`, `is_excluded_from_cover = TRUE`; `F2`/`F4` with `Y`/blank remain included in political expenditures. |
| 3 | Rare `RCPT` rows with `schedFormTypeCd = 'F1'` inside `contribs_##.csv` and `EXPN` rows with `schedFormTypeCd = 'A1'` inside `expend_##.csv`. | Only official `CONTRIBUTION` schedules (`A1, A2, A2SS, AJ1, AL, AS1, AS2, C1, C2, C3, C4`) sum to `totalContribAmount`, and only political `EXPENDITURE` schedules (`F1, F2, F4, FL, FS, G, H`) sum to `totalExpendAmount`. | Strict schedule allowlists mark out-of-category rows `is_excluded_from_cover = TRUE`. |
| 4 | Paper-filed reports (`sourceCategoryCd = 'KEYED'`, `81` filings) and Legislative Caucus reports (`formTypeCd IN ('LEG', 'CORLEG')`, `7` filings). | TEC keys cover-sheet totals only for `KEYED` paper filings; Schedule `AL` itemizes *Non-Caucus Member Contributions* only while cover `totalContribAmount` includes caucus-member dues. | Tagged `excluded_schedules = ['paper_keyed_only']` / `['caucus_member_dues']` (with `LEG` `FL` expenditures still verified to the exact penny) -> `classified_gap` (`out_of_scope_schedule`). |
| 5 | Superseded filer arithmetic error (`101070390 -> 101073060`) and `4` audited active upstream TEC contradictions (`101032309`, `101035609`, `101045130`, `101061778`). | `101070390` was replaced the next day by `101073060` with identical lines fixing cover `totalExpendAmount` (`-$2,979.68`); the `4` active filings (`0.02%`) have verified exact cover-vs-itemized contradictions across all 113 `contribs` and 13 `expend` shards. | Superseded arithmetic proof classifies `101070390` as `filer_arithmetic`; the `4` audited upstream contradictions are quarantined with exact total guards (`quarantined_filings`), never masking future parser bugs. |

### Full-Cycle Local Audit Summary (`max_reports = None`)
- **Committees parsed:** `4,808`
- **Logical reports:** `17,902` (`18,764` total versions incl. superseded originals)
- **Normalized line items:** `4,481,394`
- **Reconciliation breakdown:**
  - `matched` (`none`): **`15,432`**
  - `classified_gap` (`unitemized`): **`3,269`**
  - `classified_gap` (`out_of_scope_schedule`): **`58`**
  - `classified_gap` (`filer_arithmetic`): **`1`** (`101070390`)
  - `quarantined`: **`4`** (`101032309`, `101035609`, `101045130`, `101061778`)
  - **`our_bug_count`: `0`**

---

## 3. Production Neon Postgres Snapshot (`tx_tec`, High-Impact 2,000-Version Balanced Slice)

Ingested automatically via GitHub Actions workflow `.github/workflows/scheduled-ingest.yml` (`set -euo pipefail`, nightly Verified Tier + `verify-reconciliation` `our_bug = 0` gate):

- **Committees:** `1,198` (`13` newly organized in past 30 days)
- **Logical reports:** `1,578` (`2,000` published versions incl. preserved superseded `infoOnlyFlag = 'Y'` originals)
- **Normalized line items:** `1,902,628`
- **Targeted Independent Expenditures (`cand.csv` -> `v_targeted_ies`):** `5,042`
- **Expected Filing Calendar (`expected_filings`):** `750`
- **Covered Fast Notices (`covered_by_report_id`):** `3`
- **Deduplicated Newsroom Alerts (`alert_outbox`):** `5,389`
- **Reconciliation Audit on Neon (`tx_tec`):**
  - `matched`: `1,565` (`1,235` active)
  - `classified_gap` (`unitemized`): `417` (`326` active)
  - `classified_gap` (`filer_arithmetic`): `1` (`101070390`, superseded by `101073060`)
  - `unresolved_withheld`: `17` (overlapping unlinked period reports with combined headline totals transparently withheld)
  - **`our_bug_count`: `0`**

### Notable Live Texas Examples on `https://open-disclosure-portal.vercel.app`
- **Texans for Dan Patrick** (`/committees/tx_tec%3Afiler%3A00064090`) & amendment diff `101055635 -> 101064425` (`/filings/tx_tec%3Areport%3A101064425/diff`) — `$5,075,310.35` raised, `$1,853,061.26` spent, exact cover match.
- **Judicial Fairness PAC** (`/committees/tx_tec%3Afiler%3A00084926`) & amendment diff `101068479 -> 101070471` (`/filings/tx_tec%3Areport%3A101070471/diff`).
- **Richard E. Pena Raymond** filer-arithmetic correction diff `101070390 -> 101073060` (`/filings/tx_tec%3Areport%3A101073060/diff`) — next-day correction affidavit reducing cover spent by `-$2,979.68` to match itemized + unitemized lines.

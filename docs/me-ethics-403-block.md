# Maine Ethics Commission (`me_ethics`) HTTP 403 Access-Gate Block & Kentucky (`ky_kref`) Substitution

**Probe Timestamp:** 2026-12-08T19:22:37Z  
**Client Identity (`User-Agent`):** `OpenDisclosurePortal/3.0 (+https://github.com/open-disclosure-portal; contact=ops@example.org)`  
**Status:** **Paused / Excluded** (substituting Kentucky Registry of Election Finance, `ky_kref`, via `https://secure.kentucky.gov/kref/publicsearch/`)

---

## 1. Live Unauthenticated HTTP GET Probe Results

Polite, unauthenticated HTTP GET requests (strict TLS verification, honest identifying `User-Agent`, zero browser-header spoofing, zero cookie/challenge replay, zero WAF bypass) were issued against the Maine Commission on Governmental Ethics and Election Practices campaign finance disclosure portal and agency homepage:

| Target URL | HTTP Status | Server / Edge Header | Response Summary |
| :--- | :--- | :--- | :--- |
| `https://www.mainecampaignfinancedisclosure.com/public/filings` | **403 Forbidden** | `cloudflare` (`cf-ray: a66e23db0b4d9cb4-EWR`) | Cloudflare Managed Challenge interstitial (`<title>Just a moment...</title>`, 5,546 B HTML loading `challenges.cloudflare.com`) |
| `https://www.maine.gov/ethics/` | **403 Forbidden** | `CloudFront` (`x-cache: Error from cloudfront`, `x-amz-cf-id: phUJeJdRX8Ji0t24XlSgzvDy7w1nZgI5rJcaw18wppKF_as3qb9I-Q==`) | `403 ERROR: The request could not be satisfied. Request blocked.` (919 B HTML) |

Both the Maine Campaign Finance Public Portal (`mainecampaignfinancedisclosure.com`, gated behind Cloudflare interactive bot challenge) and the Maine Ethics Commission website (`maine.gov/ethics/`, blocked at AWS CloudFront edge) reject polite, unauthenticated automated HTTP clients with `HTTP 403 Forbidden`.

---

## 2. Policy Compliance & Substitution Decision

Per Open Disclosure Portal standing operational rules (`AGENTS.md` §3 — *Polite & Sanctioned Access Only*):
- Open Disclosure Portal **never** bypasses Cloudflare, Akamai, CloudFront, Incapsula, CAPTCHA, or authentication gates, and **never** spoofs browser TLS/header fingerprints or replays challenge cookies to circumvent edge protections.
- Consequently, Maine (`me_ethics`) is **not registered** as an active source system until the Maine Ethics Commission provides an unblocked, sanctioned bulk export or open API endpoint for automated public-interest clients.

### Selected Replacement Jurisdiction: Kentucky (`ky_kref`)

Polite, unauthenticated, strictly TLS-verified HTTPS GET requests (`<= 1 req/s`) against the Kentucky Registry of Election Finance (KREF) public search APIs and direct CSV export endpoints (`https://secure.kentucky.gov/kref/publicsearch/`) succeeded cleanly (`HTTP 200`, `text/csv` / `application/json`) across the full 2026 election cycle:

- **Dynamic Election Date Discovery:**
  - `GET /kref/publicsearch/GetAllElectionDates` (`HTTP 200`, JSON) -> 2026 dates: `5/19/2026` (Primary), `11/3/2026` (General)
  - `GET /kref/publicsearch/GetAllIEElectionDates` (`HTTP 200`, JSON) -> 2026 dates: `5/19/2026`, `11/3/2026`

| Endpoint / Snapshot Role | Official KREF CSV Endpoint | Live 2026 Row Count | Role in `ky_kref` |
| :--- | :--- | ---: | :--- |
| `organizations` | `/Home/ExportOrganizationSearch` | 3,391 | Organization directory (PACs, IE-Only Committees, Executive Committees, Campaign Committees) |
| `candidates_2026_05_19` | `/ExportSearch?ElectionDate=05/19/2026 00:00:00&ExemptionStatus=All` | 4,677 | 2026 Primary candidate profiles & active status |
| `candidates_2026_11_03` | `/ExportSearch?ElectionDate=11/03/2026 00:00:00&ExemptionStatus=All` | 5,784 | 2026 General candidate profiles & active status |
| `contributors_2026_05_19` | `/ExportContributors?ElectionDate=05/19/2026 00:00:00&ContributionSearchType=All` | 50,011 | 2026 Primary candidate & campaign committee receipts (34 cols) |
| `contributors_2026_11_03` | `/ExportContributors?ElectionDate=11/03/2026 00:00:00&ContributionSearchType=All` | 27,288 | 2026 General candidate & campaign committee receipts (34 cols) |
| `contributors_org` | `/ExportContributors?MinimalDate=01/01/2026 00:00:00&MaximalDate=12/31/2026 00:00:00&ContributionSearchType=Organization` | 19,562 | 2026 standing PAC, Executive Committee, IE-Only Committee, & Caucus receipts |
| `expenditures_2026_05_19` | `/Export?ElectionDate=05/19/2026 00:00:00` | 28,039 | 2026 Primary disbursements (16 cols) |
| `expenditures_2026_11_03` | `/Export?ElectionDate=11/03/2026 00:00:00` | 14,448 | 2026 General disbursements (16 cols) |
| `expenditures_cal` | `/Export?MinimalDate=01/01/2026 00:00:00&MaximalDate=12/31/2026 00:00:00` | 40,265 | Calendar-year 2026 disbursements capturing standing PAC/organization spending (deduplicated against election exports) |
| `independent_expenditures_2026_05_19` | `/IndependentExpenditureSearch/ExportIndependentExpenditures?ElectionDate=05/19/2026 00:00:00` | 270 | 2026 Primary Support/Oppose Targeted IEs (8 cols -> `v_targeted_ies`) |
| `independent_expenditures_2026_11_03` | `/IndependentExpenditureSearch/ExportIndependentExpenditures?ElectionDate=11/03/2026 00:00:00` | 683 | 2026 General Support/Oppose Targeted IEs (8 cols -> `v_targeted_ies`) |

Kentucky (`ky_kref`) therefore substitutes for HTTP 403-blocked Maine (`me_ethics`) as a 100% full-cycle 2026 jurisdiction covering **3,184** active committees, **7,660** statement versions (`our_bug_count = 0`, `unresolved_count = 0`), **144,668** transaction lines, and **953** first-class Support/Oppose Targeted Independent Expenditures (**$5,762,467.58** total; 766 Supported, 187 Opposed), with strict zero-street-address isolation, discarded spouse personal fields, IE non-double-counting (`EXPEND_IE_DUP`), and `America/New_York` (Eastern Time) statutory KRS 121.180 deadlines.

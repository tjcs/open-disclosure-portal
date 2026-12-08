# Virginia SBE (`va_sbe`) Access-Gate Documentation & Connecticut (`ct_seec`) Substitution

**Probe Timestamp:** 2026-12-07T20:17Z  
**Client Identity (`User-Agent`):** `OpenDisclosurePortal/3.0 (+https://github.com/open-disclosure-portal; contact=ops@example.org)`  
**Status:** **Paused / Excluded** (substituting Connecticut SEEC eCRIS, `ct_seec`, as the 7th new live state)

---

## 1. Live Unauthenticated HTTP GET Probe Results

Polite, unauthenticated HTTP GET requests (zero browser-header spoofing, zero cookie/challenge replay, zero WAF bypass) were issued against the Virginia Department of Elections (SBE) bulk campaign finance CSV endpoints:

| Target URL | HTTP Status | Server Header | Response Summary |
| :--- | :--- | :--- | :--- |
| `https://apps.elections.virginia.gov/SBE_CSV/CF/2026_12/Report.csv` | **403 Forbidden** | `AkamaiGHost` | `Access Denied` (436 B HTML, `errors.edgesuite.net` ref `#18.963ca17.1796674656.13dbaa63`) |
| `https://apps.elections.virginia.gov/SBE_CSV/CF/` | **403 Forbidden** | `AkamaiGHost` | `Access Denied` (406 B HTML, `errors.edgesuite.net` ref `#18.963ca17.1796674658.13dbc2a2`) |

Both the directory index and the monthly `2026_12/Report.csv` export are blocked at the Akamai Edge (`AkamaiGHost` / `errors.edgesuite.net`) for unauthenticated automated HTTP clients.

---

## 2. Policy Compliance & Substitution Decision

Per Open Disclosure Portal standing operational rules (`AGENTS.md` §3 — *Polite & Sanctioned Access Only*):
- Open Disclosure Portal **never** bypasses Akamai, Cloudflare, Incapsula, CAPTCHA, or authentication gates, and **never** spoofs browser TLS/header fingerprints to circumvent edge bot protections.
- Consequently, Virginia (`va_sbe`) is **not registered** as an active source system until Virginia SBE provides an unblocked, sanctioned bulk export or open API endpoint for automated public-interest clients.

### Selected 7th New State: Connecticut (`ct_seec`)
Polite unauthenticated HTTP GET requests against the Connecticut State Elections Enforcement Commission (SEEC) eCRIS bulk export endpoints succeeded cleanly (`HTTP 200`, `Microsoft-IIS/10.0`):
- Catalog page: `https://seec.ct.gov/Portal/eCRIS/CurPreYears` (`HTTP 200`, 80,383 B HTML)
- `https://seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles/Receipts2026ElectionYearCandidateExploratoryCommittees.csv` (`HTTP 200`)
- `https://seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles/Disbursements2026ElectionYearCandidateExploratoryCommittees.csv` (`HTTP 200`)
- `https://seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles/Receipts2026CalendarYearPartyPACCommittees.csv` (`HTTP 200`)
- `https://seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles/Disbursements2026CalendarYearPartyPACCommittees.csv` (`HTTP 200`)

Connecticut (`ct_seec`) therefore serves as the 7th new full-cycle 2026 state in the 12-state production expansion (`ma_ocpf`, `tx_tec`, `wa_pdc`, `ca_calaccess`, `ny_nysboe`, `co_tracer`, `pa_dos`, `il_isbe`, `ga_peachfile`, `ar_sos`, `nm_cfis`, `ct_seec`).

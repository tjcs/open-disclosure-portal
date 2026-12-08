# West Virginia SOS (`wv_sos`) TLS Certificate-Chain Block & Hawaii (`hi_csc`) Substitution

**Probe Timestamp:** 2026-12-08T15:59:39Z  
**Client Identity (`User-Agent`):** `OpenDisclosurePortal/3.0 (+https://github.com/open-disclosure-portal; contact=ops@example.org)`  
**Status:** **Paused / Excluded** (substituting Hawaii Campaign Spending Commission, `hi_csc`, via `https://hicscdata.hawaii.gov`)

---

## 1. Strict-TLS Verification Probe Results

Polite, unauthenticated HTTPS requests using strict certificate verification (`httpx` + `certifi` root store, and Python stdlib `ssl.create_default_context(cafile=certifi.where())`) failed during the TLS handshake against the West Virginia Secretary of State Campaign Finance Reporting System (`cfrs.wvsos.gov`, resolved IP `16.65.172.170`):

| Target URL | Client / Verifier | Outcome | Error Detail |
| :--- | :--- | :--- | :--- |
| `https://cfrs.wvsos.gov/` | `httpx` (`verify=certifi.where()`) | **TLS Handshake Failure** | `httpx.ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1028)` |
| `https://cfrs.wvsos.gov/index.html#/dataDownload` | `httpx` (`verify=certifi.where()`) | **TLS Handshake Failure** | `httpx.ConnectError: [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1028)` |
| `cfrs.wvsos.gov:443` | Python stdlib `ssl` (`certifi`) | **TLS Handshake Failure** | `SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate (_ssl.c:1028)')` |

### Root Cause: Missing Intermediate CA Certificate in Server Chain

Inspecting the TLS handshake chain via `openssl s_client -connect cfrs.wvsos.gov:443 -servername cfrs.wvsos.gov` shows that the server transmits the leaf certificate (`CN=*.wvsos.gov`) **twice** and omits the issuing intermediate CA certificate (`Entrust DV TLS Issuing RSA CA 2`):

```text
depth=0 CN=*.wvsos.gov
verify error:num=20:unable to get local issuer certificate
depth=0 CN=*.wvsos.gov
verify error:num=21:unable to verify the first certificate
---
Certificate chain
 0 s:CN=*.wvsos.gov
   i:C=CA, O=Entrust Limited, CN=Entrust DV TLS Issuing RSA CA 2
   v:NotBefore: Jul 21 00:00:00 2026 GMT; NotAfter: Feb  4 23:59:59 2027 GMT
 1 s:CN=*.wvsos.gov
   i:C=CA, O=Entrust Limited, CN=Entrust DV TLS Issuing RSA CA 2
   v:NotBefore: Jul 21 00:00:00 2026 GMT; NotAfter: Feb  4 23:59:59 2027 GMT
```

While desktop browsers sometimes paper over incomplete server chains via AIA chasing (`http://crt.sectigo.com/EntrustDVTLSIssuingRSACA2.crt`), standard strict TLS clients (Python `ssl`/`httpx`/`certifi`, OpenSSL, cURL) fail closed as required by RFC 5246/8446.

---

## 2. Security Policy Compliance & Substitution Decision

Per Open Disclosure Portal operational security rules (`AGENTS.md` §3 — *Polite & Sanctioned Access Only*):
- Open Disclosure Portal **never** disables TLS certificate verification (`verify=False`) and **never** ships ad-hoc unverified certificate workarounds or AIA hacks to bypass broken upstream TLS chains.
- Consequently, West Virginia (`wv_sos`) is **not registered** as an active source system until the West Virginia Secretary of State serves a complete, standards-compliant TLS certificate chain on `cfrs.wvsos.gov`.

### Selected Replacement Jurisdiction: Hawaii (`hi_csc`)

Polite, unauthenticated, strictly TLS-verified HTTPS GET requests against the Hawaii Campaign Spending Commission (CSC) official Socrata Open Data portal (`https://hicscdata.hawaii.gov`) succeeded cleanly (`HTTP 200`) across all six core 2026 campaign finance datasets (~39,992 total 2026 rows):

| Dataset ID | Official Dataset | 2026 Row Count (`date >= '2026-01-01'`) | Role in `hi_csc` |
| :--- | :--- | ---: | :--- |
| `jexd-xbcg` | Campaign Contributions Received By Hawaii State and County Candidates | 12,743 | Candidate monetary & non-monetary receipts |
| `3maa-4fgr` | Expenditures Made By Hawaii State and County Candidates | 15,510 | Candidate operating expenditures |
| `rajm-32md` | Contributions Received By Hawaii Noncandidate Committees | 7,464 | Noncandidate (PAC / Super PAC / party) receipts |
| `riiu-7d4b` | Expenditures Made By Hawaii Noncandidate Committees | 3,121 | Noncandidate expenditures + Support/Oppose Targeted IEs (`683` IEs in 2026) |
| `yf4f-x3r4` | Loans Received By Hawaii State and County Candidates | 522 | Candidate loans (`loans_cents`, excluded from operating sums) |
| `ue3d-efjr` | Other Receipts For Hawaii State and County Candidates | 632 | Candidate other receipts (interest, refunds, candidate own funds) |

Hawaii (`hi_csc`) therefore replaces West Virginia (`wv_sos`) as a full-cycle 2026 jurisdiction alongside Oregon (`or_orestar`), with strict zero-street-address isolation (isolating `street_address_1`, `street_address_2`, `address_1`, `address_2`, `mapping_address`, and `location_1` strictly in `raw_street_address`), 30-minute Fast Tier `:updated_at` polling, and `Pacific/Honolulu` (HST) statutory deadlines.

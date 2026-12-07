# Agent & Operations Standing Rules — Open Disclosure Portal

## Database Infrastructure (Neon Scale — DO NOT CAP INGESTION!)
- **Plan:** **Neon PostgreSQL 18 Scale** (`flat-recipe-39935046`, `aws-us-east-1` / `iad1`, autoscales smoothly, `max_connections = 450`, storage billed per GB-month with **NO 512 MB free-tier cap**).
- **Standing Policy:** **NEVER** apply artificial `--limit-reports`, row caps, or partial "balanced slices" to save storage or download bandwidth on production ingests. Always ingest **100% full-cycle state datasets** (`MA`, `TX`, `WA`, `CA`, `NY`, and any future states) using chunked `iter_parsed_batches()` + `BulkLineageIndex` + PostgreSQL `COPY`.
- Only use `--limit-reports` for fast local unit/smoke debugging when explicitly requested.

## Strict Operational Guardrails
1. **Reconciliation Invariant:** `our_bug_count = 0` across every published version in every state (verified via `odp.cli verify-reconciliation`). Never blindly mask genuine bugs.
2. **Zero Residential Street Addresses:** Isolate all street addresses strictly in `raw_street_address`; never expose in Layer 4 `v_*` views, `odp_portal_ro`, `search_tsv`, digests, or CSV exports.
3. **Polite & Sanctioned Access Only:** Never bypass Cloudflare/CAPTCHA/auth gates (use `data.ny.gov` official Socrata APIs for NY). On Washington PDC `my.pdc.wa.gov/public/service/reports/{id}/userdata`, obey `robots.txt` (`/public/`), send an honest identifying `User-Agent`, and enforce strict `<= 1 req/s` pacing with disk caching.
4. **Headless Browser Verification Only:** Run Playwright strictly `headless: true` (`chromium-headless-shell`); never open or focus a visible Chrome window during automated checks.

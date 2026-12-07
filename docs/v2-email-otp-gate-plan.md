# v2 Plan: Email One-Time Code (OTP) Access Gate for `disclosure.onconcourse.com`

> **Status:** Deferred to **v2** (design note saved; NOT active in v1 public release).

## 1. Where the Gate Should Go (Preview vs. Email-Gated)

Keep **high-trust preview surfaces public** (for shareable links, SEO, credibility, and legal transparency) while gating **deep drilldowns, bulk exports, and personalized newsroom tools**:

| Route / Feature | Public Preview (No Email) | Unlocked After Email OTP |
| :--- | :--- | :--- |
| `/` (Home Feed & Status Bar) | Full 5-state `StatusBar`, `JurisdictionTabs`, top **10** recent filings preview | Full paginated feed + deep filtering |
| Global Search (`/?q=...`, `/api/search`) | Total match count + top **3–5** preview results, followed by inline OTP prompt | Full search results across all committees, filings, and 11M+ allowlisted lines |
| `/committees/[id]` | **Teaser above the fold:** Committee header, authoritative Cover-Sheet KPIs (Raised, Spent, Cash on Hand, Reconciliation badge, official agency link) | Full filing history table, itemized transactions drilldown, `?as_of=` historical point-in-time queries, CSV export |
| `/filings/[id]/diff` | **Teaser above the fold:** Authoritative Cover-Sheet Delta (v1 vs v2 totals & net change) | Line-by-line added/removed/likely-revised transaction diff table |
| `/api/export` (CSV downloads) | **Gated** (returns `401` / redirects to OTP flow) | Full RFC-4180 allowlisted CSV exports (with WA `RCW 42.56.070(9)` non-commercial acknowledgement checkbox on OTP form) |
| `/watchlist`, `/api/watchlist`, `/digests` | **Gated** (preview banner explaining newsroom tracking & alerts) | Per-user personal watchlists, missing/late & targeted IE tracking, and real email digest delivery |
| `/about/disclosure`, `/corrections`, `/api/health` | **Always 100% public** | Always 100% public (neutrality, statutory exclusions, WA release notice, 60-day sunset, corrections SLA) |

## 2. Authentication Flow (Passwordless Email OTP)

1. **Request Code (`POST /api/auth/request-code`):**
   - User enters email address (plus optional non-commercial/terms acknowledgement).
   - Server generates a cryptographically random 6-digit numeric code (`crypto.randomInt(100000, 999999)`), stores `SHA-256(code + pepper)` with **10-minute expiry**, and enforces per-email & per-IP rate limits (e.g., max 5 codes/hour).
   - Sends transactional email via Resend / Postmark / AWS SES from `noreply@disclosure.onconcourse.com` with the 6-digit code (and optional 1-click magic link fallback).
2. **Verify Code (`POST /api/auth/verify-code`):**
   - Constant-time hash check; max 5 failed attempts per code before invalidation; single-use (`consumed_at = now()`).
   - Upserts `portal_users(email, verified_at, last_seen_at)`, creates a `portal_sessions` row (random 32-byte token hashed in DB, **30-day rolling TTL**), and sets an `HttpOnly; Secure; SameSite=Lax; Path=/` cookie (`odp_session`).
3. **Session Enforcement:**
   - Server Components (`web/src/app/**`) and Route Handlers (`/api/search`, `/api/export`, `/api/watchlist`) call a shared `getCurrentPortalUser()` helper that validates the session cookie.
   - Unauthenticated requests receive preview-capped slices on UI routes and `401` on gated APIs (`/api/export`, `/api/watchlist`).

## 3. Database & Least-Privilege Role Isolation

Preserve strict `odp_portal_ro` isolation — **never** grant write privileges on core disclosure tables or read access on `raw_street_address`:
- Add a dedicated migration (`010_portal_auth_otp.sql`) creating `portal_users`, `email_otp_codes`, and `portal_sessions`, and scoping `watchlist` by `user_id`.
- Create a narrow `odp_auth_rw` role granted `SELECT/INSERT/UPDATE/DELETE` **only** on `portal_users`, `email_otp_codes`, `portal_sessions`, and `watchlist` (while keeping `DATABASE_PORTAL_URL` / `odp_portal_ro` strictly read-only on `v_*` views).

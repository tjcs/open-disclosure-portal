import Link from "next/link";
import type { ReactNode } from "react";

export function SiteShell({ children }: { children: ReactNode }) {
  return (
    <>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>

      <header className="site-header">
        <div className="container header-inner">
          <div className="brand">
            <Link href="/" className="brand-title">
              Open Disclosure Portal
            </Link>
            <span className="brand-subtitle">
              Multi-State Reference Public Disclosure Portal &amp; Newsroom Filing
              Tracker (MA &middot; TX &middot; WA &middot; CA &middot; NY)
            </span>
          </div>

          <nav className="primary-nav" aria-label="Primary navigation">
            <Link href="/">Live Filings &amp; Search</Link>
            <Link href="/watchlist">Newsroom Watchlist</Link>
            <Link href="/digests">Digests</Link>
            <Link href="/corrections">Corrections Log</Link>
            <Link href="/about/disclosure">Disclosure &amp; Scope</Link>
          </nav>
        </div>

        <div className="neutrality-strip">
          <div className="container">
            <strong>Neutral Public Record:</strong> All amounts and
            classifications are displayed strictly{" "}
            <em>as reported by the filer</em> with direct links to official
            agency filings. Residential street addresses are excluded across
            search, views, digests, and CSV exports.
          </div>
        </div>
      </header>

      <main id="main-content" className="main-content" tabIndex={-1}>
        <div className="container">{children}</div>
      </main>

      <footer className="site-footer">
        <div className="container footer-grid">
          <div>
            <strong>Open Disclosure Portal v3.0</strong> — Multi-state neutral
            civic reference interface. Verify primary documents on{" "}
            <a
              href="https://www.ocpf.us"
              target="_blank"
              rel="noopener noreferrer"
            >
              Massachusetts OCPF
            </a>
            ,{" "}
            <a
              href="https://www.ethics.texas.gov/data-reports/campaign-finance/search/"
              target="_blank"
              rel="noopener noreferrer"
            >
              Texas Ethics Commission
            </a>
            ,{" "}
            <a
              href="https://www.pdc.wa.gov/political-disclosure-reporting-data/browse-search-data"
              target="_blank"
              rel="noopener noreferrer"
            >
              Washington PDC
            </a>
            ,{" "}
            <a
              href="https://cal-access.sos.ca.gov/Campaign/"
              target="_blank"
              rel="noopener noreferrer"
            >
              California SOS CAL-ACCESS
            </a>
            , and{" "}
            <a
              href="https://data.ny.gov/d/e9ss-239a"
              target="_blank"
              rel="noopener noreferrer"
            >
              New York NYSBOE Open Data
            </a>
            .
          </div>
          <ul className="footer-links" aria-label="Footer navigation">
            <li>
              <Link href="/about/disclosure">
                Operator &amp; Conflict Disclosure
              </Link>
            </li>
            <li>
              <Link href="/corrections">Public Corrections Log</Link>
            </li>
            <li>
              <Link href="/watchlist">Missing/Late &amp; IEs</Link>
            </li>
          </ul>
        </div>
      </footer>
    </>
  );
}

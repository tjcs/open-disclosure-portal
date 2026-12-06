import Link from "next/link";
import {
  getPortalStatus,
  query,
  type MissingLateFilerRow,
  type NewCommitteeRow,
  type TargetedIeRow,
  type WatchlistFeedRow,
} from "@/lib/db";
import {
  formatCents,
  formatCityStateZip,
  formatCommitteeType,
  formatDate,
  formatReportFamily,
  safeExternalUrl,
} from "@/lib/format";
import { getJurisdiction, normalizeSourceParam } from "@/lib/jurisdictions";
import { StatusBar } from "@/components/StatusBar";
import { JurisdictionTabs } from "@/components/JurisdictionTabs";
import { ReconciliationBadge } from "@/components/ReconciliationBadge";
import { WatchlistButton } from "@/components/WatchlistButton";

export const dynamic = "force-dynamic";

export default async function WatchlistPage({
  searchParams,
}: {
  searchParams: Promise<{ source?: string }>;
}) {
  const sp = await searchParams;
  const selectedSource = normalizeSourceParam(sp.source);
  const sourceWhere = selectedSource ? "WHERE source_system = $1" : "";
  const sourceParams = selectedSource ? [selectedSource] : [];

  const [{ statuses, quarantines }, watchRes, missingRes, newCommRes, ieRes] =
    await Promise.all([
      getPortalStatus(),
      query<WatchlistFeedRow>(
        `SELECT
           watchlist_id, committee_ns_id, watcher_label, notes, added_at,
           committee_name, committee_type, office_sought, city, state, zip_code,
           official_url, latest_version_id, latest_agency_filed_at,
           latest_report_family, raised_cents, spent_cents, cash_on_hand_cents,
           totals_withheld, reconciliation_status, open_missing_late_count,
           source_system, agency_filer_id
         FROM v_watchlist_feed
         ${sourceWhere}
         ORDER BY added_at DESC, committee_name ASC`,
        sourceParams
      ),
      query<MissingLateFilerRow>(
        `SELECT
           expected_id, source_system, committee_ns_id, committee_name,
           committee_type, office_sought, district_name, city, state, zip_code,
           report_family, filing_year, period_start, period_end, due_at,
           export_lag_grace_hours, status, observed_logical_report_id,
           source_note, official_url
         FROM v_missing_late_filers
         ${sourceWhere}
         ORDER BY
           CASE status
             WHEN 'missing_overdue' THEN 0
             WHEN 'filed_late' THEN 1
             WHEN 'upcoming' THEN 2
             ELSE 3
           END,
           due_at DESC
         LIMIT 50`,
        sourceParams
      ),
      query<NewCommitteeRow>(
        `SELECT
           committee_ns_id, source_system, agency_filer_id, name,
           committee_type, office_sought, district_name, party,
           city, state, zip_code, organization_date, first_seen_at, official_url
         FROM v_new_committees
         ${sourceWhere}
         ORDER BY organization_date DESC NULLS LAST, first_seen_at DESC
         LIMIT 50`,
        sourceParams
      ),
      query<TargetedIeRow>(
        `SELECT
           line_id, version_id, logical_report_id, source_system,
           committee_ns_id, committee_name, agency_filing_id, agency_filed_at,
           tx_date, amount_cents, tx_code, participant_name, city, state,
           zip_code, targeted_candidate_ns_id, targeted_candidate_name,
           is_supported, purpose_description, official_url
         FROM v_targeted_ies
         ${sourceWhere}
         ORDER BY tx_date DESC NULLS LAST, amount_cents DESC
         LIMIT 50`,
        sourceParams
      ),
    ]);

  return (
    <div>
      <h1>Newsroom Watchlist &amp; Filing Trackers</h1>

      <JurisdictionTabs basePath="/watchlist" selectedSource={selectedSource} />

      <StatusBar
        statuses={statuses}
        quarantines={quarantines}
        selectedSource={selectedSource}
      />

      <section className="card" aria-label="Watched committees">
        <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
          <h2 style={{ margin: 0 }}>
            Watched Committees ({watchRes.rows.length})
          </h2>
          <span className="small muted">
            Manage watched committees from any committee profile or below
          </span>
        </div>

        <div className="table-scroll">
          <table>
            <caption>
              Newsroom watched committees (figures as reported by the filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">Committee</th>
                <th scope="col">Latest Filing</th>
                <th scope="col" className="num">
                  Raised
                </th>
                <th scope="col" className="num">
                  Spent
                </th>
                <th scope="col" className="num">
                  Cash on Hand
                </th>
                <th scope="col">Reconciliation &amp; Alerts</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {watchRes.rows.length === 0 ? (
                <tr>
                  <td colSpan={7} className="muted">
                    No committees currently on the watchlist. Visit any
                    committee profile and select &ldquo;Watch Committee&rdquo;.
                  </td>
                </tr>
              ) : (
                watchRes.rows.map((w) => {
                  const extUrl = safeExternalUrl(w.official_url);
                  const j = getJurisdiction(w.source_system);
                  return (
                    <tr key={w.watchlist_id}>
                      <td>
                        <span
                          className="badge badge-info"
                          style={{ marginRight: "0.4rem" }}
                        >
                          {j.stateCode}
                        </span>
                        <Link
                          href={`/committees/${encodeURIComponent(
                            w.committee_ns_id
                          )}`}
                        >
                          {w.committee_name}
                        </Link>
                        <div className="small muted">
                          {formatCommitteeType(w.committee_type)} ·{" "}
                          {formatCityStateZip(w.city, w.state, w.zip_code)}
                        </div>
                      </td>
                      <td>
                        {w.latest_report_family
                          ? formatReportFamily(w.latest_report_family)
                          : "—"}
                        <div className="small muted">
                          {formatDate(w.latest_agency_filed_at)}
                        </div>
                      </td>
                      <td className="num">
                        {w.totals_withheld
                          ? "Withheld"
                          : formatCents(w.raised_cents)}
                      </td>
                      <td className="num">
                        {w.totals_withheld
                          ? "Withheld"
                          : formatCents(w.spent_cents)}
                      </td>
                      <td className="num">
                        {w.totals_withheld
                          ? "Withheld"
                          : formatCents(w.cash_on_hand_cents)}
                      </td>
                      <td>
                        <ReconciliationBadge
                          status={w.reconciliation_status}
                          totalsWithheld={w.totals_withheld}
                        />
                        {w.open_missing_late_count > 0 ? (
                          <div className="small" style={{ color: "#92400e", marginTop: "0.25rem" }}>
                            {w.open_missing_late_count} overdue expected filing(s)
                          </div>
                        ) : null}
                      </td>
                      <td>
                        <div className="actions-row">
                          <WatchlistButton
                            committeeNsId={w.committee_ns_id}
                            committeeName={w.committee_name}
                            initialWatched={true}
                          />
                          {extUrl ? (
                            <a
                              href={extUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="small"
                            >
                              {j.agencyShort}
                            </a>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card" aria-label="Missing and late filers">
        <h2>Missing &amp; Late Expected Filings ({missingRes.rows.length})</h2>
        <p className="small muted">
          Compared against official agency deadlines with a{" "}
          <strong>24-hour export-lag grace window</strong> before flagging{" "}
          <code>missing_overdue</code>.
        </p>
        <div className="table-scroll">
          <table>
            <caption>
              Expected filings and missing/late status (as reported against
              official filing deadlines)
            </caption>
            <thead>
              <tr>
                <th scope="col">Committee</th>
                <th scope="col">Expected Report</th>
                <th scope="col">Due At</th>
                <th scope="col">Status</th>
                <th scope="col">Source Note</th>
              </tr>
            </thead>
            <tbody>
              {missingRes.rows.length === 0 ? (
                <tr>
                  <td colSpan={5} className="muted">
                    No missing or overdue expected filings recorded.
                  </td>
                </tr>
              ) : (
                missingRes.rows.map((m) => {
                  const j = getJurisdiction(m.source_system);
                  return (
                  <tr key={m.expected_id}>
                    <td>
                      <span
                        className="badge badge-info"
                        style={{ marginRight: "0.4rem" }}
                      >
                        {j.stateCode}
                      </span>
                      <Link
                        href={`/committees/${encodeURIComponent(
                          m.committee_ns_id
                        )}`}
                      >
                        {m.committee_name}
                      </Link>
                      <div className="small muted">
                        {formatCityStateZip(m.city, m.state, m.zip_code)}
                      </div>
                    </td>
                    <td>
                      {formatReportFamily(m.report_family)} ({m.filing_year})
                    </td>
                    <td>{formatDate(m.due_at)}</td>
                    <td>
                      <span
                        className={
                          m.status === "missing_overdue"
                            ? "badge badge-alert"
                            : m.status === "filed_late"
                            ? "badge badge-warn"
                            : "badge badge-info"
                        }
                      >
                        [{m.status.toUpperCase()}] {m.status.replace(/_/g, " ")}
                      </span>
                    </td>
                    <td className="small">{m.source_note || "—"}</td>
                  </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card" aria-label="New committee registrations">
        <h2>New Committee Registrations (Last 30 Days: {newCommRes.rows.length})</h2>
        <div className="table-scroll">
          <table>
            <caption>
              Newly organized committees in the last 30 days (city, state, ZIP
              only)
            </caption>
            <thead>
              <tr>
                <th scope="col">Committee</th>
                <th scope="col">Type / Office</th>
                <th scope="col">Location</th>
                <th scope="col">Organized Date</th>
                <th scope="col">Official Source</th>
              </tr>
            </thead>
            <tbody>
              {newCommRes.rows.length === 0 ? (
                <tr>
                  <td colSpan={5} className="muted">
                    No newly organized committees in the past 30 days.
                  </td>
                </tr>
              ) : (
                newCommRes.rows.map((c) => {
                  const extUrl = safeExternalUrl(c.official_url);
                  const j = getJurisdiction(c.source_system);
                  return (
                    <tr key={c.committee_ns_id}>
                      <td>
                        <span
                          className="badge badge-info"
                          style={{ marginRight: "0.4rem" }}
                        >
                          {j.stateCode}
                        </span>
                        <Link
                          href={`/committees/${encodeURIComponent(
                            c.committee_ns_id
                          )}`}
                        >
                          {c.name}
                        </Link>
                        <div className="small muted">
                          {j.filerIdPrefix}
                          {c.agency_filer_id}
                        </div>
                      </td>
                      <td>
                        {formatCommitteeType(c.committee_type)}
                        {c.office_sought ? ` · ${c.office_sought}` : ""}
                      </td>
                      <td>{formatCityStateZip(c.city, c.state, c.zip_code)}</td>
                      <td>{formatDate(c.organization_date)}</td>
                      <td>
                        {extUrl ? (
                          <a
                            href={extUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            {j.profileLinkLabel}
                          </a>
                        ) : (
                          "—"
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card" aria-label="Targeted independent expenditures">
        <h2>Targeted Independent Expenditures ({ieRes.rows.length})</h2>
        <div className="table-scroll">
          <table>
            <caption>
              Targeted independent expenditures showing reported Support /
              Oppose position (as reported by the filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Spending Committee</th>
                <th scope="col">Targeted Candidate</th>
                <th scope="col">Reported Position</th>
                <th scope="col" className="num">
                  Amount
                </th>
                <th scope="col">Payee &amp; Purpose</th>
              </tr>
            </thead>
            <tbody>
              {ieRes.rows.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted">
                    No targeted independent expenditures currently recorded.
                  </td>
                </tr>
              ) : (
                ieRes.rows.map((ie) => {
                  const extUrl = safeExternalUrl(ie.official_url);
                  const j = getJurisdiction(ie.source_system);
                  return (
                    <tr key={ie.line_id}>
                      <td>{formatDate(ie.tx_date)}</td>
                      <td>
                        <span
                          className="badge badge-info"
                          style={{ marginRight: "0.4rem" }}
                        >
                          {j.stateCode}
                        </span>
                        <Link
                          href={`/committees/${encodeURIComponent(
                            ie.committee_ns_id
                          )}`}
                        >
                          {ie.committee_name}
                        </Link>
                        {extUrl ? (
                          <div className="small">
                            <a
                              href={extUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                            >
                              Filing #{ie.agency_filing_id}
                            </a>
                          </div>
                        ) : null}
                      </td>
                      <td>
                        {ie.targeted_candidate_ns_id ? (
                          <Link
                            href={`/committees/${encodeURIComponent(
                              ie.targeted_candidate_ns_id
                            )}`}
                          >
                            {ie.targeted_candidate_name ||
                              ie.targeted_candidate_ns_id}
                          </Link>
                        ) : (
                          ie.targeted_candidate_name || "—"
                        )}
                      </td>
                      <td>
                        {ie.is_supported === true ? (
                          <span className="badge badge-info">
                            [SUPPORT] Support
                          </span>
                        ) : ie.is_supported === false ? (
                          <span className="badge badge-neutral">
                            [OPPOSE] Oppose
                          </span>
                        ) : (
                          <span className="badge badge-neutral">
                            [UNSPECIFIED] Not specified
                          </span>
                        )}
                      </td>
                      <td className="num">{formatCents(ie.amount_cents)}</td>
                      <td className="small">
                        <strong>{ie.participant_name}</strong> (
                        {formatCityStateZip(ie.city, ie.state, ie.zip_code)})
                        {ie.purpose_description ? (
                          <div className="muted">{ie.purpose_description}</div>
                        ) : null}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

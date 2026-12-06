import Link from "next/link";
import { notFound } from "next/navigation";
import {
  getPortalStatus,
  query,
  type AllowlistedLineRow,
  type CommitteeProfileRow,
  type ReportRow,
} from "@/lib/db";
import {
  formatCents,
  formatCityStateZip,
  formatCommitteeType,
  formatDate,
  formatDateTime,
  formatReportFamily,
  formatVersionStatus,
  safeExternalUrl,
} from "@/lib/format";
import { getJurisdiction } from "@/lib/jurisdictions";
import { StatusBar } from "@/components/StatusBar";
import { ReconciliationBadge } from "@/components/ReconciliationBadge";
import { WatchlistButton } from "@/components/WatchlistButton";

export const dynamic = "force-dynamic";

export default async function CommitteeProfilePage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ as_of?: string; version?: string }>;
}) {
  const { id } = await params;
  const sp = await searchParams;
  const rawId = decodeURIComponent(id).trim();
  const asOfRaw = (sp.as_of ?? "").trim();
  const selectedVersionId = (sp.version ?? "").trim();

  let asOfIso: string | null = null;
  let asOfError: string | null = null;
  if (asOfRaw) {
    const parsed = new Date(asOfRaw);
    if (Number.isNaN(parsed.getTime())) {
      asOfError = `Invalid as_of timestamp "${asOfRaw}". Showing current active state.`;
    } else {
      asOfIso = parsed.toISOString();
    }
  }

  const profileRes = await query<CommitteeProfileRow>(
    `SELECT
       committee_ns_id, source_system, agency_filer_id, name,
       candidate_first_name, candidate_last_name, account_type_code,
       committee_type, office_sought, district_name, party,
       city, state, zip_code, organization_date, closed_date, is_active,
       official_url, latest_version_id, latest_logical_report_id,
       latest_report_family, latest_period_start, latest_period_end,
       latest_agency_filed_at, raised_cents, spent_cents,
       cash_on_hand_cents, loans_cents, debts_cents,
       totals_withheld, withheld_reason, reconciliation_status,
       reconciliation_gap_cents, reconciliation_gap_class,
       reconciliation_notes, excluded_schedules, report_count
     FROM v_committee_profiles
     WHERE committee_ns_id = $1 OR agency_filer_id = $1
     LIMIT 1`,
    [rawId]
  );

  if (profileRes.rowCount === 0) {
    notFound();
  }

  const profile = profileRes.rows[0];
  const committeeNsId = profile.committee_ns_id;

  const [{ statuses, quarantines }, watchRes, reportsRes] = await Promise.all([
    getPortalStatus(),
    query<{ watchlist_id: number }>(
      `SELECT watchlist_id FROM watchlist WHERE committee_ns_id = $1 LIMIT 1`,
      [committeeNsId]
    ),
    asOfIso
      ? query<ReportRow>(
          `SELECT
             version_id, logical_report_id, source_system, committee_ns_id,
             committee_name, committee_type, office_sought, district_name,
             city, state, zip_code, report_family, agency_report_type_id,
             agency_report_type_desc, is_fast_notice, filing_year,
             period_start, period_end, covered_by_report_id, agency_filing_id,
             agency_amendment_id, previous_agency_filing_id, version_status,
             amendment_reason, first_seen_at, superseded_at, release_id,
             agency_filed_at, tier, is_verified, beginning_balance_cents,
             raised_cents, spent_cents, cash_on_hand_cents, loans_cents,
             debts_cents, inkind_cents, unitemized_raised_cents,
             unitemized_spent_cents, itemized_raised_sum_cents,
             itemized_spent_sum_cents, reconciliation_status,
             reconciliation_gap_cents, reconciliation_gap_class,
             reconciliation_notes, excluded_schedules, totals_withheld,
             withheld_reason, official_url
           FROM v_reports_as_of($1::timestamptz)
           WHERE committee_ns_id = $2
           ORDER BY period_end DESC NULLS LAST, agency_filed_at DESC NULLS LAST, first_seen_at DESC`,
          [asOfIso, committeeNsId]
        )
      : query<ReportRow>(
          `SELECT
             version_id, logical_report_id, source_system, committee_ns_id,
             committee_name, committee_type, office_sought, district_name,
             city, state, zip_code, report_family, agency_report_type_id,
             agency_report_type_desc, is_fast_notice, filing_year,
             period_start, period_end, covered_by_report_id, agency_filing_id,
             agency_amendment_id, previous_agency_filing_id, version_status,
             amendment_reason, first_seen_at, superseded_at, release_id,
             agency_filed_at, tier, is_verified, beginning_balance_cents,
             raised_cents, spent_cents, cash_on_hand_cents, loans_cents,
             debts_cents, inkind_cents, unitemized_raised_cents,
             unitemized_spent_cents, itemized_raised_sum_cents,
             itemized_spent_sum_cents, reconciliation_status,
             reconciliation_gap_cents, reconciliation_gap_class,
             reconciliation_notes, excluded_schedules, totals_withheld,
             withheld_reason, official_url
           FROM v_current_reports
           WHERE committee_ns_id = $1
           ORDER BY is_fast_notice ASC, period_end DESC NULLS LAST, agency_filed_at DESC NULLS LAST, first_seen_at DESC`,
          [committeeNsId]
        ),
  ]);

  const reports = reportsRes.rows;
  const activeReport =
    (selectedVersionId
      ? reports.find((r) => r.version_id === selectedVersionId)
      : undefined) ??
    reports.find((r) => !r.is_fast_notice) ??
    reports[0] ??
    null;

  let lines: AllowlistedLineRow[] = [];
  if (activeReport) {
    const linesRes = asOfIso
      ? await query<AllowlistedLineRow>(
          `SELECT
             line_id, version_id, logical_report_id, committee_ns_id,
             agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
             tx_date, amount_cents, direction, is_subitem, participant_role,
             entity_kind, participant_name, participant_ns_committee_id,
             targeted_candidate_ns_id, targeted_candidate_name, is_supported,
             reported_employer, reported_occupation, city, state, zip_code,
             purpose_description, tender_type, row_fingerprint
           FROM v_lines_as_of($1::timestamptz)
           WHERE version_id = $2
           ORDER BY tx_date DESC NULLS LAST, line_id ASC
           LIMIT 500`,
          [asOfIso, activeReport.version_id]
        )
      : await query<AllowlistedLineRow>(
          `SELECT
             line_id, version_id, logical_report_id, committee_ns_id,
             agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
             tx_date, amount_cents, direction, is_subitem, participant_role,
             entity_kind, participant_name, participant_ns_committee_id,
             targeted_candidate_ns_id, targeted_candidate_name, is_supported,
             reported_employer, reported_occupation, city, state, zip_code,
             purpose_description, tender_type, row_fingerprint
           FROM v_allowlisted_lines
           WHERE version_id = $1
           ORDER BY tx_date DESC NULLS LAST, line_id ASC
           LIMIT 500`,
          [activeReport.version_id]
        );
    lines = linesRes.rows;
  }

  const anyWithheld =
    Boolean(activeReport?.totals_withheld) ||
    (!asOfIso && profile.totals_withheld) ||
    reports.some((r) => r.totals_withheld);
  const withheldReason =
    activeReport?.withheld_reason ??
    profile.withheld_reason ??
    "Unresolved amendment lineage: conflicting or unlinked reports exist for this filing period.";

  const officialProfileUrl = safeExternalUrl(profile.official_url);
  const officialReportUrl = safeExternalUrl(activeReport?.official_url);
  const jurisdiction = getJurisdiction(profile.source_system);
  const exportHref = activeReport
    ? `/api/export?version_id=${encodeURIComponent(activeReport.version_id)}${
        asOfIso ? `&as_of=${encodeURIComponent(asOfIso)}` : ""
      }`
    : `/api/export?committee_id=${encodeURIComponent(committeeNsId)}${
        asOfIso ? `&as_of=${encodeURIComponent(asOfIso)}` : ""
      }`;

  return (
    <div>
      <p className="small">
        <Link href="/">← Back to Live Filings &amp; Search</Link>
      </p>

      <StatusBar
        statuses={statuses}
        quarantines={quarantines}
        selectedSource={profile.source_system}
      />

      {asOfError && (
        <div className="banner banner-warn" role="alert">
          {asOfError}
        </div>
      )}

      {asOfIso && (
        <div className="banner banner-info" role="status">
          <strong>Historical Point-in-Time View:</strong> Showing non-suppressed
          filings active as of <code>{asOfIso}</code> via{" "}
          <code>v_reports_as_of</code> / <code>v_lines_as_of</code>.{" "}
          <Link href={`/committees/${encodeURIComponent(committeeNsId)}`}>
            Return to current state
          </Link>
        </div>
      )}

      <section className="card" aria-label="Committee header">
        <div className="flex-row">
          <div>
            <h1>
              {profile.name}{" "}
              <span className="badge badge-info" style={{ verticalAlign: "middle" }}>
                {jurisdiction.stateCode} &middot; {jurisdiction.agencyShort}
              </span>
            </h1>
            <p className="small muted" style={{ marginBottom: "0.25rem" }}>
              {formatCommitteeType(profile.committee_type)} ·{" "}
              {jurisdiction.filerIdPrefix}
              {profile.agency_filer_id} ·{" "}
              {formatCityStateZip(profile.city, profile.state, profile.zip_code)}
              {profile.office_sought ? ` · Office: ${profile.office_sought}` : ""}
              {profile.district_name ? ` (${profile.district_name})` : ""}
              {profile.party ? ` · Party: ${profile.party}` : ""}
            </p>
            <p className="small muted" style={{ marginBottom: 0 }}>
              Organized: {formatDate(profile.organization_date)} · Status:{" "}
              {profile.is_active ? "Active" : "Closed"}
              {officialProfileUrl ? (
                <>
                  {" "}
                  ·{" "}
                  <a
                    href={officialProfileUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Official {jurisdiction.agencyShort} Committee Record
                  </a>
                </>
              ) : null}
            </p>
          </div>

          <div className="actions-row">
            <WatchlistButton
              committeeNsId={committeeNsId}
              committeeName={profile.name}
              initialWatched={(watchRes.rowCount ?? 0) > 0}
            />
            <a href={exportHref} className="btn btn-secondary">
              Export Allowlisted CSV
            </a>
          </div>
        </div>

        <form
          method="GET"
          action={`/committees/${encodeURIComponent(committeeNsId)}`}
          className="search-form"
          style={{ marginTop: "1rem", paddingTop: "1rem", borderTop: "1px solid #e2e8f0" }}
        >
          <div className="field-group" style={{ maxWidth: "340px" }}>
            <label htmlFor="as-of-input">
              Point-in-time query (optional ISO timestamp, e.g. 2026-12-06T12:00:00Z)
            </label>
            <input
              id="as-of-input"
              name="as_of"
              type="text"
              className="input"
              defaultValue={asOfRaw}
              placeholder="YYYY-MM-DDTHH:MM:SSZ"
            />
          </div>
          <button type="submit" className="btn btn-secondary">
            Apply As-Of Time
          </button>
        </form>
      </section>

      <section className="card" aria-label="Cover-sheet-first financial summary">
        <div className="flex-row">
          <h2 style={{ margin: 0 }}>
            Cover-Sheet Summary{" "}
            <span className="small muted">(as reported by the filer)</span>
          </h2>
          <ReconciliationBadge
            status={activeReport?.reconciliation_status ?? profile.reconciliation_status}
            gapClass={
              activeReport?.reconciliation_gap_class ??
              profile.reconciliation_gap_class
            }
            gapCents={
              activeReport?.reconciliation_gap_cents ??
              profile.reconciliation_gap_cents
            }
            totalsWithheld={anyWithheld}
          />
        </div>

        {activeReport ? (
          <p className="small muted" style={{ marginTop: "0.5rem" }}>
            Displayed report: <strong>#{activeReport.agency_filing_id}</strong>{" "}
            ({activeReport.agency_report_type_desc} ·{" "}
            {formatReportFamily(activeReport.report_family)}) · Period:{" "}
            {formatDate(activeReport.period_start)} –{" "}
            {formatDate(activeReport.period_end)} · Filed:{" "}
            {formatDateTime(activeReport.agency_filed_at)}
            {officialReportUrl ? (
              <>
                {" "}
                ·{" "}
                <a
                  href={officialReportUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  Official {jurisdiction.agencyShort} Cover Sheet
                </a>
              </>
            ) : null}
          </p>
        ) : (
          <p className="muted" style={{ marginTop: "0.5rem" }}>
            No published reports found for this committee at the selected time.
          </p>
        )}

        {anyWithheld ? (
          <div className="banner banner-alert" role="alert" style={{ marginTop: "0.75rem" }}>
            <strong>Totals Withheld:</strong> {withheldReason} Individual
            official filings remain inspectable below and on{" "}
            {jurisdiction.agencyShort}, but combined headline figures are
            withheld until lineage resolves.
          </div>
        ) : activeReport ? (
          <div className="summary-grid">
            <div className="metric-box">
              <div className="metric-label">Raised</div>
              <div className="metric-value">
                {formatCents(activeReport.raised_cents)}
              </div>
              <div className="metric-note">as reported by the filer</div>
            </div>
            <div className="metric-box">
              <div className="metric-label">Spent</div>
              <div className="metric-value">
                {formatCents(activeReport.spent_cents)}
              </div>
              <div className="metric-note">as reported by the filer</div>
            </div>
            <div className="metric-box">
              <div className="metric-label">Cash on Hand</div>
              <div className="metric-value">
                {formatCents(activeReport.cash_on_hand_cents)}
              </div>
              <div className="metric-note">as reported by the filer</div>
            </div>
            <div className="metric-box">
              <div className="metric-label">Loans</div>
              <div className="metric-value">
                {formatCents(activeReport.loans_cents)}
              </div>
              <div className="metric-note">as reported by the filer</div>
            </div>
            <div className="metric-box">
              <div className="metric-label">Debts / Liabilities</div>
              <div className="metric-value">
                {formatCents(activeReport.debts_cents)}
              </div>
              <div className="metric-note">as reported by the filer</div>
            </div>
          </div>
        ) : null}

        {activeReport?.reconciliation_notes && (
          <p className="small muted" style={{ marginBottom: 0 }}>
            <strong>Reconciliation Notes:</strong>{" "}
            {activeReport.reconciliation_notes}
          </p>
        )}
      </section>

      <section className="card" aria-label="Committee filings history">
        <h2>Active Filings &amp; Notices ({reports.length})</h2>
        <div className="table-scroll">
          <table>
            <caption>
              Filings for {profile.name} (as reported by the filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">Filing ID</th>
                <th scope="col">Type &amp; Period</th>
                <th scope="col">Filed</th>
                <th scope="col" className="num">
                  Raised
                </th>
                <th scope="col" className="num">
                  Spent
                </th>
                <th scope="col" className="num">
                  Cash on Hand
                </th>
                <th scope="col">Reconciliation</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {reports.map((r) => {
                const extUrl = safeExternalUrl(r.official_url);
                return (
                  <tr key={r.version_id}>
                    <td>
                      <strong>#{r.agency_filing_id}</strong>
                      <div className="small muted">
                        {formatVersionStatus(r.version_status)}
                      </div>
                      {r.previous_agency_filing_id ? (
                        <div className="small muted">
                          Amends #{r.previous_agency_filing_id}
                        </div>
                      ) : null}
                    </td>
                    <td>
                      {r.agency_report_type_desc}
                      <div className="small muted">
                        {formatDate(r.period_start)} – {formatDate(r.period_end)}
                      </div>
                      {r.covered_by_report_id ? (
                        <div className="small muted">
                          Notice covered by{" "}
                          <code>{r.covered_by_report_id}</code>
                        </div>
                      ) : null}
                    </td>
                    <td>{formatDate(r.agency_filed_at)}</td>
                    <td className="num">
                      {r.totals_withheld ? "Withheld" : formatCents(r.raised_cents)}
                    </td>
                    <td className="num">
                      {r.totals_withheld ? "Withheld" : formatCents(r.spent_cents)}
                    </td>
                    <td className="num">
                      {r.totals_withheld
                        ? "Withheld"
                        : formatCents(r.cash_on_hand_cents)}
                    </td>
                    <td>
                      <ReconciliationBadge
                        status={r.reconciliation_status}
                        gapClass={r.reconciliation_gap_class}
                        gapCents={r.reconciliation_gap_cents}
                        totalsWithheld={r.totals_withheld}
                      />
                    </td>
                    <td>
                      <div className="actions-row small">
                        <Link
                          href={`/committees/${encodeURIComponent(
                            committeeNsId
                          )}?version=${encodeURIComponent(r.version_id)}${
                            asOfIso ? `&as_of=${encodeURIComponent(asOfIso)}` : ""
                          }`}
                        >
                          Inspect Items
                        </Link>
                        <Link
                          href={`/filings/${encodeURIComponent(
                            r.version_id
                          )}/diff${
                            asOfIso ? `?as_of=${encodeURIComponent(asOfIso)}` : ""
                          }`}
                        >
                          {r.previous_agency_filing_id
                            ? "Amendment Diff"
                            : "Version Diff"}
                        </Link>
                        {extUrl ? (
                          <a
                            href={extUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                          >
                            {jurisdiction.agencyShort}
                          </a>
                        ) : null}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card" aria-label="Allowlisted itemized transactions">
        <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
          <h2 style={{ margin: 0 }}>
            Itemized Drill-Down{" "}
            {activeReport ? `(Filing #${activeReport.agency_filing_id})` : ""}
          </h2>
          <span className="small muted">
            Allowlisted fields only: city, state, and ZIP (street addresses
            excluded)
          </span>
        </div>

        <div className="table-scroll">
          <table>
            <caption>
              Allowlisted itemized transactions for{" "}
              {activeReport ? `filing #${activeReport.agency_filing_id}` : profile.name}{" "}
              (city, state, ZIP only; as reported by the filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">Date</th>
                <th scope="col">Participant</th>
                <th scope="col">Role &amp; Schedule</th>
                <th scope="col">City / State / ZIP</th>
                <th scope="col" className="num">
                  Amount
                </th>
                <th scope="col">Purpose / Employer</th>
              </tr>
            </thead>
            <tbody>
              {lines.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted">
                    No allowlisted itemized lines available for this report (or
                    schedule is pending verification / quarantined).
                  </td>
                </tr>
              ) : (
                lines.map((l) => (
                  <tr key={l.line_id}>
                    <td>{formatDate(l.tx_date)}</td>
                    <td>
                      <strong>{l.participant_name}</strong>
                      {l.targeted_candidate_name ? (
                        <div className="small muted">
                          Target: {l.targeted_candidate_name}{" "}
                          {l.is_supported === true
                            ? "(Support)"
                            : l.is_supported === false
                            ? "(Oppose)"
                            : ""}
                        </div>
                      ) : null}
                    </td>
                    <td>
                      {l.participant_role} · {l.schedule}
                      <div className="small muted">
                        {l.tx_code} ({l.tx_code_desc})
                      </div>
                    </td>
                    <td>{formatCityStateZip(l.city, l.state, l.zip_code)}</td>
                    <td className="num">{formatCents(l.amount_cents)}</td>
                    <td className="small">
                      {l.purpose_description || "—"}
                      {l.reported_employer ? (
                        <div className="muted">
                          Employer: {l.reported_employer}
                          {l.reported_occupation
                            ? ` (${l.reported_occupation})`
                            : ""}
                        </div>
                      ) : null}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

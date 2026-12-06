import Link from "next/link";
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
  formatReportFamily,
  formatVersionStatus,
  safeExternalUrl,
} from "@/lib/format";
import { getJurisdiction, normalizeSourceParam } from "@/lib/jurisdictions";
import { StatusBar } from "@/components/StatusBar";
import { SearchBar } from "@/components/SearchBar";
import { JurisdictionTabs } from "@/components/JurisdictionTabs";
import { ReconciliationBadge } from "@/components/ReconciliationBadge";

export const dynamic = "force-dynamic";

function escapeLike(input: string): string {
  return input.replace(/[\\%_]/g, "\\$&");
}

const FEED_SELECT_COLS = `
  version_id, logical_report_id, source_system, committee_ns_id,
  committee_name, committee_type, office_sought, district_name,
  city, state, zip_code, report_family, agency_report_type_id,
  agency_report_type_desc, is_fast_notice, filing_year,
  period_start, period_end, covered_by_report_id, agency_filing_id,
  agency_amendment_id, previous_agency_filing_id, version_status,
  amendment_reason, first_seen_at, superseded_at, release_id,
  agency_filed_at, tier, is_verified, raised_cents, spent_cents,
  cash_on_hand_cents, reconciliation_status, reconciliation_gap_cents,
  reconciliation_gap_class, totals_withheld, withheld_reason, official_url
`;

export default async function HomePage({
  searchParams,
}: {
  searchParams: Promise<{ q?: string; source?: string }>;
}) {
  const sp = await searchParams;
  const q = (sp.q ?? "").trim();
  const selectedSource = normalizeSourceParam(sp.source);
  const { statuses, quarantines } = await getPortalStatus();

  let matchedCommittees: CommitteeProfileRow[] = [];
  let matchedReports: ReportRow[] = [];
  let matchedLines: AllowlistedLineRow[] = [];

  if (q) {
    const pattern = `%${escapeLike(q)}%`;
    const sourceFilter = selectedSource ? "AND source_system = $3" : "";
    const params = selectedSource ? [q, pattern, selectedSource] : [q, pattern];

    const [cRes, rRes, lRes] = await Promise.all([
      query<CommitteeProfileRow>(
        `SELECT
           committee_ns_id, source_system, agency_filer_id, name,
           candidate_first_name, candidate_last_name, committee_type,
           office_sought, district_name, party, city, state, zip_code,
           official_url, latest_version_id, latest_agency_filed_at,
           raised_cents, spent_cents, cash_on_hand_cents,
           totals_withheld, reconciliation_status, reconciliation_gap_class,
           reconciliation_gap_cents, report_count,
           similarity(name, $1) AS score
         FROM v_committee_profiles
         WHERE (
              name ILIKE $2 ESCAPE '\\'
           OR coalesce(candidate_first_name, '') || ' ' || coalesce(candidate_last_name, '') ILIKE $2 ESCAPE '\\'
           OR coalesce(office_sought, '') ILIKE $2 ESCAPE '\\'
           OR coalesce(city, '') ILIKE $2 ESCAPE '\\'
           OR agency_filer_id ILIKE $2 ESCAPE '\\'
           OR committee_ns_id ILIKE $2 ESCAPE '\\'
           OR similarity(name, $1) > 0.2
           OR to_tsvector(
                'english',
                coalesce(name, '') || ' ' ||
                coalesce(candidate_first_name, '') || ' ' ||
                coalesce(candidate_last_name, '') || ' ' ||
                coalesce(office_sought, '') || ' ' ||
                coalesce(district_name, '') || ' ' ||
                coalesce(city, '') || ' ' ||
                coalesce(agency_filer_id, '')
              ) @@ plainto_tsquery('english', $1)
         )
         ${sourceFilter}
         ORDER BY score DESC, latest_agency_filed_at DESC NULLS LAST, name ASC
         LIMIT 25`,
        params
      ),
      query<ReportRow>(
        `SELECT ${FEED_SELECT_COLS}
         FROM v_current_reports
         WHERE (
              agency_filing_id ILIKE $2 ESCAPE '\\'
           OR version_id ILIKE $2 ESCAPE '\\'
           OR committee_name ILIKE $2 ESCAPE '\\'
           OR coalesce(agency_report_type_desc, '') ILIKE $2 ESCAPE '\\'
           OR similarity(committee_name, $1) > 0.25
         )
         ${sourceFilter}
         ORDER BY agency_filed_at DESC NULLS LAST, first_seen_at DESC
         LIMIT 25`,
        params
      ),
      query<AllowlistedLineRow>(
        `SELECT
           line_id, version_id, logical_report_id, committee_ns_id,
           agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
           tx_date, amount_cents, direction, is_subitem, participant_role,
           entity_kind, participant_name, participant_ns_committee_id,
           targeted_candidate_ns_id, targeted_candidate_name, is_supported,
           reported_employer, reported_occupation, city, state, zip_code,
           purpose_description, tender_type, row_fingerprint, source_system
         FROM v_allowlisted_lines
         WHERE (
              participant_name ILIKE $2 ESCAPE '\\'
           OR coalesce(targeted_candidate_name, '') ILIKE $2 ESCAPE '\\'
           OR coalesce(reported_employer, '') ILIKE $2 ESCAPE '\\'
           OR coalesce(city, '') ILIKE $2 ESCAPE '\\'
           OR similarity(participant_name, $1) > 0.3
           OR to_tsvector(
                'english',
                coalesce(participant_name, '') || ' ' ||
                coalesce(targeted_candidate_name, '') || ' ' ||
                coalesce(reported_employer, '') || ' ' ||
                coalesce(city, '') || ' ' ||
                coalesce(purpose_description, '')
              ) @@ plainto_tsquery('english', $1)
         )
         ${sourceFilter}
         ORDER BY tx_date DESC NULLS LAST, amount_cents DESC
         LIMIT 25`,
        params
      ),
    ]);

    matchedCommittees = cRes.rows;
    matchedReports = rRes.rows;
    matchedLines = lRes.rows;
  }

  // Balanced multi-state feed: when viewing All States with >1 active jurisdiction,
  // take up to 25 latest filings per state and sort chronologically so both MA and TX appear cleanly.
  let feedRows: ReportRow[] = [];
  if (selectedSource) {
    const feedRes = await query<ReportRow>(
      `SELECT ${FEED_SELECT_COLS}
       FROM v_current_reports
       WHERE source_system = $1
       ORDER BY agency_filed_at DESC NULLS LAST, first_seen_at DESC
       LIMIT 50`,
      [selectedSource]
    );
    feedRows = feedRes.rows;
  } else if (statuses.length > 1) {
    const perState = await Promise.all(
      statuses.map((st) =>
        query<ReportRow>(
          `SELECT ${FEED_SELECT_COLS}
           FROM v_current_reports
           WHERE source_system = $1
           ORDER BY agency_filed_at DESC NULLS LAST, first_seen_at DESC
           LIMIT 25`,
          [st.source_system]
        )
      )
    );
    feedRows = perState
      .flatMap((res) => res.rows)
      .sort((a, b) => {
        const ta = a.agency_filed_at ? new Date(a.agency_filed_at).getTime() : 0;
        const tb = b.agency_filed_at ? new Date(b.agency_filed_at).getTime() : 0;
        return tb - ta;
      })
      .slice(0, 50);
  } else {
    const feedRes = await query<ReportRow>(
      `SELECT ${FEED_SELECT_COLS}
       FROM v_current_reports
       ORDER BY agency_filed_at DESC NULLS LAST, first_seen_at DESC
       LIMIT 50`
    );
    feedRows = feedRes.rows;
  }

  const activeJurisdiction = selectedSource ? getJurisdiction(selectedSource) : null;

  return (
    <div>
      <h1>
        {activeJurisdiction
          ? `${activeJurisdiction.stateName} (${activeJurisdiction.agencyShort}) Campaign Finance Disclosure Feed & Search`
          : "Multi-State Campaign Finance Disclosure Feed & Search"}
      </h1>

      <JurisdictionTabs
        basePath="/"
        selectedSource={selectedSource}
        extraParams={q ? { q } : {}}
      />

      <StatusBar
        statuses={statuses}
        quarantines={quarantines}
        selectedSource={selectedSource}
      />

      <section className="card" aria-label="Global disclosure search">
        <SearchBar initialQuery={q} initialSource={selectedSource} />
        {q && (
          <p className="small muted" style={{ marginTop: "0.75rem", marginBottom: 0 }}>
            Showing results for <strong>&ldquo;{q}&rdquo;</strong>
            {activeJurisdiction ? ` in ${activeJurisdiction.stateName}` : " across all states"} —{" "}
            {matchedCommittees.length} committee(s), {matchedReports.length}{" "}
            filing(s), {matchedLines.length} allowlisted participant line(s).{" "}
            <Link href={selectedSource ? `/?source=${selectedSource}` : "/"}>
              Clear search
            </Link>
          </p>
        )}
      </section>

      {q && (
        <section aria-label="Search results">
          {matchedCommittees.length > 0 && (
            <div className="card">
              <h2>Matching Committees ({matchedCommittees.length})</h2>
              <div className="table-scroll">
                <table>
                  <caption>
                    Committees matching &ldquo;{q}&rdquo; (city, state, ZIP
                    only; figures as reported by the filer)
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">State</th>
                      <th scope="col">Committee</th>
                      <th scope="col">Type / Office</th>
                      <th scope="col">Location</th>
                      <th scope="col" className="num">
                        Latest Raised
                      </th>
                      <th scope="col" className="num">
                        Latest Spent
                      </th>
                      <th scope="col">Reconciliation</th>
                      <th scope="col">Official Source</th>
                    </tr>
                  </thead>
                  <tbody>
                    {matchedCommittees.map((c) => {
                      const extUrl = safeExternalUrl(c.official_url);
                      const j = getJurisdiction(c.source_system);
                      return (
                        <tr key={c.committee_ns_id}>
                          <td>
                            <span className="badge badge-info">
                              {j.stateCode}
                            </span>
                          </td>
                          <td>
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
                            {c.office_sought ? (
                              <div className="small muted">
                                {c.office_sought}
                              </div>
                            ) : null}
                          </td>
                          <td>
                            {formatCityStateZip(c.city, c.state, c.zip_code)}
                          </td>
                          <td className="num">
                            {c.totals_withheld
                              ? "Withheld"
                              : formatCents(c.raised_cents)}
                          </td>
                          <td className="num">
                            {c.totals_withheld
                              ? "Withheld"
                              : formatCents(c.spent_cents)}
                          </td>
                          <td>
                            <ReconciliationBadge
                              status={c.reconciliation_status}
                              gapClass={c.reconciliation_gap_class}
                              gapCents={c.reconciliation_gap_cents}
                              totalsWithheld={c.totals_withheld}
                            />
                          </td>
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
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {matchedReports.length > 0 && (
            <div className="card">
              <h2>Matching Filings ({matchedReports.length})</h2>
              <div className="table-scroll">
                <table>
                  <caption>
                    Current filings matching &ldquo;{q}&rdquo; (as reported by
                    the filer)
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">State</th>
                      <th scope="col">Filing</th>
                      <th scope="col">Committee</th>
                      <th scope="col">Filed</th>
                      <th scope="col" className="num">
                        Raised
                      </th>
                      <th scope="col" className="num">
                        Spent
                      </th>
                      <th scope="col">Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {matchedReports.map((r) => {
                      const j = getJurisdiction(r.source_system);
                      return (
                        <tr key={r.version_id}>
                          <td>
                            <span className="badge badge-info">
                              {j.stateCode}
                            </span>
                          </td>
                          <td>
                            <Link
                              href={`/filings/${encodeURIComponent(
                                r.version_id
                              )}/diff`}
                            >
                              #{r.agency_filing_id}
                            </Link>
                            <div className="small muted">
                              {r.agency_report_type_desc}
                            </div>
                          </td>
                          <td>
                            <Link
                              href={`/committees/${encodeURIComponent(
                                r.committee_ns_id
                              )}`}
                            >
                              {r.committee_name}
                            </Link>
                          </td>
                          <td>{formatDate(r.agency_filed_at)}</td>
                          <td className="num">
                            {r.totals_withheld
                              ? "Withheld"
                              : formatCents(r.raised_cents)}
                          </td>
                          <td className="num">
                            {r.totals_withheld
                              ? "Withheld"
                              : formatCents(r.spent_cents)}
                          </td>
                          <td>
                            <ReconciliationBadge
                              status={r.reconciliation_status}
                              gapClass={r.reconciliation_gap_class}
                              gapCents={r.reconciliation_gap_cents}
                              totalsWithheld={r.totals_withheld}
                            />
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {matchedLines.length > 0 && (
            <div className="card">
              <h2>Matching Allowlisted Participants ({matchedLines.length})</h2>
              <div className="table-scroll">
                <table>
                  <caption>
                    Allowlisted participant records matching &ldquo;{q}&rdquo;
                    (city, state, ZIP only — residential street addresses
                    excluded)
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">State</th>
                      <th scope="col">Participant</th>
                      <th scope="col">Role / Schedule</th>
                      <th scope="col">City / State / ZIP</th>
                      <th scope="col">Date</th>
                      <th scope="col" className="num">
                        Amount
                      </th>
                      <th scope="col">Committee / Filing</th>
                    </tr>
                  </thead>
                  <tbody>
                    {matchedLines.map((l) => {
                      const j = getJurisdiction(l.source_system);
                      return (
                        <tr key={l.line_id}>
                          <td>
                            <span className="badge badge-info">
                              {j.stateCode}
                            </span>
                          </td>
                          <td>
                            <strong>{l.participant_name}</strong>
                            {l.reported_employer ? (
                              <div className="small muted">
                                Employer: {l.reported_employer}
                              </div>
                            ) : null}
                          </td>
                          <td>
                            {l.participant_role} ({l.schedule})
                          </td>
                          <td>
                            {formatCityStateZip(l.city, l.state, l.zip_code)}
                          </td>
                          <td>{formatDate(l.tx_date)}</td>
                          <td className="num">{formatCents(l.amount_cents)}</td>
                          <td>
                            <Link
                              href={`/committees/${encodeURIComponent(
                                l.committee_ns_id
                              )}`}
                            >
                              Committee Profile
                            </Link>{" "}
                            ·{" "}
                            <Link
                              href={`/filings/${encodeURIComponent(
                                l.version_id
                              )}/diff`}
                            >
                              Filing #{l.agency_filing_id}
                            </Link>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {matchedCommittees.length === 0 &&
            matchedReports.length === 0 &&
            matchedLines.length === 0 && (
              <div className="banner banner-info" role="status">
                No matching committees, filings, or allowlisted participants
                found for &ldquo;{q}&rdquo;.
              </div>
            )}
        </section>
      )}

      <section className="card" aria-label="Coverage exclusions">
        <h2>Coverage Scope &amp; Exclusions (MA OCPF &amp; TX TEC)</h2>
        <p className="small">
          This multi-state reference portal tracks official electronic filings
          from <strong>Massachusetts OCPF</strong> and the{" "}
          <strong>Texas Ethics Commission (TEC)</strong> on one shared
          bitemporal schema. Key boundaries:
        </p>
        <ul className="small" style={{ marginBottom: 0 }}>
          <li>
            <strong>Schedule &amp; Notice Separation:</strong> Fast notices (MA
            deposit/late notices; TX Special Session &amp; Daily Pre-Election
            telegram notices) are linked via <code>covered_by_report_id</code>{" "}
            once a periodic report covers their period and are never merged via
            fuzzy row matching.
          </li>
          <li>
            <strong>Amendment Preservation:</strong> Superseded originals are
            preserved via bitemporal versioning (MA OCPF API backfill; TX TEC{" "}
            <code>infoOnlyFlag=Y</code> and <code>COR*</code> correction
            affidavits) so reporters can inspect exact cover-sheet deltas.
          </li>
          <li>
            <strong>Privacy Allowlist:</strong> Individual residential street
            addresses are never indexed, displayed, or exported (city, state,
            and ZIP only).
          </li>
        </ul>
      </section>

      <section className="card" aria-label="Live filings feed">
        <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
          <h2 style={{ margin: 0 }}>Live Filings Feed</h2>
          <span className="small muted">
            All amounts as reported by the filer · Latest {feedRows.length}{" "}
            active versions
          </span>
        </div>

        <div className="table-scroll">
          <table>
            <caption>
              Live multi-state campaign finance filings feed (amounts as
              reported by the filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">State</th>
                <th scope="col">Filed Date</th>
                <th scope="col">Committee</th>
                <th scope="col">Filing &amp; Period</th>
                <th scope="col" className="num">
                  Raised
                </th>
                <th scope="col" className="num">
                  Spent
                </th>
                <th scope="col" className="num">
                  Cash on Hand
                </th>
                <th scope="col">Reconciliation &amp; Tier</th>
                <th scope="col">Links</th>
              </tr>
            </thead>
            <tbody>
              {feedRows.length === 0 ? (
                <tr>
                  <td colSpan={9} className="muted">
                    No active filings available yet for this selection.
                  </td>
                </tr>
              ) : (
                feedRows.map((r) => {
                  const extUrl = safeExternalUrl(r.official_url);
                  const j = getJurisdiction(r.source_system);
                  return (
                    <tr key={r.version_id}>
                      <td>
                        <span className="badge badge-info">
                          {j.stateCode} &middot; {j.agencyShort}
                        </span>
                      </td>
                      <td>
                        {formatDate(r.agency_filed_at)}
                        <div className="small muted">{r.tier} tier</div>
                      </td>
                      <td>
                        <Link
                          href={`/committees/${encodeURIComponent(
                            r.committee_ns_id
                          )}`}
                        >
                          {r.committee_name}
                        </Link>
                        <div className="small muted">
                          {formatCommitteeType(r.committee_type)} ·{" "}
                          {formatCityStateZip(r.city, r.state, r.zip_code)}
                        </div>
                      </td>
                      <td>
                        <strong>#{r.agency_filing_id}</strong>{" "}
                        <span className="small">
                          ({formatReportFamily(r.report_family)})
                        </span>
                        <div className="small muted">
                          {r.agency_report_type_desc} ·{" "}
                          {formatVersionStatus(r.version_status)}
                        </div>
                        {r.period_start || r.period_end ? (
                          <div className="small muted">
                            {formatDate(r.period_start)} –{" "}
                            {formatDate(r.period_end)}
                          </div>
                        ) : null}
                        {r.covered_by_report_id ? (
                          <div className="small muted">
                            Covered by periodic report{" "}
                            <code>{r.covered_by_report_id}</code>
                          </div>
                        ) : null}
                      </td>
                      <td className="num">
                        {r.totals_withheld
                          ? "Withheld"
                          : formatCents(r.raised_cents)}
                      </td>
                      <td className="num">
                        {r.totals_withheld
                          ? "Withheld"
                          : formatCents(r.spent_cents)}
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
                        <div className="actions-row">
                          <Link
                            href={`/filings/${encodeURIComponent(
                              r.version_id
                            )}/diff`}
                            className="small"
                          >
                            {r.previous_agency_filing_id
                              ? "Amendment Diff"
                              : "Version View"}
                          </Link>
                          {extUrl ? (
                            <a
                              href={extUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="small"
                            >
                              {j.agencyShort} Source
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
    </div>
  );
}

import Link from "next/link";
import { notFound } from "next/navigation";
import {
  getPortalStatus,
  query,
  type AllowlistedLineRow,
  type ReportRow,
} from "@/lib/db";
import {
  diffAllowlistedLines,
  formatCents,
  formatCityStateZip,
  formatDate,
  formatDateTime,
  formatDeltaCents,
  formatReportFamily,
  formatVersionStatus,
  safeExternalUrl,
} from "@/lib/format";
import { getJurisdiction } from "@/lib/jurisdictions";
import { StatusBar } from "@/components/StatusBar";
import { ReconciliationBadge } from "@/components/ReconciliationBadge";

export const dynamic = "force-dynamic";

export default async function FilingDiffPage({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<{ as_of?: string }>;
}) {
  const { id } = await params;
  const sp = await searchParams;
  const rawId = decodeURIComponent(id).trim();
  const asOfRaw = (sp.as_of ?? "").trim();

  let asOfIso: string | null = null;
  let asOfError: string | null = null;
  if (asOfRaw) {
    const parsed = new Date(asOfRaw);
    if (Number.isNaN(parsed.getTime())) {
      asOfError = `Invalid as_of timestamp "${asOfRaw}". Using full version history.`;
    } else {
      asOfIso = parsed.toISOString();
    }
  }

  const targetRes = asOfIso
    ? await query<ReportRow>(
        `SELECT *
         FROM v_reports_as_of($1::timestamptz)
         WHERE version_id = $2 OR agency_filing_id = $2
         ORDER BY first_seen_at DESC
         LIMIT 1`,
        [asOfIso, rawId]
      )
    : await query<ReportRow>(
        `SELECT *
         FROM v_report_versions_history
         WHERE version_id = $1 OR agency_filing_id = $1
         ORDER BY first_seen_at DESC
         LIMIT 1`,
        [rawId]
      );

  if (targetRes.rowCount === 0) {
    notFound();
  }

  const target = targetRes.rows[0];
  const [{ statuses, quarantines }] = await Promise.all([getPortalStatus()]);

  // Find previous version: explicit previous_agency_filing_id first, else prior version on same logical_report_id
  let previous: ReportRow | null = null;
  if (target.previous_agency_filing_id) {
    const prevRes = await query<ReportRow>(
      `SELECT *
       FROM v_report_versions_history
       WHERE source_system = $1
         AND agency_filing_id = $2
         ${asOfIso ? "AND first_seen_at <= $3::timestamptz" : ""}
       ORDER BY first_seen_at DESC
       LIMIT 1`,
      asOfIso
        ? [target.source_system, target.previous_agency_filing_id, asOfIso]
        : [target.source_system, target.previous_agency_filing_id]
    );
    previous = prevRes.rows[0] ?? null;
  }

  if (!previous) {
    const prevLogicalRes = await query<ReportRow>(
      `SELECT *
       FROM v_report_versions_history
       WHERE logical_report_id = $1
         AND version_id <> $2
         AND first_seen_at <= $3::timestamptz
       ORDER BY first_seen_at DESC
       LIMIT 1`,
      [target.logical_report_id, target.version_id, target.first_seen_at]
    );
    previous = prevLogicalRes.rows[0] ?? null;
  }

  const targetLinesRes = asOfIso
    ? await query<AllowlistedLineRow>(
        `SELECT *
         FROM v_lines_as_of($1::timestamptz)
         WHERE version_id = $2
         ORDER BY tx_date DESC NULLS LAST, line_id ASC`,
        [asOfIso, target.version_id]
      )
    : await query<AllowlistedLineRow>(
        `SELECT *
         FROM v_allowlisted_lines_all
         WHERE version_id = $1
         ORDER BY tx_date DESC NULLS LAST, line_id ASC`,
        [target.version_id]
      );

  const prevLinesRes = previous
    ? await query<AllowlistedLineRow>(
        `SELECT *
         FROM v_allowlisted_lines_all
         WHERE version_id = $1
         ORDER BY tx_date DESC NULLS LAST, line_id ASC`,
        [previous.version_id]
      )
    : { rows: [] as AllowlistedLineRow[] };

  const diff = previous
    ? diffAllowlistedLines(prevLinesRes.rows, targetLinesRes.rows)
    : null;

  const isWithheld =
    target.totals_withheld ||
    target.version_status === "unresolved" ||
    Boolean(previous?.totals_withheld);

  const targetUrl = safeExternalUrl(target.official_url);
  const prevUrl = safeExternalUrl(previous?.official_url);
  const jurisdiction = getJurisdiction(target.source_system);

  const coverRows: Array<{
    label: string;
    prev: number | null;
    cur: number | null;
  }> = [
    {
      label: "Beginning Balance (as reported by the filer)",
      prev: previous?.beginning_balance_cents ?? null,
      cur: target.beginning_balance_cents,
    },
    {
      label: "Total Raised (as reported by the filer)",
      prev: previous?.raised_cents ?? null,
      cur: target.raised_cents,
    },
    {
      label: "Total Spent (as reported by the filer)",
      prev: previous?.spent_cents ?? null,
      cur: target.spent_cents,
    },
    {
      label: "Ending Cash on Hand (as reported by the filer)",
      prev: previous?.cash_on_hand_cents ?? null,
      cur: target.cash_on_hand_cents,
    },
    {
      label: "Loans (as reported by the filer)",
      prev: previous?.loans_cents ?? null,
      cur: target.loans_cents,
    },
    {
      label: "Debts / Liabilities (as reported by the filer)",
      prev: previous?.debts_cents ?? null,
      cur: target.debts_cents,
    },
  ];

  return (
    <div>
      <p className="small">
        <Link
          href={`/committees/${encodeURIComponent(target.committee_ns_id)}`}
        >
          ← Back to {target.committee_name}
        </Link>
      </p>

      <StatusBar
        statuses={statuses}
        quarantines={quarantines}
        selectedSource={target.source_system}
      />

      {asOfError && (
        <div className="banner banner-warn" role="alert">
          {asOfError}
        </div>
      )}

      <section className="card" aria-label="Filing diff header">
        <div className="flex-row">
          <div>
            <h1>
              Filing Amendment &amp; Version Diff: #{target.agency_filing_id}{" "}
              <span className="badge badge-info" style={{ verticalAlign: "middle" }}>
                {jurisdiction.stateCode} &middot; {jurisdiction.agencyShort}
              </span>
            </h1>
            <p className="small muted" style={{ marginBottom: "0.25rem" }}>
              Committee:{" "}
              <Link
                href={`/committees/${encodeURIComponent(
                  target.committee_ns_id
                )}`}
              >
                {target.committee_name}
              </Link>{" "}
              · {target.agency_report_type_desc} (
              {formatReportFamily(target.report_family)}) · Period:{" "}
              {formatDate(target.period_start)} – {formatDate(target.period_end)}
            </p>
            <p className="small muted" style={{ marginBottom: 0 }}>
              Status: {formatVersionStatus(target.version_status)} · Filed:{" "}
              {formatDateTime(target.agency_filed_at)}
              {target.amendment_reason
                ? ` · Filer Amendment Reason: "${target.amendment_reason}"`
                : ""}
            </p>
          </div>

          <div className="actions-row">
            <ReconciliationBadge
              status={target.reconciliation_status}
              gapClass={target.reconciliation_gap_class}
              gapCents={target.reconciliation_gap_cents}
              totalsWithheld={target.totals_withheld}
            />
            <a
              href={`/api/export?version_id=${encodeURIComponent(
                target.version_id
              )}`}
              className="btn btn-secondary"
            >
              Export Target CSV
            </a>
          </div>
        </div>

        <form
          method="GET"
          action={`/filings/${encodeURIComponent(target.version_id)}/diff`}
          className="search-form"
          style={{
            marginTop: "1rem",
            paddingTop: "1rem",
            borderTop: "1px solid #e2e8f0",
          }}
        >
          <div className="field-group" style={{ maxWidth: "340px" }}>
            <label htmlFor="diff-as-of">
              Optional as-of timestamp selector (ISO UTC)
            </label>
            <input
              id="diff-as-of"
              name="as_of"
              type="text"
              className="input"
              defaultValue={asOfRaw}
              placeholder="YYYY-MM-DDTHH:MM:SSZ"
            />
          </div>
          <button type="submit" className="btn btn-secondary">
            Apply As-Of
          </button>
          {asOfIso && (
            <Link
              href={`/filings/${encodeURIComponent(target.version_id)}/diff`}
              className="btn btn-secondary"
            >
              Clear As-Of
            </Link>
          )}
        </form>
      </section>

      {isWithheld && (
        <div className="banner banner-alert" role="alert">
          <strong>[WITHHELD] Unresolved Lineage Notice:</strong>{" "}
          {target.withheld_reason ??
            "Conflicting or unlinked reports exist for this filing period."}{" "}
          Cover-sheet headline deltas are withheld to avoid presenting unverified
          combined totals; official agency filings remain linked below for direct
          verification.
        </div>
      )}

      {!previous && target.previous_agency_filing_id && (
        <div className="banner banner-warn" role="status">
          This filing cites prior filing{" "}
          <strong>#{target.previous_agency_filing_id}</strong>, which has not
          yet been backfilled into the local bitemporal store. Showing target
          filing cover sheet and allowlisted line items below.
        </div>
      )}

      <section className="card" aria-label="Authoritative cover-sheet summary delta">
        <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
          <h2 style={{ margin: 0 }}>
            Authoritative Cover-Sheet Summary{" "}
            {previous
              ? `(#${previous.agency_filing_id} → #${target.agency_filing_id})`
              : `(#${target.agency_filing_id})`}
          </h2>
          <div className="actions-row small">
            {prevUrl && previous ? (
              <a href={prevUrl} target="_blank" rel="noopener noreferrer">
                {jurisdiction.agencyShort} Prior (#{previous.agency_filing_id})
              </a>
            ) : null}
            {targetUrl ? (
              <a href={targetUrl} target="_blank" rel="noopener noreferrer">
                {jurisdiction.agencyShort} Target (#{target.agency_filing_id})
              </a>
            ) : null}
          </div>
        </div>

        <div className="table-scroll">
          <table>
            <caption>
              Authoritative cover-sheet summary comparison (as reported by the
              filer)
            </caption>
            <thead>
              <tr>
                <th scope="col">Cover-Sheet Field</th>
                <th scope="col" className="num">
                  {previous
                    ? `Prior (#${previous.agency_filing_id})`
                    : "Prior Version"}
                </th>
                <th scope="col" className="num">
                  Target (#{target.agency_filing_id})
                </th>
                <th scope="col" className="num">
                  Net Change
                </th>
              </tr>
            </thead>
            <tbody>
              {coverRows.map((row) => {
                const delta =
                  !isWithheld &&
                  previous &&
                  row.prev !== null &&
                  row.cur !== null
                    ? row.cur - row.prev
                    : null;
                return (
                  <tr key={row.label}>
                    <td>{row.label}</td>
                    <td className="num">
                      {!previous
                        ? "—"
                        : isWithheld
                        ? "Withheld"
                        : formatCents(row.prev)}
                    </td>
                    <td className="num">
                      {isWithheld ? "Withheld" : formatCents(row.cur)}
                    </td>
                    <td className="num">
                      {!previous
                        ? "—"
                        : isWithheld
                        ? "Withheld"
                        : formatDeltaCents(delta)}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </section>

      {diff ? (
        <>
          <section className="card" aria-label="Itemized diff summary">
            <h2>Itemized Line Comparison Summary</h2>
            <p className="small muted" style={{ marginBottom: 0 }}>
              Matched unchanged lines (by deterministic content fingerprint):{" "}
              <strong>{diff.unchangedCount}</strong> · Likely-revised heuristic
              pairs: <strong>{diff.heuristicPairs.length}</strong> · Added:{" "}
              <strong>{diff.added.length}</strong> · Removed:{" "}
              <strong>{diff.removed.length}</strong>
            </p>
          </section>

          {diff.heuristicPairs.length > 0 && (
            <section className="card" aria-label="Heuristic likely-revised pairings">
              <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
                <h2 style={{ margin: 0 }}>Likely-Revised Line Items</h2>
                <span className="badge badge-warn">
                  Heuristic Pairing (row IDs regenerated on full-replacement
                  amendment)
                </span>
              </div>
              <div className="table-scroll">
                <table>
                  <caption>
                    Heuristic Pairing (row IDs regenerated on full-replacement
                    amendment) — allowlisted fields only
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col">Schedule</th>
                      <th scope="col">Participant</th>
                      <th scope="col">Prior Record</th>
                      <th scope="col">Updated Record</th>
                      <th scope="col">Pairing Basis</th>
                    </tr>
                  </thead>
                  <tbody>
                    {diff.heuristicPairs.map((pair, idx) => (
                      <tr
                        key={`${pair.previous.line_id}-${pair.current.line_id}-${idx}`}
                      >
                        <td>{pair.current.schedule}</td>
                        <td>
                          <strong>{pair.current.participant_name}</strong>
                          <div className="small muted">
                            {formatCityStateZip(
                              pair.current.city,
                              pair.current.state,
                              pair.current.zip_code
                            )}
                          </div>
                        </td>
                        <td>
                          {formatCents(pair.previous.amount_cents)} ·{" "}
                          {formatDate(pair.previous.tx_date)}
                          <div className="small muted">
                            {pair.previous.purpose_description || "—"}
                          </div>
                        </td>
                        <td>
                          {formatCents(pair.current.amount_cents)} ·{" "}
                          {formatDate(pair.current.tx_date)}
                          <div className="small muted">
                            {pair.current.purpose_description || "—"}
                          </div>
                        </td>
                        <td className="small">{pair.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <section className="card" aria-label="Added itemized lines">
            <h2>Added Itemized Lines ({diff.added.length})</h2>
            <div className="table-scroll">
              <table>
                <caption>
                  Added itemized records in #{target.agency_filing_id} (city,
                  state, ZIP only)
                </caption>
                <thead>
                  <tr>
                    <th scope="col">Schedule</th>
                    <th scope="col">Date</th>
                    <th scope="col">Participant</th>
                    <th scope="col">City / State / ZIP</th>
                    <th scope="col" className="num">
                      Amount
                    </th>
                    <th scope="col">Purpose</th>
                  </tr>
                </thead>
                <tbody>
                  {diff.added.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="muted">
                        No newly added itemized lines.
                      </td>
                    </tr>
                  ) : (
                    diff.added.map((l) => (
                      <tr key={l.line_id}>
                        <td>{l.schedule}</td>
                        <td>{formatDate(l.tx_date)}</td>
                        <td>{l.participant_name}</td>
                        <td>{formatCityStateZip(l.city, l.state, l.zip_code)}</td>
                        <td className="num">{formatCents(l.amount_cents)}</td>
                        <td className="small">{l.purpose_description || "—"}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>

          <section className="card" aria-label="Removed itemized lines">
            <h2>Removed Itemized Lines ({diff.removed.length})</h2>
            <div className="table-scroll">
              <table>
                <caption>
                  Removed itemized records from #{previous?.agency_filing_id}{" "}
                  (city, state, ZIP only)
                </caption>
                <thead>
                  <tr>
                    <th scope="col">Schedule</th>
                    <th scope="col">Date</th>
                    <th scope="col">Participant</th>
                    <th scope="col">City / State / ZIP</th>
                    <th scope="col" className="num">
                      Amount
                    </th>
                    <th scope="col">Purpose</th>
                  </tr>
                </thead>
                <tbody>
                  {diff.removed.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="muted">
                        No removed itemized lines.
                      </td>
                    </tr>
                  ) : (
                    diff.removed.map((l) => (
                      <tr key={l.line_id}>
                        <td>{l.schedule}</td>
                        <td>{formatDate(l.tx_date)}</td>
                        <td>{l.participant_name}</td>
                        <td>{formatCityStateZip(l.city, l.state, l.zip_code)}</td>
                        <td className="num">{formatCents(l.amount_cents)}</td>
                        <td className="small">{l.purpose_description || "—"}</td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      ) : (
        <section className="card" aria-label="Target itemized lines">
          <h2>
            Allowlisted Itemized Lines ({targetLinesRes.rows.length})
          </h2>
          <div className="table-scroll">
            <table>
              <caption>
                Itemized lines for filing #{target.agency_filing_id} (city,
                state, ZIP only)
              </caption>
              <thead>
                <tr>
                  <th scope="col">Schedule</th>
                  <th scope="col">Date</th>
                  <th scope="col">Participant</th>
                  <th scope="col">City / State / ZIP</th>
                  <th scope="col" className="num">
                    Amount
                  </th>
                  <th scope="col">Purpose</th>
                </tr>
              </thead>
              <tbody>
                {targetLinesRes.rows.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="muted">
                      No itemized lines available for this version.
                    </td>
                  </tr>
                ) : (
                  targetLinesRes.rows.map((l) => (
                    <tr key={l.line_id}>
                      <td>{l.schedule}</td>
                      <td>{formatDate(l.tx_date)}</td>
                      <td>{l.participant_name}</td>
                      <td>{formatCityStateZip(l.city, l.state, l.zip_code)}</td>
                      <td className="num">{formatCents(l.amount_cents)}</td>
                      <td className="small">{l.purpose_description || "—"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </div>
  );
}

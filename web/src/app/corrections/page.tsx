import Link from "next/link";
import { getPortalStatus, query, type CorrectionLogRow } from "@/lib/db";
import { formatDateTime } from "@/lib/format";
import { StatusBar } from "@/components/StatusBar";

export const dynamic = "force-dynamic";

export default async function CorrectionsPage() {
  const [{ statuses, quarantines }, corrRes] = await Promise.all([
    getPortalStatus(),
    query<CorrectionLogRow>(
      `SELECT
         correction_id, published_at, severity, affected_scope,
         summary, root_cause, resolution, response_sla_hours,
         related_alert_id, status
       FROM v_corrections_log
       ORDER BY published_at DESC, correction_id DESC
       LIMIT 100`
    ),
  ]);

  return (
    <div>
      <h1>Public Corrections Log &amp; Retraction Policy</h1>

      <StatusBar statuses={statuses} quarantines={quarantines} />

      <section className="card" aria-label="Corrections and retraction policy">
        <h2>24-Hour Response SLA &amp; Retraction Procedure</h2>
        <ul>
          <li>
            <strong>Response SLA:</strong> Reported data-pipeline errors,
            parser discrepancies, or statutory redaction requests are triaged and
            logged within <strong>24 hours</strong> (
            <code>response_sla_hours = 24</code>).
          </li>
          <li>
            <strong>Statutory Suppression &amp; Tombstones:</strong> Validated
            redactions (e.g., Address Confidentiality Program or court order)
            immediately suppress records across both current views and historical{" "}
            <code>as_of</code> queries, survive release rollbacks, and append an
            immutable entry to the tombstone audit log.
          </li>
          <li>
            <strong>Material Retractions:</strong> If a published digest or
            filing alert contained a material error caused by ingestion or
            schema drift, a correction notice is logged below and linked to the
            affected alert record.
          </li>
        </ul>
        <p className="small muted" style={{ marginBottom: 0 }}>
          For governance details, see{" "}
          <Link href="/about/disclosure">
            Operator &amp; Conflict Disclosure
          </Link>
          .
        </p>
      </section>

      <section className="card" aria-label="Published corrections log">
        <h2>Corrections Log ({corrRes.rows.length})</h2>
        <div className="table-scroll">
          <table>
            <caption>
              Public Corrections Log documenting parser incidents, schema
              quarantines, and retractions
            </caption>
            <thead>
              <tr>
                <th scope="col">ID &amp; Published</th>
                <th scope="col">Severity &amp; Status</th>
                <th scope="col">Affected Scope</th>
                <th scope="col">Summary</th>
                <th scope="col">Root Cause &amp; Resolution</th>
                <th scope="col" className="num">
                  SLA
                </th>
              </tr>
            </thead>
            <tbody>
              {corrRes.rows.length === 0 ? (
                <tr>
                  <td colSpan={6} className="muted">
                    No corrections or material retractions logged to date.
                  </td>
                </tr>
              ) : (
                corrRes.rows.map((c) => (
                  <tr key={c.correction_id}>
                    <td>
                      <strong>#{c.correction_id}</strong>
                      <div className="small muted">
                        {formatDateTime(c.published_at)}
                      </div>
                    </td>
                    <td>
                      <span
                        className={
                          c.severity === "material_retraction"
                            ? "badge badge-alert"
                            : c.severity === "schema_incident"
                            ? "badge badge-warn"
                            : "badge badge-info"
                        }
                      >
                        [{c.severity.toUpperCase()}] {c.status}
                      </span>
                    </td>
                    <td>{c.affected_scope}</td>
                    <td>{c.summary}</td>
                    <td className="small">
                      <div>
                        <strong>Root cause:</strong> {c.root_cause}
                      </div>
                      <div>
                        <strong>Resolution:</strong> {c.resolution}
                      </div>
                    </td>
                    <td className="num">{c.response_sla_hours}h</td>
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

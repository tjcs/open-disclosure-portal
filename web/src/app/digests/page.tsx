import Link from "next/link";
import { getPortalStatus, query, type DigestPreviewRow } from "@/lib/db";
import { formatDateTime } from "@/lib/format";
import { getJurisdiction, normalizeSourceParam } from "@/lib/jurisdictions";
import { StatusBar } from "@/components/StatusBar";
import { JurisdictionTabs } from "@/components/JurisdictionTabs";
import { DigestPreviewClient } from "@/components/DigestPreviewClient";

export const dynamic = "force-dynamic";

export default async function DigestsPage({
  searchParams,
}: {
  searchParams: Promise<{ source?: string }>;
}) {
  const sp = await searchParams;
  const selectedSource = normalizeSourceParam(sp.source);
  const whereClause = selectedSource ? "WHERE source_system = $1" : "";
  const params = selectedSource ? [selectedSource] : [];

  const [{ statuses, quarantines }, digestsRes] = await Promise.all([
    getPortalStatus(),
    query<DigestPreviewRow>(
      `SELECT
         alert_id, source_system, agency_filing_id, agency_amendment_id,
         content_hash, alert_kind, committee_ns_id, committee_name,
         version_id, subject, body_text, body_html, status, created_at, sent_at
       FROM v_digests_preview
       ${whereClause}
       ORDER BY created_at DESC, alert_id DESC
       LIMIT 50`,
      params
    ),
  ]);

  return (
    <div>
      <h1>Newsroom Filing Digests (Neutral Dry-Run Preview)</h1>

      <JurisdictionTabs basePath="/digests" selectedSource={selectedSource} />

      <StatusBar
        statuses={statuses}
        quarantines={quarantines}
        selectedSource={selectedSource}
      />

      <section className="card" aria-label="Digest generation policy">
        <p className="small" style={{ marginBottom: 0 }}>
          Digests are deduplicated on{" "}
          <code>(agency_filing_id, agency_amendment_id, content_hash)</code>,
          exclude suppressed records and unresolved-lineage filings, omit all
          residential street addresses, and label every dollar figure{" "}
          <em>as reported by the filer</em> with a direct official state agency
          source link.
        </p>
      </section>

      {digestsRes.rows.length === 0 ? (
        <div className="banner banner-info" role="status">
          No pending or previewed digests available yet for this selection.
        </div>
      ) : (
        digestsRes.rows.map((d) => {
          const j = getJurisdiction(d.source_system);
          return (
            <article key={d.alert_id} className="card">
              <div className="flex-row" style={{ marginBottom: "0.75rem" }}>
                <div>
                  <h2 style={{ margin: 0 }}>
                    <span
                      className="badge badge-info"
                      style={{ marginRight: "0.5rem", verticalAlign: "middle" }}
                    >
                      {j.stateCode} &middot; {j.agencyShort}
                    </span>
                    {d.subject}
                  </h2>
                  <p className="small muted" style={{ margin: "0.25rem 0 0" }}>
                    Alert #{d.alert_id} · Kind: <code>{d.alert_kind}</code> ·
                    Status: <code>{d.status}</code> · Created:{" "}
                    {formatDateTime(d.created_at)}
                    {d.committee_ns_id ? (
                      <>
                        {" "}
                        ·{" "}
                        <Link
                          href={`/committees/${encodeURIComponent(
                            d.committee_ns_id
                          )}`}
                        >
                          {d.committee_name || d.committee_ns_id}
                        </Link>
                      </>
                    ) : null}
                    {d.version_id ? (
                      <>
                        {" "}
                        ·{" "}
                        <Link
                          href={`/filings/${encodeURIComponent(
                            d.version_id
                          )}/diff`}
                        >
                          Inspect Filing Diff
                        </Link>
                      </>
                    ) : null}
                  </p>
                </div>
                <span className="badge badge-info">
                  [{d.status.toUpperCase()}] {d.alert_kind.replace(/_/g, " ")}
                </span>
              </div>

              <DigestPreviewClient
                alertId={d.alert_id}
                subject={d.subject}
                bodyHtml={d.body_html}
                bodyText={d.body_text}
              />
            </article>
          );
        })
      )}
    </div>
  );
}

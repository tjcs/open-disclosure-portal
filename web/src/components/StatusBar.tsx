import type { PortalStatusRow, QuarantineStatusRow } from "@/lib/db";
import { formatDateTime } from "@/lib/format";
import { getJurisdiction } from "@/lib/jurisdictions";

function pickLatestTimestamp(
  values: Array<string | Date | null | undefined>
): Date | null {
  let best: Date | null = null;
  for (const val of values) {
    if (!val) continue;
    const d = val instanceof Date ? val : new Date(val);
    if (Number.isNaN(d.getTime())) continue;
    if (!best || d.getTime() > best.getTime()) {
      best = d;
    }
  }
  return best;
}

function renderStatusRow(st: PortalStatusRow, idx: number) {
  const j = getJurisdiction(st.source_system);
  return (
    <dl
      key={st.source_system}
      className="status-metrics"
      style={
        idx > 0
          ? {
              paddingTop: "0.65rem",
              borderTop: "1px solid var(--border-subtle)",
            }
          : undefined
      }
    >
      <div className="status-metric">
        <dt>Source:</dt>
        <dd>
          <span className="badge badge-info">
            {j.stateCode} &middot; {j.agencyShort}
          </span>
        </dd>
      </div>
      <div className="status-metric">
        <dt>Release ID:</dt>
        <dd>
          #{st.release_id} ({st.tier} tier)
        </dd>
      </div>
      <div className="status-metric">
        <dt>Source Data Through:</dt>
        <dd>{formatDateTime(st.source_data_through_at)}</dd>
      </div>
      <div className="status-metric">
        <dt>Last Fetched:</dt>
        <dd>{formatDateTime(st.last_fetched_at)}</dd>
      </div>
      <div className="status-metric">
        <dt>Last Verified:</dt>
        <dd>{formatDateTime(st.verified_at)}</dd>
      </div>
      <div className="status-metric">
        <dt>Active Quarantines:</dt>
        <dd>{st.active_quarantine_count}</dd>
      </div>
    </dl>
  );
}

export function StatusBar({
  statuses,
  quarantines,
  selectedSource = "",
}: {
  statuses: PortalStatusRow[];
  quarantines: QuarantineStatusRow[];
  selectedSource?: string;
}) {
  const visibleStatuses = selectedSource
    ? statuses.filter((s) => s.source_system === selectedSource)
    : statuses;
  const visibleQuarantines = selectedSource
    ? quarantines.filter((q) => q.source_system === selectedSource)
    : quarantines;

  const isAggregateAllStates = !selectedSource && visibleStatuses.length > 1;
  const totalQuarantines = visibleStatuses.reduce(
    (sum, st) => sum + Number(st.active_quarantine_count || 0),
    0
  );
  const latestVerified = pickLatestTimestamp(
    visibleStatuses.map((st) => st.verified_at)
  );
  const latestFetched = pickLatestTimestamp(
    visibleStatuses.map((st) => st.last_fetched_at)
  );

  return (
    <section aria-label="Data freshness and quarantine status">
      <div className="status-bar" role="status" aria-live="polite">
        {visibleStatuses.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            No published release watermark yet for this jurisdiction. Run
            ingestion to populate the portal.
          </p>
        ) : isAggregateAllStates ? (
          <div className="status-aggregate">
            <div className="status-summary-row">
              <span>
                <strong>{visibleStatuses.length} jurisdictions live</strong>
              </span>
              <span aria-hidden="true">&middot;</span>
              <span>
                {totalQuarantines} active quarantine
                {totalQuarantines === 1 ? "" : "s"}
              </span>
              <span aria-hidden="true">&middot;</span>
              <span>Latest verified: {formatDateTime(latestVerified)}</span>
              <span aria-hidden="true">&middot;</span>
              <span>Latest fetched: {formatDateTime(latestFetched)}</span>
            </div>
            <details className="status-details">
              <summary>
                View all {visibleStatuses.length} state watermarks
              </summary>
              <div className="status-details-list">
                {visibleStatuses.map((st, idx) => renderStatusRow(st, idx))}
              </div>
            </details>
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "0.65rem" }}>
            {visibleStatuses.map((st, idx) => renderStatusRow(st, idx))}
          </div>
        )}
      </div>

      {visibleQuarantines.length > 0 && (
        <div className="banner banner-alert" role="alert" aria-live="polite">
          <strong>[QUARANTINE ACTIVE] Partial Schedule Hold:</strong>{" "}
          {visibleQuarantines.length} active quarantine item
          {visibleQuarantines.length === 1 ? "" : "s"} withheld from itemized
          display while unaffected schedules remain live:
          <ul style={{ margin: "0.5rem 0 0", paddingLeft: "1.25rem" }}>
            {visibleQuarantines.map((q) => {
              const j = getJurisdiction(q.source_system);
              return (
                <li key={q.quarantine_id}>
                  <strong>[{j.stateCode} {j.agencyShort}]</strong> Scope:{" "}
                  <code>{q.scope}</code>
                  {q.file_role ? ` (${q.file_role})` : ""}
                  {q.schedule ? ` · schedule=${q.schedule}` : ""}
                  {q.agency_filing_id ? ` · filing=${q.agency_filing_id}` : ""} —{" "}
                  {q.reason}
                  {q.last_good_verified_at
                    ? ` (Last good verified: ${formatDateTime(
                        q.last_good_verified_at
                      )})`
                    : ""}
                </li>
              );
            })}
          </ul>
        </div>
      )}
    </section>
  );
}

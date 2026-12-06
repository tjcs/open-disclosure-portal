import { formatCents } from "@/lib/format";

export function ReconciliationBadge({
  status,
  gapClass,
  gapCents,
  totalsWithheld,
}: {
  status: string | null | undefined;
  gapClass?: string | null;
  gapCents?: number | null;
  totalsWithheld?: boolean;
}) {
  if (totalsWithheld || status === "unresolved_withheld") {
    return (
      <span className="badge badge-alert">
        [WITHHELD] Totals withheld (unresolved lineage)
      </span>
    );
  }

  if (status === "quarantined") {
    return (
      <span className="badge badge-alert">
        [QUARANTINED] Schedule quarantined
      </span>
    );
  }

  if (status === "pending_verification") {
    return (
      <span className="badge badge-info">
        [PENDING] Line-item verification pending
      </span>
    );
  }

  if (status === "matched") {
    return (
      <span className="badge badge-ok">
        [MATCHED] Matched cover sheet
      </span>
    );
  }

  if (status === "classified_gap") {
    const gapAmount =
      gapCents !== null && gapCents !== undefined && gapCents !== 0
        ? ` (${formatCents(Math.abs(gapCents))})`
        : "";

    if (gapClass === "unitemized") {
      return (
        <span className="badge badge-info">
          [GAP: UNITEMIZED] Classified gap: unitemized{gapAmount}
        </span>
      );
    }
    if (gapClass === "out_of_scope_schedule") {
      return (
        <span className="badge badge-info">
          [GAP: SCHEDULE] Classified gap: out-of-scope schedule{gapAmount}
        </span>
      );
    }
    if (gapClass === "filer_arithmetic") {
      return (
        <span className="badge badge-warn">
          [GAP: FILER ARITHMETIC] Classified gap: filer arithmetic{gapAmount}
        </span>
      );
    }
    if (gapClass === "our_bug") {
      return (
        <span className="badge badge-alert">
          [GAP: UNCLASSIFIED] Parser discrepancy flagged{gapAmount}
        </span>
      );
    }
    return (
      <span className="badge badge-warn">
        [GAP] Classified gap{gapAmount}
      </span>
    );
  }

  return (
    <span className="badge badge-neutral">
      [UNKNOWN] Status unavailable
    </span>
  );
}

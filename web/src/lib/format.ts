import type { AllowlistedLineRow } from "./db";

const usdFormatter = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatCents(cents: number | null | undefined): string {
  if (cents === null || cents === undefined || Number.isNaN(cents)) {
    return "Not reported";
  }
  return usdFormatter.format(cents / 100);
}

export function formatDeltaCents(cents: number | null | undefined): string {
  if (cents === null || cents === undefined || Number.isNaN(cents)) {
    return "N/A";
  }
  const sign = cents > 0 ? "+" : cents < 0 ? "-" : "";
  return `${sign}${usdFormatter.format(Math.abs(cents) / 100)}`;
}

export function formatDate(value: string | Date | null | undefined): string {
  if (!value) return "—";
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleDateString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    timeZone: "UTC",
  });
}

export function formatDateTime(
  value: string | Date | null | undefined
): string {
  if (!value) return "Pending";
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    timeZoneName: "short",
  });
}

export function formatCityStateZip(
  city?: string | null,
  state?: string | null,
  zip?: string | null
): string {
  const parts: string[] = [];
  if (city && city.trim()) parts.push(city.trim());
  const stateZip = [state?.trim(), zip?.trim()].filter(Boolean).join(" ");
  if (stateZip) parts.push(stateZip);
  return parts.length > 0 ? parts.join(", ") : "—";
}

export function formatCommitteeType(type: string | null | undefined): string {
  switch (type) {
    case "candidate":
      return "Candidate Committee";
    case "pac":
      return "PAC";
    case "iepac":
      return "Independent Expenditure PAC";
    case "lpc":
      return "Local Party Committee";
    case "bq":
      return "Ballot Question Committee";
    case "segregated":
      return "Segregated Fund";
    case "non_registered":
      return "Non-Registered Filer";
    default:
      return type || "Committee";
  }
}

export function formatReportFamily(family: string | null | undefined): string {
  switch (family) {
    case "year_end":
      return "Year-End Report";
    case "semiannual":
      return "Semiannual Report";
    case "quarterly":
      return "Quarterly Report";
    case "periodic":
      return "Periodic Report";
    case "monthly":
      return "Monthly Report";
    case "runoff":
      return "Runoff Report";
    case "special_session":
      return "Special Session Notice";
    case "unexpended":
      return "Unexpended Contributions Report";
    case "caucus":
      return "Legislative Caucus Report";
    case "pre_primary":
      return "Pre-Primary Report";
    case "pre_election":
      return "Pre-Election Report";
    case "post_election":
      return "Post-Election Report";
    case "deposit_notice":
      return "Deposit Notice";
    case "late_notice":
      return "Late Contribution Notice";
    case "bank_report":
      return "Depository Bank Report";
    case "ie_misc":
      return "Independent Expenditure Report";
    case "dissolution":
      return "Dissolution Report";
    case "subvendor":
      return "Subvendor Report";
    case "segregated_fund":
      return "Segregated Fund Report";
    default:
      return family ? family.replace(/_/g, " ") : "Filing";
  }
}

export function formatVersionStatus(status: string): string {
  switch (status) {
    case "original":
      return "Original Filing";
    case "full_replacement":
      return "Amendment (Full Replacement)";
    case "delta_amendment":
      return "Amendment (Delta)";
    case "withdrawal":
      return "Withdrawal";
    case "unresolved":
      return "Unresolved Lineage (Totals Withheld)";
    default:
      return status;
  }
}

export function safeExternalUrl(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export interface LineDiffResult {
  unchangedCount: number;
  added: AllowlistedLineRow[];
  removed: AllowlistedLineRow[];
  heuristicPairs: Array<{
    previous: AllowlistedLineRow;
    current: AllowlistedLineRow;
    reason: string;
  }>;
}

/**
 * Deterministic multiset diff using `row_fingerprint` (since OCPF regenerates `agency_item_id`
 * on full-replacement amendments), plus heuristic pairing for likely-revised items.
 */
export function diffAllowlistedLines(
  previousLines: AllowlistedLineRow[],
  currentLines: AllowlistedLineRow[]
): LineDiffResult {
  const prevByFp = new Map<string, AllowlistedLineRow[]>();
  for (const row of previousLines) {
    const bucket = prevByFp.get(row.row_fingerprint) ?? [];
    bucket.push(row);
    prevByFp.set(row.row_fingerprint, bucket);
  }

  let unchangedCount = 0;
  const added: AllowlistedLineRow[] = [];

  for (const cur of currentLines) {
    const bucket = prevByFp.get(cur.row_fingerprint);
    if (bucket && bucket.length > 0) {
      bucket.shift();
      unchangedCount += 1;
    } else {
      added.push(cur);
    }
  }

  const removed: AllowlistedLineRow[] = [];
  for (const bucket of prevByFp.values()) {
    removed.push(...bucket);
  }

  // Heuristic pairing across remaining removed & added rows:
  // Match same schedule + participant_name (or same schedule + date + amount_cents)
  const heuristicPairs: LineDiffResult["heuristicPairs"] = [];
  const usedAddedIdx = new Set<number>();
  const usedRemovedIdx = new Set<number>();

  removed.forEach((prevRow, rIdx) => {
    const prevName = prevRow.participant_name.trim().toLowerCase();
    const prevDate = prevRow.tx_date ? String(prevRow.tx_date).slice(0, 10) : "";

    let bestAIdx = -1;
    let bestReason = "";

    for (let aIdx = 0; aIdx < added.length; aIdx++) {
      if (usedAddedIdx.has(aIdx)) continue;
      const curRow = added[aIdx];
      if (curRow.schedule !== prevRow.schedule) continue;

      const curName = curRow.participant_name.trim().toLowerCase();
      const curDate = curRow.tx_date ? String(curRow.tx_date).slice(0, 10) : "";

      if (prevName && curName === prevName && prevDate === curDate) {
        bestAIdx = aIdx;
        bestReason = "Same schedule, participant name, and transaction date";
        break;
      }
      if (prevName && curName === prevName) {
        bestAIdx = aIdx;
        bestReason = "Same schedule and participant name (amount or date updated)";
      } else if (
        bestAIdx === -1 &&
        curRow.amount_cents === prevRow.amount_cents &&
        prevDate !== "" &&
        curDate === prevDate
      ) {
        bestAIdx = aIdx;
        bestReason = "Same schedule, date, and dollar amount (participant text updated)";
      }
    }

    if (bestAIdx !== -1) {
      usedAddedIdx.add(bestAIdx);
      usedRemovedIdx.add(rIdx);
      heuristicPairs.push({
        previous: prevRow,
        current: added[bestAIdx],
        reason: bestReason,
      });
    }
  });

  return {
    unchangedCount,
    added: added.filter((_, idx) => !usedAddedIdx.has(idx)),
    removed: removed.filter((_, idx) => !usedRemovedIdx.has(idx)),
    heuristicPairs,
  };
}

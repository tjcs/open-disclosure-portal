import type { AllowlistedLineRow } from "./db";

const FORMULA_PREFIXES = new Set(["=", "+", "-", "@", "\t", "\r"]);

/**
 * Neutralize spreadsheet formula injection by prefixing risky leading characters with `'`.
 */
export function sanitizeCsvFormula(value: unknown): string {
  if (value === null || value === undefined) return "";
  const str = String(value);
  if (str.length === 0) return "";
  if (FORMULA_PREFIXES.has(str[0])) {
    return `'${str}`;
  }
  return str;
}

/**
 * RFC-4180 field encoder with formula-injection protection.
 */
export function encodeCsvCell(value: unknown): string {
  const safe = sanitizeCsvFormula(value);
  if (
    safe.includes(",") ||
    safe.includes('"') ||
    safe.includes("\n") ||
    safe.includes("\r")
  ) {
    return `"${safe.replace(/"/g, '""')}"`;
  }
  return safe;
}

export const ALLOWLISTED_CSV_HEADERS = [
  "line_id",
  "version_id",
  "logical_report_id",
  "committee_ns_id",
  "agency_filing_id",
  "agency_item_id",
  "schedule",
  "tx_code",
  "tx_code_desc",
  "tx_date",
  "amount_dollars",
  "amount_cents",
  "direction",
  "is_subitem",
  "participant_role",
  "entity_kind",
  "participant_name",
  "participant_ns_committee_id",
  "targeted_candidate_ns_id",
  "targeted_candidate_name",
  "is_supported",
  "reported_employer",
  "reported_occupation",
  "city",
  "state",
  "zip_code",
  "purpose_description",
  "tender_type",
  "row_fingerprint",
] as const;

export function formatCsvLineRow(row: AllowlistedLineRow): string {
  const txDateStr = row.tx_date
    ? row.tx_date instanceof Date
      ? row.tx_date.toISOString().slice(0, 10)
      : String(row.tx_date).slice(0, 10)
    : "";
  const amountDollars = (row.amount_cents / 100).toFixed(2);
  const supportedLabel =
    row.is_supported === null ? "" : row.is_supported ? "support" : "oppose";

  const cells: unknown[] = [
    row.line_id,
    row.version_id,
    row.logical_report_id,
    row.committee_ns_id,
    row.agency_filing_id,
    row.agency_item_id,
    row.schedule,
    row.tx_code,
    row.tx_code_desc,
    txDateStr,
    amountDollars,
    row.amount_cents,
    row.direction,
    row.is_subitem ? "true" : "false",
    row.participant_role,
    row.entity_kind,
    row.participant_name,
    row.participant_ns_committee_id ?? "",
    row.targeted_candidate_ns_id ?? "",
    row.targeted_candidate_name ?? "",
    supportedLabel,
    row.reported_employer ?? "",
    row.reported_occupation ?? "",
    row.city ?? "",
    row.state ?? "",
    row.zip_code ?? "",
    row.purpose_description ?? "",
    row.tender_type ?? "",
    row.row_fingerprint,
  ];

  return cells.map(encodeCsvCell).join(",") + "\r\n";
}

export function serializeAllowlistedCsvHeader(): string {
  return ALLOWLISTED_CSV_HEADERS.map(encodeCsvCell).join(",") + "\r\n";
}

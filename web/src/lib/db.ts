import pg from "pg";

// Parse Postgres BIGINT (OID 20) as JS number so *_cents and counts never leak as strings.
pg.types.setTypeParser(20, (val: string) => {
  if (val === null || val === undefined) return null as unknown as number;
  return Number(val);
});

const DEFAULT_PORTAL_URL =
  "postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/open_disclosure_portal";

declare global {
  var __odpPortalPool: pg.Pool | undefined;
}

export function getPool(): pg.Pool {
  if (!globalThis.__odpPortalPool) {
    const connectionString =
      process.env.DATABASE_PORTAL_URL || DEFAULT_PORTAL_URL;
    const useSsl =
      connectionString.includes("sslmode=require") ||
      connectionString.includes("neon.tech");
    globalThis.__odpPortalPool = new pg.Pool({
      connectionString,
      max: 8,
      idleTimeoutMillis: 30_000,
      connectionTimeoutMillis: 10_000,
      ...(useSsl ? { ssl: { rejectUnauthorized: true } } : {}),
    });
  }
  return globalThis.__odpPortalPool;
}

export async function query<T extends pg.QueryResultRow = pg.QueryResultRow>(
  text: string,
  params?: unknown[]
): Promise<pg.QueryResult<T>> {
  const pool = getPool();
  return pool.query<T>(text, params);
}

// --- Allowlisted View Types (Layer 4 Views Only) ---

export interface PortalStatusRow {
  source_system: string;
  release_id: number;
  tier: "fast" | "verified";
  source_data_through_at: string | Date;
  last_fetched_at: string | Date;
  verified_at: string | Date | null;
  active_quarantine_count: number;
}

export interface QuarantineStatusRow {
  quarantine_id: number;
  source_system: string;
  scope: "file" | "filing";
  file_role: string | null;
  agency_filing_id: string | null;
  schedule: string | null;
  reason: string;
  last_good_verified_at: string | Date | null;
  created_at: string | Date;
}

export interface ReportRow {
  version_id: string;
  logical_report_id: string;
  source_system: string;
  committee_ns_id: string;
  committee_name: string;
  committee_type: string;
  office_sought: string | null;
  district_name: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  report_family: string;
  agency_report_type_id: string;
  agency_report_type_desc: string;
  is_fast_notice: boolean;
  filing_year: number;
  period_start: string | Date | null;
  period_end: string | Date | null;
  covered_by_report_id: string | null;
  agency_filing_id: string;
  agency_amendment_id: string;
  previous_agency_filing_id: string | null;
  version_status:
    | "original"
    | "full_replacement"
    | "delta_amendment"
    | "withdrawal"
    | "unresolved";
  amendment_reason: string | null;
  first_seen_at: string | Date;
  superseded_at: string | Date | null;
  release_id: number;
  agency_filed_at: string | Date | null;
  tier: "fast" | "verified";
  is_verified: boolean;
  beginning_balance_cents: number | null;
  raised_cents: number | null;
  spent_cents: number | null;
  cash_on_hand_cents: number | null;
  loans_cents: number | null;
  debts_cents: number | null;
  inkind_cents: number | null;
  unitemized_raised_cents: number | null;
  unitemized_spent_cents: number | null;
  itemized_raised_sum_cents: number | null;
  itemized_spent_sum_cents: number | null;
  reconciliation_status:
    | "matched"
    | "classified_gap"
    | "pending_verification"
    | "unresolved_withheld"
    | "quarantined";
  reconciliation_gap_cents: number;
  reconciliation_gap_class:
    | "none"
    | "unitemized"
    | "filer_arithmetic"
    | "out_of_scope_schedule"
    | "our_bug"
    | null;
  reconciliation_notes: string | null;
  excluded_schedules: string[];
  totals_withheld: boolean;
  withheld_reason: string | null;
  official_url: string;
}

export interface AllowlistedLineRow {
  line_id: number;
  version_id: string;
  logical_report_id: string;
  committee_ns_id: string;
  agency_filing_id: string;
  agency_item_id: string;
  schedule: string;
  tx_code: string;
  tx_code_desc: string;
  tx_date: string | Date | null;
  amount_cents: number;
  direction: "in" | "out" | "info";
  is_subitem: boolean;
  participant_role: string;
  entity_kind: string;
  participant_name: string;
  participant_ns_committee_id: string | null;
  targeted_candidate_ns_id: string | null;
  targeted_candidate_name: string | null;
  is_supported: boolean | null;
  reported_employer: string | null;
  reported_occupation: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  purpose_description: string | null;
  tender_type: string | null;
  row_fingerprint: string;
  source_system?: string;
}

export interface CommitteeProfileRow {
  committee_ns_id: string;
  source_system: string;
  agency_filer_id: string;
  name: string;
  candidate_first_name: string | null;
  candidate_last_name: string | null;
  account_type_code: string | null;
  committee_type: string;
  office_sought: string | null;
  district_name: string | null;
  party: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  organization_date: string | Date | null;
  closed_date: string | Date | null;
  is_active: boolean;
  official_url: string;
  latest_version_id: string | null;
  latest_logical_report_id: string | null;
  latest_report_family: string | null;
  latest_period_start: string | Date | null;
  latest_period_end: string | Date | null;
  latest_agency_filed_at: string | Date | null;
  raised_cents: number | null;
  spent_cents: number | null;
  cash_on_hand_cents: number | null;
  loans_cents: number | null;
  debts_cents: number | null;
  totals_withheld: boolean;
  withheld_reason: string | null;
  reconciliation_status:
    | "matched"
    | "classified_gap"
    | "pending_verification"
    | "unresolved_withheld"
    | "quarantined"
    | null;
  reconciliation_gap_cents: number | null;
  reconciliation_gap_class:
    | "none"
    | "unitemized"
    | "filer_arithmetic"
    | "out_of_scope_schedule"
    | "our_bug"
    | null;
  reconciliation_notes: string | null;
  excluded_schedules: string[];
  report_count: number;
}

export interface MissingLateFilerRow {
  expected_id: number;
  source_system: string;
  committee_ns_id: string;
  committee_name: string;
  committee_type: string;
  office_sought: string | null;
  district_name: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  report_family: string;
  filing_year: number;
  period_start: string | Date | null;
  period_end: string | Date | null;
  due_at: string | Date;
  export_lag_grace_hours: number;
  status: "upcoming" | "filed_on_time" | "filed_late" | "missing_overdue";
  observed_logical_report_id: string | null;
  source_note: string | null;
  official_url: string;
}

export interface NewCommitteeRow {
  committee_ns_id: string;
  source_system: string;
  agency_filer_id: string;
  name: string;
  committee_type: string;
  office_sought: string | null;
  district_name: string | null;
  party: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  organization_date: string | Date | null;
  first_seen_at: string | Date;
  official_url: string;
}

export interface TargetedIeRow {
  line_id: number;
  version_id: string;
  logical_report_id: string;
  source_system: string;
  committee_ns_id: string;
  committee_name: string;
  agency_filing_id: string;
  agency_filed_at: string | Date | null;
  tx_date: string | Date | null;
  amount_cents: number;
  tx_code: string;
  participant_name: string;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  targeted_candidate_ns_id: string | null;
  targeted_candidate_name: string | null;
  is_supported: boolean | null;
  purpose_description: string | null;
  official_url: string;
}

export interface WatchlistFeedRow {
  watchlist_id: number;
  committee_ns_id: string;
  watcher_label: string;
  notes: string | null;
  added_at: string | Date;
  committee_name: string;
  committee_type: string;
  office_sought: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  official_url: string;
  latest_version_id: string | null;
  latest_agency_filed_at: string | Date | null;
  latest_report_family: string | null;
  raised_cents: number | null;
  spent_cents: number | null;
  cash_on_hand_cents: number | null;
  totals_withheld: boolean;
  reconciliation_status: string | null;
  open_missing_late_count: number;
  source_system?: string;
  agency_filer_id?: string;
}

export interface CorrectionLogRow {
  correction_id: number;
  published_at: string | Date;
  severity: "minor" | "material_retraction" | "schema_incident";
  affected_scope: string;
  summary: string;
  root_cause: string;
  resolution: string;
  response_sla_hours: number;
  related_alert_id: number | null;
  status: "open" | "corrected" | "retracted";
}

export interface DigestPreviewRow {
  alert_id: number;
  source_system: string;
  agency_filing_id: string;
  agency_amendment_id: string;
  content_hash: string;
  alert_kind: string;
  committee_ns_id: string | null;
  committee_name: string | null;
  version_id: string | null;
  subject: string;
  body_text: string;
  body_html: string;
  status: string;
  created_at: string | Date;
  sent_at: string | Date | null;
}

export async function getPortalStatus(): Promise<{
  statuses: PortalStatusRow[];
  quarantines: QuarantineStatusRow[];
}> {
  const [statusRes, quarantineRes] = await Promise.all([
    query<PortalStatusRow>(
      `SELECT source_system, release_id, tier, source_data_through_at, last_fetched_at, verified_at, active_quarantine_count
       FROM v_portal_status
       ORDER BY source_system ASC`
    ),
    query<QuarantineStatusRow>(
      `SELECT quarantine_id, source_system, scope, file_role, agency_filing_id, schedule, reason, last_good_verified_at, created_at
       FROM v_quarantine_status
       ORDER BY created_at DESC, quarantine_id DESC`
    ),
  ]);
  return {
    statuses: statusRes.rows,
    quarantines: quarantineRes.rows,
  };
}

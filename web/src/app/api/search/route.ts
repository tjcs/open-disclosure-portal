import { NextRequest, NextResponse } from "next/server";
import {
  query,
  type AllowlistedLineRow,
  type CommitteeProfileRow,
  type ReportRow,
} from "@/lib/db";
import { normalizeSourceParam } from "@/lib/jurisdictions";

export const dynamic = "force-dynamic";

function escapeLike(input: string): string {
  return input.replace(/[\\%_]/g, "\\$&");
}

export async function GET(req: NextRequest) {
  const q = (req.nextUrl.searchParams.get("q") ?? "").trim();
  const source = normalizeSourceParam(req.nextUrl.searchParams.get("source"));
  const limitParam = Number(req.nextUrl.searchParams.get("limit") ?? "25");
  const limit = Number.isFinite(limitParam)
    ? Math.min(Math.max(Math.trunc(limitParam), 1), 50)
    : 25;

  if (!q) {
    return NextResponse.json({
      query: "",
      source: source || null,
      committees: [],
      reports: [],
      participants: [],
    });
  }

  const pattern = `%${escapeLike(q)}%`;
  const sourceClause = source ? "AND source_system = $4" : "";
  const queryParams = source ? [q, pattern, limit, source] : [q, pattern, limit];

  const [committeesRes, reportsRes, linesRes] = await Promise.all([
    query<CommitteeProfileRow>(
      `SELECT
         committee_ns_id, source_system, agency_filer_id, name,
         candidate_first_name, candidate_last_name, committee_type,
         office_sought, district_name, party, city, state, zip_code,
         official_url, latest_version_id, latest_agency_filed_at,
         raised_cents, spent_cents, cash_on_hand_cents,
         totals_withheld, reconciliation_status, report_count,
         similarity(name, $1) AS score
       FROM v_committee_profiles
       WHERE (
            search_tsv @@ plainto_tsquery('english', $1)
         OR name ILIKE $2 ESCAPE '\\'
         OR agency_filer_id = $1
         OR committee_ns_id = $1
       )
       ${sourceClause}
       ORDER BY score DESC, latest_agency_filed_at DESC NULLS LAST, name ASC
       LIMIT $3`,
      queryParams
    ),
    query<ReportRow>(
      `WITH matched_comms AS (
         SELECT committee_ns_id
         FROM v_committee_profiles
         WHERE (
              search_tsv @@ plainto_tsquery('english', $1)
           OR name ILIKE $2 ESCAPE '\\'
         )
         ${sourceClause}
         LIMIT 80
       )
       SELECT
         version_id, logical_report_id, source_system, committee_ns_id,
         committee_name, committee_type, office_sought, city, state, zip_code,
         report_family, agency_report_type_desc, filing_year,
         period_start, period_end, agency_filing_id, previous_agency_filing_id,
         version_status, agency_filed_at, tier, is_verified,
         raised_cents, spent_cents, cash_on_hand_cents,
         reconciliation_status, reconciliation_gap_class, totals_withheld,
         official_url
       FROM v_current_reports
       WHERE (
            agency_filing_id = $1
         OR version_id = $1
         OR committee_ns_id IN (SELECT committee_ns_id FROM matched_comms)
       )
       ${sourceClause}
       ORDER BY agency_filed_at DESC NULLS LAST, first_seen_at DESC
       LIMIT $3`,
      queryParams
    ),
    query<AllowlistedLineRow & { committee_name?: string }>(
      `WITH hits AS (
         SELECT
           line_id, version_id, logical_report_id, committee_ns_id,
           agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
           tx_date, amount_cents, direction, is_subitem, participant_role,
           entity_kind, participant_name, targeted_candidate_name, is_supported,
           reported_employer, reported_occupation, city, state, zip_code,
           purpose_description, tender_type, row_fingerprint, source_system
         FROM v_allowlisted_lines
         WHERE search_tsv @@ plainto_tsquery('english', $1)
         ${source ? "AND source_system = $3" : ""}
         LIMIT 250
       )
       SELECT *
       FROM hits
       ORDER BY tx_date DESC NULLS LAST, amount_cents DESC
       LIMIT $2`,
      source ? [q, limit, source] : [q, limit]
    ),
  ]);

  return NextResponse.json({
    query: q,
    source: source || null,
    committees: committeesRes.rows,
    reports: reportsRes.rows,
    participants: linesRes.rows,
  });
}

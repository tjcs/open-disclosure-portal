import { NextRequest, NextResponse } from "next/server";
import { query, type AllowlistedLineRow } from "@/lib/db";
import { formatCsvLineRow, serializeAllowlistedCsvHeader } from "@/lib/csv";

export const dynamic = "force-dynamic";

function safeFilenameToken(raw: string): string {
  return raw.replace(/[^a-zA-Z0-9._-]+/g, "_").slice(0, 80) || "export";
}

export async function GET(req: NextRequest) {
  const committeeId = (req.nextUrl.searchParams.get("committee_id") ?? "").trim();
  const versionId = (req.nextUrl.searchParams.get("version_id") ?? "").trim();
  const asOfRaw = (req.nextUrl.searchParams.get("as_of") ?? "").trim();

  if (!committeeId && !versionId) {
    return NextResponse.json(
      { error: "Provide committee_id or version_id query parameter." },
      { status: 400 }
    );
  }

  let asOfIso: string | null = null;
  if (asOfRaw) {
    const parsed = new Date(asOfRaw);
    if (Number.isNaN(parsed.getTime())) {
      return NextResponse.json(
        { error: "Invalid as_of ISO timestamp." },
        { status: 400 }
      );
    }
    asOfIso = parsed.toISOString();
  }

  let sqlText: string;
  let params: unknown[];

  if (asOfIso) {
    const conditions: string[] = [];
    params = [asOfIso];
    if (versionId) {
      params.push(versionId);
      conditions.push(`version_id = $${params.length}`);
    }
    if (committeeId) {
      params.push(committeeId);
      conditions.push(`committee_ns_id = $${params.length}`);
    }
    sqlText = `
      SELECT
        line_id, version_id, logical_report_id, committee_ns_id,
        agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
        tx_date, amount_cents, direction, is_subitem, participant_role,
        entity_kind, participant_name, participant_ns_committee_id,
        targeted_candidate_ns_id, targeted_candidate_name, is_supported,
        reported_employer, reported_occupation, city, state, zip_code,
        purpose_description, tender_type, row_fingerprint
      FROM v_lines_as_of($1::timestamptz)
      WHERE ${conditions.join(" AND ")}
      ORDER BY tx_date DESC NULLS LAST, line_id ASC
      LIMIT 50000
    `;
  } else if (versionId) {
    const conditions = ["version_id = $1"];
    params = [versionId];
    if (committeeId) {
      params.push(committeeId);
      conditions.push("committee_ns_id = $2");
    }
    sqlText = `
      SELECT
        line_id, version_id, logical_report_id, committee_ns_id,
        agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
        tx_date, amount_cents, direction, is_subitem, participant_role,
        entity_kind, participant_name, participant_ns_committee_id,
        targeted_candidate_ns_id, targeted_candidate_name, is_supported,
        reported_employer, reported_occupation, city, state, zip_code,
        purpose_description, tender_type, row_fingerprint
      FROM v_allowlisted_lines_all
      WHERE ${conditions.join(" AND ")}
      ORDER BY tx_date DESC NULLS LAST, line_id ASC
      LIMIT 50000
    `;
  } else {
    params = [committeeId];
    sqlText = `
      SELECT
        line_id, version_id, logical_report_id, committee_ns_id,
        agency_filing_id, agency_item_id, schedule, tx_code, tx_code_desc,
        tx_date, amount_cents, direction, is_subitem, participant_role,
        entity_kind, participant_name, participant_ns_committee_id,
        targeted_candidate_ns_id, targeted_candidate_name, is_supported,
        reported_employer, reported_occupation, city, state, zip_code,
        purpose_description, tender_type, row_fingerprint
      FROM v_allowlisted_lines
      WHERE committee_ns_id = $1
      ORDER BY tx_date DESC NULLS LAST, line_id ASC
      LIMIT 50000
    `;
  }

  const res = await query<AllowlistedLineRow>(sqlText, params);
  const encoder = new TextEncoder();
  const rows = res.rows;

  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(serializeAllowlistedCsvHeader()));
      const chunkSize = 250;
      for (let i = 0; i < rows.length; i += chunkSize) {
        let block = "";
        const end = Math.min(i + chunkSize, rows.length);
        for (let j = i; j < end; j++) {
          block += formatCsvLineRow(rows[j]);
        }
        controller.enqueue(encoder.encode(block));
      }
      controller.close();
    },
  });

  const label = safeFilenameToken(versionId || committeeId);
  return new Response(stream, {
    status: 200,
    headers: {
      "Content-Type": "text/csv; charset=utf-8",
      "Content-Disposition": `attachment; filename="odp-allowlisted-${label}.csv"`,
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

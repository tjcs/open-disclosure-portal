import { NextRequest, NextResponse } from "next/server";
import { query, type WatchlistFeedRow } from "@/lib/db";

export const dynamic = "force-dynamic";

export async function GET() {
  const res = await query<WatchlistFeedRow>(
    `SELECT
       watchlist_id, committee_ns_id, watcher_label, notes, added_at,
       committee_name, committee_type, office_sought, city, state, zip_code,
       official_url, latest_version_id, latest_agency_filed_at,
       latest_report_family, raised_cents, spent_cents, cash_on_hand_cents,
       totals_withheld, reconciliation_status, open_missing_late_count
     FROM v_watchlist_feed
     ORDER BY added_at DESC, committee_name ASC`
  );
  return NextResponse.json({ items: res.rows });
}

export async function POST(req: NextRequest) {
  let body: {
    committee_ns_id?: string;
    watcher_label?: string;
    notes?: string;
  };
  try {
    body = await req.json();
  } catch {
    return NextResponse.json({ error: "Invalid JSON body" }, { status: 400 });
  }

  const committeeNsId = (body.committee_ns_id ?? "").trim();
  if (!committeeNsId) {
    return NextResponse.json(
      { error: "committee_ns_id is required" },
      { status: 400 }
    );
  }

  const existsRes = await query<{ committee_ns_id: string }>(
    `SELECT committee_ns_id FROM v_committee_profiles WHERE committee_ns_id = $1`,
    [committeeNsId]
  );
  if (existsRes.rowCount === 0) {
    return NextResponse.json(
      { error: "Committee not found or suppressed" },
      { status: 404 }
    );
  }

  const watcherLabel =
    (body.watcher_label ?? "Newsroom Pilot Desk").trim() ||
    "Newsroom Pilot Desk";
  const notes = body.notes ? body.notes.trim() : null;

  const insertRes = await query<{
    watchlist_id: number;
    committee_ns_id: string;
    watcher_label: string;
    notes: string | null;
    created_at: string | Date;
  }>(
    `INSERT INTO watchlist (committee_ns_id, watcher_label, notes)
     VALUES ($1, $2, $3)
     ON CONFLICT (committee_ns_id)
     DO UPDATE SET
       watcher_label = EXCLUDED.watcher_label,
       notes = COALESCE(EXCLUDED.notes, watchlist.notes)
     RETURNING watchlist_id, committee_ns_id, watcher_label, notes, created_at`,
    [committeeNsId, watcherLabel, notes]
  );

  return NextResponse.json({ item: insertRes.rows[0] }, { status: 201 });
}

export async function DELETE(req: NextRequest) {
  let committeeNsId = (
    req.nextUrl.searchParams.get("committee_ns_id") ?? ""
  ).trim();

  if (!committeeNsId) {
    try {
      const body = (await req.json()) as { committee_ns_id?: string };
      committeeNsId = (body.committee_ns_id ?? "").trim();
    } catch {
      // ignore empty body
    }
  }

  if (!committeeNsId) {
    return NextResponse.json(
      { error: "committee_ns_id is required" },
      { status: 400 }
    );
  }

  const delRes = await query<{ watchlist_id: number; committee_ns_id: string }>(
    `DELETE FROM watchlist
     WHERE committee_ns_id = $1
     RETURNING watchlist_id, committee_ns_id`,
    [committeeNsId]
  );

  return NextResponse.json({
    deleted: (delRes.rowCount ?? 0) > 0,
    committee_ns_id: committeeNsId,
  });
}

import { NextResponse } from "next/server";
import { getPortalStatus, query } from "@/lib/db";

export const dynamic = "force-dynamic";

export async function GET() {
  try {
    await query("SELECT 1 AS ok");
    const { statuses, quarantines } = await getPortalStatus();
    return NextResponse.json({
      ok: true,
      statuses,
      active_quarantines: quarantines.length,
    });
  } catch (err) {
    return NextResponse.json(
      {
        ok: false,
        error: err instanceof Error ? err.message : "Database unavailable",
      },
      { status: 503 }
    );
  }
}

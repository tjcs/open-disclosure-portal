"""Command-line interface for Open Disclosure Portal (`python -m odp.cli`)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from adapters import get_adapter, list_adapters
from odp.config import get_settings
from odp.db import admin_transaction, get_admin_connection
from odp.detectors import run_all_detectors
from odp.digests import preview_digests, render_digest_bundle
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.lineage import rollback_release
from odp.reconciliation import verify_reconciliation_invariants
from odp.suppression import suppress_record


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m odp.cli",
        description="Open Disclosure Portal v3.0 administration & ingestion CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    available_sources = ", ".join(list_adapters())

    # ingest / ingest-ma
    p_ingest = sub.add_parser(
        "ingest-ma",
        aliases=["ingest"],
        help=f"Run Verified Tier bulk ingestion for a jurisdiction adapter ({available_sources}).",
    )
    p_ingest.add_argument(
        "--source",
        default="ma_ocpf",
        help=f"Jurisdiction source_system key (default: ma_ocpf; available: {available_sources}).",
    )
    p_ingest.add_argument("--year", type=int, default=2026)
    p_ingest.add_argument("--backfill-amendments", type=int, default=25)
    p_ingest.add_argument("--limit-reports", type=int, default=None)

    # poll-fast / poll-ma-fast
    p_fast = sub.add_parser(
        "poll-ma-fast",
        aliases=["poll-fast"],
        help=f"Run Fast Tier recent-filings poll for a jurisdiction adapter ({available_sources}).",
    )
    p_fast.add_argument(
        "--source",
        default="ma_ocpf",
        help=f"Jurisdiction source_system key (default: ma_ocpf; available: {available_sources}).",
    )
    p_fast.add_argument("--limit", type=int, default=200)

    # run-detectors
    p_det = sub.add_parser(
        "run-detectors",
        help="Run missing/late, new committee, and targeted IE detectors.",
    )
    p_det.add_argument(
        "--source",
        default="ma_ocpf",
        help=f"Jurisdiction source_system key (default: ma_ocpf; available: {available_sources}).",
    )
    p_det.add_argument("--year", type=int, default=2026)
    p_det.add_argument(
        "--skip-calendar-sync",
        action="store_true",
        help="Evaluate existing expected_filings without querying the adapter calendar.",
    )

    # preview-digest
    p_dig = sub.add_parser(
        "preview-digest",
        help="Generate dry-run HTML or plain-text newsroom digest preview.",
    )
    p_dig.add_argument("--source", default=None)
    p_dig.add_argument("--format", choices=("text", "html", "json"), default="text")
    p_dig.add_argument("--limit", type=int, default=50)
    p_dig.add_argument("--no-mark-previewed", action="store_true")

    # verify-reconciliation
    p_ver = sub.add_parser(
        "verify-reconciliation",
        help="Verify cover-sheet reconciliation totals and enforce our_bug = 0 invariant.",
    )
    p_ver.add_argument("--source", default=None)
    p_ver.add_argument(
        "--allow-bugs",
        action="store_true",
        help="Exit 0 even if our_bug_count > 0 (default exits 1 on our_bug > 0).",
    )

    # rollback-release
    p_rb = sub.add_parser(
        "rollback-release",
        help="Atomically roll back a release watermark and revert its supersession pointers.",
    )
    p_rb.add_argument("--release-id", type=int, required=True)
    p_rb.add_argument("--reason", required=True)

    # add-suppression
    p_sup = sub.add_parser(
        "add-suppression",
        help="Record a statutory suppression and immutable tombstone audit entry.",
    )
    p_sup.add_argument("--source", default="ma_ocpf")
    p_sup.add_argument(
        "--target-type",
        required=True,
        choices=("committee", "logical_report", "version", "line", "participant_mention"),
    )
    p_sup.add_argument("--target-id", required=True)
    p_sup.add_argument("--reason-code", required=True)
    p_sup.add_argument("--statutory-basis", required=True)
    p_sup.add_argument("--created-by", required=True)
    p_sup.add_argument("--notes", default=None)
    p_sup.add_argument("--no-tombstone", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()

    if args.command in ("ingest-ma", "ingest"):
        adapter = get_adapter(args.source)
        with admin_transaction() as conn:
            result = ingest_verified_from_adapter(
                conn,
                adapter,
                cycle_year=args.year,
                data_dir=settings.data_dir,
                backfill_amendments=args.backfill_amendments,
                limit_reports=args.limit_reports,
            )
        print(result.model_dump_json(indent=2))
        return 0

    if args.command in ("poll-ma-fast", "poll-fast"):
        adapter = get_adapter(args.source)
        with admin_transaction() as conn:
            result = ingest_fast_tier_from_adapter(conn, adapter, limit=args.limit)
        print(result.model_dump_json(indent=2))
        return 0

    if args.command == "run-detectors":
        adapter = None if args.skip_calendar_sync else get_adapter(args.source)
        with admin_transaction() as conn:
            result = run_all_detectors(
                conn,
                source_system=args.source,
                adapter=adapter,
                cycle_year=args.year,
            )
        print(result.model_dump_json(indent=2))
        return 0

    if args.command == "preview-digest":
        with admin_transaction() as conn:
            items = preview_digests(
                conn,
                source_system=args.source,
                mark_previewed=not args.no_mark_previewed,
                limit=args.limit,
            )
        if args.format == "json":
            print(json.dumps([item.model_dump(mode="json") for item in items], indent=2))
        else:
            text_out, html_out = render_digest_bundle(items)
            print(html_out if args.format == "html" else text_out)
        return 0

    if args.command == "verify-reconciliation":
        with get_admin_connection() as conn:
            summary = verify_reconciliation_invariants(conn, source_system=args.source)
        print(summary.model_dump_json(indent=2))
        if summary.our_bug_count > 0 and not args.allow_bugs:
            return 1
        return 0

    if args.command == "rollback-release":
        with admin_transaction() as conn:
            counts = rollback_release(
                conn,
                release_id=args.release_id,
                reason=args.reason,
            )
        print(json.dumps({"release_id": args.release_id, **counts}, indent=2))
        return 0

    if args.command == "add-suppression":
        with admin_transaction() as conn:
            result = suppress_record(
                conn,
                source_system=args.source,
                target_type=args.target_type,
                target_id=args.target_id,
                reason_code=args.reason_code,
                statutory_basis=args.statutory_basis,
                created_by=args.created_by,
                notes=args.notes,
                record_tombstone=not args.no_tombstone,
            )
        print(result.model_dump_json(indent=2))
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())

"""Live and cached MA OCPF 2026 ingestion & reconciliation verification tests."""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row

from adapters import get_adapter
from adapters.ma_ocpf.schemas import validate_ocpf_tsv_schema
from odp.config import get_settings
from odp.ingestion import ingest_parsed_batch
from odp.reconciliation import verify_reconciliation_invariants

LIVE_DB_URL = os.environ.get(
    "DATABASE_ADMIN_URL",
    "postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/open_disclosure_portal",
)
PORTAL_DB_URL = os.environ.get(
    "DATABASE_PORTAL_URL",
    "postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/open_disclosure_portal",
)


def _cached_2026_paths() -> dict[str, Path]:
    base = get_settings().data_dir / "ma_ocpf" / "2026"
    candidates = {
        "all_filers": base / "ocpf-filers_extracted" / "all_filers.txt",
        "reports": base / "ocpf-2026-reports_extracted" / "reports.txt",
        "report_items": base / "ocpf-2026-reports_extracted" / "report-items.txt",
        "misc_reports": base / "independent-spending-report-data_extracted" / "misc-reports.txt",
        "misc_items": base / "independent-spending-report-data_extracted" / "misc-report-items.txt",
    }
    return {role: p for role, p in candidates.items() if p.exists()}


def test_cached_2026_bulk_schemas_and_bounded_reconcile(db_conn) -> None:
    """
    Validate real cached 2026 OCPF bulk TSV schemas fail-closed and verify
    bounded real-data ingestion achieves our_bug_count == 0 in test DB.
    """
    paths = _cached_2026_paths()
    if len(paths) < 5:
        pytest.skip("Cached 2026 bulk archives not present under data/ma_ocpf/2026/")

    for role, fpath in paths.items():
        res = validate_ocpf_tsv_schema(role, fpath)
        assert res.is_valid, f"Cached {role} schema failed: {res.errors}"
        assert res.row_count > 0

    adapter = get_adapter("ma_ocpf")
    parsed = adapter.parse_reports_and_lines(paths, "00000000-0000-0000-0000-000000002026")
    # Bounded subset including edge-case reports (sub-cent 1029885/1030346/1033462/1044559, 1027211, 1056204, CC 1025328, upstream contradiction 1049677)
    priority_ids = {
        "1029885",
        "1030346",
        "1033462",
        "1044559",
        "1027211",
        "1056204",
        "1008445",
        "1008305",
        "1011561",
        "1025328",
        "1049677",
    }
    priority_versions = [v for v in parsed.versions if v.agency_filing_id in priority_ids]
    other_versions = [v for v in parsed.versions if v.agency_filing_id not in priority_ids][:100]
    kept_versions = priority_versions + other_versions
    kept_vids = {v.version_id for v in kept_versions}
    kept_lrs = {v.logical_report_id for v in kept_versions}

    kept_fids = {v.agency_filing_id for v in kept_versions}
    bounded = parsed.model_copy(
        update={
            "committees": parsed.committees[:200],
            "versions": kept_versions,
            "logical_reports": [
                lr for lr in parsed.logical_reports if lr.logical_report_id in kept_lrs
            ],
            "lines": [ln for ln in parsed.lines if ln.version_id in kept_vids],
            "quarantined_filings": {
                k: v for k, v in parsed.quarantined_filings.items() if k in kept_fids
            },
        }
    )

    ingest_parsed_batch(
        db_conn,
        bounded,
        tier="verified",
        quarantined_filings=bounded.quarantined_filings,
    )
    summary = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions >= len(kept_versions)
    assert summary.by_status.get("quarantined", 0) == 1


def test_live_open_disclosure_portal_2026_ingest_and_zero_bug() -> None:
    """
    Verify live open_disclosure_portal database after MA OCPF 2026 ingestion:
    - our_bug_count == 0 across all active published reports
    - >= 41,000 active reports ingested
    - bitemporal 1048407 -> 1056204 chain preserved
    - odp_portal_ro views expose zero raw_street_address columns
    """
    try:
        with psycopg.connect(LIVE_DB_URL, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) AS cnt FROM report_versions WHERE NOT is_rolled_back;")
                cnt = int(cur.fetchone()["cnt"])
                if cnt == 0:
                    pytest.skip("Live open_disclosure_portal DB has not been ingested yet.")

            summary = verify_reconciliation_invariants(conn, source_system="ma_ocpf")
            assert summary.our_bug_count == 0, f"Found our_bug versions: {summary.our_bug_version_ids}"
            assert summary.total_active_versions >= 41000

            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT agency_filing_id, superseded_at IS NOT NULL AS is_superseded
                    FROM v_report_versions_history
                    WHERE agency_filing_id IN ('1048407', '1056204');
                    """
                )
                hist = {r["agency_filing_id"]: r["is_superseded"] for r in cur.fetchall()}
                assert hist.get("1056204") is False
                assert hist.get("1048407") is True
    except psycopg.OperationalError:
        pytest.skip("Local Postgres open_disclosure_portal is not reachable.")

    with psycopg.connect(PORTAL_DB_URL, row_factory=dict_row) as pconn:
        with pconn.cursor() as cur:
            cur.execute("SELECT * FROM v_committee_profiles LIMIT 5;")
            rows = cur.fetchall()
            assert rows
            for row in rows:
                assert "raw_street_address" not in row

            cur.execute("SELECT * FROM v_allowlisted_lines LIMIT 5;")
            lrows = cur.fetchall()
            assert lrows
            for row in lrows:
                assert "raw_street_address" not in row

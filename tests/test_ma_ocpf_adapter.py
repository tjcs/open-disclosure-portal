"""Unit and fixture-based integration tests for MaOcpfAdapter."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import pytest

from adapters import get_adapter
from adapters.base import BulkArchiveSpec
from adapters.ma_ocpf.adapter import MaOcpfAdapter
from adapters.ma_ocpf.client import MaOcpfHttpClient
from adapters.ma_ocpf.parser import (
    parse_api_report_detail,
    parse_decimal_cents,
    parse_ocpf_bulk_files,
    parse_recent_log_entry,
)
from adapters.ma_ocpf.schemas import validate_ocpf_tsv_schema
from odp.detectors import run_all_detectors
from odp.digests import preview_digests, render_digest_bundle
from odp.ingestion import ingest_parsed_batch
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _make_zip_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_decimal_cent_precision_zero_floats() -> None:
    """Exact Decimal conversion handles dollar formatting, negatives, and sub-cent half-up."""
    assert parse_decimal_cents("$1,521.43") == 152143
    assert parse_decimal_cents("2689.0300") == 268903
    assert parse_decimal_cents("0.1750") == 18
    assert parse_decimal_cents("0.3950") == 40
    assert parse_decimal_cents("($25.50)") == -2550
    assert parse_decimal_cents("-10.05") == -1005
    assert parse_decimal_cents("") == 0
    assert parse_decimal_cents(None) == 0


def test_polite_http_client_retries_user_agent_and_sha256_dedupe(tmp_path: Path) -> None:
    """Client sends identifying ODP_USER_AGENT, retries 429/503, and deduplicates identical ZIPs."""
    seen_uas: list[str] = []
    attempts = {"zip": 0, "api": 0}
    zip_bytes = _make_zip_bytes(
        {
            "reports.txt": (FIXTURES / "reports_sample.txt").read_bytes(),
            "report-items.txt": (FIXTURES / "report_items_sample.txt").read_bytes(),
        }
    )
    expected_sha = hashlib.sha256(zip_bytes).hexdigest()

    def handler(request: httpx.Request) -> httpx.Response:
        seen_uas.append(request.headers.get("User-Agent", ""))
        if request.url.path.endswith("/reports/log"):
            attempts["api"] += 1
            if attempts["api"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(
                200, content=(FIXTURES / "ocpf_reports_log_sample.json").read_bytes()
            )
        if request.url.path.endswith("ocpf-2026-reports.zip"):
            attempts["zip"] += 1
            if request.method == "HEAD":
                return httpx.Response(
                    200,
                    headers={
                        "Last-Modified": "Sun, 06 Dec 2026 08:31:07 GMT",
                        "Content-Length": str(len(zip_bytes)),
                    },
                )
            if attempts["zip"] == 1:
                return httpx.Response(503)
            return httpx.Response(
                200,
                content=zip_bytes,
                headers={"Last-Modified": "Sun, 06 Dec 2026 08:31:07 GMT"},
            )
        return httpx.Response(404)

    custom_ua = "OpenDisclosurePortal/3.0 (test-suite; contact=test@example.org)"
    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MaOcpfHttpClient(
        user_agent=custom_ua,
        min_delay_seconds=0.0,
        backoff_base_seconds=0.0,
        max_retries=2,
        client=mock_http,
    )
    adapter = MaOcpfAdapter(client=client, data_dir=tmp_path)

    stubs = adapter.fetch_recent_index(limit=10)
    assert len(stubs) == 4
    assert attempts["api"] == 2
    assert all(ua == custom_ua for ua in seen_uas)

    spec = BulkArchiveSpec(
        archive_name="ocpf-2026-reports.zip",
        url="https://ocpf2.blob.core.windows.net/downloads/data2/ocpf-2026-reports.zip",
        file_roles=["reports", "report_items"],
        cycle_year=2026,
    )
    dl1 = adapter.download_bulk_archive(spec, tmp_path / "dl")
    assert dl1.file_sha256 == expected_sha
    assert dl1.deduplicated is False
    assert set(dl1.extracted_files.keys()) == {"reports", "report_items"}

    # Second download of identical SHA-256 must deduplicate
    dl2 = adapter.download_bulk_archive(spec, tmp_path / "dl")
    assert dl2.file_sha256 == expected_sha
    assert dl2.deduplicated is True


def test_fail_closed_schema_validator_handles_bom_trailing_tab_and_rejects_drift(
    tmp_path: Path,
) -> None:
    """All 5 real OCPF TSV schemas validate cleanly; column drift or bad row widths fail closed."""
    for role, fname in [
        ("all_filers", "all_filers_sample.txt"),
        ("reports", "reports_sample.txt"),
        ("report_items", "report_items_sample.txt"),
        ("misc_reports", "misc_reports_sample.txt"),
        ("misc_items", "misc_report_items_sample.txt"),
    ]:
        res = validate_ocpf_tsv_schema(role, FIXTURES / fname)
        assert res.is_valid, f"{role} failed: {res.errors}"
        assert res.row_count > 0

    # Drift: missing/renamed column must fail closed
    bad_header_file = tmp_path / "bad_reports.txt"
    orig_lines = (FIXTURES / "reports_sample.txt").read_text(encoding="utf-8-sig").splitlines()
    bad_header_file.write_text(
        orig_lines[0].replace("Receipts_Total", "Receipts_Total_RENAMED") + "\n" + orig_lines[1] + "\n",
        encoding="utf-8",
    )
    bad_res = validate_ocpf_tsv_schema("reports", bad_header_file)
    assert bad_res.is_valid is False
    assert any("Missing required columns" in e for e in bad_res.errors)

    # Drift: truncated data row width must fail closed
    bad_row_file = tmp_path / "bad_row_items.txt"
    item_lines = (FIXTURES / "report_items_sample.txt").read_text(encoding="utf-8-sig").splitlines()
    bad_row_file.write_text(item_lines[0] + "\n12345\t999\t201\t\n", encoding="utf-8")
    bad_row_res = validate_ocpf_tsv_schema("report_items", bad_row_file)
    assert bad_row_res.is_valid is False
    assert any("expected" in e for e in bad_row_res.errors)

    # Empty file must fail closed
    empty_file = tmp_path / "empty.txt"
    empty_file.write_bytes(b"")
    assert validate_ocpf_tsv_schema("reports", empty_file).is_valid is False


def test_parse_real_ocpf_samples_isolation_reconciliation_and_mappings() -> None:
    """
    Parser handles real OCPF edge cases:
    - embedded tabs in all_filers quoted fields
    - raw_street_address strictly isolated from city/name
    - Deposit 60 (212/305), Subvendor 63 (951), Carried Loan (519/310), Bank 70 (202->out),
      IE 315, sub-cent 319, and misc-reports targeted IEs
    - Zero our_bug across all sample reports
    """
    batch = parse_ocpf_bulk_files(
        {
            "all_filers": FIXTURES / "all_filers_sample.txt",
            "reports": FIXTURES / "reports_sample.txt",
            "report_items": FIXTURES / "report_items_sample.txt",
            "misc_reports": FIXTURES / "misc_reports_sample.txt",
            "misc_items": FIXTURES / "misc_report_items_sample.txt",
        },
        batch_id="00000000-0000-0000-0000-000000000001",
        cycle_year=2026,
    )

    comms = {c.agency_filer_id: c for c in batch.committees}
    assert "76219" in comms
    assert comms["76219"].name == "Hanover REPTC"
    assert comms["76219"].city == "Hanover"
    assert comms["76219"].raw_street_address is not None
    assert comms["76219"].raw_street_address not in comms["76219"].city
    assert comms["76219"].raw_street_address not in comms["76219"].name

    # Embedded-tab row 17945 parsed cleanly with intact committee city/state/zip
    assert "17945" in comms
    assert comms["17945"].city == "Brockton"
    assert comms["17945"].state == "MA"
    assert comms["17945"].zip_code == "02301"

    lrs = {lr.logical_report_id: lr for lr in batch.logical_reports}
    lines_by_ver: dict[str, list] = {}
    for ln in batch.lines:
        lines_by_ver.setdefault(ln.version_id, []).append(ln)
        if ln.raw_street_address:
            assert ln.raw_street_address not in (ln.city or "")
            assert ln.raw_street_address not in ln.participant_name

    # Verify Bank Report 70 Rec 202 mapped to direction='out'
    bank_lines = lines_by_ver["ma_ocpf:report:1027211"]
    rec_202 = [ln for ln in bank_lines if ln.tx_code == "202"]
    assert len(rec_202) == 1
    assert rec_202[0].direction == "out"
    assert rec_202[0].schedule == "expenditures"

    # Verify IE 315 targeted candidate linkage & support/oppose
    ie_lines = [ln for ln in lines_by_ver["ma_ocpf:report:1011632"] if ln.tx_code == "315"]
    assert ie_lines
    assert ie_lines[0].targeted_candidate_ns_id == "ma_ocpf:filer:19172"
    assert ie_lines[0].is_supported is True

    # Verify misc-reports targeted IEs
    misc_versions = [v for v in batch.versions if v.version_id.startswith("ma_ocpf:misc:")]
    assert len(misc_versions) > 0
    misc_lines = [ln for ln in batch.lines if ln.schedule == "ie_misc"]
    assert any(ln.targeted_candidate_name for ln in misc_lines)

    # Reconcile every single version in batch -> ZERO our_bug!
    for rv in batch.versions:
        lr = lrs[rv.logical_report_id]
        recon = reconcile_report(rv, lines_by_ver.get(rv.version_id, []), logical_report=lr)
        assert recon.reconciliation_gap_class != "our_bug", (
            f"Unexpected our_bug on {rv.version_id}: {recon.reconciliation_notes}"
        )


def test_adapter_fast_tier_api_parsing_and_calendar(tmp_path: Path) -> None:
    """Fast-tier /report/{id}, /filingDeadlines, /legal/nonfilers, and registry work cleanly."""
    r1048407 = json.loads((FIXTURES / "ocpf_report_1048407.json").read_text())
    r1056204 = json.loads((FIXTURES / "ocpf_report_1056204.json").read_text())

    b_orig = parse_api_report_detail(r1048407)
    b_amend = parse_api_report_detail(r1056204)
    assert b_orig is not None and b_amend is not None
    assert b_orig.logical_report.logical_report_id == b_amend.logical_report.logical_report_id
    assert b_orig.version.raised_cents == 15000
    assert b_orig.version.spent_cents == 152143
    assert b_amend.version.previous_agency_filing_id == "1048407"
    assert b_amend.version.spent_cents == 142143

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/filingDeadlines":
            return httpx.Response(200, content=(FIXTURES / "ocpf_filing_deadlines.json").read_bytes())
        if request.url.path == "/legal/nonfilers":
            return httpx.Response(200, content=(FIXTURES / "ocpf_nonfilers.json").read_bytes())
        if request.url.path == "/report/1048407":
            return httpx.Response(200, content=(FIXTURES / "ocpf_report_1048407.json").read_bytes())
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MaOcpfHttpClient(min_delay_seconds=0.0, backoff_base_seconds=0.0, client=mock_http)
    adapter = MaOcpfAdapter(client=client, data_dir=tmp_path)

    reg_adapter = get_adapter("ma_ocpf")
    assert reg_adapter.source_system == "ma_ocpf"
    assert len(adapter.coverage_exclusions()) >= 3
    assert "id=1048407" in adapter.official_filing_url("1048407")
    assert "DisplayMiscReport" in adapter.official_filing_url("misc:12345", is_misc=True)

    rules = adapter.expected_filing_calendar(2026)
    assert any(r.status_hint == "missing_overdue" for r in rules)
    assert any("nonfilers" in (r.source_note or "") for r in rules)


def test_real_ocpf_fixture_ingest_backfill_and_zero_pii_in_db(db_conn, tmp_path: Path) -> None:
    """Ingesting real OCPF fixture batch + backfilling 1048407 succeeds with our_bug = 0 and zero PII."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/report/1048407":
            return httpx.Response(200, content=(FIXTURES / "ocpf_report_1048407.json").read_bytes())
        if request.url.path == "/filingDeadlines":
            return httpx.Response(200, content=(FIXTURES / "ocpf_filing_deadlines.json").read_bytes())
        if request.url.path == "/legal/nonfilers":
            return httpx.Response(200, content=(FIXTURES / "ocpf_nonfilers.json").read_bytes())
        return httpx.Response(404)

    mock_http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MaOcpfHttpClient(min_delay_seconds=0.0, backoff_base_seconds=0.0, client=mock_http)
    adapter = MaOcpfAdapter(client=client, data_dir=tmp_path)

    batch = adapter.parse_reports_and_lines(
        {
            "all_filers": FIXTURES / "all_filers_sample.txt",
            "reports": FIXTURES / "reports_sample.txt",
            "report_items": FIXTURES / "report_items_sample.txt",
            "misc_reports": FIXTURES / "misc_reports_sample.txt",
            "misc_items": FIXTURES / "misc_report_items_sample.txt",
        },
        batch_id="00000000-0000-0000-0000-000000000002",
    )

    result = ingest_parsed_batch(
        db_conn,
        batch,
        tier="verified",
        adapter=adapter,
        backfill_amendments=10,
        observed_at=datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc),
    )
    assert result.backfilled_versions == 1
    assert result.reports_ingested > 0

    summary = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions > 0

    # Confirm bitemporal history preserves superseded 1048407 alongside tip 1056204
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, superseded_at IS NOT NULL AS is_superseded
            FROM v_report_versions_history
            WHERE agency_filing_id IN ('1048407', '1056204')
            ORDER BY agency_filing_id;
            """
        )
        rows = {r["agency_filing_id"]: r["is_superseded"] for r in cur.fetchall()}
        assert rows == {"1048407": True, "1056204": False}

    # Run detectors + digest preview and verify no raw_street_address leaks
    run_all_detectors(db_conn, source_system="ma_ocpf", adapter=adapter, cycle_year=2026)
    items = preview_digests(db_conn, source_system="ma_ocpf", mark_previewed=False)
    text_out, html_out = render_digest_bundle(items)
    assert "402 Main Sreet" not in text_out
    assert "402 Main Sreet" not in html_out

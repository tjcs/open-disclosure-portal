"""Unit and Postgres integration tests for Arkansas SOS (`ar_sos`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import timezone
from pathlib import Path

import httpx
import psycopg

from adapters.ar_sos import AR_SOURCE_SYSTEM, ArSosAdapter
from adapters.ar_sos.client import ArSosHttpClient
from adapters.ar_sos.schemas import validate_ar_file_schema
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

AR_TCON_HEADERS = [
    "Filing Entity ID", "Entity Name", "FilerType",
    "Transaction Type", "Transaction Sub Type", "Funding Source / Loan Source Type",
    "Source Name", "Source Address", "Employer Name", "Occupation",
    "Occupation Other", "Transaction Date", "Transaction Amount",
    "Transaction Description", "Transaction ID", "Election Type",
    "Election Year", "Guarantor Name", "Guarantor Address",
    "Report Filed Date", "Report Name", "Amended",
]

AR_TEXP_HEADERS = [
    "Filing Entity ID", "Entity Name", "FilerType",
    "Transaction Type", "Transaction Sub Type", "Payee Type",
    "Payee Name", "Payee Address", "Transaction Date",
    "Transaction Amount", "Transaction Description", "Transaction ID",
    "Transaction Category", "Transaction Category Others",
    "Election Type", "Election Year", "Report Filed Date",
    "Report Name", "Amended",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="\r\n") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({h: r.get(h, "") for h in headers})


def _write_ar_snapshot(snap_dir: Path) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)
    catalog = [
        # 1. County/local amended report (Amended='N' AND Amended='Y' rows in CSV -> real diff!)
        {
            "reportName": "2026 October Pre-Election Report",
            "startDate": "10/01/2026",
            "endDate": "10/24/2026",
            "dueDate": "10/27/2026",
            "filedDate": "10/28/2026",
            "filerName": "Jackson, Juanita",
            "filerType": "Candidate",
            "officeName": "Justice of the Peace",
            "reportType": "Scheduled Financial Report",
            "reportStatus": "Amended",
            "filerEntityID": 10432,
            "filerReportGuid": "ar-guid-10432-oct-v2",
            "filerFilingCalendarGuid": "ar-cal-10432-oct",
            "filerRegistrationGuid": "ar-reg-10432",
            "reportVersion": "Amended",
            "filerReportVersionId": 2,
            "hasChild": True,
            "isPaperFile": False,
            "jurisdictionName": "Howard",
            "jurisdictionTypeCode": "CTY",
            "countyID": 31,
        },
        # 2. Covering October Pre-Election report + Two-Day Fast Notice for Municipal filer
        {
            "reportName": "2026 October Pre-Election Report",
            "startDate": "10/01/2026",
            "endDate": "10/24/2026",
            "dueDate": "10/27/2026",
            "filedDate": "10/27/2026",
            "filerName": "Weaver, Judith",
            "filerType": "Candidate",
            "officeName": "City Council Member",
            "reportType": "Scheduled Financial Report",
            "reportStatus": "Original",
            "filerEntityID": 12949,
            "filerReportGuid": "ar-guid-12949-oct",
            "filerFilingCalendarGuid": "ar-cal-12949-oct",
            "filerRegistrationGuid": "ar-reg-12949",
            "reportVersion": "Original",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Clarksville",
            "jurisdictionTypeCode": "MPL",
        },
        {
            "reportName": "2026 Two Day Report",
            "startDate": "10/10/2026",
            "endDate": "10/10/2026",
            "filedDate": "10/11/2026",
            "filerName": "Weaver, Judith",
            "filerType": "Candidate",
            "officeName": "City Council Member",
            "reportType": "Scheduled Financial Report",
            "reportStatus": "Original",
            "filerEntityID": 12949,
            "filerReportGuid": "ar-guid-12949-tdr",
            "filerFilingCalendarGuid": "ar-cal-12949-tdr",
            "filerRegistrationGuid": "ar-reg-12949",
            "reportVersion": "Original",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Clarksville",
            "jurisdictionTypeCode": "MPL",
        },
        # 3. State IE PAC report + Paper-filed report
        {
            "reportName": "2026 Q1 Quarterly Report",
            "startDate": "01/01/2026",
            "endDate": "03/31/2026",
            "dueDate": "04/15/2026",
            "filedDate": "04/14/2026",
            "filerName": "Ozark Independent Action PAC",
            "filerType": "Independent Expenditure Committee",
            "officeName": "Statewide",
            "reportType": "Scheduled Financial Report",
            "reportStatus": "Original",
            "filerEntityID": 7001,
            "filerReportGuid": "ar-guid-7001-q1",
            "filerFilingCalendarGuid": "ar-cal-7001-q1",
            "filerRegistrationGuid": "ar-reg-7001",
            "reportVersion": "Original",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "State of Arkansas",
            "jurisdictionTypeCode": "ST",
        },
        {
            "reportName": "2026 Q1 Quarterly Report",
            "startDate": "01/01/2026",
            "endDate": "03/31/2026",
            "filedDate": "04/15/2026",
            "filerName": "Paper County Candidate",
            "filerType": "Candidate",
            "reportType": "Scheduled Financial Report",
            "reportStatus": "Original",
            "filerEntityID": 8888,
            "filerReportGuid": "ar-guid-8888-paper",
            "filerFilingCalendarGuid": "ar-cal-8888-q1",
            "filerRegistrationGuid": "ar-reg-8888",
            "reportVersion": "Original",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": True,
            "jurisdictionName": "Benton",
            "jurisdictionTypeCode": "CTY",
        },
    ]
    (snap_dir / "public_filing_reports.json").write_text(json.dumps(catalog), encoding="utf-8")

    tcon_rows = [
        # Original version (Amended='N') $250 -> Amended version (Amended='Y') $400 + Loan with Guarantor Address!
        {
            "Filing Entity ID": "10432",
            "Entity Name": "Jackson, Juanita",
            "FilerType": "Candidate",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Monetary",
            "Funding Source / Loan Source Type": "Individual",
            "Source Name": "Doe, Jane",
            "Source Address": "134 Navajo Trail, Maumelle, AR, 72113",
            "Employer Name": "Howard Co",
            "Occupation": "Clerk",
            "Transaction Date": "10/05/2026",
            "Transaction Amount": "$250.00",
            "Transaction ID": "1001",
            "Report Filed Date": "10/25/2026",
            "Report Name": "2026 October Pre-Election Report",
            "Amended": "N",
        },
        {
            "Filing Entity ID": "10432",
            "Entity Name": "Jackson, Juanita",
            "FilerType": "Candidate",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Monetary",
            "Funding Source / Loan Source Type": "Individual",
            "Source Name": "Doe, Jane",
            "Source Address": "134 Navajo Trail, Maumelle, AR, 72113",
            "Employer Name": "Howard Co",
            "Occupation": "Clerk",
            "Transaction Date": "10/05/2026",
            "Transaction Amount": "$400.00",
            "Transaction ID": "1002",
            "Report Filed Date": "10/28/2026",
            "Report Name": "2026 October Pre-Election Report",
            "Amended": "Y",
        },
        {
            "Filing Entity ID": "10432",
            "Entity Name": "Jackson, Juanita",
            "FilerType": "Candidate",
            "Transaction Type": "Loan",
            "Funding Source / Loan Source Type": "Individual",
            "Source Name": "Jackson, Juanita",
            "Source Address": "999 Private Loan Rd, Nashville, AR 71852",
            "Guarantor Name": "Rye Shy, April",
            "Guarantor Address": "2275 Blue Mesa Drive, Fayetteville, AR 72703",
            "Transaction Date": "10/06/2026",
            "Transaction Amount": "$1,000.00",
            "Transaction ID": "1003",
            "Report Filed Date": "10/28/2026",
            "Report Name": "2026 October Pre-Election Report",
            "Amended": "Y",
        },
        # Covering October Pre-Election + Two Day Notice for Municipal filer 12949
        {
            "Filing Entity ID": "12949",
            "Entity Name": "Weaver, Judith",
            "FilerType": "Candidate",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Monetary",
            "Funding Source / Loan Source Type": "Business/Organization/Unlisted PAC",
            "Source Name": "Anheuser Busch",
            "Source Address": "1 Busch Place, St Louis, MO 63118",
            "Transaction Date": "10/10/2026",
            "Transaction Amount": "$5,000.00",
            "Transaction ID": "2001",
            "Report Filed Date": "10/27/2026",
            "Report Name": "2026 October Pre-Election Report",
            "Amended": "N",
        },
        {
            "Filing Entity ID": "12949",
            "Entity Name": "Weaver, Judith",
            "FilerType": "Candidate",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Monetary",
            "Funding Source / Loan Source Type": "Business/Organization/Unlisted PAC",
            "Source Name": "Anheuser Busch",
            "Source Address": "1 Busch Place, St Louis, MO 63118",
            "Transaction Date": "10/10/2026",
            "Transaction Amount": "$5,000.00",
            "Transaction ID": "2002",
            "Report Filed Date": "10/11/2026",
            "Report Name": "2026 Two Day Report",
            "Amended": "N",
        },
    ]
    _write_csv(snap_dir / "AR_TCON.csv", AR_TCON_HEADERS, tcon_rows)

    texp_rows = [
        {
            "Filing Entity ID": "10432",
            "Entity Name": "Jackson, Juanita",
            "FilerType": "Candidate",
            "Transaction Type": "Debt",
            "Transaction Sub Type": "",
            "Payee Type": "Business/Organization/Unlisted PAC",
            "Payee Name": "Good Impressions printing",
            "Payee Address": "121 N College st, Mtn Home, AR 72653",
            "Transaction Date": "10/10/2026",
            "Transaction Amount": "$300.00",
            "Transaction Description": 'H" frames for yard signs',
            "Transaction ID": "3001",
            "Transaction Category": "Other Advertising",
            "Report Filed Date": "10/28/2026",
            "Report Name": "2026 October Pre-Election Report",
            "Amended": "Y",
        },
        {
            "Filing Entity ID": "7001",
            "Entity Name": "Ozark Independent Action PAC",
            "FilerType": "Independent Expenditure Committee",
            "Transaction Type": "Expenditure",
            "Transaction Sub Type": "Itemized Monetary",
            "Payee Type": "Business/Organization/Unlisted PAC",
            "Payee Name": "River Valley Media",
            "Payee Address": "400 Secret Media Way, Little Rock, AR 72201",
            "Transaction Date": "03/15/2026",
            "Transaction Amount": "$2,500.00",
            "Transaction Description": "Independent Expenditure Radio Buy",
            "Transaction ID": "3002",
            "Transaction Category": "Radio Advertising",
            "Report Filed Date": "04/14/2026",
            "Report Name": "2026 Q1 Quarterly Report",
            "Amended": "N",
        },
    ]
    _write_csv(snap_dir / "AR_TEXP.csv", AR_TEXP_HEADERS, texp_rows)
    return snap_dir


def test_ar_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "AR_TEXP.csv"
    bad_csv.write_text("Filing Entity ID,Amount\r\n1,100\r\n", encoding="utf-8")
    res = validate_ar_file_schema("texp", bad_csv)
    assert not res.is_valid
    assert any("Payee Address" in e for e in res.errors)


def test_ar_sos_end_to_end_reconciliation_lineage_privacy_and_fast(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap_dir = _write_ar_snapshot(tmp_path / "ar_snap")
    adapter = ArSosAdapter(local_dir_override=snap_dir)
    try:
        result = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert result.status == "committed"
    assert result.reports_ingested == 6  # 10432 orig + 10432 amd + 12949 oct + 12949 tdr + 7001 + 8888
    assert result.unresolved_count == 0
    assert result.covered_notices_marked == 1  # Two Day Report covered by October Pre-Election!

    audit = verify_reconciliation_invariants(db_conn, source_system=AR_SOURCE_SYSTEM)
    assert audit.our_bug_count == 0

    with portal_conn.cursor() as pcur:
        # Local/county jurisdiction district_name preserved
        pcur.execute(
            """
            SELECT agency_filer_id, district_name, office_sought
            FROM v_committee_profiles
            WHERE source_system = %s
            ORDER BY agency_filer_id;
            """,
            (AR_SOURCE_SYSTEM,),
        )
        comms = {r["agency_filer_id"]: r for r in pcur.fetchall()}
        assert comms["10432"]["district_name"] == "Howard"
        assert comms["12949"]["district_name"] == "Clarksville"

        # Amendment chain real before/after diff ($250 -> $400)
        pcur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, superseded_at,
                   raised_cents, spent_cents, loans_cents, debts_cents, covered_by_report_id
            FROM v_report_versions_history
            WHERE source_system = %s;
            """,
            (AR_SOURCE_SYSTEM,),
        )
        by_fid = {r["agency_filing_id"]: r for r in pcur.fetchall()}
        assert by_fid["ar-guid-10432-oct-v2:orig"]["raised_cents"] == 25000
        assert by_fid["ar-guid-10432-oct-v2:orig"]["superseded_at"] is not None
        assert by_fid["ar-guid-10432-oct-v2"]["previous_agency_filing_id"] == "ar-guid-10432-oct-v2:orig"
        assert by_fid["ar-guid-10432-oct-v2"]["raised_cents"] == 40000
        assert by_fid["ar-guid-10432-oct-v2"]["loans_cents"] == 100000
        assert by_fid["ar-guid-10432-oct-v2"]["debts_cents"] == 30000
        assert by_fid["ar-guid-12949-tdr"]["covered_by_report_id"] is not None
        assert by_fid["ar-guid-7001-q1"]["spent_cents"] == 250000

        # Targeted IEs surface IE committee expenditures
        pcur.execute(
            "SELECT participant_name, amount_cents FROM v_targeted_ies WHERE source_system = %s;",
            (AR_SOURCE_SYSTEM,),
        )
        ies = pcur.fetchall()
        assert len(ies) == 1
        assert ies[0]["participant_name"] == "River Valley Media"
        assert ies[0]["amount_cents"] == 250000

        # Allowlisted lines expose parsed city/state/zip without street tokens
        pcur.execute(
            "SELECT participant_name, city, state, zip_code FROM v_allowlisted_lines WHERE source_system = %s;",
            (AR_SOURCE_SYSTEM,),
        )
        line_rows = pcur.fetchall()
        assert any(
            r["participant_name"] == "Anheuser Busch" and r["city"] == "St Louis" and r["state"] == "MO" and r["zip_code"] == "63118"
            for r in line_rows
        )

        # STRICT PRIVACY CHECK: zero street tokens from Source Address, Guarantor Address, or Payee Address!
        for view in ("v_current_reports", "v_allowlisted_lines", "v_committee_profiles", "v_targeted_ies"):
            pcur.execute(f"SELECT * FROM {view} WHERE source_system = %s;", (AR_SOURCE_SYSTEM,))
            blob = repr(pcur.fetchall())
            for secret in (
                "134 Navajo Trail",
                "999 Private Loan Rd",
                "2275 Blue Mesa Drive",
                "1 Busch Place",
                "121 N College st",
                "400 Secret Media Way",
            ):
                assert secret not in blob

    # Fast Tier poll-fast test with MockTransport (including amended child resolution via disk cache)
    cache_dir = tmp_path / "data" / "ar_sos" / "2026" / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "public_filing_reports_all.json").write_text(
        json.dumps(
            [
                {
                    "filerReportGuid": "ar-guid-12949-oct",
                    "filerFilingCalendarGuid": "ar-cal-12949-oct",
                }
            ]
        ),
        encoding="utf-8",
    )
    fast_payload = {
        "data": {
            "totalItems": 2,
            "items": [
                {
                    "reportName": "2026 Q3 Quarterly Report",
                    "startDate": "07/01/2026",
                    "endDate": "09/30/2026",
                    "filedDate": "10/15/2026",
                    "filerName": "Weaver, Judith",
                    "filerType": "Candidate",
                    "officeName": "City Council Member",
                    "reportType": "Scheduled Financial Report",
                    "reportStatus": "Original",
                    "filerEntityID": 12949,
                    "filerReportGuid": "ar-fast-999",
                    "filerFilingCalendarGuid": "ar-cal-fast-999",
                    "filerReportVersionId": 1,
                    "hasChild": False,
                    "isPaperFile": False,
                    "jurisdictionName": "Clarksville",
                    "jurisdictionTypeCode": "MPL",
                },
                {
                    "reportName": "2026 October Pre-Election Report",
                    "startDate": "10/01/2026",
                    "endDate": "10/24/2026",
                    "filedDate": "10/29/2026",
                    "filerName": "Weaver, Judith",
                    "filerType": "Candidate",
                    "officeName": "City Council Member",
                    "reportType": "Scheduled Financial Report",
                    "reportStatus": "Amended",
                    "filerEntityID": 12949,
                    "filerReportGuid": "ar-guid-12949-oct-v2",
                    "filerFilingCalendarGuid": "ar-cal-12949-oct",
                    "filerReportVersionId": 2,
                    "hasChild": True,
                    "isPaperFile": False,
                    "jurisdictionName": "Clarksville",
                    "jurisdictionTypeCode": "MPL",
                },
            ],
        }
    }
    fast_client = ArSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fast_payload)),
    )
    fast_adapter = ArSosAdapter(client=fast_client, data_dir=tmp_path / "data")
    fast_res = ingest_fast_tier_from_adapter(db_conn, fast_adapter, limit=10)
    db_conn.commit()
    fast_adapter.close()
    assert fast_res.tier == "fast"
    assert fast_res.reports_ingested == 2
    assert fast_res.unresolved_count == 0

    # Cold-cache Fast Tier on a brand-new amended filing -> followed by Verified Tier synthesis
    cold_item = {
        "reportName": "2026 Q2 Quarterly Report",
        "startDate": "04/01/2026",
        "endDate": "06/30/2026",
        "filedDate": "07/20/2026",
        "filerName": "Cold Cache Filer",
        "filerType": "Candidate",
        "officeName": "State Representative",
        "reportType": "Scheduled Financial Report",
        "reportStatus": "Amended",
        "filerEntityID": 99001,
        "filerReportGuid": "ar-cold-v2",
        "filerFilingCalendarGuid": "ar-cal-cold-q2",
        "filerReportVersionId": 2,
        "hasChild": True,
        "isPaperFile": False,
        "jurisdictionName": "State of Arkansas",
        "jurisdictionTypeCode": "ST",
    }
    cold_client = ArSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": {"totalItems": 1, "items": [cold_item]}})
        ),
    )
    cold_adapter = ArSosAdapter(client=cold_client, data_dir=tmp_path / "cold_data")
    cold_fast_res = ingest_fast_tier_from_adapter(db_conn, cold_adapter, limit=10)
    db_conn.commit()
    cold_adapter.close()
    assert cold_fast_res.unresolved_count == 0

    # Now Verified Tier ingests the same calendar chain with Amended='N' + Amended='Y' CSV rows
    cold_snap = tmp_path / "ar_snap_cold"
    cold_snap.mkdir(parents=True, exist_ok=True)
    cold_cat = json.loads((snap_dir / "public_filing_reports.json").read_text(encoding="utf-8"))
    cold_cat.append(cold_item)
    (cold_snap / "public_filing_reports.json").write_text(json.dumps(cold_cat), encoding="utf-8")
    _write_csv(
        cold_snap / "AR_TCON.csv",
        AR_TCON_HEADERS,
        [
            {
                "Filing Entity ID": "99001",
                "Entity Name": "Cold Cache Filer",
                "FilerType": "Candidate",
                "Transaction Type": "Contribution",
                "Transaction Sub Type": "Itemized Monetary",
                "Funding Source / Loan Source Type": "Individual",
                "Source Name": "Smith, Bob",
                "Source Address": "10 Main St, Little Rock, AR 72201",
                "Transaction Date": "05/01/2026",
                "Transaction Amount": "$100.00",
                "Transaction ID": "9901",
                "Report Filed Date": "07/15/2026",
                "Report Name": "2026 Q2 Quarterly Report",
                "Amended": "N",
            },
            {
                "Filing Entity ID": "99001",
                "Entity Name": "Cold Cache Filer",
                "FilerType": "Candidate",
                "Transaction Type": "Contribution",
                "Transaction Sub Type": "Itemized Monetary",
                "Funding Source / Loan Source Type": "Individual",
                "Source Name": "Smith, Bob",
                "Source Address": "10 Main St, Little Rock, AR 72201",
                "Transaction Date": "05/01/2026",
                "Transaction Amount": "$350.00",
                "Transaction ID": "9902",
                "Report Filed Date": "07/20/2026",
                "Report Name": "2026 Q2 Quarterly Report",
                "Amended": "Y",
            },
        ],
    )
    (cold_snap / "AR_TEXP.csv").write_text((snap_dir / "AR_TEXP.csv").read_text(encoding="utf-8"), encoding="utf-8")
    cold_ver_adapter = ArSosAdapter(local_dir_override=cold_snap)
    try:
        cold_ver_res = ingest_verified_from_adapter(
            db_conn,
            cold_ver_adapter,
            cycle_year=2026,
            data_dir=tmp_path / "cold_data",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        cold_ver_adapter.close()
    assert cold_ver_res.unresolved_count == 0
    assert verify_reconciliation_invariants(db_conn, source_system=AR_SOURCE_SYSTEM).our_bug_count == 0
    with portal_conn.cursor() as pcur:
        pcur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, superseded_at, tier, raised_cents
            FROM v_report_versions_history
            WHERE source_system = %s AND agency_filing_id IN ('ar-cold-v2:orig', 'ar-cold-v2')
            ORDER BY agency_filing_id;
            """,
            (AR_SOURCE_SYSTEM,),
        )
        cold_rows = {r["agency_filing_id"]: r for r in pcur.fetchall()}
        assert cold_rows["ar-cold-v2:orig"]["superseded_at"] is not None
        assert cold_rows["ar-cold-v2:orig"]["raised_cents"] == 10000
        assert cold_rows["ar-cold-v2"]["previous_agency_filing_id"] == "ar-cold-v2:orig"
        assert cold_rows["ar-cold-v2"]["tier"] == "verified"
        assert cold_rows["ar-cold-v2"]["raised_cents"] == 35000

    # Calendar check (America/Chicago CT 2026 deadlines)
    ad_cal = ArSosAdapter(local_dir_override=snap_dir)
    ad_cal._active_committee_ns_ids = ["ar_sos:filer:10432"]
    rules = ad_cal.expected_filing_calendar(2026)
    ad_cal.close()
    assert len(rules) == 5
    q1 = next(r for r in rules if "Q1" in (r.source_note or ""))
    assert q1.due_at.astimezone(timezone.utc).day in (15, 16)

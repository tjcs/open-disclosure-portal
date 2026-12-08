"""Unit and Postgres integration tests for Idaho SOS Sunshine (`id_sos`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.id_sos import ID_SOURCE_SYSTEM, IdSosAdapter
from adapters.id_sos.client import IdSosHttpClient
from adapters.id_sos.schemas import (
    ID_REQUIRED_COLUMNS,
    iter_id_csv_rows,
    validate_id_file_schema,
)
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

ID_TCON_HEADERS = list(ID_REQUIRED_COLUMNS["tcon"])
ID_TEXP_HEADERS = list(ID_REQUIRED_COLUMNS["texp"])


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="\r\n") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({h: r.get(h, "") for h in headers})


def _write_id_snapshot(snap_dir: Path) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)
    catalog = [
        # 1. Amended monthly report (hasChild=True, version 2) + covering monthly for Timed Notice
        {
            "reportName": "2026 May Monthly Report",
            "startDate": "05/01/2026",
            "endDate": "05/31/2026",
            "dueDate": "06/10/2026",
            "filedDate": "06/12/2026",
            "sortFiledDate": "2026-06-12T10:15:00",
            "filerName": "McGrane, Phil",
            "filerFirstName": "Phil",
            "filerLastName": "McGrane",
            "filerType": "Candidate",
            "filerTypeCode": "CAN",
            "officeName": "Secretary of State",
            "reportType": "Campaign Finance Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportStatus": "Amended",
            "reportVersion": "Amended",
            "filerEntityId": 1,
            "filerReportGuid": "id-guid-1-may-v2",
            "filerFilingCalendarGuid": "id-cal-1-may",
            "filerRegistrationGuid": "id-reg-1",
            "filerReportVersionId": 2,
            "hasChild": True,
            "isPaperFile": False,
            "jurisdictionName": "Idaho State",
            "districtName": "Statewide",
        },
        # 2. 48-hour Timed Contribution Notice covered by May Monthly Report
        {
            "reportName": "Timed Contribution Report",
            "startDate": "05/12/2026",
            "endDate": "05/12/2026",
            "dueDate": "05/14/2026",
            "filedDate": "05/13/2026",
            "sortFiledDate": "2026-05-13T14:00:00",
            "filerName": "McGrane, Phil",
            "filerFirstName": "Phil",
            "filerLastName": "McGrane",
            "filerType": "Candidate",
            "filerTypeCode": "CAN",
            "officeName": "Secretary of State",
            "reportType": "Timed Contribution Report",
            "reportTypeCode": "FPTCR",
            "reportStatus": "Original",
            "reportVersion": "Original",
            "filerEntityId": 1,
            "filerReportGuid": "id-guid-1-tcr-may",
            "filerFilingCalendarGuid": "id-cal-1-tcr-may",
            "filerRegistrationGuid": "id-reg-1",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Idaho State",
        },
        # 3. Uncovered Nov Timed Contribution Report (blank Report Name in TCON -> Timed Report Name fallback)
        {
            "reportName": "Timed Contribution Report",
            "startDate": "11/03/2026",
            "endDate": "11/03/2026",
            "dueDate": "11/05/2026",
            "filedDate": "11/03/2026",
            "sortFiledDate": "2026-11-03T16:30:00",
            "filerName": "McGrane, Phil",
            "filerFirstName": "Phil",
            "filerLastName": "McGrane",
            "filerType": "Candidate",
            "filerTypeCode": "CAN",
            "officeName": "Secretary of State",
            "reportType": "Timed Contribution Report",
            "reportTypeCode": "FPTCR",
            "reportStatus": "Original",
            "reportVersion": "Original",
            "filerEntityId": 1,
            "filerReportGuid": "id-guid-1-tcr-nov",
            "filerFilingCalendarGuid": "id-cal-1-tcr-nov",
            "filerRegistrationGuid": "id-reg-1",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Idaho State",
        },
        # 4. PAC with Parent IE + multi-candidate splits + orphan Amended='Y' split-only IE
        {
            "reportName": "2026 October Monthly Report",
            "startDate": "10/01/2026",
            "endDate": "10/31/2026",
            "dueDate": "11/10/2026",
            "filedDate": "11/10/2026",
            "sortFiledDate": "2026-11-10T11:00:00",
            "filerName": "Idaho Legacy Action Fund",
            "filerType": "Political Committee",
            "filerTypeCode": "PAC",
            "reportType": "Campaign Finance Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportStatus": "Original",
            "reportVersion": "Original",
            "filerEntityId": 320,
            "filerReportGuid": "id-guid-320-oct",
            "filerFilingCalendarGuid": "id-cal-320-oct",
            "filerRegistrationGuid": "id-reg-320",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Idaho State",
        },
        # 5. Prior-cycle 2025 Annual Report filed Jan 2026 -> must be excluded from 2026 tree
        {
            "reportName": "2025 Annual Report",
            "startDate": "01/01/2025",
            "endDate": "12/31/2025",
            "dueDate": "01/10/2026",
            "filedDate": "01/08/2026",
            "sortFiledDate": "2026-01-08T09:00:00",
            "filerName": "Prior Cycle Committee",
            "filerType": "Political Committee",
            "filerTypeCode": "PAC",
            "reportType": "Campaign Finance Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportStatus": "Original",
            "reportVersion": "Original",
            "filerEntityId": 900,
            "filerReportGuid": "id-guid-900-2025-ann",
            "filerFilingCalendarGuid": "id-cal-900-2025-ann",
            "filerRegistrationGuid": "id-reg-900",
            "filerReportVersionId": 1,
            "hasChild": False,
            "isPaperFile": False,
            "jurisdictionName": "Idaho State",
        },
    ]
    (snap_dir / "public_filing_reports.json").write_text(json.dumps(catalog), encoding="utf-8")

    tcon_rows = [
        # Itemized contribution with residential street + dirty street token in City
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "10001",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized",
            "Contributor Type": "Person",
            "Contributor Last Name": "Forney",
            "Contributor First Name": "Kari",
            "Contributor Address Line 1": "1403 N Harrison Blvd",
            "Contributor Address Line 2": "Apt 2B",
            "Contributor Address City": "Boise",
            "Contributor Address State": "ID",
            "Contributor Address Zip Code": '="83702"',
            "Transaction Date": "05/12/2026",
            "Transaction Amount": "$1,000.00",
            "Transaction Description": "Primary donation",
            "Amended": "N",
            "Timed Report Name": "Timed Contribution Report",
            "Timed Report Date": "05/13/2026",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # Unitemized contribution + dirty street inside City column
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "10002",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Unitemized",
            "Contributor Address City": "2185 E. Freedom Lane",
            "Contributor Address State": "ID",
            "Contributor Address Zip Code": '="83704"',
            "Transaction Date": "05/15/2026",
            "Transaction Amount": "$250.00",
            "Amended": "N",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # In-Kind contribution (excluded from cash raised_cents, tracked in inkind_cents)
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "10003",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "In-Kind",
            "Contributor Type": "Company",
            "Contributor Company Name": "Boise Catering LLC",
            "Contributor Address Line 1": "500 Secret Catering Way",
            "Contributor Address City": "Boise",
            "Contributor Address State": "ID",
            "Contributor Address Zip Code": '="83702"',
            "Transaction Date": "05/20/2026",
            "Transaction Amount": "$400.00",
            "Transaction Description": "Event food",
            "Amended": "N",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # Loan Received (excluded from cash raised_cents, tracked in loans_cents)
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "10004",
            "Transaction Type": "Loan Received",
            "Contributor Type": "Self",
            "Contributor Last Name": "McGrane",
            "Contributor First Name": "Phil",
            "Contributor Address Line 1": "777 Private Home Dr",
            "Contributor Address City": "Boise",
            "Contributor Address State": "ID",
            "Contributor Address Zip Code": '="83702"',
            "Transaction Date": "05/21/2026",
            "Transaction Amount": "$5,000.00",
            "Amended": "N",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # Blank Report Name -> falls back to Timed Contribution Report (11/03/2026)
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "10005",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized",
            "Contributor Type": "Person",
            "Contributor Last Name": "Ward",
            "Contributor First Name": "Phil",
            "Contributor Address Line 1": "601 E Front Ave., 804",
            "Contributor Address City": "Coeur d'Alene",
            "Contributor Address State": "ID",
            "Contributor Address Zip Code": '="83814-3814"',
            "Transaction Date": "11/03/2026",
            "Transaction Amount": "$1,500.00",
            "Amended": "N",
            "Timed Report Name": "Timed Contribution Report",
            "Timed Report Date": "11/03/2026",
            "Report Name": "",
            "Report Filed Date": "",
        },
    ]
    _write_csv(snap_dir / "ID_TCON.csv", ID_TCON_HEADERS, tcon_rows)

    texp_rows = [
        # Regular operating expenditure
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "20001",
            "Transaction Type": "Expenditure",
            "Transaction Sub Type": "Itemized",
            "Purpose": "P - Postage",
            "Payee Type": "Company",
            "Payee Company Name": "Boise Print Works",
            "Payee Address Line 1": "800 Secret Vendor St",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83702"',
            "Transaction Date": "05/18/2026",
            "Transaction Amount": "$350.00",
            "Transaction Description": "Mailer postage",
            "Amended": "N",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # Loan Payment with Idaho's bogus Amount Applied='$0.00' & Stance='Oppose' -> MUST NOT be IE!
        {
            "Filing Entity ID": "1",
            "Filing Entity Name": "McGrane, Phil",
            "Campaign Name": "McGrane for Idaho",
            "Registration Type": "Candidate",
            "Transaction Id": "20002",
            "Transaction Type": "Loan Payment",
            "Payee Type": "Self",
            "Payee Last Name": "McGrane",
            "Payee First Name": "Phil",
            "Payee Address Line 1": "777 Private Home Dr",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83702"',
            "Transaction Date": "05/25/2026",
            "Transaction Amount": "$1,000.00",
            "Stance": "Oppose",
            "Amount Applied": "$0.00",
            "Amended": "N",
            "Report Name": "2026 May Monthly Report",
            "Report Filed Date": "06/12/2026",
        },
        # Parent IE row ($600.00) + two candidate split rows ($300 + $300) -> spent_cents MUST be $600.00!
        {
            "Filing Entity ID": "320",
            "Filing Entity Name": "Idaho Legacy Action Fund",
            "Registration Type": "Political Committee",
            "Transaction Id": "30001",
            "Transaction Type": "Independent Expenditure/ Electioneering Communication",
            "Transaction Sub Type": "Independent Expenditure",
            "Purpose": "L - Literature, Brochures, Printing",
            "Payee Type": "Company",
            "Payee Company Name": "Communications Et Al",
            "Payee Address Line 1": "PO Box 1372",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83701"',
            "Transaction Date": "10/15/2026",
            "Transaction Amount": "$600.00",
            "Amended": "N",
            "Timed Report Name": "Independent Expenditure Report",
            "Timed Report Date": "10/16/2026",
            "Report Name": "2026 October Monthly Report",
            "Report Filed Date": "11/10/2026",
        },
        {
            "Filing Entity ID": "320",
            "Filing Entity Name": "Idaho Legacy Action Fund",
            "Registration Type": "Political Committee",
            "Transaction Id": "30001",
            "Transaction Type": "Independent Expenditure/ Electioneering Communication",
            "Transaction Sub Type": "Independent Expenditure",
            "Purpose": "L - Literature, Brochures, Printing",
            "Payee Type": "Company",
            "Payee Company Name": "Communications Et Al",
            "Payee Address Line 1": "PO Box 1372",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83701"',
            "Transaction Date": "10/15/2026",
            "Transaction Amount": "$600.00",
            "Candidate Supported/Opposed": "Ricks, Douglas T",
            "Candidate Office Sought": "State Senator",
            "Measure Supported/Opposed": "Douglas T Ricks",
            "Stance": "Support",
            "Amount Applied": "$300.00",
            "Amended": "N",
            "Report Name": "2026 October Monthly Report",
            "Report Filed Date": "11/10/2026",
        },
        {
            "Filing Entity ID": "320",
            "Filing Entity Name": "Idaho Legacy Action Fund",
            "Registration Type": "Political Committee",
            "Transaction Id": "30001",
            "Transaction Type": "Independent Expenditure/ Electioneering Communication",
            "Transaction Sub Type": "Independent Expenditure",
            "Purpose": "L - Literature, Brochures, Printing",
            "Payee Type": "Company",
            "Payee Company Name": "Communications Et Al",
            "Payee Address Line 1": "PO Box 1372",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83701"',
            "Transaction Date": "10/15/2026",
            "Transaction Amount": "$600.00",
            "Candidate Supported/Opposed": "",
            "Measure Supported/Opposed": "Proposition 1: Reproductive Freedom and Privacy Act",
            "Stance": "Oppose",
            "Amount Applied": "$300.00",
            "Amended": "N",
            "Report Name": "2026 October Monthly Report",
            "Report Filed Date": "11/10/2026",
        },
        # Orphan split-only IE (Amended='Y', no parent row) -> $125 + $125 = $250 added to spent_cents!
        {
            "Filing Entity ID": "320",
            "Filing Entity Name": "Idaho Legacy Action Fund",
            "Registration Type": "Political Committee",
            "Transaction Id": "30002",
            "Transaction Type": "Independent Expenditure/ Electioneering Communication",
            "Transaction Sub Type": "Independent Expenditure",
            "Purpose": "P - Postage",
            "Payee Type": "Company",
            "Payee Company Name": "Communications Et Al",
            "Payee Address Line 1": "PO Box 1372",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83701"',
            "Transaction Date": "10/20/2026",
            "Transaction Amount": "$250.00",
            "Candidate Supported/Opposed": "Herndon, Scott",
            "Stance": "Support",
            "Amount Applied": "$125.00",
            "Amended": "Y",
            "Report Name": "2026 October Monthly Report",
            "Report Filed Date": "11/10/2026",
        },
        {
            "Filing Entity ID": "320",
            "Filing Entity Name": "Idaho Legacy Action Fund",
            "Registration Type": "Political Committee",
            "Transaction Id": "30002",
            "Transaction Type": "Independent Expenditure/ Electioneering Communication",
            "Transaction Sub Type": "Independent Expenditure",
            "Purpose": "P - Postage",
            "Payee Type": "Company",
            "Payee Company Name": "Communications Et Al",
            "Payee Address Line 1": "PO Box 1372",
            "Payee Address City": "Boise",
            "Payee Address State": "ID",
            "Payee Address Zip Code": '="83701"',
            "Transaction Date": "10/20/2026",
            "Transaction Amount": "$250.00",
            "Candidate Supported/Opposed": "Guthrie, Jim",
            "Stance": "Oppose",
            "Amount Applied": "$125.00",
            "Amended": "Y",
            "Report Name": "2026 October Monthly Report",
            "Report Filed Date": "11/10/2026",
        },
    ]
    _write_csv(snap_dir / "ID_TEXP.csv", ID_TEXP_HEADERS, texp_rows)
    return snap_dir


def test_id_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "ID_TEXP.csv"
    bad_csv.write_text("Filing Entity ID,Amount\r\n1,100\r\n", encoding="utf-8")
    res = validate_id_file_schema("texp", bad_csv)
    assert res.is_valid is False
    assert any("Missing required columns" in e for e in res.errors)

    bad_role = validate_id_file_schema("unknown_role", bad_csv)
    assert bad_role.is_valid is False

    bad_cat = tmp_path / "catalog.json"
    bad_cat.write_text('{"not": "a list"}', encoding="utf-8")
    res_cat = validate_id_file_schema("catalog", bad_cat)
    assert res_cat.is_valid is False


def test_id_csv_mojibake_unescaped_quotes_and_rfc4180(tmp_path: Path) -> None:
    # 1. TCON mojibake `,Äô` + valid RFC 4180 escaped `""` + Excel formula zip
    tcon_csv = tmp_path / "tcon_moj.csv"
    tcon_csv.write_text(
        ",".join(ID_TCON_HEADERS) + "\r\n"
        '219,"Pickens, Terri ",Terri For Idaho,Candidate,469521,Contribution,Itemized,Person,'
        'D,ÄôAgostino,Joyce,,"419 O,ÄôFarrell Street",,Coeur d,ÄôAlene,ID,="83814-3814",'
        '10/21/2026,$25.00,$0.00,$0.00,General,2026,"He said ""yes"", then gave",N,,,'
        '2026 October Monthly Report,11/10/2026\r\n',
        encoding="utf-8",
    )
    mal: list[tuple[int, int, str]] = []
    rows = list(iter_id_csv_rows(tcon_csv, malformed_collector=mal))
    assert not mal
    assert len(rows) == 1
    assert rows[0]["Contributor Last Name"] == "D'Agostino"
    assert rows[0]["Contributor Address Line 1"] == "419 O'Farrell Street"
    assert rows[0]["Contributor Address City"] == "Coeur d'Alene"
    assert rows[0]["Contributor Address Zip Code"] == "83814-3814"
    assert rows[0]["Transaction Description"] == 'He said "yes", then gave'

    # 2. TEXP unescaped inch marks (`1" x 4", White`) and single-quoted nickname + doubled close (`'Bud""`)
    texp_csv = tmp_path / "texp_quotes.csv"
    texp_csv.write_text(
        ",".join(ID_TEXP_HEADERS) + "\r\n"
        '320,Idaho Legacy Action Fund,,Political Committee,398000,'
        'Independent Expenditure/ Electioneering Communication,Independent Expenditure,'
        '"L - Literature, Brochures, Printing",Company,,,Communications Et Al,PO Box 1372,,'
        'Boise,ID,="83701",05/15/2026,$607.38,,,,05/16/2026,,"Corbus, Franklin \'Bud"",'
        'County Commissioner,"Corbus, Franklin \'Bud"",Support,$121.47,N,,,2026 May Monthly Report,06/10/2026\r\n'
        '3763,"Hall, Sean ",Sean Hall for Idaho,Candidate,393199,Expenditure,Itemized,'
        '"O - Other Advertising",Company,,,Amazon,410 Terry Ave N,,Seattle,WA,="98121",'
        '04/29/2026,$12.71,Primary,2026,"Avery Labels, 1" x 4", White, 500 Blank Labels ",,,,,,,,'
        'N,,,2026 April Monthly Report,05/09/2026\r\n',
        encoding="utf-8",
    )
    mal2: list[tuple[int, int, str]] = []
    erows = list(iter_id_csv_rows(texp_csv, malformed_collector=mal2))
    assert not mal2
    assert len(erows) == 2
    assert erows[0]["Candidate Supported/Opposed"] == "Corbus, Franklin 'Bud'"
    assert erows[0]["Amount Applied"] == "$121.47"
    assert erows[1]["Transaction Amount"] == "$12.71"
    assert '1" x 4", White' in erows[1]["Transaction Description"]


def test_id_parser_totals_ie_splits_privacy_and_lineage(tmp_path: Path) -> None:
    snap_dir = _write_id_snapshot(tmp_path / "id_snap")
    adapter = IdSosAdapter(local_dir_override=snap_dir)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "dl")
        for role, fp in dl.extracted_files.items():
            assert adapter.validate_file_schema(role, fp).is_valid

        batches = list(adapter.iter_parsed_batches(dl.extracted_files, "id-unit-batch", chunk_size=2))
        assert len(batches) >= 2
        committees = [c for b in batches for c in b.committees]
        lrs = {lr.logical_report_id: lr for b in batches for lr in b.logical_reports}
        versions = {rv.agency_filing_id: rv for b in batches for rv in b.versions}
        lines_by_vid: dict[str, list] = {}
        all_lines = []
        for b in batches:
            for ln in b.lines:
                lines_by_vid.setdefault(ln.version_id, []).append(ln)
                all_lines.append(ln)

        # Prior-cycle 2025 Annual Report must NOT appear in 2026 tree
        assert "id-guid-900-2025-ann" not in versions
        assert {c.agency_filer_id for c in committees} == {"1", "320"}

        # Amended May Monthly Report has synthesized superseded :orig node + active v2 tip
        assert "id-guid-1-may-v2:orig" in versions
        assert "id-guid-1-may-v2" in versions
        v_orig = versions["id-guid-1-may-v2:orig"]
        v_may = versions["id-guid-1-may-v2"]
        assert "superseded_lines_omitted_in_bulk_export" in v_orig.excluded_schedules
        assert v_may.previous_agency_filing_id == "id-guid-1-may-v2:orig"
        # Cash raised = $1,000 itemized + $250 unitemized = $1,250 (excludes $400 in-kind & $5,000 loan!)
        assert v_may.raised_cents == 125000
        assert v_may.unitemized_raised_cents == 25000
        assert v_may.inkind_cents == 40000
        assert v_may.loans_cents == 500000
        # Cash spent = $350 (excludes $1,000 Loan Payment!)
        assert v_may.spent_cents == 35000

        # Loan Payment with bogus Amount Applied='$0.00' / Stance='Oppose' must stay in loans, NOT IE!
        loan_pay = next(ln for ln in lines_by_vid[v_may.version_id] if ln.tx_code == "TLPAY")
        assert loan_pay.schedule == "loans"
        assert loan_pay.targeted_candidate_name is None
        assert loan_pay.is_supported is None

        # Blank Report Name fell back to Nov Timed Contribution Report ($1,500)
        v_tcr_nov = versions["id-guid-1-tcr-nov"]
        assert v_tcr_nov.raised_cents == 150000
        assert lrs[v_tcr_nov.logical_report_id].is_fast_notice is True
        assert lrs[v_tcr_nov.logical_report_id].report_family == "deposit_notice"

        # PAC October Monthly Report: $600 parent IE + $250 orphan split IE = $850 (NO double-counting!)
        v_pac = versions["id-guid-320-oct"]
        assert v_pac.spent_cents == 85000
        pac_lines = lines_by_vid[v_pac.version_id]
        ie_splits = [ln for ln in pac_lines if ln.tx_code == "TIE_SPLIT"]
        assert len(ie_splits) == 2
        assert all(ln.schedule == "ie_direct" and ln.is_subitem and ln.is_excluded_from_cover for ln in ie_splits)
        by_target = {ln.targeted_candidate_name: ln for ln in pac_lines if ln.targeted_candidate_name}
        assert by_target["Ricks, Douglas T"].is_supported is True
        assert by_target["Ricks, Douglas T"].amount_cents == 30000
        assert by_target["Proposition 1: Reproductive Freedom and Privacy Act"].is_supported is False
        assert by_target["Proposition 1: Reproductive Freedom and Privacy Act"].participant_role == "ballot_question"
        assert by_target["Herndon, Scott"].schedule == "ie_misc"
        assert by_target["Herndon, Scott"].amount_cents == 12500
        assert by_target["Guthrie, Jim"].is_supported is False

        # Strict privacy: zero street leaks in city, dirty `2185 E. Freedom Lane` moved to raw_street_address
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
        unitem_line = next(ln for ln in all_lines if ln.tx_code == "TCON_U")
        assert unitem_line.city is None
        assert unitem_line.raw_street_address == "2185 E. Freedom Lane"

        # Lineage + Reconciliation invariant: 0 unresolved, 0 our_bug
        idx = BulkLineageIndex(ID_SOURCE_SYSTEM)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        for rv in versions.values():
            lr = lrs[rv.logical_report_id]
            res_lr, _, _, _, lres = idx.resolve_new_version(
                logical_report=lr,
                version=rv,
                release_id=1,
                observed_at=now,
            )
            assert lres.version_status != "unresolved"
            rec = reconcile_report(
                rv.model_copy(update={"version_status": lres.version_status}),
                lines_by_vid.get(rv.version_id, []),
                logical_report=res_lr,
            )
            assert rec.reconciliation_gap_class != "our_bug"
        assert not idx.pending_unresolved_ids

        # Calendar (America/Boise MT 12 monthly checkpoints with weekend/holiday rollover)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == 2 * 12
        dec_rule = next(r for r in rules if r.report_family == "year_end")
        # Jan 10, 2027 is Sunday -> rolls to Mon Jan 11, 2027 23:59:59 MST = Jan 12, 2027 06:59:59 UTC
        assert dec_rule.due_at == datetime(2027, 1, 12, 6, 59, 59, tzinfo=timezone.utc)
        assert len(adapter.coverage_exclusions()) >= 3
        assert "sunshine.voteidaho.gov" in adapter.official_committee_url("1")
        assert "sunshine.voteidaho.gov" in adapter.official_filing_url("id-guid-1-may-v2")
    finally:
        adapter.close()


def test_id_http_client_fast_tier_and_catalog_cutoff(tmp_path: Path) -> None:
    calls: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else {}
        calls.append((req.url.path, body))
        if req.url.path.endswith("/GetPublicFilingReports"):
            page = body.get("pageNumber", 1)
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "data": {
                            "totalItems": 1000,
                            "items": [
                                {
                                    "filerReportGuid": "guid-2026-1",
                                    "filerFilingCalendarGuid": "cal-2026-1",
                                    "filerEntityId": 42,
                                    "filerName": "Boise Civic PAC",
                                    "filerType": "Political Committee",
                                    "filerTypeCode": "PAC",
                                    "reportName": "2026 November Monthly Report",
                                    "reportType": "Campaign Finance Disclosure Report",
                                    "reportTypeCode": "FPCFDR",
                                    "reportStatus": "Amended",
                                    "filerReportVersionId": 2,
                                    "hasChild": True,
                                    "startDate": "11/01/2026",
                                    "endDate": "11/30/2026",
                                    "filedDate": "12/08/2026",
                                    "sortFiledDate": "2026-12-08T08:00:00",
                                }
                            ] * 500,
                        }
                    },
                )
            # Page 2 starts strictly before 2026-01-01 -> pagination stops cleanly!
            return httpx.Response(
                200,
                json={
                    "data": {
                        "totalItems": 1000,
                        "items": [
                            {
                                "filerReportGuid": "guid-2025-old",
                                "filerFilingCalendarGuid": "cal-2025-old",
                                "filerEntityId": 42,
                                "filerName": "Boise Civic PAC",
                                "reportName": "2025 November Monthly Report",
                                "reportType": "Campaign Finance Disclosure Report",
                                "filedDate": "12/10/2025",
                                "sortFiledDate": "2025-12-10T08:00:00",
                            }
                        ],
                    }
                },
            )
        return httpx.Response(200, json={"data": {"items": []}})

    client = IdSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        # Verify catalog pagination stops once crossing 2026-01-01
        cache_file = tmp_path / "catalog.json"
        cat = client.fetch_or_refresh_catalog(cache_path=cache_file, cycle_year=2026)
        assert len(cat) == 501
        assert cache_file.exists()

        # Verify Fast Tier stub + detail bundle
        adapter = IdSosAdapter(client=client, data_dir=tmp_path)
        stubs = adapter.fetch_recent_index(limit=10)
        assert len(stubs) == 1  # deduplicated by filerReportGuid
        assert stubs[0].agency_filing_id == "guid-2026-1"
        assert stubs[0].is_amendment is True
        assert stubs[0].previous_agency_filing_id == "guid-2026-1:orig"
        bundle = adapter.fetch_filing_detail("guid-2026-1")
        assert bundle is not None
        assert bundle.version.tier == "fast"
        assert bundle.version.previous_agency_filing_id == "guid-2026-1:orig"
    finally:
        client.close()


def test_id_sos_end_to_end_ingest_amendments_notices_and_privacy(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap_dir = _write_id_snapshot(tmp_path / "id_snap_pg")
    adapter = IdSosAdapter(local_dir_override=snap_dir)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert res.status == "committed"
    assert res.unresolved_count == 0
    assert res.covered_notices_marked >= 1
    assert verify_reconciliation_invariants(db_conn, source_system=ID_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        # Privacy check: zero residential streets in allowlisted lines
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (ID_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) == 12
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in ("1403 N Harrison", "500 Secret Catering", "777 Private Home", "800 Secret Vendor", "2185 E. Freedom"):
                assert secret not in blob

        # Notice Coverage Rule linked May Timed Contribution Report to May Monthly Report
        cur.execute(
            """
            SELECT agency_filing_id, covered_by_report_id
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id IN ('id-guid-1-tcr-may', 'id-guid-1-tcr-nov');
            """,
            (ID_SOURCE_SYSTEM,),
        )
        cov = {r["agency_filing_id"]: r["covered_by_report_id"] for r in cur.fetchall()}
        assert cov["id-guid-1-tcr-may"] == "id_sos:logical:id-cal-1-may"
        assert cov["id-guid-1-tcr-nov"] is None

        # Targeted IEs surfaced in v_targeted_ies
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s AND targeted_candidate_name IS NOT NULL;
            """,
            (ID_SOURCE_SYSTEM,),
        )
        ies = {r["targeted_candidate_name"]: (r["is_supported"], r["amount_cents"]) for r in cur.fetchall()}
        assert ies["Ricks, Douglas T"] == (True, 30000)
        assert ies["Proposition 1: Reproductive Freedom and Privacy Act"] == (False, 30000)
        assert ies["Herndon, Scott"] == (True, 12500)
        assert ies["Guthrie, Jim"] == (False, 12500)

    # Cold-cache Fast Tier poll on a new amended report -> zero unresolved
    fast_item = {
        "reportName": "2026 November Monthly Report",
        "startDate": "11/01/2026",
        "endDate": "11/30/2026",
        "dueDate": "12/10/2026",
        "filedDate": "12/08/2026",
        "sortFiledDate": "2026-12-08T09:00:00",
        "filerName": "Cold Cache ID Candidate",
        "filerType": "Candidate",
        "filerTypeCode": "CAN",
        "reportType": "Campaign Finance Disclosure Report",
        "reportTypeCode": "FPCFDR",
        "reportStatus": "Amended",
        "filerEntityId": 55501,
        "filerReportGuid": "id-cold-v2",
        "filerFilingCalendarGuid": "id-cal-cold-nov",
        "filerRegistrationGuid": "id-reg-55501",
        "filerReportVersionId": 2,
        "hasChild": True,
        "isPaperFile": False,
    }
    fast_client = IdSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"data": {"totalItems": 1, "items": [fast_item]}})
        ),
    )
    fast_ad = IdSosAdapter(client=fast_client, data_dir=tmp_path / "cold_data")
    try:
        fast_res = ingest_fast_tier_from_adapter(db_conn, fast_ad, limit=10)
        db_conn.commit()
    finally:
        fast_ad.close()
    assert fast_res.tier == "fast"
    assert fast_res.reports_ingested == 1
    assert fast_res.unresolved_count == 0

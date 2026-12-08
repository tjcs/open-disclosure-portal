"""Unit and Postgres integration tests for shared `_ethics_portal` & `ga_peachfile` StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import (
    clean_excel_str,
    parse_comma_address,
    sanitize_city_field,
    sanitize_zip_code,
)
from adapters._ethics_portal.client import EthicsPortalHttpClient
from adapters._ethics_portal.schemas import iter_ethics_csv_rows
from adapters.ga_peachfile import GA_SOURCE_SYSTEM, GaPeachfileAdapter
from adapters.ga_peachfile.client import GaPeachfileHttpClient
from adapters.ga_peachfile.schemas import validate_ga_file_schema
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

GA_TCON_HEADERS = [
    "Filing Entity ID", "Filing Entity Name", "Campaign Committee Name",
    "Registration Type", "Registration Subtype", "Transaction Id",
    "Transaction Type", "Transaction Sub Type", "Financial Institution Name",
    "Contributor Type", "Contributor Last Name", "Contributor First Name",
    "Contributor Middle Name", "Contributor Country",
    "Contributor Address Line 1", "Contributor Address Line 2",
    "Contributor Address City", "Contributor Address State",
    "Contributor Address Zip Code", "Fiduciary Relationship",
    "Fiduciary Relationship Details",
    "Person Responsible for Loan Repayment Last Name",
    "Person Responsible for Loan Repayment First Name",
    "Person Responsible for Loan Repayment Middle Name",
    "Person Responsible for Loan Repayment Address line 1",
    "Person Responsible for Loan Repayment Address line 2",
    "Person Responsible for Loan Repayment City",
    "Person Responsible for Loan Repayment State",
    "Person Responsible for Loan Repayment Zip Code",
    "Contributor/Person Responsible for Loan Occupation",
    "Contributor/Person Responsible for Loan Employer",
    "Regulated Entity", "Regulated Entity Name",
    "Transaction Date", "Transaction Amount", "Election Type", "Election Year",
    "Transaction Description", "Amended", "Timed Report Name",
    "Timed Report Filed Date", "Disclosure Report Name", "Report Filed Date",
]

GA_TEXP_HEADERS = [
    "Filing Entity Id", "Filing Entity Name ", "Campaign Committee Name",
    "Registration Type", "Registration Sub-Type", "Transaction ID",
    "Transaction Type", "Transaction Sub Type", "Purpose",
    "Number of Unitemized Transactions", "Payee Type", "Payee Last Name",
    "Payee First Name", "Payee Middle Name", "Payee Country",
    "Payee Address Line 1", "Payee Address Line 2", "Payee Address City",
    "Payee Address State", "Payee Address Zip Code", "Payee Occupation",
    "Payee Employer", "Credit Card Holder", "End Recipient Id",
    "End Recipient Type", "End Recipient Last Name", "End Recipient First Name",
    "End Recipient Middle Name", "End Recipient Country",
    "End Recipient Address 1", "End Recipient Address 2", "End Recipient City",
    "End Recipient State", "End Recipient Zip Code", "End Recipient Occupation",
    "End Recipient Transaction Amount", "End Recipient Transaction Description",
    "Candidate/Ballot Question/Constitutional Amendment",
    "Candidate/Measure Mentioned in the Independent Expenditure",
    "Candidate Office Sought", "Stance", "Transaction Date",
    "Transaction Amount", "Election Type", "Election Year",
    "Transaction Description", "Amended", "Timed Report Name",
    "Timed Report Filed Date", "Report Name", "Report Filed Date",
]

GA_TINVT_HEADERS = [
    "Filing Entity Id", "Filing Entity Name ", "Campaign Committee Name",
    "Registration Type", "Registration Subtype", "Transaction ID",
    "Transaction Type", "Investment Name", "Investment Account Number",
    "Type of Institution/Person Holding Account Details",
    "Institution/Person Holding Account Details Last Name",
    "Institution/Person Holding Account Details First Name",
    "Institution/Person Holding Account Details Middle Name",
    "Institution/Person Holding Account Details Country",
    "Institution/Person Holding Account Details Address 1",
    "Institution/Person Holding Account Details Address 2",
    "Institution/Person Holding Account Details City",
    "Institution/Person Holding Account Details State",
    "Institution/Person Holding Account Details Zip Code",
    "Person Holding Account Details Occupation",
    "Person Holding Account Details Employer",
    "Transaction Date", "Investment Transaction Amount",
    "Person(s) Involved in Transaction", "Profit/Loss",
    "Election Type", "Election Year", "Investment Description",
    "Amended", "Timed Report Name", "Timed Report Filed Date",
    "Report Name", "Report Filed Date",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="\r\n") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({h: r.get(h, "") for h in headers})


def _write_ga_snapshot(snap_dir: Path) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)
    catalog = [
        # 1. Amended CCDR with childResults v1 (superseded, no bulk rows) -> v2 (latest, bulk rows)
        {
            "filerReportId": 1676,
            "filerReportGuid": "ga-guid-ccdr-v2",
            "filerRegistrationGuid": "ga-reg-104125",
            "filerEntityId": 104125,
            "hasChild": True,
            "filerFirstName": "William",
            "filerLastName": "Harris",
            "startDate": "2026-02-01T00:00:00",
            "endDate": "2026-04-30T00:00:00",
            "reportName": "2026 Apr 30 CCDR",
            "dueDate": "2026-04-30T00:00:00",
            "filedDate": "2026-05-05T11:03:49",
            "filerName": "Committee to Elect William Harris",
            "filerTypeCode": "CC",
            "candidateCommitteeName": "Committee to Elect William Harris",
            "officeName": "State Representative",
            "districtName": "126",
            "partyAffiliationCode": "REP",
            "partyAffiliationName": "Republican",
            "filerType": "Campaign Committee",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": 2,
            "isNoActivityReport": False,
            "reportStatus": "Amended",
            "isAmended": False,
            "isPaperFile": False,
            "childResults": {
                "totalItems": 2,
                "items": [
                    {
                        "filerReportGuid": "ga-guid-ccdr-v1",
                        "filerFilingCalendarGuid": "ga-cal-104125-apr",
                        "filerReportVersionID": 1,
                        "reportName": "2026 Apr 30 CCDR",
                        "startDate": "2026-02-01T00:00:00",
                        "endDate": "2026-04-30T00:00:00",
                        "filedDate": "2026-04-30T10:00:00",
                        "reportStatus": "Original",
                        "reportType": "Campaign Contribution Disclosure Report",
                        "isPaperFile": False,
                    },
                    {
                        "filerReportGuid": "ga-guid-ccdr-v2",
                        "filerFilingCalendarGuid": "ga-cal-104125-apr",
                        "filerReportVersionID": 2,
                        "reportName": "2026 Apr 30 CCDR",
                        "startDate": "2026-02-01T00:00:00",
                        "endDate": "2026-04-30T00:00:00",
                        "filedDate": "2026-05-05T11:03:49",
                        "reportStatus": "Version 2",
                        "reportType": "Campaign Contribution Disclosure Report",
                        "isPaperFile": False,
                    },
                ],
            },
        },
        # 2. Two Business Day Notice covered by 2026 Oct 20 CCDR (pre_election)
        {
            "filerReportId": 1701,
            "filerReportGuid": "ga-guid-tdr-1",
            "filerRegistrationGuid": "ga-reg-104125",
            "filerEntityId": 104125,
            "hasChild": False,
            "startDate": "2026-09-10T00:00:00",
            "endDate": "2026-09-10T00:00:00",
            "reportName": "Two Business Day Report",
            "filedDate": "2026-09-11T09:00:00",
            "filerName": "Committee to Elect William Harris",
            "filerTypeCode": "CC",
            "filerType": "Campaign Committee",
            "filingCycleYear": "2026",
            "reportType": "Two Business Day Report",
            "reportTypeCode": "TDR",
            "reportVersionId": 1,
            "isNoActivityReport": False,
            "reportStatus": "Original",
            "isPaperFile": False,
            "childResults": {
                "items": [
                    {
                        "filerReportGuid": "ga-guid-tdr-1",
                        "filerFilingCalendarGuid": "ga-cal-104125-tdr1",
                        "filerReportVersionID": 1,
                        "reportName": "Two Business Day Report",
                        "filedDate": "2026-09-11T09:00:00",
                        "reportStatus": "Original",
                    }
                ]
            },
        },
        {
            "filerReportId": 1702,
            "filerReportGuid": "ga-guid-ccdr-oct",
            "filerRegistrationGuid": "ga-reg-104125",
            "filerEntityId": 104125,
            "hasChild": False,
            "startDate": "2026-08-01T00:00:00",
            "endDate": "2026-10-20T00:00:00",
            "reportName": "2026 Oct 20 CCDR",
            "dueDate": "2026-10-20T00:00:00",
            "filedDate": "2026-10-20T15:00:00",
            "filerName": "Committee to Elect William Harris",
            "filerTypeCode": "CC",
            "filerType": "Campaign Committee",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": 1,
            "isNoActivityReport": True,
            "reportStatus": "Original",
            "isPaperFile": False,
        },
        # 3. No-Activity CCDR ($0 matched)
        {
            "filerReportId": 1800,
            "filerReportGuid": "ga-guid-noact",
            "filerRegistrationGuid": "ga-reg-108049",
            "filerEntityId": 108049,
            "hasChild": False,
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-01-31T00:00:00",
            "reportName": "2026 Jan 31 CCDR",
            "filedDate": "2026-02-02T13:07:06",
            "filerName": "Thomas, Nadine",
            "filerTypeCode": "CAN",
            "filerType": "Candidate",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": 1,
            "isNoActivityReport": True,
            "reportStatus": "Original",
            "isPaperFile": False,
        },
        # 4. Paper-filed report (paper_keyed_only) + Independent Expenditure committee report
        {
            "filerReportId": 1900,
            "filerReportGuid": "ga-guid-paper",
            "filerRegistrationGuid": "ga-reg-109999",
            "filerEntityId": 109999,
            "hasChild": False,
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-01-31T00:00:00",
            "reportName": "2026 Jan 31 CCDR",
            "filedDate": "2026-02-02T10:00:00",
            "filerName": "Paper Filer Committee",
            "filerTypeCode": "CAN",
            "filerType": "Candidate",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": 1,
            "isNoActivityReport": False,
            "reportStatus": "Original",
            "isPaperFile": True,
        },
        {
            "filerReportId": 2000,
            "filerReportGuid": "ga-guid-ie-rep",
            "filerRegistrationGuid": "ga-reg-101757",
            "filerEntityId": 101757,
            "hasChild": False,
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-04-30T00:00:00",
            "reportName": "2026 Apr 30 CCDR",
            "filedDate": "2026-05-01T12:00:00",
            "filerName": "Competitive Georgia Action Fund",
            "filerTypeCode": "IC",
            "filerType": "Independent Committee",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": 1,
            "isNoActivityReport": False,
            "reportStatus": "Original",
            "isPaperFile": False,
        },
    ]
    (snap_dir / "filer_reports.json").write_text(json.dumps(catalog), encoding="utf-8")

    tcon_rows = [
        # Itemized contribution on amended v2 ($1,000.00) with Excel ZIP and contributor street
        {
            "Filing Entity ID": "104125",
            "Filing Entity Name": "Committee to Elect William Harris",
            "Campaign Committee Name": "Committee to Elect William Harris",
            "Registration Type": "Candidate/Candidate Campaign Committee",
            "Transaction Id": "5001",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Contribution",
            "Contributor Type": "Individual",
            "Contributor Last Name": "Carter",
            "Contributor First Name": "Alice",
            "Contributor Address Line 1": "742 Secret Peach Street",
            "Contributor Address Line 2": "Apt 4B",
            "Contributor Address City": "Augusta",
            "Contributor Address State": "GA",
            "Contributor Address Zip Code": '="30901"',
            "Contributor/Person Responsible for Loan Repayment Occupation": "Teacher",
            "Contributor/Person Responsible for Loan Repayment Employer": "Richmond Schools",
            "Transaction Date": "03/01/2026",
            "Transaction Amount": "$1,000.00",
            "Election Year": "2026",
            "Amended": "Y",
            "Disclosure Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
        # Loan received ($5,000 -> loans_cents, excluded from raised_cents) with Loan Resp Address!
        {
            "Filing Entity ID": "104125",
            "Filing Entity Name": "Committee to Elect William Harris",
            "Campaign Committee Name": "Committee to Elect William Harris",
            "Registration Type": "Candidate/Candidate Campaign Committee",
            "Transaction Id": "5002",
            "Transaction Type": "Loan Received",
            "Contributor Type": "Self",
            "Contributor Last Name": "Harris",
            "Contributor First Name": "William",
            "Person Responsible for Loan Repayment Last Name": "Harris",
            "Person Responsible for Loan Repayment First Name": "William",
            "Person Responsible for Loan Repayment Address line 1": "888 Loan Guarantor Way",
            "Person Responsible for Loan Repayment City": "Augusta",
            "Person Responsible for Loan Repayment State": "GA",
            "Person Responsible for Loan Repayment Zip Code": '="30904"',
            "Transaction Date": "03/05/2026",
            "Transaction Amount": "$5,000.00",
            "Election Year": "2026",
            "Amended": "Y",
            "Disclosure Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
        # In-kind contribution ($250 -> inkind_cents, excluded from raised_cents)
        {
            "Filing Entity ID": "104125",
            "Filing Entity Name": "Committee to Elect William Harris",
            "Transaction Id": "5003",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "In-Kind Contribution",
            "Contributor Type": "Corporation / Business / Unregistered Committee",
            "Contributor Last Name": "Savannah Print Co",
            "Contributor Address Line 1": "100 Print Shop Rd",
            "Contributor Address City": "Savannah",
            "Contributor Address State": "GA",
            "Contributor Address Zip Code": "31401",
            "Transaction Date": "03/08/2026",
            "Transaction Amount": "$250.00",
            "Election Year": "2026",
            "Amended": "Y",
            "Disclosure Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
        # Two Business Day Report fast notice contribution ($1,500)
        {
            "Filing Entity ID": "104125",
            "Filing Entity Name": "Committee to Elect William Harris",
            "Transaction Id": "5004",
            "Transaction Type": "Contribution",
            "Transaction Sub Type": "Itemized Contribution",
            "Contributor Type": "Individual",
            "Contributor Last Name": "Bell",
            "Contributor First Name": "Jordan",
            "Contributor Address Line 1": "444 Hidden Rapid St",
            "Contributor Address City": "Macon",
            "Contributor Address State": "GA",
            "Contributor Address Zip Code": "31201",
            "Transaction Date": "09/10/2026",
            "Transaction Amount": "$1,500.00",
            "Election Year": "2026",
            "Amended": "N",
            "Timed Report Name": "Two Business Day Report",
            "Timed Report Filed Date": "09/11/2026",
        },
    ]
    _write_csv(snap_dir / "GA_TCON.csv", GA_TCON_HEADERS, tcon_rows)

    texp_rows = [
        # Parent Reimbursement expenditure ($500) + End Recipient subitem ($200) -> MUST NOT double-count!
        {
            "Filing Entity Id": "104125",
            "Filing Entity Name ": "Committee to Elect William Harris",
            "Registration Type": "Candidate/Candidate Campaign Committee",
            "Transaction ID": "9001",
            "Transaction Type": "Expenditure",
            "Transaction Sub Type": "Reimbursement",
            "Purpose": "Campaign Travel",
            "Payee Type": "Corporation / Business / Unregistered Committee",
            "Payee Last Name": "Credit Card Services",
            "Payee Address Line 1": "PO Box 2711",
            "Payee Address City": "Omaha",
            "Payee Address State": "NE",
            "Payee Address Zip Code": "68103",
            "Transaction Date": "04/01/2026",
            "Transaction Amount": "$500.00",
            "Election Year": "2026",
            "Transaction Description": "See Memo",
            "Amended": "Y",
            "Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
        {
            "Filing Entity Id": "104125",
            "Filing Entity Name ": "Committee to Elect William Harris",
            "Transaction ID": "9001",
            "Transaction Type": "Expenditure",
            "Transaction Sub Type": "Reimbursement",
            "End Recipient Id": "11",
            "End Recipient Type": "Corporation / Business / Unregistered Committee",
            "End Recipient Last Name": "Delta Air Lines",
            "End Recipient Address 1": "1030 Hidden Subvendor Blvd",
            "End Recipient City": "Atlanta",
            "End Recipient State": "GA",
            "End Recipient Zip Code": "30320",
            "End Recipient Transaction Amount": "$200.00",
            "End Recipient Transaction Description": "Airfare",
            "Transaction Date": "04/01/2026",
            "Amended": "Y",
            "Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
        # Targeted Independent Expenditure ($10,000) + ie_direct split subitem (blank Report Name!)
        {
            "Filing Entity Id": "101757",
            "Filing Entity Name ": "Competitive Georgia Action Fund",
            "Registration Type": "Non-Candidate Committee",
            "Registration Sub-Type": "Independent Committee",
            "Transaction ID": "9002",
            "Transaction Type": "Independent Expenditure",
            "Purpose": "Independent Expenditure Supporting or Opposing Others",
            "Payee Type": "Corporation / Business / Unregistered Committee",
            "Payee Last Name": "Arena Mail + Digital",
            "Payee Address Line 1": "1260 Secret Agency Ave",
            "Payee Address City": "Salt Lake",
            "Payee Address State": "UT",
            "Payee Address Zip Code": "84106",
            "Transaction Date": "04/10/2026",
            "Transaction Amount": "$10,000.00",
            "Election Year": "2026",
            "Transaction Description": "Direct Mail",
            "Amended": "N",
            "Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/01/2026",
        },
        {
            "Filing Entity Id": "101757",
            "Filing Entity Name ": "Competitive Georgia Action Fund",
            "Transaction ID": "9002",
            "Transaction Type": "Independent Expenditure",
            "Candidate/Ballot Question/Constitutional Amendment": "Candidate",
            "Candidate/Measure Mentioned in the Independent Expenditure": "LeMario Brown for Georgia",
            "Candidate Office Sought": "State Senator",
            "Stance": "Oppose",
            "Transaction Date": "04/10/2026",
            "Transaction Description": "Direct Mail",
            "Amended": "N",
        },
    ]
    _write_csv(snap_dir / "GA_TEXP.csv", GA_TEXP_HEADERS, texp_rows)

    tinvt_rows = [
        {
            "Filing Entity Id": "104125",
            "Filing Entity Name ": "Committee to Elect William Harris",
            "Transaction ID": "7001",
            "Transaction Type": "Investment",
            "Investment Name": "Certificate of Deposit",
            "Investment Account Number": "SECRET-ACCT-998877",
            "Type of Institution/Person Holding Account Details": "Corporation / Business / Unregistered Committee",
            "Institution/Person Holding Account Details Last Name": "Peach State Bank",
            "Institution/Person Holding Account Details Address 1": "5555 Investment Vault Rd",
            "Institution/Person Holding Account Details City": "Columbus",
            "Institution/Person Holding Account Details State": "GA",
            "Institution/Person Holding Account Details Zip Code": '="31909"',
            "Transaction Date": "04/15/2026",
            "Investment Transaction Amount": "$50,000.00",
            "Election Year": "2026",
            "Investment Description": "CD Purchase",
            "Amended": "Y",
            "Report Name": "2026 Apr 30 CCDR",
            "Report Filed Date": "05/05/2026",
        },
    ]
    _write_csv(snap_dir / "GA_TINVT.csv", GA_TINVT_HEADERS, tinvt_rows)
    return snap_dir


def test_shared_address_and_lenient_csv_quirks(tmp_path: Path) -> None:
    # Comma address parser isolates street tokens strictly in raw_street_address
    assert parse_comma_address("134 Navajo Trail, Maumelle, AR, 72113") == (
        "134 Navajo Trail", "Maumelle", "AR", "72113"
    )
    assert parse_comma_address("1 Busch Place, St Louis, MO 63118") == (
        "1 Busch Place", "St Louis", "MO", "63118"
    )
    assert parse_comma_address("50 West Avenue, Suite 14, Essex, CT 06426-1163") == (
        "50 West Avenue, Suite 14", "Essex", "CT", "06426-1163"
    )
    # Street-only + state/zip MUST NOT leak street into city
    st, city, state, zp = parse_comma_address("123 Main St, Apt 4B, AR 72201")
    assert st == "123 Main St, Apt 4B"
    assert city is None
    assert (state, zp) == ("AR", "72201")

    assert clean_excel_str('="30026"') == "30026"
    assert clean_excel_str('=""') is None

    # Dirty GA City/ZIP sanitization prevents street tokens from entering city/search_tsv
    assert sanitize_city_field("508 Sand Dr") == (None, "508 Sand Dr")
    assert sanitize_city_field("648 NE 3rd Ave") == (None, "648 NE 3rd Ave")
    assert sanitize_city_field("PO Box 1000") == (None, "PO Box 1000")
    assert sanitize_city_field("P.O. Box 798") == (None, "P.O. Box 798")
    assert sanitize_city_field("Suite M Box 392") == (None, "Suite M Box 392")
    assert sanitize_city_field("2233 Peachtree RD NE Suite 202 Atlanta") == (
        None,
        "2233 Peachtree RD NE Suite 202 Atlanta",
    )
    assert sanitize_city_field("Powers Ferry Rd") == (None, "Powers Ferry Rd")
    assert sanitize_city_field("Cornelia, GA 30531") == ("Cornelia", None)
    assert sanitize_city_field("Cuthbert39840") == ("Cuthbert", None)
    assert sanitize_city_field("30303") == (None, None)
    # Real city names preserved intact
    assert sanitize_city_field("Federal Way") == ("Federal Way", None)
    assert sanitize_city_field("Willow Street") == ("Willow Street", None)
    assert sanitize_city_field("Pike Road") == ("Pike Road", None)
    assert sanitize_city_field("Sault Ste. Marie") == ("Sault Ste. Marie", None)
    assert sanitize_zip_code("Macon") is None
    assert sanitize_zip_code('="30026"') == "30026"

    # Lenient CSV parser handles cp1252, unescaped quotes, trailing "", and unquoted "Monday"
    csv_path = tmp_path / "quirks.csv"
    raw_bytes = (
        b"A,B,C,D\r\n"
        b'1,"1919 50 "N" STREET, FORT SMITH, AR 72901","Monday" Organizing Tool,="30026"\r\n'
        b'2,"Lead, Encourage PAC "LEE PAC"","Big Mike" Fesi,"PO Box 4034, Houma, LA 70361"\r\n'
        b"3,Line\nBreak,Desc \xa7 1,ok\r\n"
    )
    csv_path.write_bytes(raw_bytes)
    bad: list[tuple[int, int, str]] = []
    rows = list(iter_ethics_csv_rows(csv_path, malformed_collector=bad))
    assert bad == []
    assert len(rows) == 3
    assert rows[0]["B"] == '1919 50 "N" STREET, FORT SMITH, AR 72901'
    assert rows[0]["C"] == '"Monday" Organizing Tool'
    assert rows[0]["D"] == "30026"
    assert rows[1]["B"] == 'Lead, Encourage PAC "LEE PAC"'
    assert rows[1]["C"] == '"Big Mike" Fesi'


def test_ethics_portal_client_pacing_retry_and_cache(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert "OpenDisclosurePortal" in request.headers["User-Agent"]
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"})
        return httpx.Response(200, json={"data": {"items": [{"id": 1}], "totalItems": 1}})

    client = EthicsPortalHttpClient(
        base_url="https://api.example.org/api",
        user_agent="OpenDisclosurePortal/3.0",
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    cache_file = tmp_path / "cache.json"
    items1 = client.paginate_catalog("/Catalog", page_size=100, cache_path=cache_file)
    assert items1 == [{"id": 1}]
    assert calls == 2
    assert cache_file.exists()

    # Second call reads from disk cache without hitting network
    items2 = client.paginate_catalog("/Catalog", page_size=100, cache_path=cache_file)
    assert items2 == [{"id": 1}]
    assert calls == 2
    client.close()

    # Live transport (transport=None) enforces >= 0.52s (<= 2 req/s)
    live_client = EthicsPortalHttpClient(
        base_url="https://api.example.org/api",
        min_request_interval_seconds=0.1,
    )
    assert live_client.min_interval >= 0.52
    live_client.close()


def test_ga_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "GA_TCON.csv"
    bad_csv.write_text("Filing Entity ID,Amount\r\n1,100\r\n", encoding="utf-8")
    res = validate_ga_file_schema("tcon", bad_csv)
    assert not res.is_valid
    assert any("Disclosure Report Name" in e for e in res.errors)


def test_ga_peachfile_end_to_end_reconciliation_lineage_privacy_and_fast(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap_dir = _write_ga_snapshot(tmp_path / "ga_snap")
    adapter = GaPeachfileAdapter(local_dir_override=snap_dir)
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
    assert result.reports_ingested == 7  # v1, v2, tdr-1, oct, noact, paper, ie-rep
    assert result.unresolved_count == 0
    assert result.covered_notices_marked == 1  # Two Business Day Report covered by Oct 20 CCDR!

    audit = verify_reconciliation_invariants(db_conn, source_system=GA_SOURCE_SYSTEM)
    assert audit.our_bug_count == 0

    with portal_conn.cursor() as pcur:
        pcur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, superseded_at,
                   raised_cents, spent_cents, loans_cents, inkind_cents, covered_by_report_id
            FROM v_report_versions_history
            WHERE source_system = %s
            ORDER BY agency_filing_id;
            """,
            (GA_SOURCE_SYSTEM,),
        )
        by_fid = {r["agency_filing_id"]: r for r in pcur.fetchall()}

        # Amendment chain v1 -> v2
        assert by_fid["ga-guid-ccdr-v1"]["superseded_at"] is not None
        assert by_fid["ga-guid-ccdr-v2"]["previous_agency_filing_id"] == "ga-guid-ccdr-v1"
        assert by_fid["ga-guid-ccdr-v2"]["raised_cents"] == 100000  # excludes $5k loan & $250 inkind
        assert by_fid["ga-guid-ccdr-v2"]["spent_cents"] == 50000    # excludes $200 End Recipient subitem!
        assert by_fid["ga-guid-ccdr-v2"]["loans_cents"] == 500000
        assert by_fid["ga-guid-ccdr-v2"]["inkind_cents"] == 25000
        assert by_fid["ga-guid-tdr-1"]["covered_by_report_id"] is not None
        assert by_fid["ga-guid-noact"]["raised_cents"] == 0
        assert by_fid["ga-guid-ie-rep"]["spent_cents"] == 1000000

        # Targeted IE view picks up Oppose target split cleanly
        pcur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents DESC;
            """,
            (GA_SOURCE_SYSTEM,),
        )
        ies = pcur.fetchall()
        assert len(ies) == 2
        assert ies[0]["amount_cents"] == 1000000
        assert ies[1]["targeted_candidate_name"] == "LeMario Brown for Georgia"
        assert ies[1]["is_supported"] is False
        assert ies[1]["amount_cents"] == 0

        # STRICT PRIVACY CHECK: zero street addresses or account numbers anywhere in public views!
        for view in ("v_current_reports", "v_allowlisted_lines", "v_committee_profiles", "v_targeted_ies"):
            pcur.execute(f"SELECT * FROM {view} WHERE source_system = %s;", (GA_SOURCE_SYSTEM,))
            blob = repr(pcur.fetchall())
            for secret in (
                "742 Secret Peach Street",
                "888 Loan Guarantor Way",
                "1030 Hidden Subvendor Blvd",
                "1260 Secret Agency Ave",
                "5555 Investment Vault Rd",
                "SECRET-ACCT-998877",
            ):
                assert secret not in blob

    # Fast Tier poll-fast test with MockTransport (including null reportVersionId -> "1" upgrade to Verified)
    fast_payload = {
        "data": {
            "totalItems": 2,
            "items": [
                {
                    "filerReportGuid": "ga-fast-999",
                    "filerFilingCalendarGuid": "ga-cal-fast-999",
                    "filerEntityId": 104125,
                    "filerName": "Committee to Elect William Harris",
                    "filerTypeCode": "CC",
                    "filerType": "Campaign Committee",
                    "reportName": "Two Business Day Report",
                    "reportType": "Two Business Day Report",
                    "reportTypeCode": "TDR",
                    "filedDate": "2026-10-25T14:00:00",
                    "filingCycleYear": "2026",
                    "reportVersionId": 1,
                    "reportStatus": "Original",
                    "isPaperFile": False,
                },
                {
                    "filerReportGuid": "ga-fast-nullver",
                    "filerFilingCalendarGuid": "ga-cal-fast-nullver",
                    "filerEntityId": 104125,
                    "filerName": "Committee to Elect William Harris",
                    "filerTypeCode": "CC",
                    "filerType": "Campaign Committee",
                    "reportName": "2026 Jul 31 CCDR",
                    "startDate": "2026-05-01T00:00:00",
                    "endDate": "2026-07-31T00:00:00",
                    "filedDate": "2026-07-31T14:00:00",
                    "filingCycleYear": "2026",
                    "reportVersionId": None,
                    "reportStatus": "Original",
                    "isPaperFile": False,
                },
            ],
        }
    }
    fast_client = GaPeachfileHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fast_payload)),
    )
    fast_adapter = GaPeachfileAdapter(client=fast_client)
    fast_res = ingest_fast_tier_from_adapter(db_conn, fast_adapter, limit=10)
    db_conn.commit()
    fast_adapter.close()
    assert fast_res.tier == "fast"
    assert fast_res.reports_ingested == 2
    assert fast_res.unresolved_count == 0

    # Verify Verified Tier upgrades the null-reportVersionId Fast Tier filing in-place cleanly
    up_dir = tmp_path / "ga_snap_upgrade"
    up_dir.mkdir(parents=True, exist_ok=True)
    up_cat = json.loads((snap_dir / "filer_reports.json").read_text(encoding="utf-8"))
    up_cat.append(
        {
            "filerReportId": 2100,
            "filerReportGuid": "ga-fast-nullver",
            "filerRegistrationGuid": "ga-reg-104125",
            "filerFilingCalendarGuid": "ga-cal-fast-nullver",
            "filerEntityId": 104125,
            "hasChild": False,
            "startDate": "2026-05-01T00:00:00",
            "endDate": "2026-07-31T00:00:00",
            "reportName": "2026 Jul 31 CCDR",
            "filedDate": "2026-07-31T14:00:00",
            "filerName": "Committee to Elect William Harris",
            "filerTypeCode": "CC",
            "filerType": "Campaign Committee",
            "filingCycleYear": "2026",
            "reportType": "Campaign Contribution Disclosure Report",
            "reportTypeCode": "FPCFDR",
            "reportVersionId": None,
            "isNoActivityReport": True,
            "reportStatus": "Original",
            "isPaperFile": False,
        }
    )
    (up_dir / "filer_reports.json").write_text(json.dumps(up_cat), encoding="utf-8")
    for fname in ("GA_TCON.csv", "GA_TEXP.csv", "GA_TINVT.csv"):
        (up_dir / fname).write_text((snap_dir / fname).read_text(encoding="utf-8"), encoding="utf-8")
    up_adapter = GaPeachfileAdapter(local_dir_override=up_dir)
    try:
        up_res = ingest_verified_from_adapter(
            db_conn,
            up_adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        up_adapter.close()
    assert up_res.unresolved_count == 0
    assert verify_reconciliation_invariants(db_conn, source_system=GA_SOURCE_SYSTEM).our_bug_count == 0
    with portal_conn.cursor() as pcur:
        pcur.execute(
            "SELECT tier, agency_amendment_id, reconciliation_status FROM v_report_versions_history WHERE source_system = %s AND agency_filing_id = %s;",
            (GA_SOURCE_SYSTEM, "ga-fast-nullver"),
        )
        row_up = pcur.fetchone()
        assert row_up is not None
        assert row_up["tier"] == "verified"
        assert row_up["agency_amendment_id"] == "1"
        assert row_up["reconciliation_status"] == "matched"

    # Calendar check (America/New_York ET weekend rollover: Jan 31, 2026 -> Mon Feb 2, 2026)
    cal = GaPeachfileAdapter(local_dir_override=snap_dir).expected_filing_calendar(2026)
    jan_rule = next(
        r for r in build_test_cal_rules(snap_dir) if r.period_end.month == 1
    )
    assert jan_rule.due_at.astimezone(timezone.utc).day in (2, 3)  # Feb 2 ET -> Feb 3 UTC 04:59:59
    assert isinstance(cal, list)


def build_test_cal_rules(snap_dir: Path):
    ad = GaPeachfileAdapter(local_dir_override=snap_dir)
    ad._active_committee_ns_ids = ["ga_peachfile:filer:104125"]
    rules = ad.expected_filing_calendar(2026)
    ad.close()
    return rules

"""Unit and Postgres integration tests for the Kentucky KREF (`ky_kref`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import psycopg

from adapters.ky_kref import KY_SOURCE_SYSTEM, KyKrefAdapter
from adapters.ky_kref.calendar import (
    KY_TZ,
    build_ky_expected_filing_calendar,
    ky_general_election_date,
    ky_primary_election_date,
)
from adapters.ky_kref.client import KyKrefHttpClient, format_kref_query_date
from adapters.ky_kref.parser import (
    parse_ky_cents,
    parse_ky_recent_stubs_and_bundles,
)
from adapters.ky_kref.schemas import KY_REQUIRED_COLUMNS, validate_ky_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


_ORG_HEADERS = [
    "Organization Name",
    "Organization Type",
    "Candidate First Name",
    "Candidate Last Name",
    "Ballot Measure",
    "Political View",
    "Office Sought",
    "Location",
    "Election Date",
    "Election Type",
    "Chair Name",
    "Chair Address 1",
    "Chair Address 2",
    "Chair City",
    "Chair State",
    "Chair Phone",
    "Treasurer Name",
    "Treasurer Address 1",
    "Treasurer Address 2",
    "Treasurer City",
    "Treasurer State",
    "Treasurer Phone",
    "Contact Name",
    "Contact Address 1",
    "Contact Address 2",
    "Contact City",
    "Contact State",
    "Contact Phone",
    "Is Active",
]

_CAND_HEADERS = [
    "Last Name",
    "First Name",
    "Office Sought",
    "Is Active",
    "Location",
    "Election Date",
    "Election Type",
    "Exemption Status",
    "Total Receipts",
    "Total Disburse",
]

_CONTRIB_HEADERS = [
    "To Organization",
    "From Organization Name",
    "Contributor Last Name",
    "Contributor First Name",
    "Recipient Last Name",
    "Recipient First Name",
    "Office Sought",
    "Location",
    "Election Date",
    "Election Type",
    "Exemption Status",
    "OtherText",
    "Address 1",
    "Address 2",
    "City",
    "State",
    "Zip",
    "Amount",
    "Contribution Type",
    "Contribution Mode",
    "Occupation",
    "Other Occupation",
    "Employer",
    "Spouse Prefix",
    "Spouse Last Name",
    "Spouse First Name",
    "Spouse Middle Initial",
    "Spouse Suffix",
    "Spouse Occupation",
    "Spouse Employer",
    "Number Of Contributors",
    "In kind Description",
    "Receipt Date",
    "Statement Type",
]

_EXPEND_HEADERS = [
    "Recipient Last Name",
    "Recipient First Name",
    "Organization Name",
    "Purpose",
    "Occupation",
    "Disbursement Code",
    "Disbursement Amount",
    "Disbursement Date",
    "From Candidate First Name",
    "From Candidate Last Name",
    "From Organization Name",
    "Statement Type",
    "Office Sought",
    "Election Date",
    "Election Type",
    "Is Independent Expenditure",
]

_IE_HEADERS = [
    "To Whome Made",
    "Name",
    "Date",
    "Candidate Name",
    "Support / Oppose",
    "Office / Ballot Measure",
    "Election Date",
    "Amount",
]


def _write_ky_snapshot(snapshot_dir: Path) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Organizations directory — includes Campaign Committee, IE-Only Committee (with targeted candidate!),
    # State PAC, and County Executive Committee + officer street/phone PII that must NOT leak!
    _write_csv(
        snapshot_dir / "organizations.csv",
        _ORG_HEADERS,
        [
            {
                "Organization Name": "Committee to Elect Judge Whitney Johns",
                "Organization Type": "Campaign Committee",
                "Candidate First Name": "Whitney",
                "Candidate Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Chair Name": "Hidden Chair Person",
                "Chair Address 1": "701 Secret Officer Lane",
                "Chair Address 2": "Suite 9",
                "Chair City": "Frankfort",
                "Chair State": "KY",
                "Chair Phone": "502-555-0199",
                "Is Active": "Active",
            },
            {
                "Organization Name": "Bluegrass Liberty IE Fund",
                "Organization Type": "Independent Expenditure-Only Committee",
                # KREF lists targeted candidates on IE-only rows — must NOT hijack candidate name!
                "Candidate First Name": "Whitney",
                "Candidate Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Treasurer Address 1": "808 Hidden Pac Blvd",
                "Treasurer City": "Lexington",
                "Treasurer State": "KY",
                "Treasurer Phone": "859-555-0144",
                "Is Active": "Active",
            },
            {
                "Organization Name": "Fayette County Civic Executive Committee",
                "Organization Type": "Executive Committee",
                "Is Active": "Active",
            },
            {
                "Organization Name": "Kentucky Builders Permanent PAC",
                "Organization Type": "State Pac",
                "Is Active": "Active",
            },
        ],
    )

    # 2. Candidates directory (Primary + General)
    _write_csv(
        snapshot_dir / "candidates_2026_05_19.csv",
        _CAND_HEADERS,
        [
            {
                "Last Name": "Johns",
                "First Name": "Whitney",
                "Office Sought": "CIRCUIT JUDGE",
                "Is Active": "Active",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "Total Receipts": "1500.00",
                "Total Disburse": "400.00",
            }
        ],
    )
    _write_csv(
        snapshot_dir / "candidates_2026_11_03.csv",
        _CAND_HEADERS,
        [
            {
                "Last Name": "Johns",
                "First Name": "Whitney",
                "Office Sought": "CIRCUIT JUDGE",
                "Is Active": "Active",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Exemption Status": "False",
                "Total Receipts": "1200.00",
                "Total Disburse": "500.00",
            }
        ],
    )

    # 3. Primary Contributors — monetary + loan + debt assumption + loan offset + in-kind + SPOUSE + STREET!
    _write_csv(
        snapshot_dir / "contributors_2026_05_19.csv",
        _CONTRIB_HEADERS,
        [
            {
                "To Organization": "Committee to Elect Judge Whitney Johns",
                "Contributor First Name": "Alice",
                "Contributor Last Name": "Boone",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "Address 1": "1234 Secret Bourbon Trail",
                "Address 2": "Apt 4B",
                "City": "Danville",
                "State": "KY",
                "Zip": "40422",
                "Amount": "1500.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Occupation": "Attorney",
                "Employer": "Boone Legal",
                "Spouse Prefix": "Mr.",
                "Spouse First Name": "SecretSpouseFirst",
                "Spouse Last Name": "SecretSpouseLast",
                "Spouse Occupation": "SecretSpouseJob",
                "Spouse Employer": "SecretSpouseCorp",
                "Number Of Contributors": "0",
                "In kind Description": "",
                "Receipt Date": "4/10/2026",
                "Statement Type": "30 DAY PRE",
            },
            # Candidate Loan ($5,000 -> loans_cents, excluded from cash raised_cents)
            {
                "To Organization": "",
                "Contributor First Name": "Whitney",
                "Contributor Last Name": "Johns",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "Address 1": "555 Private Candidate Way",
                "City": "Danville",
                "State": "KY",
                "Zip": "40422",
                "Amount": "5000.00",
                "Contribution Type": "CANDIDATE",
                "Contribution Mode": "LOAN",
                "Number Of Contributors": "0",
                "Receipt Date": "4/12/2026",
                "Statement Type": "30 DAY PRE",
            },
            # Loan offset + Candidate Debt Assumption pair (-$1,000 LOAN + +$1,000 CANDIDATE_DEBT_ASSUMPTION)
            {
                "To Organization": "",
                "Contributor First Name": "Whitney",
                "Contributor Last Name": "Johns",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "OtherText": "DEBT ASSUMPTION FOR Candidate Loan",
                "Address 1": "555 Private Candidate Way",
                "City": "Danville",
                "State": "KY",
                "Zip": "40422",
                "Amount": "-1000.00",
                "Contribution Type": "OTHER",
                "Contribution Mode": "LOAN",
                "Number Of Contributors": "0",
                "Receipt Date": "6/05/2026",
                "Statement Type": "30 DAY POST",
            },
            {
                "To Organization": "",
                "Contributor First Name": "Whitney",
                "Contributor Last Name": "Johns",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "OtherText": "DEBT ASSUMPTION FOR Candidate Loan",
                "Address 1": "555 Private Candidate Way",
                "City": "Danville",
                "State": "KY",
                "Zip": "40422",
                "Amount": "1000.00",
                "Contribution Type": "CANDIDATE_DEBT_ASSUMPTION",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "6/05/2026",
                "Statement Type": "30 DAY POST",
            },
            # In-Kind Contribution ($250.50 -> inkind_cents, excluded from cash raised_cents)
            # Also test accidental street paste inside City & Employer!
            {
                "To Organization": "",
                "Contributor First Name": "Sam",
                "Contributor Last Name": "Clay",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "Address 1": "999 Leaked Oak Ridge Dr",
                "City": "999 Leaked Oak Ridge Dr",
                "State": "KY",
                "Zip": "40422",
                "Amount": "250.50",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Employer": "999 Leaked Oak Ridge Dr",
                "In kind Description": "Yard signs and banners",
                "Number Of Contributors": "0",
                "Receipt Date": "4/15/2026",
                "Statement Type": "30 DAY PRE",
            },
            # Annual report on Primary (to test overlap safety vs General ANNUAL!)
            {
                "To Organization": "",
                "Contributor First Name": "Alice",
                "Contributor Last Name": "Boone",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Exemption Status": "False",
                "Address 1": "1234 Secret Bourbon Trail",
                "City": "Danville",
                "State": "KY",
                "Zip": "40422",
                "Amount": "500.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "11/15/2025",
                "Statement Type": "ANNUAL",
            },
        ],
    )

    # 4. General Contributors (same candidate running in BOTH Primary and General + General ANNUAL!)
    _write_csv(
        snapshot_dir / "contributors_2026_11_03.csv",
        _CONTRIB_HEADERS,
        [
            {
                "To Organization": "Committee to Elect Judge Whitney Johns",
                "Contributor First Name": "Marcus",
                "Contributor Last Name": "Shelby",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Exemption Status": "False",
                "Address 1": "246 Hidden Meadow Pkwy",
                "City": "Harrodsburg",
                "State": "KY",
                "Zip": "40330",
                "Amount": "1200.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "10/10/2026",
                "Statement Type": "15 DAY PRE",
            },
            {
                "To Organization": "",
                "Contributor First Name": "Marcus",
                "Contributor Last Name": "Shelby",
                "Recipient First Name": "Whitney",
                "Recipient Last Name": "Johns",
                "Office Sought": "CIRCUIT JUDGE",
                "Location": "50TH CIRCUIT-1ST DIVISION",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Exemption Status": "False",
                "Address 1": "246 Hidden Meadow Pkwy",
                "City": "Harrodsburg",
                "State": "KY",
                "Zip": "40330",
                "Amount": "300.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "11/20/2025",
                "Statement Type": "ANNUAL",
            },
        ],
    )

    # 5. Standing PAC / Org Contributors (blank Election Date: QUARTERLY across Q1 & Q3, SEMI-ANNUAL, 30 DAY PRE)
    _write_csv(
        snapshot_dir / "contributors_org_2026.csv",
        _CONTRIB_HEADERS,
        [
            {
                "To Organization": "Bluegrass Liberty IE Fund",
                "From Organization Name": "Commonwealth Business Association",
                "Election Date": "",
                "Election Type": "",
                "Address 1": "777 Confidential Main St",
                "City": "Louisville",
                "State": "KY",
                "Zip": "40202",
                "Amount": "25000.00",
                "Contribution Type": "CONTRIBUTINGORGANIZATION",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "9/25/2026",
                "Statement Type": "30 DAY PRE",
            },
            {
                "To Organization": "Kentucky Builders Permanent PAC",
                "Contributor First Name": "Dana",
                "Contributor Last Name": "Mason",
                "Election Date": "",
                "Election Type": "",
                "Address 1": "321 Private Elm Ct",
                "City": "Lexington",
                "State": "KY",
                "Zip": "40507",
                "Amount": "2000.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "2/14/2026",
                "Statement Type": "QUARTERLY",
            },
            {
                "To Organization": "Kentucky Builders Permanent PAC",
                "Contributor First Name": "Dana",
                "Contributor Last Name": "Mason",
                "Election Date": "",
                "Election Type": "",
                "Address 1": "321 Private Elm Ct",
                "City": "Lexington",
                "State": "KY",
                "Zip": "40507",
                "Amount": "1500.00",
                "Contribution Type": "INDIVIDUAL",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "0",
                "Receipt Date": "8/20/2026",
                "Statement Type": "QUARTERLY",
            },
            {
                "To Organization": "Fayette County Civic Executive Committee",
                "Election Date": "",
                "Election Type": "",
                "Amount": "750.00",
                "Contribution Type": "UNITEMIZED",
                "Contribution Mode": "DIRECT",
                "Number Of Contributors": "15",
                "Receipt Date": "5/10/2026",
                "Statement Type": "SEMI-ANNUAL",
            },
        ],
    )

    # 6. Expenditures (Primary, General, + Calendar overlap with IE-Only dup + non-IE county party false flag!)
    _write_csv(
        snapshot_dir / "expenditures_2026_05_19.csv",
        _EXPEND_HEADERS,
        [
            {
                "Organization Name": "Bluegrass Print Co",
                "Purpose": "Primary mailers",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "400.00",
                "Disbursement Date": "4/18/2026",
                "From Candidate First Name": "Whitney",
                "From Candidate Last Name": "Johns",
                "From Organization Name": "Committee to Elect Judge Whitney Johns",
                "Statement Type": "30 DAY PRE",
                "Office Sought": "CIRCUIT JUDGE",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Is Independent Expenditure": "",
            },
            # In-Kind Disbursement mirror ($250.50 -> excluded from cash spent_cents!)
            {
                "Recipient First Name": "Sam",
                "Recipient Last Name": "Clay",
                "Purpose": "Yard signs and banners",
                "Disbursement Code": "INKIND",
                "Disbursement Amount": "250.50",
                "Disbursement Date": "4/15/2026",
                "From Candidate First Name": "Whitney",
                "From Candidate Last Name": "Johns",
                "Statement Type": "30 DAY PRE",
                "Office Sought": "CIRCUIT JUDGE",
                "Election Date": "5/19/2026",
                "Election Type": "PRIMARY",
                "Is Independent Expenditure": "",
            },
        ],
    )

    _write_csv(
        snapshot_dir / "expenditures_2026_11_03.csv",
        _EXPEND_HEADERS,
        [
            {
                "Organization Name": "Kentucky Media Partners",
                "Purpose": "General election radio spots",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "500.00",
                "Disbursement Date": "10/12/2026",
                "From Candidate First Name": "Whitney",
                "From Candidate Last Name": "Johns",
                "From Organization Name": "Committee to Elect Judge Whitney Johns",
                "Statement Type": "15 DAY PRE",
                "Office Sought": "CIRCUIT JUDGE",
                "Election Date": "11/3/2026",
                "Election Type": "GENERAL",
                "Is Independent Expenditure": "",
            },
            # Overlapping blank-ED IE-Only committee rows ALSO present in expenditures_cal_2026.csv!
            {
                "Organization Name": "Apex Ad Buying LLC",
                "Purpose": "Direct mail IE",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "15000.00",
                "Disbursement Date": "10/14/2026",
                "From Organization Name": "Bluegrass Liberty IE Fund",
                "Statement Type": "15 DAY PRE",
                "Election Date": "",
                "Election Type": "",
                "Is Independent Expenditure": "True",
            },
        ],
    )

    _write_csv(
        snapshot_dir / "expenditures_cal_2026.csv",
        _EXPEND_HEADERS,
        [
            # Exact cross-file duplicate of Bluegrass Liberty IE Fund row above (must dedup cleanly!)
            {
                "Organization Name": "Apex Ad Buying LLC",
                "Purpose": "Direct mail IE",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "15000.00",
                "Disbursement Date": "10/14/2026",
                "From Organization Name": "Bluegrass Liberty IE Fund",
                "Statement Type": "15 DAY PRE",
                "Election Date": "",
                "Election Type": "",
                "Is Independent Expenditure": "True",
            },
            # Non-IE operating disbursement for Bluegrass Liberty IE Fund ($1,200 compliance)
            {
                "Organization Name": "Frankfort Compliance LLC",
                "Purpose": "Accounting & legal",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "1200.00",
                "Disbursement Date": "10/10/2026",
                "From Organization Name": "Bluegrass Liberty IE Fund",
                "Statement Type": "15 DAY PRE",
                "Election Date": "",
                "Election Type": "",
                "Is Independent Expenditure": "False",
            },
            # County party accidentally flagged Is Independent Expenditure=True on PO Box rent (NOT in IE CSV!)
            {
                "Organization Name": "USPS",
                "Purpose": "PO Box Rent",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "120.00",
                "Disbursement Date": "6/15/2026",
                "From Organization Name": "Fayette County Civic Executive Committee",
                "Statement Type": "SEMI-ANNUAL",
                "Election Date": "",
                "Election Type": "",
                "Is Independent Expenditure": "True",
            },
            # Stray 2027 election row in calendar export -> MUST be filtered out of 2026 cycle!
            {
                "Organization Name": "Future Vendor LLC",
                "Purpose": "2027 race exploratory",
                "Disbursement Code": "MONETARY",
                "Disbursement Amount": "9999.00",
                "Disbursement Date": "11/10/2026",
                "From Candidate First Name": "Future",
                "From Candidate Last Name": "Runner",
                "Statement Type": "ANNUAL",
                "Office Sought": "GOVERNOR",
                "Election Date": "5/18/2027",
                "Election Type": "PRIMARY",
                "Is Independent Expenditure": "",
            },
        ],
    )

    # 7. Independent Expenditures (8 columns -> first-class v_targeted_ies!)
    # Includes Bluegrass Liberty IE Fund (matching $15,000 total split across 2 candidates -> zero double-count!)
    # PLUS standalone out-of-state IE spender ("Appalachian Voters Coalition")
    _write_csv(
        snapshot_dir / "ie_2026_05_19.csv",
        _IE_HEADERS,
        [
            {
                "To Whome Made": "Mountain Digital LLC",
                "Name": "Appalachian Voters Coalition",
                "Date": "5/01/2026",
                "Candidate Name": "Cassie Lyles",
                "Support / Oppose": "Supported",
                "Office / Ballot Measure": "STATE REPRESENTATIVE",
                "Election Date": "5/19/2026",
                "Amount": "$12,500.00",
            },
        ],
    )
    _write_csv(
        snapshot_dir / "ie_2026_11_03.csv",
        _IE_HEADERS,
        [
            {
                "To Whome Made": "Apex Ad Buying LLC",
                "Name": "Bluegrass Liberty IE Fund",
                "Date": "10/14/2026",
                "Candidate Name": "Whitney Johns",
                "Support / Oppose": "Supported",
                "Office / Ballot Measure": "CIRCUIT JUDGE",
                "Election Date": "11/3/2026",
                "Amount": "$10,000.00",
            },
            {
                "To Whome Made": "Apex Ad Buying LLC",
                "Name": "Bluegrass Liberty IE Fund",
                "Date": "10/14/2026",
                "Candidate Name": "Opponent Candidate",
                "Support / Oppose": "Opposed",
                "Office / Ballot Measure": "CIRCUIT JUDGE",
                "Election Date": "11/3/2026",
                "Amount": "$5,000.00",
            },
            # Legitimate identical-day identical-amount duplicate within ONE file (must preserve both!)
            {
                "To Whome Made": "Deliver Strategies",
                "Name": "Appalachian Voters Coalition",
                "Date": "10/20/2026",
                "Candidate Name": "Cassie Lyles",
                "Support / Oppose": "Supported",
                "Office / Ballot Measure": "STATE REPRESENTATIVE",
                "Election Date": "11/3/2026",
                "Amount": "$250.00",
            },
            {
                "To Whome Made": "Deliver Strategies",
                "Name": "Appalachian Voters Coalition",
                "Date": "10/20/2026",
                "Candidate Name": "Cassie Lyles",
                "Support / Oppose": "Supported",
                "Office / Ballot Measure": "STATE REPRESENTATIVE",
                "Election Date": "11/3/2026",
                "Amount": "$250.00",
            },
        ],
    )

    return snapshot_dir


def test_ky_kref_adapter_metadata_and_exclusions() -> None:
    adapter = KyKrefAdapter()
    try:
        assert adapter.source_system == KY_SOURCE_SYSTEM == "ky_kref"
        exclusions = adapter.coverage_exclusions()
        assert len(exclusions) >= 3
        assert "OrganizationSearch" in adapter.official_committee_url("ORG-1234567890AB")
        assert "CandidateSearch" in adapter.official_committee_url("CAND-1234567890AB")
        assert "IndependentExpenditureSearch" in adapter.official_committee_url("IE-1234567890AB")
        assert "IndependentExpenditureSearch" in adapter.official_filing_url(
            "ORG-1234567890AB:2026-11-03:KY_IE", is_misc=True
        )
        assert format_kref_query_date(date(2026, 5, 19)) == "05/19/2026 00:00:00"
        assert parse_ky_cents("$20,000.00") == 2000000
        assert parse_ky_cents("($12.34)") == -1234
        assert parse_ky_cents("-1000.00") == -100000
    finally:
        adapter.close()


def test_ky_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_ky_csv_schema("contributors_2026_05_19", empty).is_valid

    bad = tmp_path / "bad_ie.csv"
    bad.write_text("Name,Amount\nTest PAC,100\n", encoding="utf-8")
    res_bad = validate_ky_csv_schema("independent_expenditures_2026_11_03", bad)
    assert not res_bad.is_valid
    assert any("support / oppose" in e for e in res_bad.errors)

    assert not validate_ky_csv_schema("unknown_role", bad).is_valid

    snap = _write_ky_snapshot(tmp_path / "good")
    for role, fname in (
        ("organizations", "organizations.csv"),
        ("candidates_2026_05_19", "candidates_2026_05_19.csv"),
        ("contributors_2026_05_19", "contributors_2026_05_19.csv"),
        ("contributors_org", "contributors_org_2026.csv"),
        ("expenditures_2026_05_19", "expenditures_2026_05_19.csv"),
        ("expenditures_cal", "expenditures_cal_2026.csv"),
        ("independent_expenditures_2026_11_03", "ie_2026_11_03.csv"),
    ):
        res = validate_ky_csv_schema(role, snap / fname)
        assert res.is_valid, f"{role} failed: {res.errors}"
        assert res.row_count >= 1


def test_ky_client_dynamic_election_discovery_and_polite_headers(tmp_path: Path) -> None:
    seen_ua: list[str] = []
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("user-agent", ""))
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/GetAllElectionDates"):
            return httpx.Response(
                200,
                json=["5/18/2027", "11/3/2026", "5/19/2026", "3/10/2026", "11/5/2024"],
            )
        if request.url.path.endswith("/GetAllIEElectionDates"):
            return httpx.Response(200, json=["11/3/2026", "5/19/2026", "12/16/2025"])
        return httpx.Response(404)

    client = KyKrefHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        all_dates, ie_dates = client.discover_cycle_election_dates(2026)
    finally:
        client.close()

    # Discovers Primary, General, AND Special Election dynamically for 2026!
    assert all_dates == [date(2026, 3, 10), date(2026, 5, 19), date(2026, 11, 3)]
    assert ie_dates == [date(2026, 5, 19), date(2026, 11, 3)]
    assert all("OpenDisclosurePortal" in ua for ua in seen_ua)
    assert any(p.endswith("/GetAllElectionDates") for p in seen_paths)
    assert any(p.endswith("/GetAllIEElectionDates") for p in seen_paths)


def test_ky_parser_reconciliation_ie_dedup_loans_and_privacy_unit(tmp_path: Path) -> None:
    snap = _write_ky_snapshot(tmp_path / "ky_unit")
    adapter = KyKrefAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "data")
        assert dl.deduplicated is True

        # Stream via iter_parsed_batches() with small chunk_size to verify chunking parity
        chunks = list(adapter.iter_parsed_batches(dl.extracted_files, "batch-ky-unit", chunk_size=3))
        assert len(chunks) >= 2
        committees = {c.committee_ns_id: c for ch in chunks for c in ch.committees}
        logical_reports = {lr.logical_report_id: lr for ch in chunks for lr in ch.logical_reports}
        versions = [v for ch in chunks for v in ch.versions]
        lines = [ln for ch in chunks for ln in ch.lines]
    finally:
        adapter.close()

    # 5 active 2026 committees (Whitney Johns, Bluegrass Liberty IE Fund, KY Builders PAC,
    # Fayette County Exec Comm, Appalachian Voters Coalition; Future Runner 2027 filtered out!)
    assert len(committees) == 5
    by_name = {c.name: c for c in committees.values()}
    assert "Committee to Elect Judge Whitney Johns" in by_name
    assert by_name["Committee to Elect Judge Whitney Johns"].committee_type == "candidate"
    assert by_name["Bluegrass Liberty IE Fund"].committee_type == "ie_pac"
    # IE-Only org must NOT inherit targeted candidate metadata!
    assert by_name["Bluegrass Liberty IE Fund"].candidate_last_name is None
    assert by_name["Kentucky Builders Permanent PAC"].committee_type == "pac"
    assert by_name["Fayette County Civic Executive Committee"].committee_type == "party"
    assert by_name["Appalachian Voters Coalition"].committee_type == "ie_pac"
    assert all("Future" not in c.name for c in committees.values())

    # Zero duplicate (version_id, agency_item_id, schedule) keys
    line_keys = [(ln.version_id, ln.agency_item_id, ln.schedule) for ln in lines]
    assert len(line_keys) == len(set(line_keys))

    # Strict in-memory BulkLineageIndex + Reconciliation: our_bug=0, unresolved=0!
    lines_by_vid: dict[str, list] = {}
    for ln in lines:
        lines_by_vid.setdefault(ln.version_id, []).append(ln)

    lineage_idx = BulkLineageIndex(KY_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    for v in versions:
        lr = logical_reports[v.logical_report_id]
        vlines = lines_by_vid.get(v.version_id, [])
        _, _, _, _, lres = lineage_idx.resolve_new_version(
            logical_report=lr,
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        assert lres.version_status != "unresolved", f"Unresolved collision on {v.agency_filing_id}"
        recon = reconcile_report(v, vlines, logical_report=lr)
        assert recon.reconciliation_status == "matched"
        assert recon.reconciliation_gap_class == "none"
        assert recon.reconciliation_gap_cents == 0
    assert len(lineage_idx.pending_unresolved_ids) == 0

    # Verify Candidate Whitney Johns accounting (loans, debts, inkind separated from cash!)
    wj_id = by_name["Committee to Elect Judge Whitney Johns"].committee_ns_id
    wj_versions = [v for v in versions if logical_reports[v.logical_report_id].committee_ns_id == wj_id]
    assert sum(v.raised_cents for v in wj_versions) == 350000  # $1500 + $500 + $1200 + $300
    assert sum(v.spent_cents for v in wj_versions) == 90000    # $400 + $500 (inkind excluded!)
    assert sum(v.loans_cents for v in wj_versions) == 500000   # $5000 loan
    assert sum(v.debts_cents for v in wj_versions) == 100000   # $1000 debt assumption
    assert sum(v.inkind_cents for v in wj_versions) == 25050   # $250.50 in-kind
    assert all(v.cash_on_hand_cents is None for v in wj_versions)

    # Verify IE Deduplication: Bluegrass Liberty IE Fund spent = $1,200 operating + $15,000 IE = $16,200 (ZERO double-count!)
    bg_id = by_name["Bluegrass Liberty IE Fund"].committee_ns_id
    bg_versions = [v for v in versions if logical_reports[v.logical_report_id].committee_ns_id == bg_id]
    assert sum(v.raised_cents for v in bg_versions) == 2500000
    assert sum(v.spent_cents for v in bg_versions) == 1620000
    bg_dup_lines = [
        ln
        for v in bg_versions
        for ln in lines_by_vid.get(v.version_id, [])
        if ln.tx_code == "EXPEND_IE_DUP"
    ]
    assert len(bg_dup_lines) == 1
    assert bg_dup_lines[0].is_excluded_from_cover is True
    assert bg_dup_lines[0].amount_cents == 1500000

    # Verify Fayette County party's accidental IsIE=True PO Box rent stays operating expenditure (NOT in v_targeted_ies!)
    fc_id = by_name["Fayette County Civic Executive Committee"].committee_ns_id
    fc_versions = [v for v in versions if logical_reports[v.logical_report_id].committee_ns_id == fc_id]
    assert sum(v.spent_cents for v in fc_versions) == 12000

    # Verify Targeted IEs (5 rows total: 2 Bluegrass + 1 Primary + 2 identical-day General Appalachian)
    ie_lines = [ln for ln in lines if ln.schedule in ("ie_misc", "ie_direct")]
    assert len(ie_lines) == 5
    assert sum(ln.amount_cents for ln in ie_lines) == 2800000  # $12.5k + $10k + $5k + $250 + $250
    supported = [ln for ln in ie_lines if ln.is_supported is True]
    opposed = [ln for ln in ie_lines if ln.is_supported is False]
    assert len(supported) == 4
    assert len(opposed) == 1
    assert opposed[0].targeted_candidate_name == "Opponent Candidate"

    # CRITICAL PRIVACY CHECK: zero street addresses, zero officer phone numbers, and zero spouse fields leak!
    forbidden_pii = (
        "1234 Secret Bourbon",
        "555 Private Candidate",
        "999 Leaked Oak Ridge",
        "246 Hidden Meadow",
        "777 Confidential Main",
        "321 Private Elm",
        "701 Secret Officer",
        "808 Hidden Pac",
        "502-555-0199",
        "859-555-0144",
        "SecretSpouseFirst",
        "SecretSpouseLast",
        "SecretSpouseJob",
        "SecretSpouseCorp",
    )
    for c in committees.values():
        pub_c = " ".join(
            str(x)
            for x in (
                c.name,
                c.candidate_first_name,
                c.candidate_last_name,
                c.office_sought,
                c.district_name,
                c.city,
                c.state,
                c.zip_code,
            )
            if x
        )
        for bad in forbidden_pii:
            assert bad not in pub_c, f"PII leak in committee {c.name}: {bad}"

    for ln in lines:
        pub_l = " ".join(
            str(x)
            for x in (
                ln.participant_name,
                ln.participant_first_name,
                ln.participant_last_name,
                ln.city,
                ln.state,
                ln.zip_code,
                ln.purpose_description,
                ln.reported_employer,
                ln.reported_occupation,
                ln.targeted_candidate_name,
            )
            if x
        )
        for bad in forbidden_pii:
            assert bad not in pub_l, f"PII leak in line {ln.agency_item_id}: {bad}"
    # Verify raw_street_address IS populated on contributor lines
    assert any(ln.raw_street_address == "1234 Secret Bourbon Trail, Apt 4B" for ln in lines)


def test_ky_fast_tier_stubs_and_bundles() -> None:
    stubs, bundles = parse_ky_recent_stubs_and_bundles(
        {
            "contributors": [
                {
                    "To Organization": "",
                    "Contributor First Name": "Jane",
                    "Contributor Last Name": "Doe",
                    "Recipient First Name": "Todd",
                    "Recipient Last Name": "King",
                    "Office Sought": "MAYOR (A2)",
                    "Location": "CADIZ-TRIGG",
                    "Election Date": "11/3/2026",
                    "Election Type": "GENERAL",
                    "Address 1": "900 Secret Fast Ln",
                    "City": "Cadiz",
                    "State": "KY",
                    "Zip": "42211",
                    "Amount": "750.00",
                    "Contribution Type": "INDIVIDUAL",
                    "Contribution Mode": "DIRECT",
                    "Spouse First Name": "PrivateSpouse",
                    "Receipt Date": "12/3/2026",
                    "Statement Type": "30 DAY POST",
                }
            ],
            "independent_expenditures": [
                {
                    "To Whome Made": "Fast Media LLC",
                    "Name": "Bluegrass Rapid IE",
                    "Date": "12/2/2026",
                    "Candidate Name": "Todd King",
                    "Support / Oppose": "Opposed",
                    "Office / Ballot Measure": "MAYOR (A2)",
                    "Election Date": "11/3/2026",
                    "Amount": "$4,200.00",
                }
            ],
        },
        cycle_year=2026,
    )
    assert len(stubs) == 2
    assert stubs[0].raised_cents == 75000
    bundle = bundles[stubs[0].agency_filing_id]
    assert bundle.version.tier == "fast"
    assert bundle.lines[0].raw_street_address == "900 Secret Fast Ln"
    assert "PrivateSpouse" not in json.dumps(bundle.model_dump(mode="json"))


def test_ky_expected_filing_calendar_et_rollover() -> None:
    assert ky_primary_election_date(2026) == date(2026, 5, 19)
    assert ky_general_election_date(2026) == date(2026, 11, 3)
    assert ZoneInfo("America/New_York") == KY_TZ

    rules = build_ky_expected_filing_calendar(
        2026,
        active_committee_ns_ids=[
            "ky_kref:committee:CAND-000000000001",
            "ky_kref:committee:ORG-000000000002",
            "ky_kref:committee:ORG-000000000003",
        ],
        committee_types_by_ns_id={
            "ky_kref:committee:CAND-000000000001": "candidate",
            "ky_kref:committee:ORG-000000000002": "pac",
            "ky_kref:committee:ORG-000000000003": "party",
        },
    )
    cand_rules = [r for r in rules if r.committee_ns_id.endswith("0001")]
    pac_rules = [r for r in rules if r.committee_ns_id.endswith("0002")]
    party_rules = [r for r in rules if r.committee_ns_id.endswith("0003")]

    assert len(cand_rules) == 7
    assert len(pac_rules) == 4
    assert len(party_rules) == 2

    # 30-Day Pre-Primary: May 19 - 30d = Apr 19, 2026 (Sunday) -> rolls to Mon Apr 20, 2026 23:59:59 EDT (= Apr 21 03:59:59 UTC)
    pre30_prim = cand_rules[0]
    assert pre30_prim.due_at.astimezone(KY_TZ).date() == date(2026, 4, 20)
    assert pre30_prim.due_at == datetime(2026, 4, 21, 3, 59, 59, tzinfo=timezone.utc)

    # 30-Day Pre-General: Nov 3 - 30d = Oct 4, 2026 (Sunday) -> rolls to Mon Oct 5, 2026 EDT
    pre30_gen = [r for r in cand_rules if r.report_family == "pre_election"][1]
    assert pre30_gen.due_at.astimezone(KY_TZ).date() == date(2026, 10, 5)

    # Party H2 Semi-Annual: Jan 31, 2027 (Sunday) -> rolls to Mon Feb 1, 2027 23:59:59 EST (= Feb 2 04:59:59 UTC)
    party_h2 = party_rules[1]
    assert party_h2.due_at.astimezone(KY_TZ).date() == date(2027, 2, 1)
    assert party_h2.due_at == datetime(2027, 2, 2, 4, 59, 59, tzinfo=timezone.utc)


def test_ky_kref_end_to_end_reconciliation_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_ky_snapshot(tmp_path / "ky_e2e")
    adapter = KyKrefAdapter(local_dir_override=snap)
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

    assert res.source_system == "ky_kref"
    assert res.status == "committed"
    assert res.committees_upserted == 5
    assert res.reports_ingested >= 9
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="ky_kref")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == res.reports_ingested

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'ky_kref'
            ORDER BY amount_cents DESC, targeted_candidate_name ASC;
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'ky_kref';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'ky_kref';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 5
    assert ie_rows[0]["targeted_candidate_name"] == "Cassie Lyles"
    assert ie_rows[0]["is_supported"] is True
    assert ie_rows[0]["amount_cents"] == 1250000
    assert any(
        r["targeted_candidate_name"] == "Opponent Candidate"
        and r["is_supported"] is False
        and r["amount_cents"] == 500000
        for r in ie_rows
    )

    # CRITICAL PRIVACY CHECK: zero street addresses, officer phones, or spouse fields leak into odp_portal_ro views!
    for forbidden in (
        "1234 Secret Bourbon",
        "555 Private Candidate",
        "999 Leaked Oak Ridge",
        "246 Hidden Meadow",
        "777 Confidential Main",
        "321 Private Elm",
        "701 Secret Officer",
        "808 Hidden Pac",
        "502-555-0199",
        "859-555-0144",
        "SecretSpouseFirst",
        "SecretSpouseLast",
        "SecretSpouseJob",
        "SecretSpouseCorp",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump

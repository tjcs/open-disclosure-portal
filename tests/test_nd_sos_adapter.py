"""Unit and Postgres integration tests for North Dakota SOS CFRS (`nd_sos`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import psycopg

from adapters.nd_sos import ND_SOURCE_SYSTEM, NdSosAdapter, NdSosHttpClient
from adapters.nd_sos.calendar import ND_TZ, build_nd_expected_filing_calendar
from adapters.nd_sos.parser import (
    _extract_tx_address,
    _parse_nd_comma_address,
    _parse_nd_space_csv_address,
    classify_nd_report_family,
    official_committee_url,
    official_filing_url,
)
from adapters.nd_sos.schemas import validate_nd_file_schema
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

ND_CON_CSV_HEADERS = [
    "RegistrantID",
    "CommitteeName",
    "CandidateName",
    "TransactionType",
    "TransactionCategory",
    "TransactionDate",
    "TransactionAmount",
    "ContributorPayeeType",
    "ContributorPayeeName",
    "ContributorAddress",
    "EmployerName",
    "FiledDate",
]

ND_EXP_CSV_HEADERS = [
    "RegistrantID",
    "CommitteeName",
    "CandidateName",
    "TransactionType",
    "ExpenditureType",
    "ExpenditurePurpose",
    "TransactionDate",
    "TransactionAmount",
    "RecipientType",
    "RecipientName",
    "RecipientAddress",
    "FiledDate",
]

ND_SCHED_CSV_HEADERS = [
    "ElectionName",
    "ReportingCycle",
    "ReportingPeriodDescription",
    "FormType",
    "ReportType",
    "BeginDate",
    "Enddate",
    "DueDate",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="\r\n") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore", lineterminator="\r\n")
        writer.writeheader()
        for r in rows:
            writer.writerow({h: r.get(h, "") for h in headers})


def _write_nd_snapshot(snap_dir: Path) -> Path:
    snap_dir.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "orgID": 1318,
            "orgVersID": 2,
            "entityId": "1010001318",
            "orgName": None,
            "candidateName": "Mrs. Novak, Anna Sophia",
            "orgTypeCode": "101",
            "orgType": "Candidate/Candidate Committee",
            "orgSubType": "Candidate",
            "orgSubTypeCode": "CAND",
            "registrationDate": "2026-01-10T09:00:00",
            "orgAddress": "412 Prairie Secret Ln, Bismarck, ND, UAS, 58501",
            "office": "State Representative",
            "district": "District 33",
            "party": "North Dakota Republican Party",
            "orgStatus": "Active",
        },
        {
            "orgID": 1626,
            "orgVersID": 2,
            "entityId": "1040001626",
            "orgName": "StrongND Fund",
            "candidateName": None,
            "orgTypeCode": "104",
            "orgType": "Independent Expenditure Committee",
            "orgSubType": "Organization",
            "orgSubTypeCode": "IONZ",
            "registrationDate": "2026-05-01T10:30:00",
            "orgAddress": "1323 E Front Ave Suite 5, Bismarck, ND, 58504",
            "office": None,
            "district": None,
            "party": None,
            "orgStatus": "Active",
        },
        {
            "orgID": 1628,
            "orgVersID": 1,
            "entityId": "1020001628",
            "orgName": "Together for School Meals",
            "candidateName": None,
            "orgTypeCode": "102",
            "orgType": "Committee/PAC",
            "orgSubType": "Ballot Measure Committee",
            "orgSubTypeCode": "BMEC",
            "registrationDate": "2026-01-05T12:00:00",
            "orgAddress": "PO Box 9988, Fargo, ND, 58102",
            "office": None,
            "district": None,
            "party": None,
            "orgStatus": "Active",
        },
    ]

    filed_reports = [
        # 1. Candidate 2025 Year-End Report (filed Jan 2026) -> categorical expenditure
        {
            "orgID": 1318,
            "orgVersionID": 1,
            "reportID": 201,
            "reportVersionID": 1,
            "registrantID": "1010001318",
            "committeeName": None,
            "candidateName": "Mrs. Novak, Anna Sophia",
            "committeeType": "Candidate/Candidate Committee",
            "committeeSubType": "Candidate",
            "reportFileName": "2025 Year End Report",
            "reportFormType": "Campaign Financial Statement",
            "startDate": "2025-01-01T00:00:00",
            "endDate": "2025-12-31T00:00:00",
            "dueDate": "2026-01-31T00:00:00",
            "filedDate": "2026-01-28T00:00:00",
            "reportStatus": "Original",
            "isAmendHistory": False,
            "documentBarCode": "AAAA1111BBBB2222",
        },
        # 2. Candidate 2026 Pre-Primary Report (0 live txs after Pre-General swept YTD)
        {
            "orgID": 1318,
            "orgVersionID": 2,
            "reportID": 501,
            "reportVersionID": 1,
            "registrantID": "1010001318",
            "committeeName": None,
            "candidateName": "Mrs. Novak, Anna Sophia",
            "committeeType": "Candidate/Candidate Committee",
            "committeeSubType": "Candidate",
            "reportFileName": "2026 Pre-Primary Report",
            "reportFormType": "Campaign Financial Statement",
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-04-30T00:00:00",
            "dueDate": "2026-05-08T00:00:00",
            "filedDate": "2026-05-06T00:00:00",
            "reportStatus": "Original",
            "isAmendHistory": False,
            "documentBarCode": "BBBB1111CCCC2222",
        },
        # 3. Candidate 2026 Pre-General Report (3-version amendment chain v1 -> v2 -> v3!)
        {
            "orgID": 1318,
            "orgVersionID": 2,
            "reportID": 1200,
            "reportVersionID": 3,
            "registrantID": "1010001318",
            "committeeName": None,
            "candidateName": "Mrs. Novak, Anna Sophia",
            "committeeType": "Candidate/Candidate Committee",
            "committeeSubType": "Candidate",
            "reportFileName": "2026 Pre-General Report",
            "reportFormType": "Campaign Financial Statement",
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-09-24T00:00:00",
            "dueDate": "2026-10-02T00:00:00",
            "filedDate": "2026-10-05T00:00:00",
            "reportStatus": "Amended",
            "isAmendHistory": True,
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # 4. Candidate 48-hour Notice inside Pre-General window -> should be marked covered!
        {
            "orgID": 1318,
            "orgVersionID": 2,
            "reportID": 988,
            "reportVersionID": 1,
            "registrantID": "1010001318",
            "committeeName": None,
            "candidateName": "Mrs. Novak, Anna Sophia",
            "committeeType": "Candidate/Candidate Committee",
            "committeeSubType": "Candidate",
            "reportFileName": "48 Hour Report",
            "reportFormType": "48-hour Report of Contributions",
            "startDate": "2026-05-15T00:00:00",
            "endDate": "2026-05-15T00:00:00",
            "dueDate": "2026-05-17T00:00:00",
            "filedDate": "2026-05-16T00:00:00",
            "reportStatus": "Original",
            "isAmendHistory": False,
            "documentBarCode": "DDDD5555EEEE6666",
        },
        # 5. IE Report (2-version chain v1 -> v2) targeting Candidate + Ballot Measure
        {
            "orgID": 1626,
            "orgVersionID": 2,
            "reportID": 1654,
            "reportVersionID": 2,
            "registrantID": "1040001626",
            "committeeName": "StrongND Fund",
            "candidateName": "",
            "committeeType": "Independent Expenditure Committee",
            "committeeSubType": "Organization",
            "reportFileName": "IE Report",
            "reportFormType": "Independent Expenditure Report",
            "startDate": "2026-11-03T00:00:00",
            "endDate": "2026-11-03T00:00:00",
            "dueDate": "2026-11-05T00:00:00",
            "filedDate": "2026-11-04T00:00:00",
            "reportStatus": "Amended",
            "isAmendHistory": True,
            "documentBarCode": "3AACBB0A89094FE9",
        },
        # 6. Ballot Measure Committee Pre-General with CSV name enrichment fallback
        {
            "orgID": 1628,
            "orgVersionID": 1,
            "reportID": 1400,
            "reportVersionID": 1,
            "registrantID": "1020001628",
            "committeeName": "Together for School Meals",
            "candidateName": "",
            "committeeType": "Committee/PAC",
            "committeeSubType": "Ballot Measure Committee",
            "reportFileName": "2026 Pre-General Report",
            "reportFormType": "Campaign Financial Statement",
            "startDate": "2026-01-01T00:00:00",
            "endDate": "2026-09-24T00:00:00",
            "dueDate": "2026-10-02T00:00:00",
            "filedDate": "2026-10-02T00:00:00",
            "reportStatus": "Original",
            "isAmendHistory": False,
            "documentBarCode": "7403DA8DF8F54164",
        },
    ]

    amend_history = {
        "1200": [
            {
                "reportID": 1200,
                "reportVersionID": 2,
                "reportFileName": "2026 Pre-General Report",
                "registrantID": "1010001318",
                "committeeName": None,
                "candidateName": "Mrs. Novak, Anna Sophia",
                "reportFormType": "Campaign Financial Statement",
                "startDate": "2026-01-01T00:00:00",
                "endDate": "2026-09-24T00:00:00",
                "filedDate": "2026-10-02T00:00:00",
                "dueDate": "2026-10-02T00:00:00",
                "reportStatus": "Amended",
                "documentBarCode": "CCCC2222DDDD3333",
            },
            {
                "reportID": 1200,
                "reportVersionID": 1,
                "reportFileName": "2026 Pre-General Report",
                "registrantID": "1010001318",
                "committeeName": None,
                "candidateName": "Mrs. Novak, Anna Sophia",
                "reportFormType": "Campaign Financial Statement",
                "startDate": "2026-01-01T00:00:00",
                "endDate": "2026-09-24T00:00:00",
                "filedDate": "2026-09-30T00:00:00",
                "dueDate": "2026-10-02T00:00:00",
                "reportStatus": "Original",
                "documentBarCode": "CCCC1111DDDD2222",
            },
        ],
        "1654": [
            {
                "reportID": 1654,
                "reportVersionID": 1,
                "reportFileName": "IE Report",
                "registrantID": "1040001626",
                "committeeName": "StrongND Fund",
                "candidateName": "",
                "reportFormType": "Independent Expenditure Report",
                "startDate": "2026-11-03T00:00:00",
                "endDate": "2026-11-03T00:00:00",
                "filedDate": "2026-11-03T00:00:00",
                "dueDate": "2026-11-05T00:00:00",
                "reportStatus": "Original",
                "documentBarCode": "09057B689EC54458",
            }
        ],
    }

    transactions = [
        # 2025 Year-End categorical expenditure (purpose only, no payee name)
        {
            "transactionID": 1001,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 425.50,
            "transactionDate": "2025-11-15T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Expenditures",
            "transactionCategoryDesc": "Monetary",
            "transactionPurpose": "Advertising",
            "contributorPayeeName": None,
            "entityTypeDesc": None,
            "addressLine1": None,
            "city": None,
            "stateCode": None,
            "zipCode": None,
            "filedDate": "2026-01-28T00:00:00",
            "reportFileName": "2025 Year End Report",
            "reportVersionID": "1",
            "documentBarCode": "AAAA1111BBBB2222",
        },
        # Pre-General v3: Monetary contribution (individual, residential street MUST isolate)
        {
            "transactionID": 2001,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 1000.00,
            "transactionDate": "2026-08-10T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Grueneich, James",
            "entityTypeDesc": "Individual",
            "contributorAddress": "136 East Lake Secret Dr, Ellendale, ND, UAS, 58436",
            "addressLine1": "136 East Lake Secret Dr",
            "addressLine2": "Apt 4B",
            "city": "Ellendale",
            "stateCode": "ND",
            "zipCode": "58436  ",
            "employerName": "Prairie Farms",
            "employerOccupation": "Rancher",
            "filedDate": "2026-10-05T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "3",
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # Pre-General v3: In-Kind contribution (included in raised_cents AND inkind_cents)
        {
            "transactionID": 2002,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 250.00,
            "transactionDate": "2026-08-12T00:00:00",
            "transactionStatus": "E",
            "amendedFlag": True,
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "In-Kind",
            "contributorPayeeName": "Dakota Signs LLC",
            "entityTypeDesc": "Business or Organization",
            "addressLine1": "800 Industrial Way",
            "city": "Mandan",
            "stateCode": "ND",
            "zipCode": "58554",
            "filedDate": "2026-10-05T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "3",
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # Pre-General v3: Lump-sum $200 or less
        {
            "transactionID": 2003,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 315.25,
            "transactionDate": "2026-09-20T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Total - $200 or less",
            "contributorPayeeName": "Total - $200 or less",
            "entityTypeDesc": None,
            "filedDate": "2026-10-05T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "3",
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # Pre-General v3: Deleted contribution (`transactionStatus="D"`) -> MUST be excluded from raised_cents!
        {
            "transactionID": 2004,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 500.00,
            "transactionDate": "2026-08-15T00:00:00",
            "transactionStatus": "D",
            "amendedFlag": True,
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Erroneous Duplicate Donor",
            "entityTypeDesc": "Individual",
            "addressLine1": "999 Deleted Street",
            "city": "Bismarck",
            "stateCode": "ND",
            "zipCode": "58501",
            "filedDate": "2026-10-05T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "3",
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # Pre-General v3: Reimbursement of Expenditure (included in raised_cents per ND statutory Total Receipts)
        {
            "transactionID": 2005,
            "entityID": "1010001318",
            "orgID": 1318,
            "transactionAmount": 75.00,
            "transactionDate": "2026-09-22T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Reimbursement of Expenditure",
            "contributorPayeeName": "Bismarck Venue Co",
            "entityTypeDesc": "Business or Organization",
            "addressLine1": "100 Main Ave",
            "city": "Bismarck",
            "stateCode": "ND",
            "zipCode": "58501",
            "filedDate": "2026-10-05T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "3",
            "documentBarCode": "CCCC3333DDDD4444",
        },
        # IE Report v2: Candidate-targeted IE (Support) matching Anna Sophia Novak -> targeted_candidate_ns_id!
        {
            "transactionID": 3001,
            "entityID": "1040001626",
            "orgID": 1626,
            "transactionAmount": 4500.00,
            "transactionDate": "2026-11-03T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Independent Expenditures",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Caliber Campaigns, LLC",
            "entityTypeDesc": "Business or Organization",
            "addressLine1": "1935 Richmond Hwy Unit 101",
            "city": "Alexandria",
            "stateCode": "VA",
            "zipCode": "22301  ",
            "stanceDescription": "Support",
            "candidateNameAssocation": "Novak, Anna Sophia",
            "ballotMeasureDescription": None,
            "filedDate": "2026-11-04T00:00:00",
            "reportFileName": "IE Report",
            "reportVersionID": "2",
            "documentBarCode": "3AACBB0A89094FE9",
        },
        # IE Report v2: Ballot-measure IE (Oppose)
        {
            "transactionID": 3002,
            "entityID": "1040001626",
            "orgID": 1626,
            "transactionAmount": 8048.04,
            "transactionDate": "2026-11-03T00:00:00",
            "transactionStatus": "E",
            "amendedFlag": True,
            "transactionTypeDesc": "Independent Expenditures",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Prairie Broadcast Media",
            "entityTypeDesc": "Business or Organization",
            "addressLine1": "200 Broadcast Secret Blvd",
            "city": "Fargo",
            "stateCode": "ND",
            "zipCode": "58103",
            "stanceDescription": "Oppose",
            "candidateNameAssocation": None,
            "ballotMeasureDescription": "2026 HCR 3003 Constitutional Measure 1",
            "filedDate": "2026-11-04T00:00:00",
            "reportFileName": "IE Report",
            "reportVersionID": "2",
            "documentBarCode": "3AACBB0A89094FE9",
        },
        # IE Report v2: Deleted IE (`transactionStatus="D"`) -> MUST stay out of v_targeted_ies and spent_cents!
        {
            "transactionID": 3003,
            "entityID": "1040001626",
            "orgID": 1626,
            "transactionAmount": 999.99,
            "transactionDate": "2026-11-03T00:00:00",
            "transactionStatus": "D",
            "amendedFlag": True,
            "transactionTypeDesc": "Independent Expenditures",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Withdrawn Ad Buy",
            "entityTypeDesc": "Business or Organization",
            "stanceDescription": "Support",
            "candidateNameAssocation": "Novak, Anna Sophia",
            "filedDate": "2026-11-04T00:00:00",
            "reportFileName": "IE Report",
            "reportVersionID": "2",
            "documentBarCode": "3AACBB0A89094FE9",
        },
        # Ballot Measure Committee: JSON omits contributorPayeeName -> recovered from CSV!
        {
            "transactionID": 4001,
            "entityID": "1020001628",
            "orgID": 1628,
            "transactionAmount": 25000.00,
            "transactionDate": "2026-04-09T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": None,
            "entityTypeDesc": "Business or Organization",
            "addressLine1": None,
            "city": None,
            "stateCode": None,
            "zipCode": None,
            "filedDate": "2026-10-02T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "1",
            "documentBarCode": "7403DA8DF8F54164",
        },
        {
            "transactionID": 4002,
            "entityID": "1020001628",
            "orgID": 1628,
            "transactionAmount": 4465.89,
            "transactionDate": "2026-04-29T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Expenditures",
            "transactionCategoryDesc": "Itemized - greater than $100",
            "contributorPayeeName": None,
            "entityTypeDesc": "Business or Organization",
            "addressLine1": None,
            "city": None,
            "stateCode": None,
            "zipCode": None,
            "filedDate": "2026-10-02T00:00:00",
            "reportFileName": "2026 Pre-General Report",
            "reportVersionID": "1",
            "documentBarCode": "7403DA8DF8F54164",
        },
    ]

    (snap_dir / "committees.json").write_text(json.dumps(committees), encoding="utf-8")
    (snap_dir / "filed_reports.json").write_text(json.dumps(filed_reports), encoding="utf-8")
    (snap_dir / "amend_history.json").write_text(json.dumps(amend_history), encoding="utf-8")
    (snap_dir / "transactions.json").write_text(json.dumps(transactions), encoding="utf-8")

    _write_csv(
        snap_dir / "contributions_bulk.csv",
        ND_CON_CSV_HEADERS,
        [
            {
                "RegistrantID": "1020001628",
                "CommitteeName": "Together for School Meals",
                "CandidateName": "",
                "TransactionType": "Contributions",
                "TransactionCategory": "Monetary",
                "TransactionDate": "2026-04-09",
                "TransactionAmount": "25000.0000",
                "ContributorPayeeType": "Business or Organization",
                "ContributorPayeeName": "North Dakota Farmers Union",
                "ContributorAddress": "1415 12th Ave SE Secret   Jamestown ND 58401  ",
                "EmployerName": "",
                "FiledDate": "2026-10-02",
            }
        ],
    )
    _write_csv(
        snap_dir / "expenditures_bulk.csv",
        ND_EXP_CSV_HEADERS,
        [
            {
                "RegistrantID": "1020001628",
                "CommitteeName": "Together for School Meals",
                "CandidateName": "",
                "TransactionType": "Expenditures",
                "ExpenditureType": "Itemized - greater than $100",
                "ExpenditurePurpose": "",
                "TransactionDate": "2026-04-29",
                "TransactionAmount": "4465.8900",
                "RecipientType": "Business or Organization",
                "RecipientName": "Robins Kaplan",
                "RecipientAddress": "800 LaSalle Secret Ave   Minneapolis MN 55402  ",
                "FiledDate": "2026-10-02",
            }
        ],
    )
    _write_csv(
        snap_dir / "reporting_schedule.csv",
        ND_SCHED_CSV_HEADERS,
        [
            {
                "ElectionName": "2026 Election - Statewide",
                "ReportingCycle": "2026 Reporting Cycle",
                "ReportingPeriodDescription": "2026 Pre-Primary Report",
                "FormType": "Campaign Financial Statement",
                "ReportType": "Pre-Primary",
                "BeginDate": "2026-01-01",
                "Enddate": "2026-04-30",
                "DueDate": "2026-05-08",
            }
        ],
    )
    return snap_dir


def test_nd_schema_validation_fail_closed(tmp_path: Path) -> None:
    snap_dir = _write_nd_snapshot(tmp_path / "valid_snap")
    for role, fname in (
        ("filed_reports", "filed_reports.json"),
        ("amend_history", "amend_history.json"),
        ("committees", "committees.json"),
        ("transactions", "transactions.json"),
        ("contributions_csv", "contributions_bulk.csv"),
        ("expenditures_csv", "expenditures_bulk.csv"),
        ("reporting_schedule_csv", "reporting_schedule.csv"),
    ):
        res = validate_nd_file_schema(role, snap_dir / fname)
        assert res.is_valid, f"Expected valid schema for {role}: {res.errors}"

    # Fail closed on missing required CSV column
    bad_csv = tmp_path / "bad_con.csv"
    bad_csv.write_text("RegistrantID,TransactionAmount\r\n1010001318,100.00\r\n", encoding="utf-8")
    res_bad_csv = validate_nd_file_schema("contributions_csv", bad_csv)
    assert not res_bad_csv.is_valid
    assert any("ContributorAddress" in e for e in res_bad_csv.errors)

    # Fail closed on missing JSON key
    bad_json = tmp_path / "bad_reports.json"
    bad_json.write_text(json.dumps([{"orgID": 1}]), encoding="utf-8")
    res_bad_json = validate_nd_file_schema("filed_reports", bad_json)
    assert not res_bad_json.is_valid
    assert any("reportID" in e for e in res_bad_json.errors)

    # Fail closed on invalid amend_history structure
    bad_am = tmp_path / "bad_amend.json"
    bad_am.write_text(json.dumps({"1200": [{"reportID": 1200}]}), encoding="utf-8")
    res_bad_am = validate_nd_file_schema("amend_history", bad_am)
    assert not res_bad_am.is_valid
    assert any("reportVersionID" in e for e in res_bad_am.errors)

    # Unknown role fails closed
    res_unknown = validate_nd_file_schema("mystery_role", snap_dir / "filed_reports.json")
    assert not res_unknown.is_valid


def test_nd_privacy_address_isolation() -> None:
    # 1. ND comma address with 'UAS' country typo
    raw_st, city, state, z = _parse_nd_comma_address(
        "1754 Santa Gertrudis Drive, Bismarck, ND, UAS, 58503"
    )
    assert raw_st == "1754 Santa Gertrudis Drive"
    assert city == "Bismarck"
    assert state == "ND"
    assert z == "58503"

    # 2. Street stuffed into explicit JSON city field -> isolated to raw_street_address ONLY!
    tx_leak = {
        "addressLine1": "100 Oak St",
        "addressLine2": "",
        "city": "100 Oak St Apt 2",
        "stateCode": "ND",
        "zipCode": "58501  ",
    }
    raw_st2, city2, state2, z2 = _extract_tx_address(tx_leak)
    assert city2 is None
    assert "100 Oak St" in (raw_st2 or "")
    assert state2 == "ND"
    assert z2 == "58501"

    # 3. Bulk CSV space-delimited address -> street stays strictly in raw_street_address
    raw_st3, city3, state3, z3 = _parse_nd_space_csv_address(
        "1415 12th Ave SE   Jamestown ND 58401  "
    )
    assert raw_st3 == "1415 12th Ave SE"
    assert city3 == "Jamestown"
    assert state3 == "ND"
    assert z3 == "58401"

    # 4. Ambiguous single-spaced CSV string -> raw_street_address ONLY, city=None
    raw_st4, city4, state4, z4 = _parse_nd_space_csv_address("PO Box 55 Bismarck ND 58501")
    assert city4 is None
    assert raw_st4 == "PO Box 55 Bismarck ND 58501"

    # 5. Street address accidentally pasted into employerName -> scrubbed from reported_employer
    from adapters.nd_sos.parser import _parse_nd_transaction_line

    leaked_emp_line = _parse_nd_transaction_line(
        {
            "transactionID": 4939,
            "entityID": "1010001318",
            "transactionAmount": 250.0,
            "transactionDate": "2026-08-01T00:00:00",
            "transactionStatus": "N",
            "transactionTypeDesc": "Contributions",
            "transactionCategoryDesc": "Monetary",
            "contributorPayeeName": "Garaas, Jonathan",
            "entityTypeDesc": "Individual",
            "addressLine1": "1314 23rd St S",
            "city": "Fargo",
            "stateCode": "ND",
            "zipCode": "58103",
            "employerName": "1314 23rd St S",
            "employerOccupation": "PO Box 446",
        },
        version_id="nd_sos:report:1:v1",
        candidate_lookup={},
    )
    assert leaked_emp_line.reported_employer is None
    assert leaked_emp_line.reported_occupation is None
    assert leaked_emp_line.raw_street_address == "1314 23rd St S"
    assert leaked_emp_line.city == "Fargo"


def test_nd_parser_amendment_chain_reconciliation_and_ies(tmp_path: Path) -> None:
    snap_dir = _write_nd_snapshot(tmp_path / "nd_snap")
    adapter = NdSosAdapter(local_dir_override=snap_dir)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "dest")
        for role, fpath in dl.extracted_files.items():
            assert adapter.validate_file_schema(role, fpath).is_valid

        batch = adapter.parse_reports_and_lines(dl.extracted_files, "test-batch-1")

        # Streaming iter_parsed_batches yields identical counts across chunks
        streamed_versions = []
        streamed_lines = []
        chunk_count = 0
        for chunk in adapter.iter_parsed_batches(dl.extracted_files, "test-batch-stream", chunk_size=2):
            chunk_count += 1
            streamed_versions.extend(chunk.versions)
            streamed_lines.extend(chunk.lines)
        assert chunk_count >= 3
        assert len(streamed_versions) == len(batch.versions)
        assert len(streamed_lines) == len(batch.lines)
    finally:
        adapter.close()

    # Exact counts: 3 committees, 6 logical reports, 9 versions (6 tips + 2 prior for 1200 + 1 prior for 1654)
    assert len(batch.committees) == 3
    assert len(batch.logical_reports) == 6
    assert len(batch.versions) == 9
    assert len(batch.lines) == 11

    # Verify official URLs
    comm_by_id = {c.agency_filer_id: c for c in batch.committees}
    assert comm_by_id["1010001318"].official_url == official_committee_url("1010001318")
    assert comm_by_id["1010001318"].candidate_first_name == "Anna Sophia"
    assert comm_by_id["1010001318"].candidate_last_name == "Novak"
    assert comm_by_id["1010001318"].city == "Bismarck"
    assert comm_by_id["1010001318"].raw_street_address == "412 Prairie Secret Ln"
    assert comm_by_id["1020001628"].committee_type == "ballot_question"
    assert comm_by_id["1040001626"].committee_type == "ie_pac"

    # Verify 3-version amendment chain + exact totals (excluding deleted tx 2004!)
    ver_by_fid = {v.agency_filing_id: v for v in batch.versions}
    assert ver_by_fid["1200-v1"].version_status == "original"
    assert ver_by_fid["1200-v1"].previous_agency_filing_id is None
    assert "superseded_lines_omitted_in_bulk_export" in ver_by_fid["1200-v1"].excluded_schedules
    assert ver_by_fid["1200-v1"].official_url == official_filing_url("1200-v1", document_barcode="CCCC1111DDDD2222")

    assert ver_by_fid["1200-v2"].version_status == "full_replacement"
    assert ver_by_fid["1200-v2"].previous_agency_filing_id == "1200-v1"

    assert ver_by_fid["1200-v3"].version_status == "full_replacement"
    assert ver_by_fid["1200-v3"].previous_agency_filing_id == "1200-v2"
    # Active receipts = 1000.00 + 250.00 (in-kind) + 315.25 (lump-sum) + 75.00 (reimb) = 1640.25 (164025c)
    # Deleted 500.00 tx 2004 MUST NOT be counted!
    assert ver_by_fid["1200-v3"].raised_cents == 164025
    assert ver_by_fid["1200-v3"].inkind_cents == 25000
    assert ver_by_fid["1200-v3"].beginning_balance_cents is None
    assert ver_by_fid["1200-v3"].cash_on_hand_cents is None

    # IE Report v2 totals exclude deleted IE 3003 ($999.99): 4500.00 + 8048.04 = 1254804c
    assert ver_by_fid["1654-v2"].spent_cents == 1254804
    assert ver_by_fid["1654-v2"].previous_agency_filing_id == "1654-v1"

    # Verify targeted IEs (only 2 active ie_misc lines; deleted 3003 sits on schedule='deleted'!)
    ie_lines = [ln for ln in batch.lines if ln.schedule == "ie_misc"]
    assert len(ie_lines) == 2
    ie_by_id = {ln.agency_item_id: ln for ln in ie_lines}
    assert ie_by_id["3001"].targeted_candidate_ns_id == "nd_sos:filer:1010001318"
    assert ie_by_id["3001"].targeted_candidate_name == "Novak, Anna Sophia"
    assert ie_by_id["3001"].is_supported is True
    assert ie_by_id["3002"].targeted_candidate_ns_id is None
    assert ie_by_id["3002"].targeted_candidate_name == "2026 HCR 3003 Constitutional Measure 1"
    assert ie_by_id["3002"].is_supported is False

    deleted_lines = [ln for ln in batch.lines if ln.tx_code == "ND_DELETED"]
    assert len(deleted_lines) == 2
    assert all(ln.schedule == "deleted" and ln.is_excluded_from_cover for ln in deleted_lines)

    # Verify CSV name enrichment fallback on Together for School Meals (4001 & 4002)
    lines_by_id = {ln.agency_item_id: ln for ln in batch.lines}
    assert lines_by_id["4001"].participant_name == "North Dakota Farmers Union"
    assert lines_by_id["4001"].city == "Jamestown"
    assert lines_by_id["4001"].state == "ND"
    assert lines_by_id["4001"].zip_code == "58401"
    assert lines_by_id["4001"].raw_street_address == "1415 12th Ave SE Secret"
    assert lines_by_id["4002"].participant_name == "Robins Kaplan"
    assert lines_by_id["4002"].city == "Minneapolis"
    assert lines_by_id["4002"].raw_street_address == "800 LaSalle Secret Ave"

    # Verify Year-End categorical expenditure
    assert lines_by_id["1001"].participant_name == "Year-End Category: Advertising"
    assert lines_by_id["1001"].tx_code == "EXP_CAT"
    assert ver_by_fid["201-v1"].spent_cents == 42550

    # Verify ZERO street leaks across ALL allowlisted DTO fields
    for secret in (
        "412 Prairie Secret Ln",
        "136 East Lake Secret Dr",
        "Apt 4B",
        "200 Broadcast Secret Blvd",
        "1415 12th Ave SE Secret",
        "800 LaSalle Secret Ave",
    ):
        for c in batch.committees:
            assert secret not in f"{c.name}|{c.city}|{c.state}|{c.zip_code}|{c.district_name}"
        for ln in batch.lines:
            assert secret not in f"{ln.participant_name}|{ln.city}|{ln.state}|{ln.zip_code}|{ln.purpose_description}|{ln.reported_employer}"

    # Verify 100% in-memory reconciliation (`our_bug == 0`) AND lineage (`unresolved == 0`)
    lr_by_id = {lr.logical_report_id: lr for lr in batch.logical_reports}
    lines_by_vid: dict[str, list[Any]] = {}
    for ln in batch.lines:
        lines_by_vid.setdefault(ln.version_id, []).append(ln)

    idx = BulkLineageIndex(ND_SOURCE_SYSTEM)
    now_ts = datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc)
    for v in batch.versions:
        lr = lr_by_id[v.logical_report_id]
        resolved_lr, _, _, _, lineage_res = idx.resolve_new_version(
            logical_report=lr,
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        assert lineage_res.version_status != "unresolved", f"Unexpected unresolved: {v.version_id}"
        recon = reconcile_report(v, lines_by_vid.get(v.version_id, []), logical_report=resolved_lr)
        assert recon.reconciliation_gap_class != "our_bug", f"our_bug on {v.version_id}: {recon}"
        assert recon.reconciliation_status == "matched"

    assert len(idx.pending_unresolved_ids) == 0
    # Prior versions 1200-v1, 1200-v2, and 1654-v1 were superseded!
    assert "nd_sos:report:1200:v1" in idx.pending_supersessions
    assert "nd_sos:report:1200:v2" in idx.pending_supersessions
    assert "nd_sos:report:1654:v1" in idx.pending_supersessions


def test_nd_fast_tier_and_cold_backfill_mock_transport(tmp_path: Path) -> None:
    seen_ua: list[str] = []
    call_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_ua.append(request.headers.get("User-Agent", ""))
        call_urls.append(str(request.url))
        url = str(request.url)
        if "getAllFiledReportDataListForPublic" in url:
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "responseData": {
                        "totalRecords": 2,
                        "data": [
                            {
                                "orgID": 1626,
                                "reportID": 1654,
                                "reportVersionID": 2,
                                "registrantID": "1040001626",
                                "committeeName": "StrongND Fund",
                                "candidateName": "",
                                "committeeType": "Independent Expenditure Committee",
                                "committeeSubType": "Organization",
                                "reportFileName": "IE Report",
                                "reportFormType": "Independent Expenditure Report",
                                "startDate": "2026-11-03T00:00:00",
                                "endDate": "2026-11-03T00:00:00",
                                "filedDate": "2026-11-04T00:00:00",
                                "reportStatus": "Amended",
                                "isAmendHistory": True,
                                "documentBarCode": "3AACBB0A89094FE9",
                            },
                            {
                                "orgID": 1318,
                                "reportID": 1659,
                                "reportVersionID": 1,
                                "registrantID": "1010001318",
                                "committeeName": None,
                                "candidateName": "Mrs. Novak, Anna Sophia",
                                "committeeType": "Candidate/Candidate Committee",
                                "committeeSubType": "Candidate",
                                "reportFileName": "48 Hour Report",
                                "reportFormType": "48-hour Report of Contributions",
                                "startDate": "2026-11-03T00:00:00",
                                "endDate": "2026-11-03T00:00:00",
                                "filedDate": "2026-11-06T00:00:00",
                                "reportStatus": "Original",
                                "isAmendHistory": False,
                                "documentBarCode": "AE4A66EC4FC4423C",
                            },
                        ],
                    },
                },
            )
        if "getAllPublicTransactionDataList" in url:
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "responseData": {
                        "totalRecords": 1,
                        "data": [
                            {
                                "transactionID": 21074,
                                "entityID": "1010001318",
                                "orgID": 1318,
                                "transactionAmount": 2000.00,
                                "transactionDate": "2026-11-03T00:00:00",
                                "transactionStatus": "N",
                                "transactionTypeDesc": "Contributions",
                                "transactionCategoryDesc": "Monetary",
                                "contributorPayeeName": "Grueneich, James",
                                "entityTypeDesc": "Individual",
                                "addressLine1": "136 Lake Dr",
                                "city": "Ellendale",
                                "stateCode": "ND",
                                "zipCode": "58436",
                                "filedDate": "2026-11-06T00:00:00",
                                "reportFileName": "48 Hour Report",
                                "reportVersionID": "1",
                                "documentBarCode": "AE4A66EC4FC4423C",
                            }
                        ],
                    },
                },
            )
        if "getOrgFiledReportAmendHistory/1654" in url:
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "responseData": [
                        {
                            "reportID": 1654,
                            "reportVersionID": 1,
                            "reportFileName": "IE Report",
                            "registrantID": "1040001626",
                            "committeeName": "StrongND Fund",
                            "reportFormType": "Independent Expenditure Report",
                            "startDate": "2026-11-03T00:00:00",
                            "endDate": "2026-11-03T00:00:00",
                            "filedDate": "2026-11-03T00:00:00",
                            "reportStatus": "Original",
                            "documentBarCode": "09057B689EC54458",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    client = NdSosHttpClient(
        user_agent="OpenDisclosurePortal/3.0 (test)",
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    adapter = NdSosAdapter(client=client, data_dir=tmp_path / "data")
    try:
        stubs = adapter.fetch_recent_index(limit=50)
        assert len(stubs) == 2
        assert len(call_urls) == 2  # Exactly 2 HTTP calls for Fast Tier poll!
        assert all(ua == "OpenDisclosurePortal/3.0 (test)" for ua in seen_ua)

        by_fid = {s.agency_filing_id: s for s in stubs}
        assert by_fid["1654-v2"].is_amendment is True
        assert by_fid["1654-v2"].previous_agency_filing_id == "1654-v1"
        assert by_fid["1654-v2"].report_family == "ie_misc"
        assert by_fid["1659-v1"].is_fast_notice is True
        assert by_fid["1659-v1"].raised_cents == 200000

        # Warm fetch_filing_detail uses cache -> ZERO additional network requests!
        bundle = adapter.fetch_filing_detail("1659-v1")
        assert bundle is not None
        assert len(call_urls) == 2
        assert bundle.version.raised_cents == 200000
        assert len(bundle.lines) == 1
        assert bundle.lines[0].city == "Ellendale"

        # Cold backfill fetch_filing_detail("1654-v1") hits getOrgFiledReportAmendHistory/1654
        prior_bundle = adapter.fetch_filing_detail("1654-v1")
        assert prior_bundle is not None
        assert prior_bundle.version.agency_filing_id == "1654-v1"
        assert prior_bundle.version.version_status == "original"
        assert "09057B689EC54458" in prior_bundle.version.official_url
        assert len(call_urls) == 3
    finally:
        adapter.close()


def test_nd_client_incremental_amend_history_cache(tmp_path: Path) -> None:
    fetched_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        rid = str(request.url).rsplit("/", 1)[-1]
        fetched_ids.append(rid)
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "responseData": [
                    {
                        "reportID": int(rid),
                        "reportVersionID": 1,
                        "filedDate": "2026-09-25T00:00:00",
                        "reportStatus": "Original",
                    }
                ],
            },
        )

    client = NdSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    cache_path = tmp_path / "amend_history_cache.json"
    reports = [
        {"reportID": 100, "reportVersionID": 1, "isAmendHistory": False},
        {"reportID": 200, "reportVersionID": 2, "isAmendHistory": True},
    ]
    try:
        h1 = client.fetch_or_refresh_amend_histories(reports, cache_path=cache_path)
        assert list(h1.keys()) == ["200"]
        assert fetched_ids == ["200"]

        # Second call with unchanged reportVersionID=2 hits disk cache -> 0 new HTTP requests!
        h2 = client.fetch_or_refresh_amend_histories(reports, cache_path=cache_path)
        assert h2 == h1
        assert fetched_ids == ["200"]

        # Version bumps to 3 -> refreshes only reportID 200!
        reports[1]["reportVersionID"] = 3
        client.fetch_or_refresh_amend_histories(reports, cache_path=cache_path)
        assert fetched_ids == ["200", "200"]
    finally:
        client.close()


def test_nd_expected_filing_calendar_ct() -> None:
    rules_2026 = build_nd_expected_filing_calendar(
        2026, active_committee_ns_ids=["nd_sos:filer:1010001318"]
    )
    assert len(rules_2026) == 4
    by_fam_yr = {(r.report_family, r.filing_year): r for r in rules_2026}

    # 2025 Year-End due Jan 31, 2026 (Saturday) -> rolls to Monday Feb 2, 2026 23:59:59 CT
    ye_2025 = by_fam_yr[("year_end", 2025)]
    assert ye_2025.due_at.astimezone(ND_TZ).date() == date(2026, 2, 2)
    assert ye_2025.period_end == date(2025, 12, 31)

    # 2026 Pre-Primary: Jan 1 - Apr 30, due May 8, 2026 CT
    pp_2026 = by_fam_yr[("pre_primary", 2026)]
    assert pp_2026.period_end == date(2026, 4, 30)
    assert pp_2026.due_at.astimezone(ND_TZ).date() == date(2026, 5, 8)

    # 2026 Pre-General: Jan 1 - Sep 24, due Oct 2, 2026 CT
    pg_2026 = by_fam_yr[("pre_election", 2026)]
    assert pg_2026.period_end == date(2026, 9, 24)
    assert pg_2026.due_at.astimezone(ND_TZ).date() == date(2026, 10, 2)

    # 2026 Year-End due Jan 31, 2027 (Sunday) -> rolls to Monday Feb 1, 2027 23:59:59 CT
    ye_2026 = by_fam_yr[("year_end", 2026)]
    assert ye_2026.due_at.astimezone(ND_TZ).date() == date(2027, 2, 1)

    # Odd off-year has 1 Year-End rule
    rules_2027 = build_nd_expected_filing_calendar(
        2027, active_committee_ns_ids=["nd_sos:filer:1010001318"]
    )
    assert len(rules_2027) == 1
    assert rules_2027[0].report_family == "year_end"

    # Report family classifier coverage check
    assert classify_nd_report_family("48-hour Report of Contributions", "48 Hour Report") == (
        "deposit_notice",
        True,
        "204",
    )
    assert classify_nd_report_family("Independent Expenditure Report", "IE Report") == (
        "ie_misc",
        False,
        "202",
    )
    assert classify_nd_report_family("Campaign Financial Statement", "2025 Building Fund Report")[0] == "building_fund"
    assert classify_nd_report_family("Campaign Financial Statement", "2026 Post-Convention Report")[0] == "post_convention"


def test_nd_sos_end_to_end_reconciliation_lineage_privacy_and_fast(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap_dir = _write_nd_snapshot(tmp_path / "nd_snap")
    adapter = NdSosAdapter(local_dir_override=snap_dir)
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
    assert result.committees_upserted == 3
    assert result.reports_ingested == 9
    assert result.lines_ingested == 11
    assert result.unresolved_count == 0
    # 48-hour notice (2026-05-15) covered by Pre-General (2026-01-01..2026-09-24)!
    assert result.covered_notices_marked == 1

    audit = verify_reconciliation_invariants(db_conn, source_system=ND_SOURCE_SYSTEM)
    assert audit.our_bug_count == 0
    assert audit.total_active_versions == 6

    with portal_conn.cursor() as pcur:
        # 1. Committee profiles preserve office, district, party, city/state/zip
        pcur.execute(
            """
            SELECT agency_filer_id, committee_type, office_sought, district_name, party, city, state
            FROM v_committee_profiles
            WHERE source_system = %s
            ORDER BY agency_filer_id;
            """,
            (ND_SOURCE_SYSTEM,),
        )
        comms = {r["agency_filer_id"]: r for r in pcur.fetchall()}
        assert comms["1010001318"]["office_sought"] == "State Representative"
        assert comms["1010001318"]["district_name"] == "District 33"
        assert comms["1010001318"]["city"] == "Bismarck"
        assert comms["1020001628"]["committee_type"] == "ballot_question"
        assert comms["1040001626"]["committee_type"] == "ie_pac"

        # 2. 3-version amendment lineage + Notice Coverage Rule
        pcur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, superseded_at,
                   raised_cents, spent_cents, inkind_cents, covered_by_report_id
            FROM v_report_versions_history
            WHERE source_system = %s;
            """,
            (ND_SOURCE_SYSTEM,),
        )
        by_fid = {r["agency_filing_id"]: r for r in pcur.fetchall()}
        assert by_fid["1200-v1"]["superseded_at"] is not None
        assert by_fid["1200-v2"]["superseded_at"] is not None
        assert by_fid["1200-v2"]["previous_agency_filing_id"] == "1200-v1"
        assert by_fid["1200-v3"]["superseded_at"] is None
        assert by_fid["1200-v3"]["previous_agency_filing_id"] == "1200-v2"
        assert by_fid["1200-v3"]["raised_cents"] == 164025
        assert by_fid["1200-v3"]["inkind_cents"] == 25000
        assert by_fid["988-v1"]["covered_by_report_id"] is not None
        assert by_fid["1654-v1"]["superseded_at"] is not None
        assert by_fid["1654-v2"]["spent_cents"] == 1254804

        # 3. Targeted IEs surface active candidate + ballot measure IEs ONLY (deleted 3003 excluded!)
        pcur.execute(
            """
            SELECT participant_name, amount_cents, targeted_candidate_ns_id,
                   targeted_candidate_name, is_supported
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents ASC;
            """,
            (ND_SOURCE_SYSTEM,),
        )
        ies = pcur.fetchall()
        assert len(ies) == 2
        assert ies[0]["participant_name"] == "Caliber Campaigns, LLC"
        assert ies[0]["targeted_candidate_ns_id"] == "nd_sos:filer:1010001318"
        assert ies[0]["is_supported"] is True
        assert ies[1]["participant_name"] == "Prairie Broadcast Media"
        assert ies[1]["targeted_candidate_name"] == "2026 HCR 3003 Constitutional Measure 1"
        assert ies[1]["is_supported"] is False

        # 4. Allowlisted lines include CSV-enriched names
        pcur.execute(
            "SELECT participant_name, city, state, zip_code FROM v_allowlisted_lines WHERE source_system = %s;",
            (ND_SOURCE_SYSTEM,),
        )
        line_rows = pcur.fetchall()
        assert any(
            r["participant_name"] == "North Dakota Farmers Union"
            and r["city"] == "Jamestown"
            and r["state"] == "ND"
            and r["zip_code"] == "58401"
            for r in line_rows
        )

        # 5. STRICT PRIVACY CHECK: zero street tokens across ALL allowlisted serving views!
        for view in ("v_current_reports", "v_allowlisted_lines", "v_committee_profiles", "v_targeted_ies"):
            pcur.execute(f"SELECT * FROM {view} WHERE source_system = %s;", (ND_SOURCE_SYSTEM,))
            blob = repr(pcur.fetchall())
            for secret in (
                "412 Prairie Secret Ln",
                "136 East Lake Secret Dr",
                "Apt 4B",
                "800 Industrial Way",
                "999 Deleted Street",
                "1935 Richmond Hwy Unit 101",
                "200 Broadcast Secret Blvd",
                "1415 12th Ave SE Secret",
                "800 LaSalle Secret Ave",
                "PO Box 9988",
            ):
                assert secret not in blob, f"Privacy leak of {secret!r} in {view}"

    # 6. Fast Tier poll-fast test: brand-new 48-hour notice + amendment v4 of 1200!
    def fast_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "getAllFiledReportDataListForPublic" in url:
            return httpx.Response(
                200,
                json={
                    "isSuccess": True,
                    "responseData": {
                        "totalRecords": 2,
                        "data": [
                            {
                                "orgID": 1318,
                                "reportID": 1659,
                                "reportVersionID": 1,
                                "registrantID": "1010001318",
                                "committeeName": None,
                                "candidateName": "Mrs. Novak, Anna Sophia",
                                "committeeType": "Candidate/Candidate Committee",
                                "committeeSubType": "Candidate",
                                "reportFileName": "48 Hour Report",
                                "reportFormType": "48-hour Report of Contributions",
                                "startDate": "2026-11-03T00:00:00",
                                "endDate": "2026-11-03T00:00:00",
                                "filedDate": "2026-11-06T00:00:00",
                                "reportStatus": "Original",
                                "isAmendHistory": False,
                                "documentBarCode": "FAST48HR00001111",
                            },
                            {
                                "orgID": 1318,
                                "reportID": 1200,
                                "reportVersionID": 4,
                                "registrantID": "1010001318",
                                "committeeName": None,
                                "candidateName": "Mrs. Novak, Anna Sophia",
                                "committeeType": "Candidate/Candidate Committee",
                                "committeeSubType": "Candidate",
                                "reportFileName": "2026 Pre-General Report",
                                "reportFormType": "Campaign Financial Statement",
                                "startDate": "2026-01-01T00:00:00",
                                "endDate": "2026-09-24T00:00:00",
                                "filedDate": "2026-10-09T00:00:00",
                                "reportStatus": "Amended",
                                "isAmendHistory": True,
                                "documentBarCode": "CCCC4444DDDD5555",
                            },
                        ],
                    },
                },
            )
        return httpx.Response(200, json={"isSuccess": True, "responseData": {"totalRecords": 0, "data": []}})

    fast_client = NdSosHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(fast_handler),
    )
    fast_adapter = NdSosAdapter(client=fast_client, data_dir=tmp_path / "data")
    try:
        fast_res = ingest_fast_tier_from_adapter(db_conn, fast_adapter, limit=10)
        db_conn.commit()
    finally:
        fast_adapter.close()

    assert fast_res.tier == "fast"
    assert fast_res.reports_ingested == 2
    assert fast_res.unresolved_count == 0

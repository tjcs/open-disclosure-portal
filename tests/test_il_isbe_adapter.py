"""Unit and Postgres integration tests for Illinois ISBE (`il_isbe`) StateAdapter."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg

from adapters import get_adapter, list_adapters, register_adapter
from adapters.il_isbe import IL_SOURCE_SYSTEM, IlIsbeAdapter
from adapters.il_isbe.calendar import next_il_business_day
from adapters.il_isbe.parser import iter_il_isbe_parsed_batches
from adapters.il_isbe.schemas import IL_REQUIRED_COLUMNS, validate_il_tsv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants


def _write_tsv(path: Path, headers: tuple[str, ...] | list[str], rows: list[dict[str, str]]) -> None:
    lines = ["\t".join(headers)]
    for r in rows:
        lines.append("\t".join(r.get(h, "") for h in headers))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_il_snapshot(snapshot_dir: Path, *, amend_q1: bool = False) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "ID": "1001",
            "TypeOfCommittee": "Candidate",
            "Name": "Friends of Maya Chen",
            "Address1": "742 Secret Michigan Ave",
            "Address2": "Apt 4B",
            "Address3": "Mailroom",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60611",
            "Status": "A",
            "CreationDate": "2025-01-10 00:00:00",
            "PartyAffiliation": "Democratic",
        },
        {
            "ID": "2002",
            "TypeOfCommittee": "Independent Expenditure",
            "Name": "Prairie State Action IE PAC",
            "Address1": "990 Hidden LaSalle St",
            "City": "Springfield",
            "State": "IL",
            "Zip": "62701",
            "Status": "A",
            "CreationDate": "2026-02-01 00:00:00",
        },
        {
            "ID": "9999",
            "TypeOfCommittee": "Political Action",
            "Name": "Dissolved Historical PAC",
            "City": "Peoria",
            "State": "IL",
            "Zip": "61602",
            "Status": "F",
            "StatusDate": "2024-12-31 00:00:00",
            "CreationDate": "2020-01-01 00:00:00",
        },
    ]

    candidates = [
        {
            "ID": "501",
            "LastName": "Chen",
            "FirstName": "Maya",
            "Address1": "123 Candidate Home Ln",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60611",
            "Office": "State Senator",
            "DistrictType": "Legislative",
            "District": "12",
            "PartyAffiliation": "Democratic",
            "RedactionRequested": "False",
        },
        {
            "ID": "502",
            "LastName": "JudgeRedacted",
            "FirstName": "Alex",
            "Address1": "Redaction Requested",
            "City": "Urbana",
            "State": "IL",
            "Zip": "61801",
            "Office": "Circuit Judge",
            "DistrictType": "Circuit",
            "District": "6",
            "RedactionRequested": "True",
        },
    ]

    links = [
        {"ID": "1", "CommitteeID": "1001", "CandidateID": "501"},
    ]

    # FiledDocs:
    # - 70001: Q1 D-2 Original (Pre-Primary/Quarterly, 2026-01-01..2026-03-31)
    # - 70002: Q1 D-2 Amendment (if amend_q1=True)
    # - 70003: A-1 Rapid Contribution Notice (2026-03-10) -> covered by Q1 D-2
    # - 70004: B-1 IE Notice by IE PAC 2002 (2026-03-12) -> targeted IE opposing opponent
    # - 70005: Archived D-2 (must be ignored!)
    # - 60001: Historical 2022 D-2 (must be filtered out!)
    filed_docs = [
        {
            "ID": "70001",
            "CommitteeID": "1001",
            "FiledDocType": "D-2",
            "DocName": "Pre-Election Quarterly Report",
            "Amend": "False",
            "ElectionType": "Primary",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-01-01 00:00:00",
            "RptPdEndDate": "2026-03-31 00:00:00",
            "RcvdDateTime": "2026-04-14 10:15:00",
            "SbmttrAddress1": "555 Submitter Secret Rd",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        {
            "ID": "70003",
            "CommitteeID": "1001",
            "FiledDocType": "A-1",
            "DocName": "Schedule A-1",
            "Amend": "False",
            "ElectionType": "Primary",
            "ElectionYear": "2026",
            "RcvdDateTime": "2026-03-10 14:00:00",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        {
            "ID": "70004",
            "CommitteeID": "2002",
            "FiledDocType": "B-1",
            "DocName": "Schedule B-1",
            "Amend": "False",
            "ElectionType": "Primary",
            "ElectionYear": "2026",
            "RcvdDateTime": "2026-03-12 16:30:00",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        {
            "ID": "70005",
            "CommitteeID": "1001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-04-01 00:00:00",
            "RptPdEndDate": "2026-06-30 00:00:00",
            "RcvdDateTime": "2026-07-14 10:00:00",
            "Archived": "True",
            "RedactionRequested": "False",
        },
        {
            "ID": "60001",
            "CommitteeID": "1001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2022",
            "RptPdBegDate": "2022-01-01 00:00:00",
            "RptPdEndDate": "2022-03-31 00:00:00",
            "RcvdDateTime": "2022-04-15 10:00:00",
            "Archived": "False",
            "RedactionRequested": "False",
        },
    ]

    # D2Totals for 70001:
    # BegFundsAvail = $100.00
    # IndivContribI = $500.00, IndivContribNI = $50.00, LoanRcvI = $200.00 -> TotalReceipts = $750.00
    # InKindI = $125.00 -> TotalInKind = $125.00 (NOT in TotalReceipts!)
    # ExpendI = $300.00, ExpendNI = $25.00 -> TotalExpend = $325.00
    # EndFundsAvail = 100 + 750 - 325 = $525.00
    # TotalDebts = $400.00, TotalInvest = $1000.00
    d2_totals = [
        {
            "ID": "1",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "BegFundsAvail": "100.00",
            "IndivContribI": "500.00",
            "IndivContribNI": "50.00",
            "XferInI": "0.00",
            "XferInNI": "0.00",
            "LoanRcvI": "200.00",
            "LoanRcvNI": "0.00",
            "OtherRctI": "0.00",
            "OtherRctNI": "0.00",
            "TotalReceipts": "750.00",
            "InKindI": "125.00",
            "InKindNI": "0.00",
            "TotalInKind": "125.00",
            "XferOutI": "0.00",
            "XferOutNI": "0.00",
            "LoanMadeI": "0.00",
            "LoanMadeNI": "0.00",
            "ExpendI": "300.00",
            "ExpendNI": "25.00",
            "IndependentExpI": "0.00",
            "IndependentExpNI": "0.00",
            "TotalExpend": "325.00",
            "DebtsI": "400.00",
            "DebtsNI": "0.00",
            "TotalDebts": "400.00",
            "TotalInvest": "1000.00",
            "EndFundsAvail": "525.00",
            "Archived": "False",
        },
        {
            "ID": "2",
            "CommitteeID": "1001",
            "FiledDocID": "70005",
            "BegFundsAvail": "0",
            "TotalReceipts": "0.00",
            "TotalExpend": "0",
            "EndFundsAvail": "0.00",
            "Archived": "True",
        },
    ]

    investments = [
        {
            "ID": "901",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "Description": "Treasury CD",
            "PurchaseDate": "2026-01-15 00:00:00",
            "PurchasePrice": "1000.00",
            "CurrentValue": "1000.00",
            "LastOnlyName": "First Midwest Bank",
            "Address1": "321 Hidden Bank Plaza",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60601",
            "Archived": "False",
        },
    ]

    receipts = [
        # 1A Regular individual contribution ($500) with RedactionRequested=False + VendorAddress1
        {
            "ID": "8001",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "LastOnlyName": '"Smith" O\'Connor',
            "FirstName": "Jordan",
            "RcvDate": "2026-02-10 00:00:00",
            "Amount": "500.00",
            "Occupation": "Architect",
            "Employer": "Loop Design",
            "Address1": "111 Private Donor Ave",
            "City": "Evanston",
            "State": "IL",
            "Zip": "60201",
            "D2Part": "1A",
            "VendorAddress1": "222 Secret Vendor Way",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # 3A Loan received ($200) -> INCLUDED in TotalReceipts!
        {
            "ID": "8002",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "LastOnlyName": "Chen",
            "FirstName": "Maya",
            "RcvDate": "2026-02-12 00:00:00",
            "Amount": "200.00",
            "LoanAmount": "200.00",
            "Address1": "333 Secret Lender Ct",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60611",
            "D2Part": "3A",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # 5A In-kind ($125) -> is_excluded_from_cover=True (tracked in TotalInKind, NOT TotalReceipts!)
        {
            "ID": "8003",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "LastOnlyName": "Lakefront Printing LLC",
            "RcvDate": "2026-02-20 00:00:00",
            "Amount": "125.00",
            "Description": "Yard signs",
            "Address1": "444 Secret Print Blvd",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60607",
            "D2Part": "5A",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # A-1 rapid notice contribution ($1,500) with RedactionRequested=True (must redact PII!)
        {
            "ID": "8004",
            "CommitteeID": "1001",
            "FiledDocID": "70003",
            "LastOnlyName": "JudgeSecretName",
            "FirstName": "Pat",
            "RcvDate": "2026-03-09 00:00:00",
            "Amount": "1500.00",
            "Occupation": "Circuit Judge",
            "Employer": "Cook County",
            "Address1": "777 Confidential Judge Ln",
            "City": "Oak Park",
            "State": "IL",
            "Zip": "60302",
            "D2Part": "1A",
            "Archived": "False",
            "RedactionRequested": "True",
        },
        # Archived receipt row (must be dropped!)
        {
            "ID": "8005",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "LastOnlyName": "Archived Ghost",
            "Amount": "9999.00",
            "D2Part": "1A",
            "Archived": "True",
            "RedactionRequested": "False",
        },
        # Historical 2022 receipt row (must be discarded in streaming pass!)
        {
            "ID": "60099",
            "CommitteeID": "1001",
            "FiledDocID": "60001",
            "LastOnlyName": "Old 2022 Donor",
            "Amount": "100.00",
            "D2Part": "1A",
            "Archived": "False",
            "RedactionRequested": "False",
        },
    ]

    expenditures = [
        # 8A operating expenditure ($300)
        {
            "ID": "9001",
            "CommitteeID": "1001",
            "FiledDocID": "70001",
            "LastOnlyName": "Midwest Digital Media",
            "ExpendedDate": "2026-03-01 00:00:00",
            "Amount": "300.00",
            "Address1": "888 Secret Payee Ave",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60602",
            "D2Part": "8A",
            "Purpose": "Digital ads",
            "Supporting": "False",
            "Opposing": "False",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # B-1 IE Notice ($12,000) opposing candidate -> schedule="ie_misc" -> v_targeted_ies!
        {
            "ID": "9002",
            "CommitteeID": "2002",
            "FiledDocID": "70004",
            "LastOnlyName": "Red Horse Mailers",
            "ExpendedDate": "2026-03-11 00:00:00",
            "Amount": "12000.00",
            "Address1": "999 IE Vendor St",
            "City": "Springfield",
            "State": "IL",
            "Zip": "62701",
            "D2Part": "9B",
            "Purpose": "Direct mail mailer",
            "CandidateName": "Victor Opponent",
            "Office": "State Senator 12",
            "Supporting": "False",
            "Opposing": "True",
            "Archived": "False",
            "RedactionRequested": "False",
        },
    ]

    if amend_q1:
        filed_docs.append(
            {
                "ID": "70002",
                "CommitteeID": "1001",
                "FiledDocType": "D-2",
                "DocName": "Pre-Election Quarterly Report",
                "Amend": "True",
                "Clarification": "Added late $250 check",
                "ElectionType": "Primary",
                "ElectionYear": "2026",
                "RptPdBegDate": "2026-01-01 00:00:00",
                "RptPdEndDate": "2026-03-31 00:00:00",
                "RcvdDateTime": "2026-04-20 09:00:00",
                "Archived": "False",
                "RedactionRequested": "False",
            }
        )
        d2_totals.append(
            {
                "ID": "3",
                "CommitteeID": "1001",
                "FiledDocID": "70002",
                "BegFundsAvail": "100.00",
                "IndivContribI": "750.00",
                "IndivContribNI": "50.00",
                "XferInI": "0.00",
                "XferInNI": "0.00",
                "LoanRcvI": "200.00",
                "LoanRcvNI": "0.00",
                "OtherRctI": "0.00",
                "OtherRctNI": "0.00",
                "TotalReceipts": "1000.00",
                "InKindI": "125.00",
                "InKindNI": "0.00",
                "TotalInKind": "125.00",
                "XferOutI": "0.00",
                "XferOutNI": "0.00",
                "LoanMadeI": "0.00",
                "LoanMadeNI": "0.00",
                "ExpendI": "300.00",
                "ExpendNI": "25.00",
                "IndependentExpI": "0.00",
                "IndependentExpNI": "0.00",
                "TotalExpend": "325.00",
                "DebtsI": "400.00",
                "DebtsNI": "0.00",
                "TotalDebts": "400.00",
                "TotalInvest": "1000.00",
                "EndFundsAvail": "775.00",
                "Archived": "False",
            }
        )
        receipts.extend(
            [
                {
                    "ID": "8101",
                    "CommitteeID": "1001",
                    "FiledDocID": "70002",
                    "LastOnlyName": '"Smith" O\'Connor',
                    "FirstName": "Jordan",
                    "RcvDate": "2026-02-10 00:00:00",
                    "Amount": "500.00",
                    "City": "Evanston",
                    "State": "IL",
                    "Zip": "60201",
                    "D2Part": "1A",
                    "Archived": "False",
                    "RedactionRequested": "False",
                },
                {
                    "ID": "8102",
                    "CommitteeID": "1001",
                    "FiledDocID": "70002",
                    "LastOnlyName": "Chen",
                    "FirstName": "Maya",
                    "RcvDate": "2026-02-12 00:00:00",
                    "Amount": "200.00",
                    "D2Part": "3A",
                    "Archived": "False",
                    "RedactionRequested": "False",
                },
                {
                    "ID": "8103",
                    "CommitteeID": "1001",
                    "FiledDocID": "70002",
                    "LastOnlyName": "Lakefront Printing LLC",
                    "RcvDate": "2026-02-20 00:00:00",
                    "Amount": "125.00",
                    "D2Part": "5A",
                    "Archived": "False",
                    "RedactionRequested": "False",
                },
                {
                    "ID": "8104",
                    "CommitteeID": "1001",
                    "FiledDocID": "70002",
                    "LastOnlyName": "Patel",
                    "FirstName": "Nadia",
                    "RcvDate": "2026-03-18 00:00:00",
                    "Amount": "250.00",
                    "City": "Skokie",
                    "State": "IL",
                    "Zip": "60077",
                    "D2Part": "1A",
                    "Archived": "False",
                    "RedactionRequested": "False",
                },
            ]
        )
        expenditures.append(
            {
                "ID": "9101",
                "CommitteeID": "1001",
                "FiledDocID": "70002",
                "LastOnlyName": "Midwest Digital Media",
                "ExpendedDate": "2026-03-01 00:00:00",
                "Amount": "300.00",
                "City": "Chicago",
                "State": "IL",
                "Zip": "60602",
                "D2Part": "8A",
                "Purpose": "Digital ads",
                "Archived": "False",
                "RedactionRequested": "False",
            }
        )

    _write_tsv(snapshot_dir / "Committees.txt", IL_REQUIRED_COLUMNS["committees"], committees)
    _write_tsv(snapshot_dir / "Candidates.txt", IL_REQUIRED_COLUMNS["candidates"], candidates)
    _write_tsv(snapshot_dir / "CmteCandidateLinks.txt", IL_REQUIRED_COLUMNS["cmte_cand_links"], links)
    _write_tsv(snapshot_dir / "FiledDocs.txt", IL_REQUIRED_COLUMNS["filed_docs"], filed_docs)
    _write_tsv(snapshot_dir / "D2Totals.txt", IL_REQUIRED_COLUMNS["d2_totals"], d2_totals)
    _write_tsv(snapshot_dir / "Investments.txt", IL_REQUIRED_COLUMNS["investments"], investments)
    _write_tsv(snapshot_dir / "Receipts.txt", IL_REQUIRED_COLUMNS["receipts"], receipts)
    _write_tsv(snapshot_dir / "Expenditures.txt", IL_REQUIRED_COLUMNS["expenditures"], expenditures)
    return snapshot_dir


def test_il_isbe_adapter_metadata_and_calendar() -> None:
    register_adapter(IL_SOURCE_SYSTEM, IlIsbeAdapter)
    assert IL_SOURCE_SYSTEM in list_adapters()
    adapter = get_adapter(IL_SOURCE_SYSTEM)
    assert isinstance(adapter, IlIsbeAdapter)
    assert adapter.source_system == "il_isbe"
    assert adapter.fetch_recent_index() == []
    assert adapter.fetch_filing_detail("70001") is None
    assert len(adapter.coverage_exclusions()) >= 3
    assert "CommitteeDetail.aspx?ID=1001" in adapter.official_committee_url("1001")
    assert "D2Quarterly.aspx?FiledDocID=70001" in adapter.official_filing_url("70001")
    assert "B1List.aspx?FiledDocID=70004" in adapter.official_filing_url("70004", is_misc=True)

    # 2026-01-15 is Thu; 2026-04-15 is Wed; 2026-07-15 is Wed; 2026-10-15 is Thu; 2027-01-15 is Fri
    assert next_il_business_day(date(2026, 8, 15)) == date(2026, 8, 17)  # Sat -> Mon
    assert next_il_business_day(date(2026, 1, 19)) == date(2026, 1, 20)  # MLK Day -> Tue
    adapter.close()


def test_il_tsv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert not validate_il_tsv_schema("committees", empty).is_valid
    assert not validate_il_tsv_schema("unknown_role", empty).is_valid

    bad = tmp_path / "bad_receipts.txt"
    bad.write_text("ID\tAmount\n1\t10.00\n", encoding="utf-8")
    res_bad = validate_il_tsv_schema("receipts", bad)
    assert not res_bad.is_valid
    assert any("RedactionRequested" in e for e in res_bad.errors)

    snap = _write_il_snapshot(tmp_path / "snap")
    for role, fname in (
        ("committees", "Committees.txt"),
        ("candidates", "Candidates.txt"),
        ("cmte_cand_links", "CmteCandidateLinks.txt"),
        ("filed_docs", "FiledDocs.txt"),
        ("d2_totals", "D2Totals.txt"),
        ("investments", "Investments.txt"),
        ("receipts", "Receipts.txt"),
        ("expenditures", "Expenditures.txt"),
    ):
        res = validate_il_tsv_schema(role, snap / fname)
        assert res.is_valid, f"{role} failed: {res.errors}"


def test_il_isbe_end_to_end_reconciliation_amendments_ie_redaction_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap1 = _write_il_snapshot(tmp_path / "il_snap_1", amend_q1=False)
    adapter1 = IlIsbeAdapter(local_dir_override=snap1)
    try:
        res1 = ingest_verified_from_adapter(
            db_conn,
            adapter1,
            cycle_year=2026,
            data_dir=tmp_path / "data1",
            backfill_amendments=0,
        )
        db_conn.commit()
        cal_rules = adapter1.expected_filing_calendar(2026)
    finally:
        adapter1.close()

    assert res1.source_system == "il_isbe"
    assert res1.status == "committed"
    # 70001 (D-2 Q1), 70003 (A-1), 70004 (B-1), 70005 (superseded/archived Q2) — 60001 2022 excluded!
    assert res1.reports_ingested == 4
    assert res1.covered_notices_marked == 1  # A-1 70003 covered by pre_election D-2 70001!

    # Only active committees (1001, 2002) appear in calendar; Status='F' 9999 excluded!
    cal_cids = {r.committee_ns_id for r in cal_rules}
    assert "il_isbe:committee:1001" in cal_cids
    assert "il_isbe:committee:2002" in cal_cids
    assert "il_isbe:committee:9999" not in cal_cids
    assert all(r.report_family == "quarterly" for r in cal_rules)

    # Release 2: Q1 D-2 amended (70002) -> supersedes 70001!
    snap2 = _write_il_snapshot(tmp_path / "il_snap_2", amend_q1=True)
    adapter2 = IlIsbeAdapter(local_dir_override=snap2)
    try:
        res2 = ingest_verified_from_adapter(
            db_conn,
            adapter2,
            cycle_year=2026,
            data_dir=tmp_path / "data2",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter2.close()

    assert res2.status == "committed"

    summary = verify_reconciliation_invariants(db_conn, source_system="il_isbe")
    assert summary.our_bug_count == 0, f"Unexpected bugs: {summary.our_bug_version_ids}"
    assert summary.total_published_versions == 5
    assert summary.total_active_versions == 4

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, superseded_at,
                   raised_cents, spent_cents, cash_on_hand_cents, loans_cents, debts_cents,
                   inkind_cents, unitemized_raised_cents, unitemized_spent_cents,
                   reconciliation_status, reconciliation_gap_class, amendment_reason
            FROM report_versions
            WHERE source_system = 'il_isbe'
            ORDER BY agency_filing_id;
            """
        )
        by_fid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    v_orig = by_fid["70001"]
    v_amend = by_fid["70002"]
    v_a1 = by_fid["70003"]
    v_b1 = by_fid["70004"]

    assert v_orig["logical_report_id"] == v_amend["logical_report_id"]
    assert v_orig["superseded_at"] is not None
    assert v_amend["superseded_at"] is None
    assert v_amend["version_status"] == "full_replacement"
    assert v_amend["amendment_reason"] == "Added late $250 check"

    # 70001: $750 raised ($500 1A + $200 3A + $50 unitem; 5A in-kind & investments excluded), $325 spent
    assert v_orig["raised_cents"] == 75000
    assert v_orig["loans_cents"] == 20000
    assert v_orig["inkind_cents"] == 12500
    assert v_orig["debts_cents"] == 40000
    assert v_orig["spent_cents"] == 32500
    assert v_orig["cash_on_hand_cents"] == 52500
    assert v_orig["unitemized_raised_cents"] == 5000
    assert v_orig["unitemized_spent_cents"] == 2500
    assert v_orig["reconciliation_gap_class"] == "unitemized"

    # 70002: $1000 raised, $775 COH
    assert v_amend["raised_cents"] == 100000
    assert v_amend["cash_on_hand_cents"] == 77500
    assert v_amend["reconciliation_gap_class"] == "unitemized"

    # A-1 & B-1 notices
    assert v_a1["raised_cents"] == 150000
    assert v_a1["reconciliation_status"] == "matched"
    assert v_b1["spent_cents"] == 1200000
    assert v_b1["reconciliation_status"] == "matched"

    # Unescaped literal quote preserved cleanly on Jordan "Smith" O'Connor
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT participant_name, raw_street_address, city, state, zip_code,
                   reported_employer, reported_occupation
            FROM reported_lines
            WHERE source_system = 'il_isbe'
              AND agency_item_id IN ('il:r:8001', 'il:r:8004')
            ORDER BY agency_item_id;
            """
        )
        lines_by_id = cur.fetchall()
    assert lines_by_id[0]["participant_name"] == 'Jordan "Smith" O\'Connor'
    assert "111 Private Donor Ave" in (lines_by_id[0]["raw_street_address"] or "")
    assert "222 Secret Vendor Way" in (lines_by_id[0]["raw_street_address"] or "")

    # RedactionRequested=True on 8004 MUST strip ALL protected PII while keeping $1,500!
    assert lines_by_id[1]["participant_name"] == "Redacted per ISBE Request"
    assert lines_by_id[1]["raw_street_address"] is None
    assert lines_by_id[1]["city"] is None
    assert lines_by_id[1]["state"] is None
    assert lines_by_id[1]["zip_code"] is None
    assert lines_by_id[1]["reported_employer"] is None
    assert lines_by_id[1]["reported_occupation"] is None

    # Notice Coverage Rule linked A-1 70003 -> D-2 70001
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT covered_by_report_id FROM logical_reports WHERE logical_report_id = %s;",
            (v_a1["logical_report_id"],),
        )
        cov = cur.fetchone()
    assert cov is not None and cov["covered_by_report_id"] == v_orig["logical_report_id"]

    # Targeted IE from B-1 9B Opposing MUST appear in v_targeted_ies under odp_portal_ro!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'il_isbe';
            """
        )
        ies = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'il_isbe';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'il_isbe';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ies) == 1
    assert ies[0]["targeted_candidate_name"] == "Victor Opponent"
    assert ies[0]["is_supported"] is False
    assert ies[0]["amount_cents"] == 1200000

    # CRITICAL PRIVACY CHECK: zero street addresses or redacted PII leak into odp_portal_ro views!
    for forbidden in (
        "742 Secret Michigan",
        "990 Hidden LaSalle",
        "123 Candidate Home",
        "555 Submitter Secret",
        "321 Hidden Bank",
        "111 Private Donor",
        "222 Secret Vendor",
        "333 Secret Lender",
        "444 Secret Print",
        "777 Confidential Judge",
        "888 Secret Payee",
        "999 IE Vendor",
        "JudgeSecretName",
        "Oak Park",
        "60302",
        "Cook County",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_il_hash_bucket_streaming_chunks(tmp_path: Path) -> None:
    snap = _write_il_snapshot(tmp_path / "il_stream", amend_q1=True)
    file_paths = {
        "committees": snap / "Committees.txt",
        "candidates": snap / "Candidates.txt",
        "cmte_cand_links": snap / "CmteCandidateLinks.txt",
        "filed_docs": snap / "FiledDocs.txt",
        "d2_totals": snap / "D2Totals.txt",
        "investments": snap / "Investments.txt",
        "receipts": snap / "Receipts.txt",
        "expenditures": snap / "Expenditures.txt",
    }
    chunks = list(
        iter_il_isbe_parsed_batches(
            file_paths,
            "test-batch",
            chunk_size=1,
            num_buckets=4,
        )
    )
    assert len(chunks) >= 2
    total_versions = sum(len(c.versions) for c in chunks)
    assert total_versions == 5


def test_il_isbe_real_world_tsv_quirks_regression(
    tmp_path: Path,
    db_conn: psycopg.Connection,
) -> None:
    """
    Regression coverage for real 2026 ISBE TSV quirks discovered on full-cycle data:
    1. Embedded unescaped newline/tab inside Address2 of Expenditures.txt / Receipts.txt
    2. Archived='True' superseded D-2 versions & A-1 notices retain matching Archived='True' lines
    3. Source='D' paper-filed D-2 with D2Totals only classifies as paper_keyed_only (out_of_scope_schedule)
    4. Period-corrected amendment (Amend='True' shifting RptPdBegDate) merges into one logical chain
    """
    snap = tmp_path / "il_quirks"
    snap.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "ID": "3001",
            "TypeOfCommittee": "Candidate",
            "Name": "Citizens for Illinois Regression",
            "City": "Springfield",
            "State": "IL",
            "Zip": "62701",
            "Status": "A",
        }
    ]
    filed_docs = [
        # Original Q1 with Archived='True' and period 2026-01-01..2026-03-31
        {
            "ID": "80001",
            "CommitteeID": "3001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-01-01 00:00:00",
            "RptPdEndDate": "2026-03-31 00:00:00",
            "RcvdDateTime": "2026-04-10 10:00:00",
            "Source": "I",
            "Archived": "True",
            "RedactionRequested": "False",
        },
        # Period-corrected amendment (shifted RptPdBegDate -> 2026-02-01) with Archived='False'
        {
            "ID": "80002",
            "CommitteeID": "3001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "True",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-02-01 00:00:00",
            "RptPdEndDate": "2026-03-31 00:00:00",
            "RcvdDateTime": "2026-04-15 12:00:00",
            "Source": "I",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # Paper-filed Source='D' Q2 D-2 with D2Totals only
        {
            "ID": "80003",
            "CommitteeID": "3001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-04-01 00:00:00",
            "RptPdEndDate": "2026-06-30 00:00:00",
            "RcvdDateTime": "2026-07-15 12:00:00",
            "Source": "D",
            "Archived": "False",
            "RedactionRequested": "False",
        },
    ]
    d2_totals = [
        {
            "ID": "101",
            "CommitteeID": "3001",
            "FiledDocID": "80001",
            "BegFundsAvail": "0.00",
            "TotalReceipts": "0.00",
            "ExpendI": "100.00",
            "TotalExpend": "100.00",
            "EndFundsAvail": "-100.00",
            "Archived": "True",
        },
        {
            "ID": "102",
            "CommitteeID": "3001",
            "FiledDocID": "80002",
            "BegFundsAvail": "0.00",
            "TotalReceipts": "0.00",
            "ExpendI": "250.00",
            "TotalExpend": "250.00",
            "EndFundsAvail": "-250.00",
            "Archived": "False",
        },
        {
            "ID": "103",
            "CommitteeID": "3001",
            "FiledDocID": "80003",
            "BegFundsAvail": "-250.00",
            "IndivContribI": "500.00",
            "TotalReceipts": "500.00",
            "TotalExpend": "0.00",
            "EndFundsAvail": "250.00",
            "Archived": "False",
        },
    ]

    _write_tsv(snap / "Committees.txt", IL_REQUIRED_COLUMNS["committees"], committees)
    _write_tsv(snap / "Candidates.txt", IL_REQUIRED_COLUMNS["candidates"], [])
    _write_tsv(snap / "CmteCandidateLinks.txt", IL_REQUIRED_COLUMNS["cmte_cand_links"], [])
    _write_tsv(snap / "FiledDocs.txt", IL_REQUIRED_COLUMNS["filed_docs"], filed_docs)
    _write_tsv(snap / "D2Totals.txt", IL_REQUIRED_COLUMNS["d2_totals"], d2_totals)
    _write_tsv(snap / "Investments.txt", IL_REQUIRED_COLUMNS["investments"], [])
    _write_tsv(snap / "Receipts.txt", IL_REQUIRED_COLUMNS["receipts"], [])

    # Write Expenditures.txt manually with an embedded newline inside Address2 on 80002 ($150)
    # plus an embedded tab inside Address1 on 80002 ($100), and an Archived=True row on 80001 ($100).
    exp_hdr = "\t".join(IL_REQUIRED_COLUMNS["expenditures"])
    exp_rows = [
        "9501\t3001\t80001\t0\tOld Vendor\t\t2026-02-01\t100.00\t100.00\t10 Main St\t\tSpringfield\tIL\t62701\t8B\tSupplies\t\t\tFalse\tFalse\tTrue\t\tFalse",
        "9502\t3001\t80002\t0\tNewline Vendor\t\t2026-02-15\t150.00\t150.00\tc/o Treasurer\tSuite\n100 Secret Rd\tOkawville\tIL\t62271\t8B\tPrinting\t\t\tFalse\tFalse\tFalse\t\tFalse",
        "9503\t3001\t80002\t0\tTab Vendor\t\t2026-02-20\t100.00\t100.00\t542 Maywood\tUnit B\tDecatur\tIL\t62526\tIL\t62526\t8B\tMailing\t\t\tFalse\tFalse\tFalse\t\tFalse",
    ]
    # Note: row 9503 above has 24 tab fields (extra tab in Address1/2 area -> Wait: let's make sure cols match 24)
    # Actually count fields on 9503: 9503(0)..542 Maywood(10), Unit B(11), Decatur(12), IL(13), 62526(14?) -> wait 24 fields!
    exp_rows[2] = (
        "9503\t3001\t80002\t0\tTab Vendor\t\t2026-02-20\t100.00\t100.00\t"
        "542 Maywood\tExtra Tab\tUnit B\tDecatur\tIL\t62526\t8B\tMailing\t\t\tFalse\tFalse\tFalse\t\tFalse"
    )
    (snap / "Expenditures.txt").write_text(
        exp_hdr + "\n" + "\n".join(exp_rows) + "\n", encoding="utf-8"
    )

    adapter = IlIsbeAdapter(local_dir_override=snap)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data_quirks",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert res.status == "committed"
    assert res.reports_ingested == 3
    summary = verify_reconciliation_invariants(db_conn, source_system="il_isbe")
    assert summary.our_bug_count == 0, f"Unexpected bugs: {summary.our_bug_version_ids}"

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, superseded_at,
                   reconciliation_status, reconciliation_gap_class, excluded_schedules
            FROM report_versions
            WHERE source_system = 'il_isbe'
              AND agency_filing_id IN ('80001', '80002', '80003')
            ORDER BY agency_filing_id;
            """
        )
        rows = {r["agency_filing_id"]: r for r in cur.fetchall()}

    assert rows["80001"]["logical_report_id"] == rows["80002"]["logical_report_id"]
    assert rows["80001"]["superseded_at"] is not None
    assert rows["80001"]["reconciliation_status"] == "matched"
    assert rows["80002"]["superseded_at"] is None
    assert rows["80002"]["version_status"] == "full_replacement"
    assert rows["80002"]["reconciliation_status"] == "matched"
    assert rows["80003"]["reconciliation_gap_class"] == "out_of_scope_schedule"
    assert "paper_keyed_only" in (rows["80003"]["excluded_schedules"] or [])


def test_il_isbe_comprehensive_redaction_requested_enforcement(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    """
    Regression coverage for all 3 Gate-2 RedactionRequested privacy paths:
    1. Candidates.RedactionRequested='True' linked via CmteCandidateLinks.txt strips committee address/city/state/zip
    2. FiledDocs.RedactionRequested='True' propagates doc_redacted=True to Receipts, Expenditures, and Investments
    3. Blank-FirstName redacted rows (entity_kind='unknown') redact participant_name cleanly without leaking LastOnlyName
    """
    snap = tmp_path / "il_redaction"
    snap.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "ID": "4001",
            "TypeOfCommittee": "Candidate",
            "Name": "Committee for Judge Redacted",
            "Address1": "900 Judicial Home Pkwy",
            "Address2": "Unit 1",
            "City": "Naperville",
            "State": "IL",
            "Zip": "60540",
            "Status": "A",
        },
        {
            "ID": "4002",
            "TypeOfCommittee": "Political Action",
            "Name": "Non-Redacted PAC",
            "Address1": "100 Public Plaza",
            "City": "Chicago",
            "State": "IL",
            "Zip": "60601",
            "Status": "A",
        },
    ]
    candidates = [
        {
            "ID": "601",
            "LastName": "JudgePrivacy",
            "FirstName": "Morgan",
            "Address1": "900 Judicial Home Pkwy",
            "City": "Naperville",
            "State": "IL",
            "Zip": "60540",
            "Office": "Circuit Judge",
            "DistrictType": "Circuit",
            "District": "18",
            "RedactionRequested": "True",
        }
    ]
    links = [{"ID": "10", "CommitteeID": "4001", "CandidateID": "601"}]

    filed_docs = [
        {
            "ID": "90001",
            "CommitteeID": "4001",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-01-01 00:00:00",
            "RptPdEndDate": "2026-03-31 00:00:00",
            "RcvdDateTime": "2026-04-14 10:00:00",
            "Source": "I",
            "Archived": "False",
            "RedactionRequested": "True",
        },
        {
            "ID": "90002",
            "CommitteeID": "4002",
            "FiledDocType": "D-2",
            "DocName": "Quarterly",
            "Amend": "False",
            "ElectionYear": "2026",
            "RptPdBegDate": "2026-01-01 00:00:00",
            "RptPdEndDate": "2026-03-31 00:00:00",
            "RcvdDateTime": "2026-04-14 11:00:00",
            "Source": "I",
            "Archived": "False",
            "RedactionRequested": "False",
        },
    ]
    d2_totals = [
        {
            "ID": "201",
            "CommitteeID": "4001",
            "FiledDocID": "90001",
            "BegFundsAvail": "0.00",
            "IndivContribI": "500.00",
            "TotalReceipts": "500.00",
            "ExpendI": "200.00",
            "TotalExpend": "200.00",
            "TotalInvest": "1000.00",
            "EndFundsAvail": "300.00",
            "Archived": "False",
        },
        {
            "ID": "202",
            "CommitteeID": "4002",
            "FiledDocID": "90002",
            "BegFundsAvail": "0.00",
            "IndivContribI": "300.00",
            "TotalReceipts": "300.00",
            "ExpendI": "150.00",
            "TotalExpend": "150.00",
            "EndFundsAvail": "150.00",
            "Archived": "False",
        },
    ]
    receipts = [
        # On RedactionRequested=True FiledDoc 90001 with row RedactionRequested=False -> must inherit doc_redacted!
        {
            "ID": "9101",
            "CommitteeID": "4001",
            "FiledDocID": "90001",
            "LastOnlyName": "DocInheritedDonor",
            "FirstName": "Robin",
            "RcvDate": "2026-02-01",
            "Amount": "500.00",
            "Occupation": "Attorney",
            "Employer": "Private Firm",
            "Address1": "111 DocRedacted Rd",
            "City": "Wheaton",
            "State": "IL",
            "Zip": "60187",
            "D2Part": "1A",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # Blank FirstName on row RedactionRequested=True (entity_kind='unknown') -> must still redact LastOnlyName!
        {
            "ID": "9102",
            "CommitteeID": "4002",
            "FiledDocID": "90002",
            "LastOnlyName": "OVERSTREET DAVID",
            "FirstName": "",
            "RcvDate": "2026-02-05",
            "Amount": "300.00",
            "Occupation": "Judge",
            "Employer": "State Courts",
            "Address1": "222 BlankFirst Home St",
            "City": "Mt Vernon",
            "State": "IL",
            "Zip": "62864",
            "D2Part": "1A",
            "Archived": "False",
            "RedactionRequested": "True",
        },
    ]
    expenditures = [
        # On RedactionRequested=True FiledDoc 90001 -> must inherit doc_redacted!
        {
            "ID": "9201",
            "CommitteeID": "4001",
            "FiledDocID": "90001",
            "LastOnlyName": "DocRedactedPayee",
            "FirstName": "",
            "ExpendedDate": "2026-02-10",
            "Amount": "200.00",
            "Address1": "333 DocRedacted Exp Ln",
            "City": "Downers Grove",
            "State": "IL",
            "Zip": "60515",
            "D2Part": "8B",
            "Purpose": "Consulting",
            "Archived": "False",
            "RedactionRequested": "False",
        },
        # Blank FirstName on row RedactionRequested=True -> must redact LastOnlyName!
        {
            "ID": "9202",
            "CommitteeID": "4002",
            "FiledDocID": "90002",
            "LastOnlyName": "SMITH JANE",
            "FirstName": "",
            "ExpendedDate": "2026-02-11",
            "Amount": "150.00",
            "Address1": "444 BlankFirst Exp Ave",
            "City": "Marion",
            "State": "IL",
            "Zip": "62959",
            "D2Part": "8B",
            "Purpose": "Reimbursement",
            "Archived": "False",
            "RedactionRequested": "True",
        },
    ]
    investments = [
        # On RedactionRequested=True FiledDoc 90001 -> must strip address/city/state/zip; org bank keeps name, individual redacted
        {
            "ID": "9301",
            "CommitteeID": "4001",
            "FiledDocID": "90001",
            "Description": "CD",
            "PurchaseDate": "2026-02-15",
            "CurrentValue": "1000.00",
            "LastOnlyName": "Hidden Custodian",
            "FirstName": "Taylor",
            "Address1": "555 Redacted Inv Blvd",
            "City": "Lisle",
            "State": "IL",
            "Zip": "60532",
            "Archived": "False",
        }
    ]

    _write_tsv(snap / "Committees.txt", IL_REQUIRED_COLUMNS["committees"], committees)
    _write_tsv(snap / "Candidates.txt", IL_REQUIRED_COLUMNS["candidates"], candidates)
    _write_tsv(snap / "CmteCandidateLinks.txt", IL_REQUIRED_COLUMNS["cmte_cand_links"], links)
    _write_tsv(snap / "FiledDocs.txt", IL_REQUIRED_COLUMNS["filed_docs"], filed_docs)
    _write_tsv(snap / "D2Totals.txt", IL_REQUIRED_COLUMNS["d2_totals"], d2_totals)
    _write_tsv(snap / "Investments.txt", IL_REQUIRED_COLUMNS["investments"], investments)
    _write_tsv(snap / "Receipts.txt", IL_REQUIRED_COLUMNS["receipts"], receipts)
    _write_tsv(snap / "Expenditures.txt", IL_REQUIRED_COLUMNS["expenditures"], expenditures)

    adapter = IlIsbeAdapter(local_dir_override=snap)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data_redaction",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert res.status == "committed"
    summary = verify_reconciliation_invariants(db_conn, source_system="il_isbe")
    assert summary.our_bug_count == 0

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT raw_street_address, city, state, zip_code
            FROM committees
            WHERE committee_ns_id = 'il_isbe:committee:4001';
            """
        )
        cmte = cur.fetchone()
        assert cmte is not None
        assert cmte["raw_street_address"] is None
        assert cmte["city"] is None
        assert cmte["state"] is None
        assert cmte["zip_code"] is None

        cur.execute(
            """
            SELECT agency_item_id, participant_name, participant_first_name, participant_last_name,
                   raw_street_address, city, state, zip_code, reported_employer, reported_occupation
            FROM reported_lines
            WHERE source_system = 'il_isbe'
              AND agency_item_id IN ('il:r:9101', 'il:r:9102', 'il:e:9201', 'il:e:9202', 'il:inv:9301')
            ORDER BY agency_item_id;
            """
        )
        lines_by_id = {r["agency_item_id"]: r for r in cur.fetchall()}

    for item_id in ("il:r:9101", "il:r:9102", "il:e:9201", "il:e:9202", "il:inv:9301"):
        row = lines_by_id[item_id]
        assert row["participant_name"] == "Redacted per ISBE Request", f"{item_id}: {row}"
        assert row["participant_first_name"] is None
        assert row["participant_last_name"] is None
        assert row["raw_street_address"] is None
        assert row["city"] is None
        assert row["state"] is None
        assert row["zip_code"] is None
        assert row["reported_employer"] is None
        assert row["reported_occupation"] is None

    with portal_conn.cursor() as cur:
        cur.execute("SELECT * FROM v_committee_profiles WHERE committee_ns_id = 'il_isbe:committee:4001';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'il_isbe';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    for leaked in (
        "900 Judicial Home",
        "Naperville",
        "60540",
        "DocInheritedDonor",
        "111 DocRedacted",
        "Wheaton",
        "60187",
        "OVERSTREET DAVID",
        "222 BlankFirst",
        "Mt Vernon",
        "62864",
        "DocRedactedPayee",
        "333 DocRedacted",
        "Downers Grove",
        "60515",
        "SMITH JANE",
        "444 BlankFirst",
        "Marion",
        "62959",
        "Hidden Custodian",
        "555 Redacted Inv",
        "Lisle",
        "60532",
    ):
        assert leaked not in comm_dump
        assert leaked not in line_dump

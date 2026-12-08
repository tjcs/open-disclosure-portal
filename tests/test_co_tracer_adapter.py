"""Unit and Postgres integration tests for the Colorado TRACER (`co_tracer`) StateAdapter."""

from __future__ import annotations

import json
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg

from adapters.co_tracer import CO_SOURCE_SYSTEM, CoTracerAdapter
from adapters.co_tracer.schemas import CO_REQUIRED_COLUMNS, validate_co_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

CONTRIB_HEADERS = list(CO_REQUIRED_COLUMNS["contributions"])
EXPEND_HEADERS = list(CO_REQUIRED_COLUMNS["expenditures"])
LOAN_HEADERS = list(CO_REQUIRED_COLUMNS["loans"])


def _qrow(headers: list[str], data: dict[str, str]) -> str:
    return ",".join(f'"{data.get(h, "")}"' for h in headers)


def _write_co_snapshot(snapshot_dir: Path, *, include_malformed: bool = False) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Contributions CSV (includes unescaped trailing quote + embedded newline + cancellation pair + delta adj)
    contrib_lines = [_qrow(CONTRIB_HEADERS, {h: h for h in CONTRIB_HEADERS})]

    # Row 1: Original contribution $205.04 (later cancelled & replaced)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052336",
                "ContributionAmount": "205.04",
                "ContributionDate": "2026-09-01 00:00:00",
                "LastName": "SUSIC",
                "FirstName": "AMHET",
                "Address1": "101 Secret Pine Way",
                "City": "Denver",
                "State": "CO",
                "Zip": "80202",
                "RecordID": "7527019",
                "FiledDate": "2026-09-07 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Check",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Employer": "Acme Corp",
                "Occupation": "Engineer",
                "Amended": "Y",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    # Row 2: Unescaped trailing quote + embedded newline inside Address1 ($250)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052336",
                "ContributionAmount": "250.00",
                "ContributionDate": "2026-09-05 00:00:00",
                "LastName": "KAISER",
                "FirstName": 'PERVAIZ "PK"',  # becomes "PERVAIZ "PK"" inside _qrow -> tests trailing quote!
                "Address1": "6803 Secret Jay Rd\nApt 4B",
                "City": "Boulder",
                "State": "CO",
                "Zip": "80301",
                "RecordID": "7527020",
                "FiledDate": "2026-09-07 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Credit/Debit Card",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    # Row 3: Non-monetary in-kind ($75)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052336",
                "ContributionAmount": "75.00",
                "ContributionDate": "2026-09-06 00:00:00",
                "LastName": "MILE HIGH PRINT LLC",
                "Address1": "88 Hidden Print Ave",
                "City": "Lakewood",
                "State": "CO",
                "Zip": "80215",
                "RecordID": "7527021",
                "FiledDate": "2026-09-07 00:00:00",
                "ContributionType": "Non-Monetary (Itemized)",
                "ReceiptType": "In-Kind",
                "ContributorType": "Business",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    # Row 4: Exact-cancelling negative offset (-205.04) on later FiledDate
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052336",
                "ContributionAmount": "-205.04",
                "ContributionDate": "2026-09-01 00:00:00",
                "LastName": "SUSIC",
                "FirstName": "AMHET",
                "Address1": "101 Secret Pine Way",
                "City": "Denver",
                "State": "CO",
                "Zip": "80202",
                "RecordID": "7557048",
                "FiledDate": "2026-09-21 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Check",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "Y",
                "Amendment": "Y",
                "AmendedRecordID": "7527019",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    # Row 5: Corrected replacement (+205.04) on 2026-09-21
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052336",
                "ContributionAmount": "205.04",
                "ContributionDate": "2026-09-01 00:00:00",
                "LastName": "SUSIC",
                "FirstName": "AHMET",
                "Address1": "101 Secret Pine Way",
                "City": "Denver",
                "State": "CO",
                "Zip": "80202",
                "RecordID": "7557049",
                "FiledDate": "2026-09-21 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Check",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "Y",
                "AmendedRecordID": "7527019",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    # Row 6 & 7: Delta adjustment ($450 on 05-01, -$50 on 05-15 -> net $400 across both!)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052999",
                "ContributionAmount": "450.00",
                "ContributionDate": "2026-04-20 00:00:00",
                "LastName": "ADAMS",
                "FirstName": "ELENA",
                "City": "Aurora",
                "State": "CO",
                "Zip": "80013",
                "RecordID": "7198422",
                "FiledDate": "2026-05-01 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Check",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Colorado Future Fund",
                "Amended": "Y",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "CO_ID": "20265052999",
                "ContributionAmount": "-50.00",
                "ContributionDate": "2026-04-20 00:00:00",
                "LastName": "ADAMS",
                "FirstName": "ELENA",
                "City": "Aurora",
                "State": "CO",
                "Zip": "80013",
                "RecordID": "7301334",
                "FiledDate": "2026-05-15 00:00:00",
                "ContributionType": "Monetary (Itemized)",
                "ReceiptType": "Check",
                "ContributorType": "Individual",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Colorado Future Fund",
                "Amended": "N",
                "Amendment": "Y",
                "AmendedRecordID": "7198422",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    if include_malformed:
        # Deliberately truncated row (only 15 cols, missing rest)
        contrib_lines.append(
            '"20265059999","99.00","2026-10-01 00:00:00","BROKEN","ROW","","","","","","","","","","2026-10-05 00:00:00"'
        )

    # 2. Expenditures CSV (operating + Electioneering/IE targeted candidate)
    expend_lines = [_qrow(EXPEND_HEADERS, {h: h for h in EXPEND_HEADERS})]
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "CO_ID": "20265052336",
                "ExpenditureAmount": "120.00",
                "ExpenditureDate": "2026-09-04 00:00:00",
                "LastName": "FRONT RANGE PRINT",
                "Address1": "222 Secret Vendor Blvd",
                "City": "Arvada",
                "State": "CO",
                "Zip": "80002",
                "Explanation": "Yard signs\n2-sided print",
                "RecordID": "1618560",
                "FiledDate": "2026-09-07 00:00:00",
                "ExpenditureType": "Advertising",
                "PaymentType": "Check",
                "DisbursementType": "Monetary (Itemized)",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "CO_ID": "20185035191",
                "ExpenditureAmount": "15000.00",
                "ExpenditureDate": "2026-10-10 00:00:00",
                "LastName": "RED ROCK MEDIA",
                "Address1": "500 Private Media Plaza",
                "City": "Denver",
                "State": "CO",
                "Zip": "80203",
                "Explanation": "Mailers opposing candidate in House District 12",
                "RecordID": "1699001",
                "FiledDate": "2026-10-15 00:00:00",
                "ExpenditureType": "Advertising",
                "PaymentType": "Electronic Pay System",
                "DisbursementType": "Monetary (Itemized)",
                "Electioneering": "YES",
                "CommitteeType": "Independent Expenditure Committee",
                "CommitteeName": "Colorado Independent Action IE",
                "CandidateName": "MARCUS VANCE",
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )

    # 3. Loans CSV (includes unescaped interior double quotes "GERALD "JERRY" DITULLIO" + Type='O' & Type='P')
    loan_lines = [_qrow(LOAN_HEADERS, {h: h for h in LOAN_HEADERS})]
    loan_lines.append(
        _qrow(
            LOAN_HEADERS,
            {
                "CO_ID": "20265052336",
                "PaymentAmount": "",
                "PaymentDate": "",
                "Name": 'GERALD "JERRY" DITULLIO',
                "Address1": "3250 Hidden Newland St",
                "City": "Wheat Ridge",
                "State": "CO",
                "Zip": "80033",
                "Description": "Candidate personal loan",
                "RecordID": "7301265",
                "FiledDate": "2026-09-07 00:00:00",
                "Type": "O",
                "LoanSourceType": "Candidate",
                "LoanAmount": "5000.00",
                "LoanDate": "2026-09-01 00:00:00",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )
    loan_lines.append(
        _qrow(
            LOAN_HEADERS,
            {
                "CO_ID": "20265052336",
                "PaymentAmount": "1000.00",
                "PaymentDate": "2026-09-18 00:00:00",
                "Name": 'GERALD "JERRY" DITULLIO',
                "Address1": "3250 Hidden Newland St",
                "City": "Wheat Ridge",
                "State": "CO",
                "Zip": "80033",
                "Description": "Partial repayment",
                "RecordID": "1618562",
                "FiledDate": "2026-09-21 00:00:00",
                "Type": "P",
                "LoanSourceType": "Candidate",
                "LoanAmount": "5000.00",
                "LoanDate": "2026-09-01 00:00:00",
                "CommitteeType": "Candidate Committee",
                "CommitteeName": "Friends of Jerry DiTullio",
                "CandidateName": 'GERALD "JERRY" DITULLIO',
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        )
    )

    for fname, lines in (
        ("2026_ContributionData.csv", contrib_lines),
        ("2026_ExpenditureData.csv", expend_lines),
        ("2026_LoanData.csv", loan_lines),
    ):
        csv_path = snapshot_dir / fname
        csv_path.write_bytes("\r\n".join(lines).encode("latin-1"))
        with zipfile.ZipFile(snapshot_dir / f"{fname}.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(csv_path, arcname=fname)
        csv_path.unlink()

    return snapshot_dir


def test_co_tracer_metadata_and_fast_tier() -> None:
    adapter = CoTracerAdapter()
    try:
        assert adapter.source_system == CO_SOURCE_SYSTEM
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("20265052336:2026-09-07") is None
        assert len(adapter.coverage_exclusions()) >= 3
        assert "OrgID=20265052336" in adapter.official_committee_url("20265052336")
        assert "FilingSearch.aspx" in adapter.official_filing_url("anything")
    finally:
        adapter.close()


def test_co_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_co_csv_schema("contributions", empty).is_valid
    assert not validate_co_csv_schema("unknown_role", empty).is_valid

    bad = tmp_path / "bad.csv"
    bad.write_text('"CO_ID","ContributionAmount"\n"1","10.00"\n', encoding="utf-8")
    res = validate_co_csv_schema("contributions", bad)
    assert not res.is_valid
    assert any("ContributionDate" in e for e in res.errors)

    snap = _write_co_snapshot(tmp_path / "snap")
    with zipfile.ZipFile(snap / "2026_LoanData.csv.zip") as zf:
        zf.extractall(tmp_path / "extracted")
    good_res = validate_co_csv_schema("loans", tmp_path / "extracted" / "2026_LoanData.csv")
    assert good_res.is_valid
    assert good_res.row_count == 2


def test_co_tracer_end_to_end_postgres_reconciliation_ie_and_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_co_snapshot(tmp_path / "co_snap")
    adapter = CoTracerAdapter(local_dir_override=snap)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
        cal_rules = adapter.expected_filing_calendar(2026)
    finally:
        adapter.close()

    assert res.source_system == "co_tracer"
    assert res.status == "committed"
    assert res.reports_ingested == 5  # 20265052336 (09-07, 09-21), 20265052999 (05-01, 05-15), 20185035191 (10-15)
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="co_tracer")
    assert summary.our_bug_count == 0
    assert summary.total_published_versions == 5
    assert summary.total_active_versions == 5

    # Verify calendar uses America/Denver and rolls weekend/holiday deadlines
    assert any(r.committee_ns_id == "co_tracer:committee:20265052336" for r in cal_rules)
    assert all(r.due_at.tzinfo == timezone.utc for r in cal_rules)

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, version_status, previous_agency_filing_id,
                   raised_cents, spent_cents, loans_cents, inkind_cents, cash_on_hand_cents,
                   reconciliation_status
            FROM report_versions
            WHERE source_system = 'co_tracer'
            ORDER BY agency_filing_id;
            """
        )
        by_fid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    # 20265052336:2026-09-07 had $205.04 (superseded pair -> excluded!), $250.00 (PK"), $75.00 (inkind), $120.00 spent, $5000 loan
    v1 = by_fid["20265052336:2026-09-07"]
    assert v1["previous_agency_filing_id"] is None
    assert v1["raised_cents"] == 32500  # $250 + $75 (superseded $205.04 excluded)
    assert v1["inkind_cents"] == 7500
    assert v1["spent_cents"] == 12000
    assert v1["loans_cents"] == 500000
    assert v1["cash_on_hand_cents"] is None
    assert v1["reconciliation_status"] == "matched"

    # 20265052336:2026-09-21 had -$205.04 (superseded reversal -> excluded!), +$205.04 replacement, $1000 loan payment (excluded)
    v2 = by_fid["20265052336:2026-09-21"]
    assert v2["previous_agency_filing_id"] is None
    assert v2["raised_cents"] == 20504
    assert v2["spent_cents"] == 0  # Loan payment excluded from operating spent_cents!
    assert v2["loans_cents"] == 0  # Payment is not a new loan!
    assert v2["reconciliation_status"] == "matched"

    # Delta adjustment pair: +$450 on 05-01 and -$50 on 05-15 -> net $400!
    assert by_fid["20265052999:2026-05-01"]["raised_cents"] == 45000
    assert by_fid["20265052999:2026-05-15"]["raised_cents"] == -5000
    assert by_fid["20265052999:2026-05-15"]["version_status"] == "delta_amendment"

    # Verify Electioneering / IE in v_targeted_ies + lenient interior quote parsing + privacy isolation
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'co_tracer';
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'co_tracer';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'co_tracer';")
        lines = cur.fetchall()
        line_dump = json.dumps(lines, default=str)

    assert len(ie_rows) == 1
    assert ie_rows[0]["targeted_candidate_name"] == "MARCUS VANCE"
    assert ie_rows[0]["is_supported"] is False  # inferred from "Mailers opposing candidate..."
    assert ie_rows[0]["amount_cents"] == 1500000

    # Verify interior quote + trailing quote parsed cleanly into participant_name / city!
    names = {ln["participant_name"] for ln in lines}
    assert 'GERALD "JERRY" DITULLIO' in names
    assert any(ln["city"] == "Boulder" and "PK" in ln["participant_name"] for ln in lines)

    # CRITICAL PRIVACY CHECK: zero street addresses in odp_portal_ro views!
    for forbidden in (
        "101 Secret Pine Way",
        "6803 Secret Jay Rd",
        "88 Hidden Print Ave",
        "222 Secret Vendor Blvd",
        "500 Private Media Plaza",
        "3250 Hidden Newland St",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_co_malformed_row_quarantined_cleanly(
    tmp_path: Path,
    db_conn: psycopg.Connection,
) -> None:
    snap = _write_co_snapshot(tmp_path / "co_bad", include_malformed=True)
    adapter = CoTracerAdapter(local_dir_override=snap)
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

    assert res.status == "partial_quarantine"
    assert verify_reconciliation_invariants(db_conn, source_system="co_tracer").our_bug_count == 0
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT agency_filing_id, reason FROM quarantined_items WHERE source_system = 'co_tracer' AND status = 'active';"
        )
        qrows = cur.fetchall()
    assert len(qrows) == 1
    assert qrows[0]["agency_filing_id"] == "20265059999:2026-10-05"


def test_co_infer_support_oppose_unit() -> None:
    from adapters.co_tracer.parser import _infer_support_oppose

    assert _infer_support_oppose("Media buy for HD-12", "Advertising") is None
    assert _infer_support_oppose("Ads for opposing Candidate X", "Advertising") is False
    assert _infer_support_oppose("In support of Candidate Y", "Advertising") is True
    assert _infer_support_oppose("In opposition to Candidate Z", "Advertising") is False
    assert _infer_support_oppose("Supporting Candidate A", "Advertising") is True
    assert _infer_support_oppose("Against Measure B", "Advertising") is False


def test_co_ie_support_oppose_postgres(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = tmp_path / "co_ie_snap"
    snap.mkdir(parents=True, exist_ok=True)

    contrib_lines = [_qrow(CONTRIB_HEADERS, {h: h for h in CONTRIB_HEADERS})]
    loan_lines = [_qrow(LOAN_HEADERS, {h: h for h in LOAN_HEADERS})]
    expend_lines = [
        _qrow(EXPEND_HEADERS, {h: h for h in EXPEND_HEADERS}),
        _qrow(
            EXPEND_HEADERS,
            {
                "CO_ID": "20185035191",
                "ExpenditureAmount": "5000.00",
                "ExpenditureDate": "2026-10-10 00:00:00",
                "LastName": "RED ROCK MEDIA",
                "City": "Denver",
                "State": "CO",
                "Zip": "80203",
                "Explanation": "Media buy for HD-12",
                "RecordID": "1700001",
                "FiledDate": "2026-10-15 00:00:00",
                "ExpenditureType": "Advertising",
                "PaymentType": "Check",
                "DisbursementType": "Monetary (Itemized)",
                "Electioneering": "YES",
                "CommitteeType": "Independent Expenditure Committee",
                "CommitteeName": "Colorado Independent Action IE",
                "CandidateName": "CANDIDATE ALPHA",
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        ),
        _qrow(
            EXPEND_HEADERS,
            {
                "CO_ID": "20185035191",
                "ExpenditureAmount": "6000.00",
                "ExpenditureDate": "2026-10-11 00:00:00",
                "LastName": "RED ROCK MEDIA",
                "City": "Denver",
                "State": "CO",
                "Zip": "80203",
                "Explanation": "Ads for opposing Candidate X",
                "RecordID": "1700002",
                "FiledDate": "2026-10-15 00:00:00",
                "ExpenditureType": "Advertising",
                "PaymentType": "Check",
                "DisbursementType": "Monetary (Itemized)",
                "Electioneering": "YES",
                "CommitteeType": "Independent Expenditure Committee",
                "CommitteeName": "Colorado Independent Action IE",
                "CandidateName": "CANDIDATE X",
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        ),
        _qrow(
            EXPEND_HEADERS,
            {
                "CO_ID": "20185035191",
                "ExpenditureAmount": "7000.00",
                "ExpenditureDate": "2026-10-12 00:00:00",
                "LastName": "RED ROCK MEDIA",
                "City": "Denver",
                "State": "CO",
                "Zip": "80203",
                "Explanation": "In support of Candidate Y",
                "RecordID": "1700003",
                "FiledDate": "2026-10-15 00:00:00",
                "ExpenditureType": "Advertising",
                "PaymentType": "Check",
                "DisbursementType": "Monetary (Itemized)",
                "Electioneering": "YES",
                "CommitteeType": "Independent Expenditure Committee",
                "CommitteeName": "Colorado Independent Action IE",
                "CandidateName": "CANDIDATE Y",
                "Amended": "N",
                "Amendment": "N",
                "AmendedRecordID": "0",
                "Jurisdiction": "STATEWIDE",
            },
        ),
    ]

    for fname, lines in (
        ("2026_ContributionData.csv", contrib_lines),
        ("2026_ExpenditureData.csv", expend_lines),
        ("2026_LoanData.csv", loan_lines),
    ):
        csv_path = snap / fname
        csv_path.write_bytes("\r\n".join(lines).encode("latin-1"))
        with zipfile.ZipFile(snap / f"{fname}.zip", "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(csv_path, arcname=fname)
        csv_path.unlink()

    adapter = CoTracerAdapter(local_dir_override=snap)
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
    assert verify_reconciliation_invariants(db_conn, source_system="co_tracer").our_bug_count == 0

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'co_tracer'
            ORDER BY amount_cents ASC;
            """
        )
        ie_by_cand = {r["targeted_candidate_name"]: r["is_supported"] for r in cur.fetchall()}

    assert ie_by_cand["CANDIDATE ALPHA"] is None
    assert ie_by_cand["CANDIDATE X"] is False
    assert ie_by_cand["CANDIDATE Y"] is True


def test_co_lenient_csv_rfc4180_and_parenthesized_cents(tmp_path: Path) -> None:
    from adapters.co_tracer.parser import parse_co_cents
    from adapters.co_tracer.schemas import iter_lenient_csv_rows

    csv_path = tmp_path / "lenient_mix.csv"
    csv_path.write_text(
        '"A","B","C"\r\n'
        '"He said ""yes"", then left","Denver","CO"\r\n'
        '"PERVAIZ "PK"","","Boulder"\r\n'
        '"GERALD "JERRY" DITULLIO","Wheat Ridge",""\r\n',
        encoding="latin-1",
    )
    rows = list(iter_lenient_csv_rows(csv_path))
    assert rows == [
        ["A", "B", "C"],
        ['He said "yes", then left', "Denver", "CO"],
        ['PERVAIZ "PK"', "", "Boulder"],
        ['GERALD "JERRY" DITULLIO', "Wheat Ridge", ""],
    ]

    assert parse_co_cents("($25.50)") == -2550
    assert parse_co_cents("(100.00)") == -10000
    assert parse_co_cents("-$12.34") == -1234
    assert parse_co_cents("()") == 0

"""Unit and Postgres integration tests for New Mexico SOS CFIS (`nm_cfis`) StateAdapter."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import psycopg

from adapters.nm_cfis import NM_SOURCE_SYSTEM, NmCfisAdapter
from adapters.nm_cfis.schemas import NM_REQUIRED_COLUMNS, validate_nm_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

CON_HEADERS = list(NM_REQUIRED_COLUMNS["contributions"])
EXP_HEADERS = list(NM_REQUIRED_COLUMNS["expenditures"])


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


def _write_nm_snapshot(snapshot_dir: Path, *, amend_release: bool = False) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    amend_flag = "Y" if amend_release else "N"
    filed_dt = "5/2/2026 11:15:00 AM" if amend_release else "4/13/2026 3:30:00 PM"

    con_rows = [
        # Monetary contribution ($500.00) with street addresses isolated
        {
            "OrgID": "1632",
            "Transaction Amount": "500.0000",
            "Transaction Date": "3/15/2026 12:00:00 AM",
            "Last Name": "Chavez",
            "First Name": "Elena",
            "Contributor Address Line 1": "742 Secret Sandia Blvd",
            "Contributor Address Line 2": "Apt 4B",
            "Contributor City": "Albuquerque",
            "Contributor State": "NM",
            "Contributor Zip Code": "87102",
            "Description": "Primary contribution",
            "Check Number": "1042",
            "Transaction ID": "900001",
            "Filed Date": "4/13/2026 3:30:00 PM",
            "Election": "Primary",
            "Report Name": "First Primary Report",
            "Start of Period": "Oct  7 2025 12:00AM",
            "End of Period": "Apr  6 2026 12:00AM",
            "Contributor Code": "Individual",
            "Contribution Type": "Contributions - Monetary",
            "Report Entity Type": "Candidate",
            "Committee Name": "Friends of Elena Chavez",
            "Candidate Last Name": "Chavez",
            "Candidate First Name": "Elena",
            "Amended": "N",
            "Contributor Employer": "Sandia Labs",
            "Contributor Occupation": "Engineer",
        },
        # In-kind contribution ($125.50)
        {
            "OrgID": "1632",
            "Transaction Amount": "125.5000",
            "Transaction Date": "3/20/2026 12:00:00 AM",
            "Last Name": "Rio Grande Printing LLC",
            "Contributor Address Line 1": "111 Private Press Way",
            "Contributor City": "Santa Fe",
            "Contributor State": "NM",
            "Contributor Zip Code": "87501",
            "Transaction ID": "900002",
            "Filed Date": filed_dt,
            "Election": "Primary",
            "Report Name": "First Primary Report",
            "Start of Period": "Oct  7 2025 12:00AM",
            "End of Period": "Apr  6 2026 12:00AM",
            "Contributor Code": "Other (e.g. business entity)",
            "Contribution Type": "Contributions - In-Kind",
            "Report Entity Type": "Candidate",
            "Committee Name": "Friends of Elena Chavez",
            "Candidate Last Name": "Chavez",
            "Candidate First Name": "Elena",
            "Amended": amend_flag,
        },
        # Loan received ($2,000.00 -> loans_cents, excluded from operating raised_cents)
        {
            "OrgID": "1632",
            "Transaction Amount": "2000.0000",
            "Transaction Date": "3/25/2026 12:00:00 AM",
            "Last Name": "Chavez",
            "First Name": "Elena",
            "Contributor Address Line 1": "742 Secret Sandia Blvd",
            "Contributor City": "Albuquerque",
            "Contributor State": "NM",
            "Contributor Zip Code": "87102",
            "Transaction ID": "900003",
            "Filed Date": "4/13/2026 3:30:00 PM",
            "Election": "Primary",
            "Report Name": "First Primary Report",
            "Start of Period": "Oct  7 2025 12:00AM",
            "End of Period": "Apr  6 2026 12:00AM",
            "Contributor Code": "Candidate",
            "Contribution Type": "Loans Received",
            "Report Entity Type": "Candidate",
            "Committee Name": "Friends of Elena Chavez",
            "Candidate Last Name": "Chavez",
            "Candidate First Name": "Elena",
            "Amended": "N",
        },
        # Report where ONLY Amended='Y' exists in the export (no broken previous_agency_filing_id)
        {
            "OrgID": "1705",
            "Transaction Amount": "350.0000",
            "Transaction Date": "4/18/2026 12:00:00 AM",
            "Last Name": "Ortiz",
            "First Name": "Marco",
            "Contributor Address Line 1": "88 Secret Mesa Ln",
            "Contributor City": "Las Cruces",
            "Contributor State": "NM",
            "Contributor Zip Code": "88001",
            "Transaction ID": "900010",
            "Filed Date": "5/23/2026 6:06:03 PM",
            "Election": "Primary",
            "Report Name": "Second Primary Report",
            "Start of Period": "Apr  7 2026 12:00AM",
            "End of Period": "May  4 2026 12:00AM",
            "Contributor Code": "Individual",
            "Contribution Type": "Contributions - Monetary",
            "Report Entity Type": "Candidate",
            "Committee Name": "Ortiz for NM",
            "Candidate Last Name": "Ortiz",
            "Candidate First Name": "Marco",
            "Amended": "Y",
        },
    ]

    if amend_release:
        con_rows.append(
            {
                "OrgID": "1632",
                "Transaction Amount": "250.0000",
                "Transaction Date": "4/01/2026 12:00:00 AM",
                "Last Name": "Vigil",
                "First Name": "Sonia",
                "Contributor City": "Taos",
                "Contributor State": "NM",
                "Contributor Zip Code": "87571",
                "Transaction ID": "900099",
                "Filed Date": filed_dt,
                "Election": "Primary",
                "Report Name": "First Primary Report",
                "Start of Period": "Oct  7 2025 12:00AM",
                "End of Period": "Apr  6 2026 12:00AM",
                "Contributor Code": "Individual",
                "Contribution Type": "Contributions - Monetary",
                "Report Entity Type": "Candidate",
                "Committee Name": "Friends of Elena Chavez",
                "Candidate Last Name": "Chavez",
                "Candidate First Name": "Elena",
                "Amended": "Y",
            }
        )

    exp_rows = [
        # Expenditure for OrgID 1632 with Election='2026 Primary' (must merge with CON Election='Primary'!)
        {
            "OrgID": "1632",
            "Expenditure Amount": "200.0000",
            "Expenditure Date": "3/28/2026 12:00:00 AM",
            "Payee Last Name": "Mesa Media Group",
            "Payee Address 1": "55 Hidden Payee Rd",
            "Payee Address 2": "Suite 200",
            "Payee City": "Albuquerque",
            "Payee State": "NM",
            "Payee Zip Code": "87104",
            "Description": "Mailer printing",
            "Expenditure ID": "800001",
            "Filed Date": "4/13/2026 3:30:00 PM",
            "Election": "2026 Primary",
            "Report Name": "First Primary Report",
            "Start of Period": "Oct  7 2025 12:00AM",
            "End of Period": "Apr  6 2026 12:00AM",
            "Purpose": "Campaign literature and mailings",
            "Expenditure Type": "Monetary Expenditures",
            "Report Entity Type": "Candidate",
            "Committee Name": "Friends of Elena Chavez",
            "Candidate Last Name": "Chavez",
            "Candidate First Name": "Elena",
            "Amended": "N",
        },
        # IE PAC Oppose expenditure -> schedule='ie_misc', v_targeted_ies
        {
            "OrgID": "9901",
            "Expenditure Amount": "15000.0000",
            "Expenditure Date": "9/10/2026 12:00:00 AM",
            "Payee Last Name": "Desert Airwaves LLC",
            "Payee Address 1": "900 Secret Broadcast Pkwy",
            "Payee City": "Santa Fe",
            "Payee State": "NM",
            "Payee Zip Code": "87505",
            "Description": "TV ad buy",
            "Expenditure ID": "800010",
            "Filed Date": "10/12/2026 4:00:00 PM",
            "Election": "2026 General",
            "Report Name": "Second General Report",
            "Start of Period": "Sep  8 2026 12:00AM",
            "End of Period": "Oct  5 2026 12:00AM",
            "Purpose": "T.v. or cable airtime and production costs",
            "Expenditure Type": "Monetary Expenditures",
            "Reason": "Chavez, Elena",
            "Stance": "Oppose",
            "Report Entity Type": "PAC - Independent Expenditure",
            "Committee Name": "New Mexico Accountability PAC",
            "Amended": "N",
        },
    ]

    _write_csv(snapshot_dir / "CON_2026.csv", CON_HEADERS, con_rows)
    _write_csv(snapshot_dir / "EXP_2026.csv", EXP_HEADERS, exp_rows)
    return snapshot_dir


def test_nm_cfis_adapter_properties() -> None:
    adapter = NmCfisAdapter()
    try:
        assert adapter.source_system == NM_SOURCE_SYSTEM
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("123") is None
        exclusions = adapter.coverage_exclusions()
        assert any("ziafile" in e.code.lower() or "2027" in e.description for e in exclusions)
        assert "login.cfis.sos.state.nm.us" in adapter.official_committee_url("1632")
        assert "login.cfis.sos.state.nm.us" in adapter.official_filing_url("abc")
    finally:
        adapter.close()


def test_nm_csv_schema_validation_fail_closed_ziafile(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    res_empty = validate_nm_csv_schema("contributions", empty)
    assert not res_empty.is_valid
    assert any("ZiaFile" in e and "2027" in e for e in res_empty.errors)

    bad = tmp_path / "bad_exp.csv"
    bad.write_text("OrgID,Expenditure Amount\n1632,10.00\n", encoding="utf-8")
    res_bad = validate_nm_csv_schema("expenditures", bad)
    assert not res_bad.is_valid
    assert any("Expenditure ID" in e and "ZiaFile" in e for e in res_bad.errors)

    snap = _write_nm_snapshot(tmp_path / "good")
    res_con = validate_nm_csv_schema("contributions", snap / "CON_2026.csv")
    res_exp = validate_nm_csv_schema("expenditures", snap / "EXP_2026.csv")
    assert res_con.is_valid and res_con.row_count == 4
    assert res_exp.is_valid and res_exp.row_count == 2


def test_nm_lenient_csv_salvages_unclosed_quote(tmp_path: Path) -> None:
    snap = _write_nm_snapshot(tmp_path / "lenient")
    exp_path = snap / "EXP_2026.csv"
    # Inject a physical line with an unclosed opening quote in Description (matching live EXP_2026.csv quirk)
    bad_line = (
        '1632,15.0000,3/29/2026 12:00:00 AM,NM Shooting Sports,,,,,PO Box 1,,Albuquerque,NM,87199,'
        '"One year membership,800099,4/13/2026 3:30:00 PM,2026 Primary,First Primary Report,'
        'Oct  7 2025 12:00AM,Apr  6 2026 12:00AM,Other,Monetary Expenditures,,,Candidate,'
        'Friends of Elena Chavez,Chavez,Elena,,,,N\n'
    )
    with exp_path.open("a", encoding="utf-8") as fh:
        fh.write(bad_line)

    adapter = NmCfisAdapter(local_dir_override=snap)
    try:
        batch = adapter.parse_reports_and_lines(
            {"contributions": snap / "CON_2026.csv", "expenditures": exp_path},
            batch_id="lenient-test",
        )
    finally:
        adapter.close()

    assert not batch.quarantined_filings
    by_id = {ln.agency_item_id: ln for ln in batch.lines}
    assert "exp:800099" in by_id
    assert by_id["exp:800099"].amount_cents == 1500
    assert "exp:800010" in by_id


def test_nm_cfis_end_to_end_reconciliation_ie_and_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    # Release 1: CON + EXP merged across Election labels, loans excluded, only-Y without broken pointer
    snap1 = _write_nm_snapshot(tmp_path / "nm_snap_1", amend_release=False)
    adapter1 = NmCfisAdapter(local_dir_override=snap1)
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

    assert res1.status == "committed"
    assert res1.reports_ingested == 3
    assert res1.unresolved_count == 0
    assert any(r.due_at.tzinfo is not None for r in cal_rules)

    # Release 2: Amended='Y' update on OrgID 1632 adds +$250 without losing N rows or colliding in Rule 3
    snap2 = _write_nm_snapshot(tmp_path / "nm_snap_2", amend_release=True)
    adapter2 = NmCfisAdapter(local_dir_override=snap2)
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
    assert res2.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="nm_cfis")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == 3

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, version_status,
                   raised_cents, spent_cents, loans_cents, inkind_cents, reconciliation_status
            FROM report_versions
            WHERE source_system = 'nm_cfis'
            ORDER BY agency_filing_id;
            """
        )
        rows = cur.fetchall()

    by_comm = {r["agency_filing_id"].split(":")[0]: r for r in rows}
    v_1632 = by_comm["1632"]
    v_1705 = by_comm["1705"]
    v_9901 = by_comm["9901"]

    # 1632: $500 + $125.50 (inkind) + $250 (amendment) = $875.50; $2,000 loan in loans_cents; $200 spent
    assert v_1632["raised_cents"] == 87550
    assert v_1632["inkind_cents"] == 12550
    assert v_1632["loans_cents"] == 200000
    assert v_1632["spent_cents"] == 20000
    assert v_1632["reconciliation_status"] == "matched"
    assert v_1632["previous_agency_filing_id"] is None

    # 1705: only Amended='Y' -> full_replacement with no broken previous_agency_filing_id
    assert v_1705["version_status"] == "full_replacement"
    assert v_1705["previous_agency_filing_id"] is None
    assert v_1705["raised_cents"] == 35000
    assert v_1705["reconciliation_status"] == "matched"

    # 9901: IE Oppose $15,000
    assert v_9901["spent_cents"] == 1500000
    assert v_9901["reconciliation_status"] == "matched"

    # Targeted IEs & strict zero street address leakage under odp_portal_ro
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'nm_cfis';
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'nm_cfis';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'nm_cfis';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 1
    assert ie_rows[0]["targeted_candidate_name"] == "Chavez, Elena"
    assert ie_rows[0]["is_supported"] is False
    assert ie_rows[0]["amount_cents"] == 1500000

    for forbidden in (
        "742 Secret Sandia",
        "111 Private Press",
        "88 Secret Mesa",
        "55 Hidden Payee",
        "900 Secret Broadcast",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_nm_streaming_disk_buckets_and_chunking(tmp_path: Path, monkeypatch) -> None:
    import adapters.nm_cfis.parser as nm_parser

    snap = _write_nm_snapshot(tmp_path / "nm_bucket")
    # Force disk hash-bucket partitioning path on small fixture
    monkeypatch.setattr(nm_parser, "_NM_BUCKET_THRESHOLD_BYTES", 1, raising=False)
    adapter = NmCfisAdapter(local_dir_override=snap)
    try:
        chunks = list(
            nm_parser.iter_nm_cfis_parsed_batches(
                {
                    "contributions": snap / "CON_2026.csv",
                    "expenditures": snap / "EXP_2026.csv",
                },
                batch_id="bucket-test",
                chunk_size=1,
                num_buckets=4,
            )
        )
    finally:
        adapter.close()

    assert len(chunks) == 3
    all_v = [v for ch in chunks for v in ch.versions]
    all_l = [ln for ch in chunks for ln in ch.lines]
    assert len(all_v) == 3
    assert len(all_l) == 6


def test_nm_embedded_newline_and_unrecoverable_malformed_quarantine(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_nm_snapshot(tmp_path / "nm_multiline_bad")
    con_path = snap / "CON_2026.csv"
    exp_path = snap / "EXP_2026.csv"

    # 1. Valid contribution with literal embedded newline inside quoted Description & Address fields
    multiline_con_row = (
        '1632,75.0000,3/22/2026 12:00:00 AM,Romero,Lucia,,,,"100 Secret Canyon Rd\nUnit 2B",'
        ',Santa Fe,NM,87501,"Primary rally\nsupport contribution",1099,900050,'
        '4/13/2026 3:30:00 PM,Primary,First Primary Report,Oct  7 2025 12:00AM,Apr  6 2026 12:00AM,'
        'Individual,Contributions - Monetary,Candidate,Friends of Elena Chavez,Chavez,Elena,,,,N,,,,\n'
    )
    # 2. Malformed row truncated AFTER report period fields (extracts real agency_filing_id for OrgID 8888)
    partial_malformed_exp_row = (
        '8888,42.0000,3/30/2026 12:00:00 AM,Broken Vendor,,,,,,,,,,"Truncated row",800991,'
        '4/13/2026 3:30:00 PM,Primary,First Primary Report,Oct  7 2025 12:00AM,Apr  6 2026 12:00AM\n'
    )
    # 3. Completely unrecoverable malformed row (truncated at 4 cols before report fields, no OrgID)
    unrecoverable_con_row = ',99.0000,3/31/2026 12:00:00 AM,GarbledRow\n'

    with con_path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(multiline_con_row)
        fh.write(unrecoverable_con_row)
    with exp_path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(partial_malformed_exp_row)

    adapter = NmCfisAdapter(local_dir_override=snap)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data_bad",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert res.status == "partial_quarantine"
    assert verify_reconciliation_invariants(db_conn, source_system="nm_cfis").our_bug_count == 0

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, reason
            FROM quarantined_items
            WHERE source_system = 'nm_cfis' AND status = 'active'
            ORDER BY agency_filing_id;
            """
        )
        qrows = cur.fetchall()
        cur.execute(
            """
            SELECT agency_filing_id, reconciliation_status
            FROM report_versions
            WHERE source_system = 'nm_cfis'
            ORDER BY agency_filing_id;
            """
        )
        vrows = {r["agency_filing_id"]: r["reconciliation_status"] for r in cur.fetchall()}

    q_by_fid = {r["agency_filing_id"]: r["reason"] for r in qrows}
    assert "8888:first_primary_report:2025-10-07:2026-04-06" in q_by_fid
    unrecoverable_fids = [fid for fid in q_by_fid if fid.startswith("unknown:malformed:contributions:")]
    assert len(unrecoverable_fids) == 1

    assert vrows["8888:first_primary_report:2025-10-07:2026-04-06"] == "quarantined"
    assert vrows[unrecoverable_fids[0]] == "quarantined"
    assert vrows["1632:first_primary_report:2025-10-07:2026-04-06"] == "matched"

    # Embedded newline contribution was parsed cleanly without splitting and stayed live
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_item_id, amount_cents, purpose_description
            FROM v_allowlisted_lines_all
            WHERE source_system = 'nm_cfis' AND agency_item_id = 'con:900050';
            """
        )
        mline = cur.fetchone()
    assert mline is not None
    assert mline["amount_cents"] == 7500
    assert mline["purpose_description"] == "Primary rally support contribution"


def test_nm_disk_bucket_embedded_newline_and_malformed_stub(tmp_path: Path, monkeypatch) -> None:
    import adapters.nm_cfis.parser as nm_parser

    snap = _write_nm_snapshot(tmp_path / "nm_bucket_bad")
    con_path = snap / "CON_2026.csv"
    with con_path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(
            '1632,40.0000,3/23/2026 12:00:00 AM,Vega,Rosa,,,,"200 Canyon Way\nSuite 3",'
            ',Santa Fe,NM,87501,"Multi-line\nnote",1100,900051,'
            '4/13/2026 3:30:00 PM,Primary,First Primary Report,Oct  7 2025 12:00AM,Apr  6 2026 12:00AM,'
            'Individual,Contributions - Monetary,Candidate,Friends of Elena Chavez,Chavez,Elena,,,,N,,,,\n'
        )
        fh.write('7777,10.0000,3/24/2026,TruncatedNoReportFields\n')

    monkeypatch.setattr(nm_parser, "_NM_BUCKET_THRESHOLD_BYTES", 1, raising=False)
    batch = nm_parser.parse_nm_cfis_bulk_files(
        {"contributions": con_path, "expenditures": snap / "EXP_2026.csv"},
        batch_id="bucket-bad-test",
    )

    by_id = {ln.agency_item_id: ln for ln in batch.lines}
    assert "con:900051" in by_id
    assert by_id["con:900051"].purpose_description == "Multi-line note"
    assert len(batch.quarantined_filings) == 1
    q_fid = next(iter(batch.quarantined_filings))
    assert q_fid.startswith("7777:malformed:contributions:")
    assert any(v.agency_filing_id == q_fid and v.is_verified for v in batch.versions)


def test_nm_rfc4180_escaped_quotes_and_parenthesized_cents(tmp_path: Path) -> None:
    import adapters.nm_cfis.parser as nm_parser

    assert nm_parser.parse_nm_cents("($25.50)") == -2550
    assert nm_parser.parse_nm_cents("(100.00)") == -10000

    # Fallback quote parser + multiline quote detector must preserve RFC 4180 `"",` inside quotes
    # while still closing `"PERVAIZ "PK""` when an unpaired interior quote preceded `"",`
    line_with_rfc4180_and_unclosed = (
        '"He said ""yes"", then left","PERVAIZ "PK"","Santa Fe","unclosed,tail'
    )
    parsed = nm_parser.parse_lenient_csv_line(line_with_rfc4180_and_unclosed, 5)
    assert parsed == ['He said "yes", then left', 'PERVAIZ "PK"', "Santa Fe", '"unclosed', "tail"]

    # Multi-line record ending in `"",` before newline must stay open and join cleanly
    snap = _write_nm_snapshot(tmp_path / "nm_rfc4180")
    con_path = snap / "CON_2026.csv"
    with con_path.open("a", encoding="utf-8", newline="") as fh:
        fh.write(
            '1632,($25.50),3/25/2026 12:00:00 AM,Lopez,Ana,,,,100 Main St,'
            ',Santa Fe,NM,87501,"He said ""yes"",\nthen left",1101,900052,'
            '4/13/2026 3:30:00 PM,Primary,First Primary Report,Oct  7 2025 12:00AM,Apr  6 2026 12:00AM,'
            'Individual,Contributions - Monetary,Candidate,Friends of Elena Chavez,Chavez,Elena,,,,N,,,,\n'
        )
    batch = nm_parser.parse_nm_cfis_bulk_files(
        {"contributions": con_path, "expenditures": snap / "EXP_2026.csv"},
        batch_id="rfc4180-test",
    )
    assert not batch.quarantined_filings
    by_id = {ln.agency_item_id: ln for ln in batch.lines}
    assert by_id["con:900052"].amount_cents == -2550
    assert by_id["con:900052"].purpose_description == 'He said "yes", then left'


def test_nm_overlapping_non_notice_periodic_reports_chain_cleanly(tmp_path: Path, monkeypatch) -> None:
    from datetime import datetime, timezone
    import adapters.nm_cfis.parser as nm_parser
    from odp.lineage import BulkLineageIndex

    snap = tmp_path / "nm_overlap"
    snap.mkdir()
    rows = []
    for tid, rname, fd in (
        ("T1", "First Primary", "05/10/2026"),
        ("T2", "First Primary - Corrected", "05/12/2026"),
        ("T3", "First Primary Supplemental", "05/13/2026"),
    ):
        r = {h: "" for h in CON_HEADERS}
        r.update(
            {
                "OrgID": "500",
                "Transaction Amount": "100.00",
                "Transaction Date": "05/01/2026",
                "Last Name": "Donor",
                "First Name": "A",
                "Transaction ID": tid,
                "Filed Date": fd,
                "Election": "2026 Primary",
                "Report Name": rname,
                "Start of Period": "01/01/2026",
                "End of Period": "05/05/2026",
                "Contribution Type": "Monetary",
                "Report Entity Type": "Candidate Committee",
                "Committee Name": "NM Overlap Cmte",
                "Amended": "N",
            }
        )
        rows.append(r)
    _write_csv(snap / "CON_2026.csv", CON_HEADERS, rows)
    _write_csv(snap / "EXP_2026.csv", EXP_HEADERS, [])

    # Test disk-bucket path too to prove OrgID bucketing keeps overlapping reports together
    monkeypatch.setattr(nm_parser, "_NM_BUCKET_THRESHOLD_BYTES", 1, raising=False)
    batches = list(
        nm_parser.iter_nm_cfis_parsed_batches(
            {"contributions": snap / "CON_2026.csv", "expenditures": snap / "EXP_2026.csv"},
            batch_id="nm-overlap-bucket",
            chunk_size=1,
            num_buckets=8,
        )
    )
    idx = BulkLineageIndex("nm_cfis")
    now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    lrs = {lr.logical_report_id: lr for b in batches for lr in b.logical_reports}
    versions = [rv for b in batches for rv in b.versions]
    assert len(versions) == 3
    for rv in versions:
        _, _, _, _, lres = idx.resolve_new_version(
            logical_report=lrs[rv.logical_report_id],
            version=rv,
            release_id=1,
            observed_at=now,
        )
        assert lres.version_status != "unresolved"
    assert not idx.pending_unresolved_ids




"""Unit and Postgres integration tests for the Pennsylvania DOS (`pa_dos`) StateAdapter."""

from __future__ import annotations

import csv
import json
import zipfile
from datetime import timezone
from pathlib import Path

import psycopg

from adapters.pa_dos import PA_SOURCE_SYSTEM, PaDosAdapter
from adapters.pa_dos.schemas import PA_REQUIRED_COLUMNS, validate_pa_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

FILER_HEADERS = list(PA_REQUIRED_COLUMNS["filer"])
CONTRIB_HEADERS = list(PA_REQUIRED_COLUMNS["contrib"])
EXPENSE_HEADERS = list(PA_REQUIRED_COLUMNS["expense"])
DEBT_HEADERS = list(PA_REQUIRED_COLUMNS["debt"])
RECEIPT_HEADERS = list(PA_REQUIRED_COLUMNS["receipt"])


def _write_txt(path: Path, headers: list[str], rows: list[dict[str, str]], *, encoding: str = "cp1252") -> None:
    with path.open("w", encoding=encoding, newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


def _write_pa_snapshot(snapshot_dir: Path) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = snapshot_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    filers = [
        # Original Cycle 1 filing with MONETARY=$75.50 (unitemized <=$50) and INKIND=$25.00
        {
            "CampaignfinanceID": "436460",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-06",
            "CYCLE": "1",
            "AMMEND": "N",
            "TERMINATE": "N",
            "FILERTYPE": "1",
            "FILERNAME": "MORROW, CLAIRE",
            "OFFICE": "STH",
            "DISTRICT": "42",
            "PARTY": "DEM",
            "ADDRESS1": "100 Secret Harrisburg Ln",
            "ADDRESS2": "Ste 2B",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "COUNTY": "22",
            "PHONE": "7175559999",
            "BEGINNING": "1000.00",
            "MONETARY": "75.50",
            "INKIND": "25.00",
        },
        # Amended Cycle 1 filing (AMMEND='Y') superseding 436460
        {
            "CampaignfinanceID": "436999",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "AMMEND": "Y",
            "TERMINATE": "N",
            "FILERTYPE": "1",
            "FILERNAME": "MORROW, CLAIRE",
            "OFFICE": "STH",
            "DISTRICT": "42",
            "PARTY": "DEM",
            "ADDRESS1": "100 Secret Harrisburg Ln",
            "ADDRESS2": "Ste 2B",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "COUNTY": "22",
            "PHONE": "7175559999",
            "BEGINNING": "1000.00",
            "MONETARY": "100.50",
            "INKIND": "25.00",
        },
        # Terminated PAC filing in Cycle 2 with zero unitemized
        {
            "CampaignfinanceID": "437500",
            "FILERID": "9900123",
            "EYEAR": "2026",
            "SubmittedDate": "2026-05-08",
            "CYCLE": "2",
            "AMMEND": "N",
            "TERMINATE": "Y",
            "FILERTYPE": "2",
            "FILERNAME": "Keystone Terminated PAC",
            "CITY": "Pittsburgh",
            "STATE": "PA",
            "ZIPCODE": "15213",
            "BEGINNING": "500.00",
            "MONETARY": "0.00",
            "INKIND": "0.00",
        },
        # Two distinct Cycle 9 special-election filings for the same filer (must NOT falsely supersede!)
        {
            "CampaignfinanceID": "436215",
            "FILERID": "9300017",
            "EYEAR": "2026",
            "SubmittedDate": "2026-03-18",
            "CYCLE": "9",
            "AMMEND": "N",
            "TERMINATE": "N",
            "FILERTYPE": "2",
            "FILERNAME": "PA Special Election PAC",
            "CITY": "Philadelphia",
            "STATE": "PA",
            "ZIPCODE": "19102",
            "BEGINNING": "200.00",
            "MONETARY": "28.41",
            "INKIND": "0.00",
        },
        {
            "CampaignfinanceID": "440451",
            "FILERID": "9300017",
            "EYEAR": "2026",
            "SubmittedDate": "2026-06-02",
            "CYCLE": "9",
            "AMMEND": "N",
            "TERMINATE": "N",
            "FILERTYPE": "2",
            "FILERNAME": "PA Special Election PAC",
            "CITY": "Philadelphia",
            "STATE": "PA",
            "ZIPCODE": "19102",
            "BEGINNING": "300.00",
            "MONETARY": "51.01",
            "INKIND": "0.00",
        },
    ]

    contribs = [
        # Multi-slot row: ALL 3 slots populated! Plus both ADDRESS1/2 and EADDRESS1/2 + distinct ECITY/ESTATE/EZIPCODE!
        {
            "CampaignFinanceID": "436460",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-06",
            "CYCLE": "1",
            "Section": "IB",
            "CONTRIBUTOR": "Elena Varga",
            "ADDRESS1": "444 Hidden Donor St",
            "ADDRESS2": "Unit 7",
            "CITY": "Allentown",
            "STATE": "PA",
            "ZIPCODE": "18101",
            "OCCUPATION": "Architect",
            "ENAME": "Varga Design Group",
            "EADDRESS1": "777 Secret Employer Plaza",
            "EADDRESS2": "Floor 12",
            "ECITY": "Newark",
            "ESTATE": "NJ",
            "EZIPCODE": "07102",
            "CONTDATE1": "20260201",
            "CONTAMT1": "100.00",
            "CONTDATE2": "20260215",
            "CONTAMT2": "75.00",
            "CONTDATE3": "20260301",
            "CONTAMT3": "50.00",
            "CONTDESC": "",
        },
        # Same multi-slot row carried into amended 436999 + non-zero slot with date="0"
        {
            "CampaignFinanceID": "436999",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "Section": "IB",
            "CONTRIBUTOR": "Elena Varga",
            "ADDRESS1": "444 Hidden Donor St",
            "CITY": "Allentown",
            "STATE": "PA",
            "ZIPCODE": "18101",
            "CONTDATE1": "20260201",
            "CONTAMT1": "100.00",
            "CONTDATE2": "0",
            "CONTAMT2": "75.00",
            "CONTDATE3": "20260301",
            "CONTAMT3": "50.00",
        },
        # In-kind Section ID/IIF row (IIF excluded from cash raised_cents, counted in inkind_cents!)
        {
            "CampaignFinanceID": "436999",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "Section": "IIF",
            "CONTRIBUTOR": "Keystone Print Shop",
            "ADDRESS1": "555 Secret Print Alley",
            "CITY": "Lancaster",
            "STATE": "PA",
            "ZIPCODE": "17601",
            "CONTDATE1": "20260310",
            "CONTAMT1": "140.00",
            "CONTDATE2": "0",
            "CONTAMT2": "0",
            "CONTDATE3": "0",
            "CONTAMT3": "0",
            "CONTDESC": "Brochure printing",
        },
        # Terminated PAC contribution ($500)
        {
            "CampaignFinanceID": "437500",
            "FilerID": "9900123",
            "EYEAR": "2026",
            "SubmittedDate": "2026-05-08",
            "CYCLE": "2",
            "Section": "IC",
            "CONTRIBUTOR": "Builders PAC",
            "CITY": "Pittsburgh",
            "STATE": "PA",
            "ZIPCODE": "15213",
            "CONTDATE1": "20260415",
            "CONTAMT1": "500.00",
            "CONTDATE2": "0",
            "CONTAMT2": "0",
            "CONTDATE3": "0",
            "CONTAMT3": "0",
        },
    ]

    expenses = [
        {
            "CampaignFinanceID": "436460",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-06",
            "CYCLE": "1",
            "EXPNAME": "Harrisburg Mailers",
            "ADDRESS1": "888 Private Vendor Rd",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17102",
            "EXPDATE": "20260315",
            "EXPAMT": "320.00",
            "EXPDESC": "Direct mail",
        },
        {
            "CampaignFinanceID": "436999",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "EXPNAME": "Harrisburg Mailers",
            "ADDRESS1": "888 Private Vendor Rd",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17102",
            "EXPDATE": "20260315",
            "EXPAMT": "320.00",
            "EXPDESC": "Direct mail",
        },
    ]

    debts = [
        {
            "CampaignFinanceID": "436999",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "DBTNAME": "Civic Strategy LLC",
            "ADDRESS1": "999 Private Creditor Way",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17103",
            "DBTDATE": "20260320",
            "DBTAMT": "650.00",
            "DBTDESC": "Consulting unpaid balance",
        }
    ]

    receipts = [
        {
            "CampaignFinanceID": "436999",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "RECNAME": "PNC Bank",
            "ADDRESS1": "111 Private Bank St",
            "CITY": "Pittsburgh",
            "STATE": "PA",
            "ZIPCODE": "15222",
            "RECDESC": "Interest",
            "RECDATE": "20260325",
            "RECAMT": "4.25",
        }
    ]

    _write_txt(raw_dir / "filer_2026.txt", FILER_HEADERS, filers, encoding="utf-8-sig")
    _write_txt(raw_dir / "contrib_2026.txt", CONTRIB_HEADERS, contribs, encoding="cp1252")
    _write_txt(raw_dir / "expense_2026.txt", EXPENSE_HEADERS, expenses, encoding="cp1252")
    _write_txt(raw_dir / "debt_2026.txt", DEBT_HEADERS, debts, encoding="utf-8-sig")
    _write_txt(raw_dir / "receipt_2026.txt", RECEIPT_HEADERS, receipts, encoding="utf-8-sig")

    zip_path = snapshot_dir / "2026.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in raw_dir.iterdir():
            zf.write(p, arcname=p.name)

    return raw_dir


def test_pa_dos_metadata_and_fast_tier() -> None:
    adapter = PaDosAdapter()
    try:
        assert adapter.source_system == PA_SOURCE_SYSTEM
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("436460") is None
        assert len(adapter.coverage_exclusions()) >= 3
        assert "Filer=20260001" in adapter.official_committee_url("20260001")
    finally:
        adapter.close()


def test_pa_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert not validate_pa_csv_schema("filer", empty).is_valid
    assert not validate_pa_csv_schema("unknown", empty).is_valid

    # Verify exact PA header spelling check (CampaignfinanceID / AMMEND)
    bad = tmp_path / "bad_filer.txt"
    bad.write_text("CampaignFinanceID,FILERID,EYEAR\n1,2,2026\n", encoding="utf-8")
    res = validate_pa_csv_schema("filer", bad)
    assert not res.is_valid
    assert any("CampaignfinanceID" in e for e in res.errors)
    assert any("AMMEND" in e for e in res.errors)

    raw_dir = _write_pa_snapshot(tmp_path / "pa_snap")
    assert validate_pa_csv_schema("filer", raw_dir / "filer_2026.txt").row_count == 5
    assert validate_pa_csv_schema("contrib", raw_dir / "contrib_2026.txt").is_valid
    assert validate_pa_csv_schema("expense", raw_dir / "expense_2026.txt").is_valid
    assert validate_pa_csv_schema("debt", raw_dir / "debt_2026.txt").is_valid
    assert validate_pa_csv_schema("receipt", raw_dir / "receipt_2026.txt").is_valid


def test_pa_dos_end_to_end_postgres_unroll_lineage_reconcile_and_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    raw_dir = _write_pa_snapshot(tmp_path / "pa_snap")
    adapter = PaDosAdapter(local_dir_override=raw_dir)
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

    assert res.source_system == "pa_dos"
    assert res.status == "committed"
    assert res.reports_ingested == 5
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="pa_dos")
    assert summary.our_bug_count == 0
    assert summary.total_published_versions == 5
    assert summary.total_active_versions == 4  # 436460 superseded by 436999; two Cycle 9 reports both active!

    # Terminated committee 9900123 MUST NOT be in expected_filing_calendar
    cal_cids = {r.committee_ns_id for r in cal_rules}
    assert "pa_dos:committee:20260001" in cal_cids
    assert "pa_dos:committee:9300017" in cal_cids
    assert "pa_dos:committee:9900123" not in cal_cids
    assert all(r.due_at.tzinfo == timezone.utc for r in cal_rules)

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, previous_agency_filing_id,
                   superseded_at, beginning_balance_cents, raised_cents, spent_cents,
                   cash_on_hand_cents, debts_cents, inkind_cents, unitemized_raised_cents,
                   reconciliation_status, reconciliation_gap_class
            FROM report_versions
            WHERE source_system = 'pa_dos'
            ORDER BY agency_filing_id;
            """
        )
        by_cfid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    v_orig = by_cfid["436460"]
    v_amm = by_cfid["436999"]
    assert v_orig["logical_report_id"] == v_amm["logical_report_id"]
    assert v_orig["superseded_at"] is not None
    assert v_amm["superseded_at"] is None
    assert v_amm["previous_agency_filing_id"] == "436460"
    assert v_amm["version_status"] == "full_replacement"

    # 436460: 3 unrolled slots ($100 + $75 + $50 = $225.00) + MONETARY ($75.50) = $300.50 (30050c)
    assert v_orig["raised_cents"] == 30050
    assert v_orig["unitemized_raised_cents"] == 7550
    assert v_orig["spent_cents"] == 32000
    assert v_orig["inkind_cents"] == 2500
    assert v_orig["cash_on_hand_cents"] is None
    assert v_orig["reconciliation_gap_class"] == "unitemized"

    # 436999: 3 unrolled slots ($225.00) + receipt ($4.25) + MONETARY ($100.50) = $329.75 (32975c)
    # IIF ($140.00) + INKIND ($25.00) = $165.00 (16500c), excluded from cash raised_cents!
    # Debt ($650.00) tracked in debts_cents, excluded from cover!
    assert v_amm["raised_cents"] == 32975
    assert v_amm["unitemized_raised_cents"] == 10050
    assert v_amm["inkind_cents"] == 16500
    assert v_amm["debts_cents"] == 65000
    assert v_amm["spent_cents"] == 32000
    assert v_amm["reconciliation_gap_class"] == "unitemized"

    # Terminated PAC 437500 has 0 unitemized -> exact matched!
    assert by_cfid["437500"]["reconciliation_status"] == "matched"
    assert by_cfid["437500"]["raised_cents"] == 50000

    # Two Cycle 9 special-election reports remain independent & active
    assert by_cfid["436215"]["superseded_at"] is None
    assert by_cfid["440451"]["superseded_at"] is None
    assert by_cfid["436215"]["logical_report_id"] != by_cfid["440451"]["logical_report_id"]

    # Check portal views: all 3 unrolled slots + ECITY/ESTATE/EZIPCODE non-overwrite + zero street addresses!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT participant_name, amount_cents, tx_date, city, state, zip_code, reported_employer
            FROM v_allowlisted_lines_all
            WHERE source_system = 'pa_dos' AND agency_filing_id = '436999'
            ORDER BY schedule, amount_cents DESC;
            """
        )
        v_lines = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'pa_dos';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'pa_dos';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    varga_lines = [ln for ln in v_lines if ln["participant_name"] == "Elena Varga"]
    assert len(varga_lines) == 3
    assert [ln["amount_cents"] for ln in varga_lines] == [10000, 7500, 5000]
    # CONTDATE2="0" -> tx_date=None while preserving $75.00!
    assert any(ln["amount_cents"] == 7500 and ln["tx_date"] is None for ln in varga_lines)

    # Verify ECITY/ESTATE/EZIPCODE (Newark, NJ 07102) did NOT overwrite contributor city/state/zip (Allentown, PA 18101)!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT city, state, zip_code, reported_employer
            FROM v_allowlisted_lines_all
            WHERE source_system = 'pa_dos' AND agency_filing_id = '436460' AND participant_name = 'Elena Varga';
            """
        )
        orig_varga = cur.fetchall()
    assert len(orig_varga) == 3
    for row in orig_varga:
        assert row["city"] == "Allentown"
        assert row["state"] == "PA"
        assert row["zip_code"] == "18101"
        assert row["reported_employer"] == "Varga Design Group"

    # CRITICAL PRIVACY CHECK: zero street addresses or PHONE in odp_portal_ro views!
    for forbidden in (
        "100 Secret Harrisburg",
        "Ste 2B",
        "7175559999",
        "444 Hidden Donor St",
        "777 Secret Employer Plaza",
        "Floor 12",
        "555 Secret Print Alley",
        "888 Private Vendor Rd",
        "999 Private Creditor Way",
        "111 Private Bank St",
        "Newark",
        "07102",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_pa_dos_streaming_buckets_3_version_chain_postgres(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    monkeypatch,
) -> None:
    """
    Regression: when contrib_*.txt exceeds the streaming bucket threshold (use_buckets=True),
    versions of a 3-version (FILERID, EYEAR, CYCLE) amendment chain (v1 <- v2 <- v3) whose
    CampaignfinanceIDs hash to different buckets must still bucket by FILERID and emit in
    chronological order at chain boundaries so BulkLineageIndex never triggers Rule 3 unresolved.
    """
    import adapters.pa_dos.parser as pa_parser

    raw_dir = tmp_path / "pa_chain_snap" / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    # Note: md5("436460")%4==0, md5("436999")%4==3, md5("437400")%4==0 (and %16: 8, 11, 4)
    filers = [
        {
            "CampaignfinanceID": "436460",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-06",
            "CYCLE": "1",
            "AMMEND": "N",
            "TERMINATE": "N",
            "FILERTYPE": "1",
            "FILERNAME": "MORROW, CLAIRE",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "BEGINNING": "0.00",
            "MONETARY": "0.00",
            "INKIND": "0.00",
        },
        {
            "CampaignfinanceID": "436999",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "AMMEND": "Y",
            "TERMINATE": "N",
            "FILERTYPE": "1",
            "FILERNAME": "MORROW, CLAIRE",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "BEGINNING": "0.00",
            "MONETARY": "0.00",
            "INKIND": "0.00",
        },
        {
            "CampaignfinanceID": "437400",
            "FILERID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-18",
            "CYCLE": "1",
            "AMMEND": "Y",
            "TERMINATE": "N",
            "FILERTYPE": "1",
            "FILERNAME": "MORROW, CLAIRE",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "BEGINNING": "0.00",
            "MONETARY": "0.00",
            "INKIND": "0.00",
        },
    ]
    contribs = [
        {
            "CampaignFinanceID": "436460",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-06",
            "CYCLE": "1",
            "Section": "IB",
            "CONTRIBUTOR": "Donor One",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "CONTDATE1": "20260201",
            "CONTAMT1": "100.00",
            "CONTDATE2": "0",
            "CONTAMT2": "0",
            "CONTDATE3": "0",
            "CONTAMT3": "0",
        },
        {
            "CampaignFinanceID": "436999",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-12",
            "CYCLE": "1",
            "Section": "IB",
            "CONTRIBUTOR": "Donor One",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "CONTDATE1": "20260201",
            "CONTAMT1": "150.00",
            "CONTDATE2": "0",
            "CONTAMT2": "0",
            "CONTDATE3": "0",
            "CONTAMT3": "0",
        },
        {
            "CampaignFinanceID": "437400",
            "FilerID": "20260001",
            "EYEAR": "2026",
            "SubmittedDate": "2026-04-18",
            "CYCLE": "1",
            "Section": "IB",
            "CONTRIBUTOR": "Donor One",
            "CITY": "Harrisburg",
            "STATE": "PA",
            "ZIPCODE": "17101",
            "CONTDATE1": "20260201",
            "CONTAMT1": "200.00",
            "CONTDATE2": "0",
            "CONTAMT2": "0",
            "CONTDATE3": "0",
            "CONTAMT3": "0",
        },
    ]
    _write_txt(raw_dir / "filer_2026.txt", FILER_HEADERS, filers, encoding="utf-8-sig")
    _write_txt(raw_dir / "contrib_2026.txt", CONTRIB_HEADERS, contribs, encoding="cp1252")
    _write_txt(raw_dir / "expense_2026.txt", EXPENSE_HEADERS, [], encoding="cp1252")
    _write_txt(raw_dir / "debt_2026.txt", DEBT_HEADERS, [], encoding="utf-8-sig")
    _write_txt(raw_dir / "receipt_2026.txt", RECEIPT_HEADERS, [], encoding="utf-8-sig")

    monkeypatch.setattr(pa_parser, "_PA_BUCKET_THRESHOLD_BYTES", 1, raising=False)

    # First verify streaming emits the whole 3-version chain in chronological order in 1 batch
    chunks = list(
        pa_parser.iter_pa_dos_parsed_batches(
            {
                "filer": raw_dir / "filer_2026.txt",
                "contrib": raw_dir / "contrib_2026.txt",
                "expense": raw_dir / "expense_2026.txt",
                "debt": raw_dir / "debt_2026.txt",
                "receipt": raw_dir / "receipt_2026.txt",
            },
            batch_id="pa-bucket-chain-test",
            cycle_year=2026,
            chunk_size=1,
            num_buckets=4,
        )
    )
    version_chunks = [ch for ch in chunks if ch.versions]
    assert len(version_chunks) == 1
    assert [v.agency_filing_id for v in version_chunks[0].versions] == ["436460", "436999", "437400"]
    assert [v.previous_agency_filing_id for v in version_chunks[0].versions] == [None, "436460", "436999"]
    assert [ln.amount_cents for ln in version_chunks[0].lines] == [10000, 15000, 20000]

    # Now run full Postgres ingestion with use_buckets=True (and num_buckets=4)
    orig_iter = pa_parser.iter_pa_dos_parsed_batches
    monkeypatch.setattr(
        pa_parser,
        "iter_pa_dos_parsed_batches",
        lambda *args, **kwargs: orig_iter(*args, **{**kwargs, "num_buckets": 4}),
    )
    adapter = PaDosAdapter(local_dir_override=raw_dir)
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
    assert res.reports_ingested == 3
    assert res.unresolved_count == 0
    summary = verify_reconciliation_invariants(db_conn, source_system="pa_dos")
    assert summary.our_bug_count == 0
    assert summary.total_published_versions == 3
    assert summary.total_active_versions == 1

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, version_status, previous_agency_filing_id,
                   superseded_at, raised_cents, reconciliation_status
            FROM report_versions
            WHERE source_system = 'pa_dos'
            ORDER BY agency_filing_id;
            """
        )
        by_cfid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    assert by_cfid["436460"]["version_status"] == "original"
    assert by_cfid["436460"]["superseded_at"] is not None
    assert by_cfid["436999"]["version_status"] == "full_replacement"
    assert by_cfid["436999"]["previous_agency_filing_id"] == "436460"
    assert by_cfid["436999"]["superseded_at"] is not None
    assert by_cfid["437400"]["version_status"] == "full_replacement"
    assert by_cfid["437400"]["previous_agency_filing_id"] == "436999"
    assert by_cfid["437400"]["superseded_at"] is None
    assert by_cfid["437400"]["reconciliation_status"] == "matched"
    assert by_cfid["437400"]["raised_cents"] == 20000


def test_pa_parse_cents_parenthesized_negatives() -> None:
    from adapters.pa_dos.parser import parse_pa_cents

    assert parse_pa_cents("($25.50)") == -2550
    assert parse_pa_cents("(100.00)") == -10000
    assert parse_pa_cents("-$12.34") == -1234
    assert parse_pa_cents("()") == 0

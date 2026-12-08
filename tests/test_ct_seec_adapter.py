"""Unit and Postgres integration tests for Connecticut SEEC eCRIS (`ct_seec`) StateAdapter."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import psycopg

from adapters.ct_seec import CT_SOURCE_SYSTEM, CtSeecAdapter
from adapters.ct_seec.schemas import CT_REQUIRED_COLUMNS, validate_ct_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

RC_HEADERS = list(CT_REQUIRED_COLUMNS["receipts_cand"])
DC_HEADERS = list(CT_REQUIRED_COLUMNS["disbursements_cand"])
RP_HEADERS = list(CT_REQUIRED_COLUMNS["receipts_pac"])
DP_HEADERS = list(CT_REQUIRED_COLUMNS["disbursements_pac"])


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


def _write_ct_snapshot(snapshot_dir: Path) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    receipts_cand = [
        # Original July 10 Filing (E100001) for Committee 14643: $400 itemized + $1,000 loan + $50 small contribs
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Elena Morales",
            "District": "001",
            "Office Sought": "State Representative",
            "Employer": "Hartford Hospital",
            "Receipt Type": "Itemized Contributions from Individuals",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "05/10/2026",
            "File To State": "07/08/2026",
            "Amount": "400.00",
            "Receipt State": "Original",
            "Occupation": "Nurse",
            "ElectionYear": "2026",
            "Data Source": "Electronic",
            "Refiled Electronically": "Yes",
            "Street Address": "123 Secret Capitol Ave",
            "City": "Hartford",
            "State": "CT                                                ",
            "zip": "06106",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "B",
            "Section Name": "Itemized Contributions from Individuals",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Contributor First Name": "Elena",
            "Contributor Last Name": "Morales",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100001",
            "Form": "30",
        },
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Mateo Morales",
            "Receipt Type": "Loans Received",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "05/12/2026",
            "File To State": "07/08/2026",
            "Amount": "1000.00",
            "Receipt State": "Original",
            "ElectionYear": "2026",
            "Street Address": "123 Secret Capitol Ave",
            "City": "Hartford",
            "State": "CT                                                ",
            "zip": "06106",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "D",
            "Section Name": "Loans Received this Period",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100001",
            "Form": "30",
        },
        # Amended July 10 Filing (E100002) superseding E100001: $500 itemized + $50 small contribs + $75 in-kind
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Elena Morales",
            "Receipt Type": "Itemized Contributions from Individuals",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "05/10/2026",
            "File To State": "07/20/2026",
            "Amount": "500.00",
            "Receipt State": "Amended",
            "ElectionYear": "2026",
            "Street Address": "123 Secret Capitol Ave",
            "City": "Hartford",
            "State": "CT                                                ",
            "zip": "06106",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "B",
            "Section Name": "Itemized Contributions from Individuals",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Contributor First Name": "Elena",
            "Contributor Last Name": "Morales",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100002",
            "Form": "30",
        },
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Small Contributors",
            "Receipt Type": "Total Contributions From Small Contributors",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "06/30/2026",
            "File To State": "07/20/2026",
            "Amount": "50.00",
            "Receipt State": "Amended",
            "ElectionYear": "2026",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "A",
            "Section Name": "Total Contributions from Small Contributors",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100002",
            "Form": "30",
        },
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Hartford Print Co",
            "Receipt Type": "In Kind Contribution",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "06/15/2026",
            "File To State": "07/20/2026",
            "Amount": "75.00",
            "Receipt State": "Amended",
            "ElectionYear": "2026",
            "Street Address": "44 Hidden Inkind Alley",
            "City": "Hartford",
            "State": "CT",
            "zip": "06103",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "M",
            "Section Name": "In-Kind Contributions",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100002",
            "Form": "30",
        },
        # Weekly Supplemental notice overlapping July 10 Filing period -> must NOT cause unresolved!
        {
            "Committee": "Morales for Hartford",
            "Contributor Name": "Sonia Patel",
            "Receipt Type": "Itemized Contributions from Individuals",
            "Committee Type": "Candidate Committee",
            "Transaction Date": "06/25/2026",
            "File To State": "06/26/2026",
            "Amount": "100.00",
            "Receipt State": "Original",
            "ElectionYear": "2026",
            "City": "West Hartford",
            "State": "CT",
            "zip": "06107",
            "Report Name": "First Weekly Supplemental Filing Primary",
            "Committee ID": "14643",
            "Section Letter": "B",
            "Section Name": "Itemized Contributions from Individuals",
            "Period Start": "06/20/2026",
            "Period End": "06/26/2026",
            "Contributor First Name": "Sonia",
            "Contributor Last Name": "Patel",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100009",
            "Form": "30",
        },
    ]

    # Disbursements for SAME Report IDs (E100001 and E100002) -> MUST merge into 1 version per Report ID!
    disbursements_cand = [
        {
            "Committee": "Morales for Hartford",
            "Committee Type": "Candidate Committee",
            "Payee": "Elm City Printers",
            "Purpose of Expenditure": "PRNT(Cost of printing, photocopying or reproducing literature)",
            "Description": "Palm cards",
            "Payment Method": "Check",
            "Payment Date": "05/20/2026",
            "Amount": "150.00",
            "File to State": "07/08/2026",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Election Year": "2026",
            "Status": "Original",
            "Street Address": "99 Secret Printer Row",
            "City": "New Haven",
            "State": "CT                                                ",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "N",
            "Section Name": "Expenses Paid By Committee",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100001",
            "Form": "30",
        },
        {
            "Committee": "Morales for Hartford",
            "Committee Type": "Candidate Committee",
            "Payee": "Elm City Printers",
            "Purpose of Expenditure": "PRNT(Cost of printing, photocopying or reproducing literature)",
            "Description": "Updated palm cards",
            "Payment Method": "Check",
            "Payment Date": "05/20/2026",
            "Amount": "200.00",
            "File to State": "07/20/2026",
            "Period Start": "04/01/2026",
            "Period End": "06/30/2026",
            "Election Year": "2026",
            "Status": "Amendment",
            "Street Address": "99 Secret Printer Row",
            "City": "New Haven",
            "State": "CT                                                ",
            "Report Name": "July 10 Filing",
            "Committee ID": "14643",
            "Section Letter": "N",
            "Section Name": "Expenses Paid By Committee",
            "Candidate First Name": "Mateo",
            "Candidate Middle Intial": "J",
            "Candidate Last Name": "Morales",
            "Report ID": "E100002",
            "Form": "30",
        },
    ]

    receipts_pac = [
        {
            "Committee": "Constitution State Action PAC",
            "Contributor Name": "CT Labor Council",
            "Receipt Type": "Contributions from Other Committees",
            "Committee Type": "Political Action Committee",
            "Transaction Date": "09/15/2026",
            "File To State": "10/10/2026",
            "Amount": "5000.00",
            "Receipt State": "Original",
            "ElectionYear": "2026",
            "Street Address": "555 Secret Union Way",
            "City": "Stamford",
            "State": "CT",
            "zip": "06901",
            "Report Name": "Independent Expenditure General Election",
            "Committee ID": "20500",
            "Section Letter": "C1",
            "Section Name": "Contributions from Other Committees",
            "Period Start": "09/01/2026",
            "Period End": "10/05/2026",
            "Report ID": "E200001",
        },
    ]

    disbursements_pac = [
        # Same Report ID E200001 across receipts_pac and disbursements_pac!
        {
            "Committee": "Constitution State Action PAC",
            "Committee Type": "Political Action Committee",
            "Payee": "Nutmeg Media LLC",
            "Purpose of Expenditure": "A-DM(Advertise through direct mail)",
            "Description": "Support Mateo Morales mailer",
            "Payment Method": "ACH",
            "Payment Date": "09/20/2026",
            "Amount": "3500.00",
            "File to State": "10/10/2026",
            "Period Start": "09/01/2026",
            "Period End": "10/05/2026",
            "Election Year": "2026",
            "Status": "Original",
            "Street Address": "777 Private Agency St",
            "City": "Bridgeport",
            "State": "CT                                                ",
            "Report Name": "Independent Expenditure General Election",
            "Committee ID": "20500",
            "Section Letter": "P",
            "Section Name": "Expenses Paid By Committee",
            "Report ID": "E200001",
        },
    ]

    _write_csv(snapshot_dir / "Receipts2026ElectionYearCandidateExploratoryCommittees.csv", RC_HEADERS, receipts_cand)
    _write_csv(snapshot_dir / "Disbursements2026ElectionYearCandidateExploratoryCommittees.csv", DC_HEADERS, disbursements_cand)
    _write_csv(snapshot_dir / "Receipts2026CalendarYearPartyPACCommittees.csv", RP_HEADERS, receipts_pac)
    _write_csv(snapshot_dir / "Disbursements2026CalendarYearPartyPACCommittees.csv", DP_HEADERS, disbursements_pac)
    return snapshot_dir


def test_ct_seec_adapter_properties() -> None:
    adapter = CtSeecAdapter()
    try:
        assert adapter.source_system == CT_SOURCE_SYSTEM
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("E100001") is None
        assert len(adapter.coverage_exclusions()) >= 3
        assert "seec.ct.gov" in adapter.official_committee_url("14643")
        assert "seec.ct.gov" in adapter.official_filing_url("E100001")
    finally:
        adapter.close()


def test_ct_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_ct_csv_schema("receipts_cand", empty).is_valid

    bad = tmp_path / "bad_rc.csv"
    bad.write_text("Committee,Amount\nTest,10.00\n", encoding="utf-8")
    res = validate_ct_csv_schema("receipts_cand", bad)
    assert not res.is_valid
    assert any("Candidate Middle Intial" in e for e in res.errors)

    snap = _write_ct_snapshot(tmp_path / "good")
    assert validate_ct_csv_schema("receipts_cand", snap / "Receipts2026ElectionYearCandidateExploratoryCommittees.csv").is_valid
    assert validate_ct_csv_schema("disbursements_cand", snap / "Disbursements2026ElectionYearCandidateExploratoryCommittees.csv").is_valid
    assert validate_ct_csv_schema("receipts_pac", snap / "Receipts2026CalendarYearPartyPACCommittees.csv").is_valid
    assert validate_ct_csv_schema("disbursements_pac", snap / "Disbursements2026CalendarYearPartyPACCommittees.csv").is_valid


def test_ct_seec_4file_merge_lineage_ie_and_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_ct_snapshot(tmp_path / "ct_snap")
    adapter = CtSeecAdapter(local_dir_override=snap)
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

    assert res.status == "committed"
    # 4 distinct Report IDs: E100001 (merged rc+dc), E100002 (merged rc+dc), E100009 (notice), E200001 (merged rp+dp)
    assert res.reports_ingested == 4
    assert res.unresolved_count == 0
    assert any(r.report_family == "quarterly" for r in cal_rules)

    summary = verify_reconciliation_invariants(db_conn, source_system="ct_seec")
    assert summary.our_bug_count == 0
    assert summary.total_published_versions == 4
    assert summary.total_active_versions == 3

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, version_status, superseded_at,
                   raised_cents, spent_cents, loans_cents, inkind_cents, unitemized_raised_cents,
                   cash_on_hand_cents, reconciliation_status
            FROM report_versions
            WHERE source_system = 'ct_seec'
            ORDER BY agency_filing_id;
            """
        )
        by_rid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    v_orig = by_rid["E100001"]
    v_amend = by_rid["E100002"]
    v_sup = by_rid["E100009"]
    v_pac = by_rid["E200001"]

    # Merged receipts + disbursements for E100001 & E100002, with E100002 superseding E100001!
    assert v_orig["superseded_at"] is not None
    assert v_orig["raised_cents"] == 40000
    assert v_orig["loans_cents"] == 100000
    assert v_orig["spent_cents"] == 15000

    assert v_amend["superseded_at"] is None
    assert v_amend["previous_agency_filing_id"] == "E100001"
    assert v_amend["version_status"] == "full_replacement"
    assert v_amend["raised_cents"] == 55000   # $500 + $50 small contributors (In-Kind $75 excluded)
    assert v_amend["unitemized_raised_cents"] == 5000
    assert v_amend["inkind_cents"] == 7500
    assert v_amend["spent_cents"] == 20000
    assert v_amend["cash_on_hand_cents"] is None
    assert v_amend["reconciliation_status"] == "matched"

    assert v_sup["superseded_at"] is None
    assert v_sup["raised_cents"] == 10000

    assert v_pac["superseded_at"] is None
    assert v_pac["raised_cents"] == 500000
    assert v_pac["spent_cents"] == 350000
    assert v_pac["reconciliation_status"] == "matched"

    # Space-padded State normalized + disbursements zip=None + IE in v_targeted_ies + zero street leaks!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents, state, zip_code
            FROM v_targeted_ies
            WHERE source_system = 'ct_seec';
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'ct_seec';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'ct_seec';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 1
    assert ie_rows[0]["is_supported"] is True
    assert ie_rows[0]["amount_cents"] == 350000
    assert ie_rows[0]["state"] == "CT"
    assert ie_rows[0]["zip_code"] is None

    for forbidden in (
        "123 Secret Capitol",
        "44 Hidden Inkind",
        "99 Secret Printer",
        "555 Secret Union",
        "777 Private Agency",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_ct_streaming_disk_buckets_preserve_4file_merge(tmp_path: Path, monkeypatch) -> None:
    import adapters.ct_seec.parser as ct_parser

    snap = _write_ct_snapshot(tmp_path / "ct_bucket")
    monkeypatch.setattr(ct_parser, "_CT_BUCKET_THRESHOLD_BYTES", 1, raising=False)
    chunks = list(
        ct_parser.iter_ct_seec_parsed_batches(
            {
                "receipts_cand": snap / "Receipts2026ElectionYearCandidateExploratoryCommittees.csv",
                "disbursements_cand": snap / "Disbursements2026ElectionYearCandidateExploratoryCommittees.csv",
                "receipts_pac": snap / "Receipts2026CalendarYearPartyPACCommittees.csv",
                "disbursements_pac": snap / "Disbursements2026CalendarYearPartyPACCommittees.csv",
            },
            batch_id="ct-bucket-test",
            chunk_size=1,
            num_buckets=4,
        )
    )
    all_v = [v for ch in chunks for v in ch.versions]
    all_l = [ln for ch in chunks for ln in ch.lines]
    assert len(all_v) == 4
    assert len({v.agency_filing_id for v in all_v}) == 4
    assert len(all_l) == 10


def test_ct_parenthesized_cents_and_overlapping_corrected_report(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    import adapters.ct_seec.parser as ct_parser
    from odp.lineage import BulkLineageIndex

    assert ct_parser.parse_ct_cents("($25.50)") == -2550
    assert ct_parser.parse_ct_cents("(100.00)") == -10000

    ct_rc = tmp_path / "ct_overlap_rc.csv"
    rows = []
    for rid, rname, fts in (
        ("9001", "April 10 Quarterly", "04/10/2026"),
        ("9002", "April 10 Quarterly - Corrected", "04/12/2026"),
    ):
        row = {h: "" for h in RC_HEADERS}
        row.update(
            {
                "Committee": "CT Test Cmte",
                "Contributor Name": "Alice CT",
                "Committee Type": "Candidate",
                "Transaction Date": "04/01/2026",
                "File To State": fts,
                "Amount": "100.00",
                "Receipt State": "Original",
                "City": "Hartford",
                "State": "CT   ",
                "zip": "06103",
                "Report Name": rname,
                "Committee ID": "CT1",
                "Section Letter": "B",
                "Section Name": "Individual Contributions",
                "Period Start": "01/01/2026",
                "Period End": "03/31/2026",
                "Report ID": rid,
            }
        )
        rows.append(row)
    _write_csv(ct_rc, RC_HEADERS, rows)

    batches = list(ct_parser.iter_ct_seec_parsed_batches({"receipts_cand": ct_rc}, "ct-overlap-test"))
    idx = BulkLineageIndex("ct_seec")
    now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    lrs = {lr.logical_report_id: lr for b in batches for lr in b.logical_reports}
    versions = [rv for b in batches for rv in b.versions]
    assert len(versions) == 2
    assert versions[1].previous_agency_filing_id == "9001"
    for rv in versions:
        _, _, _, _, lres = idx.resolve_new_version(
            logical_report=lrs[rv.logical_report_id],
            version=rv,
            release_id=1,
            observed_at=now,
        )
        assert lres.version_status != "unresolved"
    assert not idx.pending_unresolved_ids



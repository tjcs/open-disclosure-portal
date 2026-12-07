"""Unit and Postgres integration tests for the New York NYSBOE (`ny_nysboe`) StateAdapter."""

from __future__ import annotations

import csv
import json
from pathlib import Path

import psycopg

from adapters import get_adapter, list_adapters
from adapters.ny_nysboe import NY_SOURCE_SYSTEM, NyNysboeAdapter
from adapters.ny_nysboe.parser import parse_ny_recent_stubs
from adapters.ny_nysboe.schemas import validate_ny_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants

FILER_HEADERS = [
    "filer_id",
    "filer_name",
    "compliance_type_desc",
    "filer_type_desc",
    "filer_status",
    "committee_type_desc",
    "office_desc",
    "district",
    "county_desc",
    "municipality_desc_subdivision",
    "treasurer_first_name",
    "treasurer_middle_name",
    "treasurer_last_name",
    "address",
    "city",
    "state",
    "zipcode",
]

DISC_HEADERS = [
    "filer_id",
    "cand_comm_name",
    "election_year",
    "election_type",
    "report_type",
    "county_desc",
    "filing_abbrev",
    "filing_desc",
    "r_amend",
    "filing_cat_desc",
    "filing_sched_abbrev",
    "filing_sched_desc",
    "loan_lib_number",
    "trans_number",
    "trans_mapping",
    "sched_date",
    "org_date",
    "cntrbr_type_desc",
    "cntrbn_type_desc",
    "transfer_type_desc",
    "receipt_type_desc",
    "receipt_code_desc",
    "purpose_code_desc",
    "r_subcontractor",
    "flng_ent_name",
    "flng_ent_first_name",
    "flng_ent_middle_name",
    "flng_ent_last_name",
    "flng_ent_add1",
    "flng_ent_city",
    "flng_ent_state",
    "flng_ent_zip",
    "flng_ent_country",
    "payment_type_desc",
    "pay_number",
    "owed_amt",
    "org_amt",
    "loan_other_desc",
    "trans_explntn",
    "r_itemized",
    "r_liability",
    "election_year_r",
    "office_desc",
    "district",
    "dist_off_cand_bal_prop",
    "ie_cntrbr_occ",
    "ie_cntrbr_emp",
    "r_ie_supported",
    "r_claim",
    "r_in_district",
    "r_minor",
    "r_vendor",
    "r_lobbyist",
    "r_support_oppose",
    "r_contributions",
    "employer",
    "emp_occupation",
    "emp_addr_addr1",
    "emp_addr_city",
    "emp_addr_state",
    "emp_addr_zip",
    "emp_country",
    "r_is_qualified_expense",
    "filing_trans_id",
]


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


def _write_ny_snapshot(snapshot_dir: Path, *, amend_january: bool = False) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    filers = [
        {
            "filer_id": "10027",
            "filer_name": "Friends of Elena Morales for Senate",
            "compliance_type_desc": "COMMITTEE",
            "filer_type_desc": "State",
            "filer_status": "ACTIVE",
            "committee_type_desc": "Authorized Single Candidate Committee",
            "office_desc": "State Senator",
            "district": "13",
            "county_desc": "Queens",
            "address": "742 Secret Queens Blvd Apt 9C",
            "city": "Queens",
            "state": "NY",
            "zipcode": "11372",
        },
        {
            "filer_id": "175887",
            "filer_name": "Empire State Independent Action PAC",
            "compliance_type_desc": "COMMITTEE",
            "filer_type_desc": "State",
            "filer_status": "ACTIVE",
            "committee_type_desc": "Independent Expenditure Committee",
            "address": "990 Private Broadway Ste 400",
            "city": "New York",
            "state": "NY",
            "zipcode": "10007",
        },
        {
            "filer_id": "99999",
            "filer_name": "Old Closed Committee",
            "compliance_type_desc": "COMMITTEE",
            "filer_type_desc": "County",
            "filer_status": "TERMINATED",
            "committee_type_desc": "Authorized Single Candidate Committee",
            "city": "Albany",
            "state": "NY",
            "zipcode": "12207",
        },
    ]

    r_amend_flag = "Y" if amend_january else "N"
    disclosures = [
        # Schedule A itemized individual contribution ($500) with BOTH flng_ent_add1 and emp_addr_addr1
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "A",
            "filing_sched_desc": "Monetary Contributions Received From Ind. & Part.",
            "sched_date": "2025-11-15T00:00:00.000",
            "cntrbr_type_desc": "Individual",
            "flng_ent_first_name": "Marcus",
            "flng_ent_last_name": "Diaz",
            "flng_ent_add1": "111 Hidden Donor St",
            "flng_ent_city": "Brooklyn",
            "flng_ent_state": "NY",
            "flng_ent_zip": "11201",
            "payment_type_desc": "Check",
            "org_amt": "500.00",
            "r_itemized": "Y",
            "employer": "Metro Transit",
            "emp_occupation": "Engineer",
            "emp_addr_addr1": "222 Secret Employer Ave",
            "filing_trans_id": "300001",
        },
        # Schedule A unitemized summary (r_itemized='N', $81.65)
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "A",
            "filing_sched_desc": "Monetary Contributions Received From Ind. & Part.",
            "sched_date": "2025-12-01T00:00:00.000",
            "org_amt": "81.65",
            "trans_explntn": "A-Unitemized",
            "r_itemized": "N",
            "filing_trans_id": "300002",
        },
        # Schedule O LLC attribution subitem (MUST NOT double-count into raised_cents!)
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "O",
            "filing_sched_desc": "LLCs/Partnership/Subcontractor",
            "sched_date": "2025-12-01T00:00:00.000",
            "flng_ent_first_name": "Howard",
            "flng_ent_last_name": "Avrutine",
            "flng_ent_add1": "333 Hidden Subitem Rd",
            "flng_ent_city": "Huntington",
            "flng_ent_state": "NY",
            "flng_ent_zip": "11743",
            "org_amt": "150.00",
            "trans_explntn": "100 PERCENT",
            "r_itemized": "Y",
            "filing_trans_id": "300003",
        },
        # Schedule I Loan Received ($1,000 -> loans_cents, excluded from operating raised_cents)
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "I",
            "filing_sched_desc": "Loans Received",
            "sched_date": "2025-12-05T00:00:00.000",
            "flng_ent_name": "Elena Morales",
            "org_amt": "1000.00",
            "r_itemized": "Y",
            "filing_trans_id": "300004",
        },
        # Schedule N Outstanding Liability ($2,500 owed_amt -> debts_cents, excluded from cover)
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "N",
            "filing_sched_desc": "Outstanding Liabilities/Loans",
            "sched_date": "2025-12-31T00:00:00.000",
            "flng_ent_name": "Queens Printing LLC",
            "owed_amt": "2500.00",
            "org_amt": "3500.00",
            "r_itemized": "Y",
            "filing_trans_id": "300005",
        },
        # Schedule F Expenditure ($200)
        {
            "filer_id": "10027",
            "cand_comm_name": "Friends of Elena Morales for Senate",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "county_desc": "Queens",
            "filing_abbrev": "J",
            "filing_desc": "January Periodic",
            "r_amend": r_amend_flag,
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "F",
            "filing_sched_desc": "Expenditures/ Payments",
            "sched_date": "2025-12-10T00:00:00.000",
            "purpose_code_desc": "Postage",
            "flng_ent_name": "USPS Queens",
            "flng_ent_city": "Queens",
            "flng_ent_state": "NY",
            "org_amt": "200.00",
            "r_itemized": "Y",
            "filing_trans_id": "300006",
        },
        # IE PAC July Periodic: Schedule F (r_ie_supported='Y', $19,000) + Schedule R Oppose subitem ($19,000)
        {
            "filer_id": "175887",
            "cand_comm_name": "Empire State Independent Action PAC",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "filing_abbrev": "K",
            "filing_desc": "July Periodic",
            "r_amend": "N",
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "F",
            "filing_sched_desc": "Expenditures/ Payments",
            "sched_date": "2026-06-15T00:00:00.000",
            "purpose_code_desc": "Direct Mail",
            "flng_ent_name": "Red Horse Strategies",
            "flng_ent_add1": "55 Secret Vendor St",
            "flng_ent_city": "Brooklyn",
            "flng_ent_state": "NY",
            "flng_ent_zip": "11201",
            "org_amt": "19000.00",
            "r_itemized": "Y",
            "r_ie_supported": "Y",
            "filing_trans_id": "400001",
        },
        {
            "filer_id": "175887",
            "cand_comm_name": "Empire State Independent Action PAC",
            "election_year": "2026",
            "election_type": "State/Local",
            "report_type": "Periodic",
            "filing_abbrev": "K",
            "filing_desc": "July Periodic",
            "r_amend": "N",
            "filing_cat_desc": "Itemized",
            "filing_sched_abbrev": "R",
            "filing_sched_desc": "Expense Allocation Among Candidates",
            "sched_date": "2026-06-15T00:00:00.000",
            "flng_ent_first_name": "Elena",
            "flng_ent_last_name": "Morales",
            "org_amt": "19000.00",
            "trans_explntn": "Direct Mail",
            "r_itemized": "Y",
            "office_desc": "State Senator",
            "district": "13",
            "r_support_oppose": "O",
            "filing_trans_id": "400002",
        },
    ]

    if amend_january:
        # Amendment adds a $250 contribution on Schedule A!
        disclosures.append(
            {
                "filer_id": "10027",
                "cand_comm_name": "Friends of Elena Morales for Senate",
                "election_year": "2026",
                "election_type": "State/Local",
                "report_type": "Periodic",
                "county_desc": "Queens",
                "filing_abbrev": "J",
                "filing_desc": "January Periodic",
                "r_amend": "Y",
                "filing_cat_desc": "Itemized",
                "filing_sched_abbrev": "A",
                "filing_sched_desc": "Monetary Contributions Received From Ind. & Part.",
                "sched_date": "2025-12-20T00:00:00.000",
                "cntrbr_type_desc": "Individual",
                "flng_ent_first_name": "Sonia",
                "flng_ent_last_name": "Patel",
                "flng_ent_city": "Astoria",
                "flng_ent_state": "NY",
                "org_amt": "250.00",
                "r_itemized": "Y",
                "filing_trans_id": "300099",
            }
        )

    _write_csv(snapshot_dir / "filers.csv", FILER_HEADERS, filers)
    _write_csv(snapshot_dir / "disclosures.csv", DISC_HEADERS, disclosures)
    return snapshot_dir


def test_ny_nysboe_adapter_registered() -> None:
    assert NY_SOURCE_SYSTEM in list_adapters()
    adapter = get_adapter(NY_SOURCE_SYSTEM)
    assert isinstance(adapter, NyNysboeAdapter)
    assert adapter.source_system == "ny_nysboe"
    assert len(adapter.coverage_exclusions()) >= 3
    adapter.close()


def test_ny_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_ny_csv_schema("filers", empty).is_valid

    bad = tmp_path / "bad_disc.csv"
    bad.write_text("filer_id,org_amt\n100,10.00\n", encoding="utf-8")
    res = validate_ny_csv_schema("disclosures", bad)
    assert not res.is_valid
    assert any("filing_sched_abbrev" in e for e in res.errors)

    good_dir = _write_ny_snapshot(tmp_path / "good")
    res_f = validate_ny_csv_schema("filers", good_dir / "filers.csv")
    res_d = validate_ny_csv_schema("disclosures", good_dir / "disclosures.csv")
    assert res_f.is_valid and res_f.row_count == 3
    assert res_d.is_valid and res_d.row_count == 8


def test_ny_nysboe_end_to_end_reconciliation_amendment_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    # Release 1: original January Periodic (r_amend='N') + July Periodic IE report
    snap1 = _write_ny_snapshot(tmp_path / "ny_snap_1", amend_january=False)
    adapter1 = NyNysboeAdapter(local_dir_override=snap1)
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

    assert res1.source_system == "ny_nysboe"
    assert res1.status == "committed"
    assert res1.reports_ingested == 2

    # Terminated committee 99999 MUST NOT be in expected_filing_calendar
    cal_cids = {r.committee_ns_id for r in cal_rules}
    assert "ny_nysboe:committee:10027" in cal_cids
    assert "ny_nysboe:committee:175887" in cal_cids
    assert "ny_nysboe:committee:99999" not in cal_cids

    # Release 2: January Periodic amended (r_amend='Y') with +$250 contribution -> bitemporal supersession!
    snap2 = _write_ny_snapshot(tmp_path / "ny_snap_2", amend_january=True)
    adapter2 = NyNysboeAdapter(local_dir_override=snap2)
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

    summary = verify_reconciliation_invariants(db_conn, source_system="ny_nysboe")
    assert summary.our_bug_count == 0
    assert summary.total_published_versions == 3  # Jan N (superseded), Jan Y (active), Jul N (active)
    assert summary.total_active_versions == 2

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, superseded_at,
                   raised_cents, spent_cents, loans_cents, debts_cents,
                   unitemized_raised_cents, reconciliation_status
            FROM report_versions
            WHERE source_system = 'ny_nysboe'
            ORDER BY agency_filing_id;
            """
        )
        by_fid = {r["agency_filing_id"]: r for r in cur.fetchall()}

    v_orig = by_fid["10027:2026:SL:PERI:J:N"]
    v_amend = by_fid["10027:2026:SL:PERI:J:Y"]
    v_ie = by_fid["175887:2026:SL:PERI:K:N"]

    assert v_orig["logical_report_id"] == v_amend["logical_report_id"]
    assert v_orig["superseded_at"] is not None
    assert v_amend["superseded_at"] is None
    assert v_orig["raised_cents"] == 58165   # $500 + $81.65 (O/I/N excluded!)
    assert v_amend["raised_cents"] == 83165  # +$250 amendment!
    assert v_orig["unitemized_raised_cents"] == 8165
    assert v_orig["loans_cents"] == 100000
    assert v_orig["debts_cents"] == 250000
    assert v_orig["spent_cents"] == 20000
    assert v_ie["spent_cents"] == 1900000    # Schedule R NOT double-counted!
    assert v_amend["reconciliation_status"] == "matched"
    assert v_ie["reconciliation_status"] == "matched"

    # Schedule R Oppose subitem MUST appear in v_targeted_ies under odp_portal_ro!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'ny_nysboe';
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'ny_nysboe';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'ny_nysboe';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 1
    assert ie_rows[0]["targeted_candidate_name"] == "Elena Morales"
    assert ie_rows[0]["is_supported"] is False
    assert ie_rows[0]["amount_cents"] == 1900000

    # CRITICAL PRIVACY CHECK: zero street addresses leak into odp_portal_ro views!
    for forbidden in (
        "742 Secret Queens",
        "990 Private Broadway",
        "111 Hidden Donor",
        "222 Secret Employer",
        "333 Hidden Subitem",
        "55 Secret Vendor",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump


def test_ny_fast_tier_stub_parsing() -> None:
    stubs = parse_ny_recent_stubs(
        [
            {
                "filer_id": "10027",
                "cand_comm_name": "Friends of Elena Morales",
                "election_year": "2026",
                "election_type": "State/Local",
                "report_type": "General",
                "filing_abbrev": "E",
                "filing_desc": "11-Day Pre-General",
                "r_amend": "Y",
                "filing_sched_abbrev": "A",
                "org_amt": "425.50",
                "r_itemized": "Y",
                "sched_date": "2026-10-15T00:00:00.000",
                "filing_trans_id": "5551",
            }
        ]
    )
    assert len(stubs) == 1
    assert stubs[0].source_system == "ny_nysboe"
    assert stubs[0].is_amendment is True
    assert stubs[0].raised_cents == 42550
    assert stubs[0].report_family == "pre_election"

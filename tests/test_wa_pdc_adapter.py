"""Unit and Postgres integration tests for the Washington PDC (`wa_pdc`) StateAdapter."""

from __future__ import annotations

import json
from pathlib import Path

import psycopg

from adapters import get_adapter, list_adapters
from adapters.wa_pdc import WA_SOURCE_SYSTEM, WaPdcAdapter
from adapters.wa_pdc.parser import build_wa_report_bundle_from_row, parse_wa_recent_stub
from adapters.wa_pdc.schemas import validate_wa_json_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _write_sample_wa_snapshot(snapshot_dir: Path) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "committee_id": "41001",
            "filer_id": "CASC-101",
            "filer_name": "Friends of Maya Chen",
            "election_year": "2026",
            "filer_type": "CA",
            "office": "State Senator",
            "jurisdiction": "Leg District 43 - Senate",
            "party": "Democratic",
            "committee_address": "742 Evergreen Terrace Apt 3B",
            "committee_city": "Seattle",
            "committee_state": "Washington",
            "committee_zip": "98101",
            "receipt_date": "2026-01-12T00:00:00.000",
            "url": {"url": "https://my.pdc.wa.gov/registration/public/-/#/public/registration/99001"},
        },
        {
            "committee_id": "42002",
            "filer_id": "PUGT-202",
            "filer_name": "Puget Sound Civic Action PAC",
            "election_year": "2026",
            "filer_type": "CO",
            "committee_category": "Independent Expenditure",
            "jurisdiction": "Statewide",
            "committee_address": "900 Secret Home Ave",
            "committee_city": "Tacoma",
            "committee_state": "WA",
            "committee_zip": "98402",
            "receipt_date": "2026-02-01T00:00:00.000",
            "url": {"url": "https://my.pdc.wa.gov/registration/public/-/#/public/registration/99002"},
        },
    ]

    # 1. C3 Deposit Notice (covered by C4 below)
    c3_meta = json.dumps(
        {
            "sums": {
                "itemized_contributions": {"amount": 500.00},
                "small": {"amount": 50.00},
                "personal": {"amount": 0},
                "anonymous": {"amount": 0},
                "loans": {"amount": 0},
                "misc_auction": {"amount": 0},
            }
        }
    )
    # 2. Original C4 (superseded by 110400020; Socrata drops lines for superseded reports)
    c4_orig_meta = json.dumps(
        {
            "sums": {
                "receipts": {
                    "cash_receipts": {"amount": 550.00},
                    "inkind_receipts": {"amount": 0},
                    "total_receipts": {"amount": 550.00},
                },
                "expenditures": {
                    "cash_expenditures": {"amount": 200.00, "count": 1},
                    "credit_expenditures": {"amount": 0, "count": 0},
                    "inkind_expenditures": {"amount": 0, "count": 0},
                    "total_expenditures": {"amount": 200.00},
                },
                "cash_summary": {
                    "cash_on_hand": {"amount": 350.00},
                    "liabilities": {"amount": 0},
                },
            }
        }
    )
    # 3. Amended C4 replacing 110400010 (with B.1 in-kind + L.2 excluded offset + exact expenditures)
    c4_amend_meta = json.dumps(
        {
            "sums": {
                "receipts": {
                    "cash_receipts": {"amount": 550.00},
                    "inkind_receipts": {"amount": 125.00},
                    "total_receipts": {"amount": 675.00},
                },
                "expenditures": {
                    "cash_expenditures": {"amount": 300.00, "count": 1},
                    "credit_expenditures": {"amount": 0, "count": 0},
                    "inkind_expenditures": {"amount": 125.00, "count": 1},
                    "total_expenditures": {"amount": 425.00},
                },
                "cash_summary": {
                    "cash_on_hand": {"amount": 250.00},
                    "liabilities": {"amount": 0},
                },
            }
        }
    )
    # 4. Active C4 with Line 11.1 credit_expenditures offset + omitted D-PYMT debt payment test
    c4_credit_meta = json.dumps(
        {
            "sums": {
                "receipts": {
                    "cash_receipts": {"amount": 0},
                    "inkind_receipts": {"amount": 0},
                    "total_receipts": {"amount": 0},
                },
                "expenditures": {
                    "cash_expenditures": {"amount": 100.00, "count": 1},
                    "credit_expenditures": {"amount": 75.00, "count": 1},
                    "inkind_expenditures": {"amount": 0, "count": 0},
                    "total_expenditures": {"amount": 100.00},
                },
                "cash_summary": {"cash_on_hand": {"amount": 500.00}, "liabilities": {"amount": 75.00}},
            }
        }
    )
    c4_dpymt_meta = json.dumps(
        {
            "sums": {
                "receipts": {
                    "cash_receipts": {"amount": 0},
                    "inkind_receipts": {"amount": 0},
                    "total_receipts": {"amount": 0},
                },
                "expenditures": {
                    "cash_expenditures": {"amount": 900.00, "count": 2},
                    "credit_expenditures": {"amount": 0, "count": 0},
                    "inkind_expenditures": {"amount": 0, "count": 0},
                    "total_expenditures": {"amount": 900.00},
                },
                "cash_summary": {"cash_on_hand": {"amount": 100.00}, "liabilities": {"amount": 0}},
            }
        }
    )

    reports = [
        {
            "report_number": "110400001",
            "origin": "C3",
            "committee_id": "41001",
            "filer_id": "CASC-101",
            "filer_name": "Friends of Maya Chen",
            "type": "CA",
            "election_year": "2026",
            "receipt_date": "2026-07-10T00:00:00.000",
            "report_from": "2026-07-10T00:00:00.000",
            "report_through": "2026-07-10T00:00:00.000",
            "metadata": c3_meta,
            "url": {"url": "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110400001"},
        },
        {
            "report_number": "110400010",
            "origin": "C4",
            "amended_by_report": "110400020",
            "committee_id": "41001",
            "filer_id": "CASC-101",
            "filer_name": "Friends of Maya Chen",
            "type": "CA",
            "election_year": "2026",
            "receipt_date": "2026-08-05T00:00:00.000",
            "report_from": "2026-07-01T00:00:00.000",
            "report_through": "2026-07-31T00:00:00.000",
            "metadata": c4_orig_meta,
            "url": {"url": "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110400010"},
        },
        {
            "report_number": "110400020",
            "origin": "C4",
            "amends_report": "110400010",
            "committee_id": "41001",
            "filer_id": "CASC-101",
            "filer_name": "Friends of Maya Chen",
            "type": "CA",
            "election_year": "2026",
            "receipt_date": "2026-08-12T00:00:00.000",
            "report_from": "2026-07-01T00:00:00.000",
            "report_through": "2026-07-31T00:00:00.000",
            "metadata": c4_amend_meta,
            "url": {"url": "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110400020"},
        },
        {
            "report_number": "110400030",
            "origin": "C4",
            "committee_id": "42002",
            "filer_id": "PUGT-202",
            "filer_name": "Puget Sound Civic Action PAC",
            "type": "CO",
            "election_year": "2026",
            "receipt_date": "2026-09-10T00:00:00.000",
            "report_from": "2026-08-01T00:00:00.000",
            "report_through": "2026-08-31T00:00:00.000",
            "metadata": c4_credit_meta,
            "url": {"url": "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110400030"},
        },
        {
            "report_number": "110400040",
            "origin": "C4",
            "committee_id": "42002",
            "filer_id": "PUGT-202",
            "filer_name": "Puget Sound Civic Action PAC",
            "type": "CO",
            "election_year": "2026",
            "receipt_date": "2026-10-10T00:00:00.000",
            "report_from": "2026-09-01T00:00:00.000",
            "report_through": "2026-09-30T00:00:00.000",
            "metadata": c4_dpymt_meta,
            "url": {"url": "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110400040"},
        },
        {
            "report_number": "14999",
            "origin": "C6",
            "committee_id": "42002",
            "filer_id": "PUGT-202",
            "filer_name": "Puget Sound Civic Action PAC",
            "type": "CO",
            "election_year": "2026",
            "receipt_date": "2026-10-20T00:00:00.000",
            "url": {"url": "https://my.pdc.wa.gov/c6/public/-/#/public/report/14999"},
        },
    ]

    contribs = [
        # C3 itemized + small contributions = $550.00 exact
        {
            "id": "c-1",
            "report_number": "110400001",
            "origin": "C3",
            "amount": "500.00",
            "cash_or_in_kind": "Cash",
            "receipt_date": "2026-07-08T00:00:00.000",
            "contributor_name": "Jordan Patel",
            "contributor_address": "111 Private Rd",
            "contributor_city": "Seattle",
            "contributor_state": "WA",
            "contributor_zip": "98109",
            "contributor_employer_name": "Cascadia Health",
            "contributor_occupation": "Nurse",
            "code": "Individual",
        },
        {
            "id": "c-2",
            "report_number": "110400001",
            "origin": "C3",
            "amount": "50.00",
            "cash_or_in_kind": "Cash",
            "receipt_date": "2026-07-09T00:00:00.000",
            "contributor_name": "SMALL CONTRIBUTIONS",
            "code": "Other",
        },
        # C4 amended B.1 in-kind receipt ($125.00) + L.2 loan-repayment offset (excluded)
        {
            "id": "c-3",
            "report_number": "110400020",
            "origin": "B.1",
            "amount": "125.00",
            "cash_or_in_kind": "In-kind",
            "receipt_date": "2026-07-15T00:00:00.000",
            "contributor_name": "Rainier Print Co",
            "contributor_city": "Seattle",
            "contributor_state": "WA",
            "contributor_zip": "98104",
            "description": "Flyer printing",
        },
        {
            "id": "c-4",
            "report_number": "110400020",
            "origin": "L.2",
            "amount": "-100.00",
            "cash_or_in_kind": "Cash",
            "receipt_date": "2026-07-20T00:00:00.000",
            "contributor_name": "Loan Repayment Offset",
        },
    ]

    expend = [
        # C4 amended: $300 cash + $125 in-kind = $425 exact; plus L.2 excluded offset
        {
            "id": "e-1",
            "report_number": "110400020",
            "origin": "A/GT50",
            "amount": "300.00",
            "expenditure_date": "2026-07-18T00:00:00.000",
            "recipient_name": "Emerald Media LLC",
            "recipient_address": "222 Hidden Alley",
            "recipient_city": "Bellevue",
            "recipient_state": "WA",
            "recipient_zip": "98004",
            "description": "Digital ads",
        },
        {
            "id": "e-2",
            "report_number": "110400020",
            "origin": "B.1",
            "amount": "125.00",
            "expenditure_date": "2026-07-15T00:00:00.000",
            "recipient_name": "Rainier Print Co",
            "recipient_city": "Seattle",
            "recipient_state": "WA",
            "description": "In-kind flyers",
        },
        {
            "id": "e-3",
            "report_number": "110400020",
            "origin": "L.2",
            "amount": "-100.00",
            "expenditure_date": "2026-07-20T00:00:00.000",
            "recipient_name": "Loan Repayment Offset",
        },
        # C4 110400030: $100 cash + $75 Line 11.1 credit expenditure in tijg-9zyp -> offset exactly -$75
        {
            "id": "e-4",
            "report_number": "110400030",
            "origin": "A/GT50",
            "amount": "100.00",
            "expenditure_date": "2026-08-10T00:00:00.000",
            "recipient_name": "Sound Printing",
            "recipient_city": "Tacoma",
            "recipient_state": "WA",
        },
        {
            "id": "e-5",
            "report_number": "110400030",
            "origin": "A/GT50",
            "amount": "75.00",
            "expenditure_date": "2026-08-12T00:00:00.000",
            "recipient_name": "Credit Order Vendor",
            "recipient_city": "Tacoma",
            "recipient_state": "WA",
        },
        # C4 110400040: cash_exp_cnt=2 ($900), tijg-9zyp has only 1 A/GT50 ($400) because $500 is D-PYMT
        {
            "id": "e-6",
            "report_number": "110400040",
            "origin": "A/GT50",
            "amount": "400.00",
            "expenditure_date": "2026-09-12T00:00:00.000",
            "recipient_name": "Cascadia Consulting",
            "recipient_city": "Seattle",
            "recipient_state": "WA",
        },
    ]

    ies = [
        {
            "id": "26999.expn",
            "report_number": "14999",
            "origin": "C6.2 - Itemized Expenditures",
            "sponsor_id": "2147",
            "sponsor_name": "Puget Sound Civic Action PAC",
            "report_type": "Independent Expenditure Ad",
            "report_date": "2026-10-20T00:00:00.000",
            "election_year": "2026",
            "total_this_report": "2500.00",
            "expenditure_amount": "2500.00",
            "expenditure_description": "District 43 mailer supporting Maya Chen",
            "date_expense_obligated": "2026-10-18T00:00:00.000",
            "vendor_name": "Northwest Mailhouse",
            "vendor_address": "555 Vendor Way",
            "vendor_city": "Spokane",
            "vendor_state": "WA",
            "vendor_zipcode": "99201",
        },
        {
            "id": "37999.entity",
            "report_number": "14999",
            "origin": "C6.3 - Identified Entities",
            "sponsor_id": "2147",
            "sponsor_name": "Puget Sound Civic Action PAC",
            "report_type": "Independent Expenditure Ad",
            "report_date": "2026-10-20T00:00:00.000",
            "election_year": "2026",
            "total_this_report": "2500.00",
            "candidate_committee_id": "41001",
            "candidate_name": "Maya Chen",
            "candidate_office": "State Senator",
            "portion_of_amount": "2500.00",
            "for_or_against": "For",
        },
    ]

    for fname, data in (
        ("committees.json", committees),
        ("reports.json", reports),
        ("contribs.json", contribs),
        ("expend.json", expend),
        ("ies.json", ies),
    ):
        (snapshot_dir / fname).write_text(json.dumps(data), encoding="utf-8")

    return snapshot_dir


def test_wa_pdc_adapter_registered() -> None:
    assert WA_SOURCE_SYSTEM in list_adapters()
    adapter = get_adapter(WA_SOURCE_SYSTEM)
    assert isinstance(adapter, WaPdcAdapter)
    assert adapter.source_system == "wa_pdc"
    assert len(adapter.coverage_exclusions()) >= 3
    adapter.close()


def test_wa_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_json = tmp_path / "reports.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    res_bad = validate_wa_json_schema("reports", bad_json)
    assert not res_bad.is_valid

    missing_cols = tmp_path / "contribs.json"
    missing_cols.write_text(json.dumps([{"id": "1", "amount": "10.00"}]), encoding="utf-8")
    res_missing = validate_wa_json_schema("contribs", missing_cols)
    assert not res_missing.is_valid
    assert any("report_number" in err for err in res_missing.errors)

    good = tmp_path / "good_contribs.json"
    good.write_text(
        json.dumps([{"id": "1", "report_number": "110", "origin": "C3", "amount": "10.00"}]),
        encoding="utf-8",
    )
    res_good = validate_wa_json_schema("contribs", good)
    assert res_good.is_valid
    assert res_good.row_count == 1


def test_wa_pdc_end_to_end_reconciliation_lineage_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap_dir = _write_sample_wa_snapshot(tmp_path / "wa_snap")
    adapter = WaPdcAdapter(local_dir_override=snap_dir)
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

    assert result.source_system == "wa_pdc"
    assert result.status == "committed"
    assert result.reports_ingested == 6
    assert result.covered_notices_marked == 1  # C3 110400001 covered by C4 110400020!

    # Zero our_bug across all 6 versions (active + superseded)
    summary = verify_reconciliation_invariants(db_conn, source_system="wa_pdc")
    assert summary.our_bug_count == 0, f"Unexpected our_bug: {summary.our_bug_version_ids}"
    assert summary.total_published_versions == 6
    assert summary.total_active_versions == 5  # 110400010 superseded by 110400020

    # Verify amendment lineage supersession & notice coverage in DB
    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, superseded_at,
                   raised_cents, spent_cents, reconciliation_status, reconciliation_gap_class
            FROM report_versions
            WHERE source_system = 'wa_pdc'
            ORDER BY agency_filing_id;
            """
        )
        by_fid = {row["agency_filing_id"]: row for row in cur.fetchall()}

    assert by_fid["110400010"]["logical_report_id"] == by_fid["110400020"]["logical_report_id"]
    assert by_fid["110400010"]["superseded_at"] is not None
    assert by_fid["110400020"]["superseded_at"] is None
    assert by_fid["110400020"]["version_status"] == "full_replacement"
    assert by_fid["110400020"]["raised_cents"] == 67500
    assert by_fid["110400020"]["spent_cents"] == 42500
    assert by_fid["110400001"]["reconciliation_status"] == "matched"
    assert by_fid["14999"]["reconciliation_status"] == "matched"

    # Verify Notice Coverage Rule linked C3 110400001 to C4 logical report
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT covered_by_report_id FROM logical_reports WHERE logical_report_id = 'wa_pdc:logical:110400001';"
        )
        cov = cur.fetchone()
    assert cov is not None and cov["covered_by_report_id"] == "wa_pdc:logical:110400010"

    # Verify C6 targeted IE appears in allowlisted v_targeted_ies under odp_portal_ro
    with portal_conn.cursor() as cur:
        cur.execute(
            "SELECT targeted_candidate_name, is_supported, amount_cents FROM v_targeted_ies WHERE source_system = 'wa_pdc';"
        )
        ie_rows = cur.fetchall()
    assert len(ie_rows) == 1
    assert ie_rows[0]["targeted_candidate_name"] == "Maya Chen"
    assert ie_rows[0]["is_supported"] is True
    assert ie_rows[0]["amount_cents"] == 250000

    # CRITICAL PRIVACY CHECK: zero street addresses leak into odp_portal_ro views or search_tsv!
    forbidden_streets = ("742 Evergreen", "900 Secret Home", "111 Private Rd", "222 Hidden Alley", "555 Vendor Way")
    with portal_conn.cursor() as cur:
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'wa_pdc';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines WHERE source_system = 'wa_pdc';")
        line_dump = json.dumps(cur.fetchall(), default=str)
    for street in forbidden_streets:
        assert street not in comm_dump
        assert street not in line_dump


def test_wa_reconciliation_still_catches_real_parser_bug() -> None:
    """Negative guard: if B.1 in-kind or expenditure sum is genuinely wrong, our_bug MUST fire."""
    broken_row = {
        "report_number": "110499999",
        "origin": "C4",
        "committee_id": "41001",
        "filer_id": "CASC-101",
        "filer_name": "Test Committee",
        "election_year": "2026",
        "receipt_date": "2026-10-10T00:00:00.000",
        "report_from": "2026-09-01T00:00:00.000",
        "report_through": "2026-09-30T00:00:00.000",
        "metadata": json.dumps(
            {
                "sums": {
                    "receipts": {
                        "cash_receipts": {"amount": 100.00},
                        "inkind_receipts": {"amount": 50.00},
                        "total_receipts": {"amount": 150.00},
                    },
                    "expenditures": {
                        "cash_expenditures": {"amount": 500.00, "count": 1},
                        "credit_expenditures": {"amount": 0, "count": 0},
                        "inkind_expenditures": {"amount": 0, "count": 0},
                        "total_expenditures": {"amount": 500.00},
                    },
                }
            }
        ),
    }
    # Supply 1 A/GT50 row of only $300 (matches count=1, credit=0, so NOT D-PYMT and NOT credit offset!)
    bundle, q_reason = build_wa_report_bundle_from_row(
        broken_row,
        contrib_rows=[],  # Missing $50 B.1 in-kind -> wa_c3_cash_deposits guard MUST NOT fire!
        expend_rows=[{"id": "e1", "origin": "A/GT50", "amount": "300.00", "recipient_name": "Vendor"}],
        tier="verified",
    )
    assert q_reason is None
    assert bundle is not None
    assert "wa_c3_cash_deposits" not in bundle.version.excluded_schedules
    assert "wa_debt_payments_omitted_by_socrata" not in bundle.version.excluded_schedules
    rec = reconcile_report(bundle.version, bundle.lines, logical_report=bundle.logical_report)
    assert rec.reconciliation_gap_class == "our_bug"


def test_wa_fast_tier_stub_parsing() -> None:
    stub = parse_wa_recent_stub(
        {
            "report_number": "110455555",
            "origin": "C4",
            "amends_report": "110444444",
            "committee_id": "41001",
            "filer_id": "CASC-101",
            "filer_name": "Friends of Maya Chen",
            "election_year": "2026",
            "receipt_date": "2026-11-10T00:00:00.000",
            "report_from": "2026-10-01T00:00:00.000",
            "report_through": "2026-10-31T00:00:00.000",
            "metadata": json.dumps(
                {
                    "sums": {
                        "receipts": {"total_receipts": {"amount": 1234.56}},
                        "expenditures": {"total_expenditures": {"amount": 789.01}},
                    }
                }
            ),
        }
    )
    assert stub is not None
    assert stub.agency_filing_id == "110455555"
    assert stub.previous_agency_filing_id == "110444444"
    assert stub.is_amendment is True
    assert stub.raised_cents == 123456
    assert stub.spent_cents == 78901


def test_wa_userdata_superseded_chain_110404964_to_110404965(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    """
    Verify superseded-line-item recovery via PDC /public/service/reports/{id}/userdata on the real
    WA amendment chain 110404964 -> 110404965 (+$0.10 misc receipt; cash on hand $1,495.65 -> $1,495.75).
    """
    snap_dir = tmp_path / "wa_chain_110404964"
    snap_dir.mkdir(parents=True, exist_ok=True)

    meta_110404964 = {
        "sums": {
            "receipts": {
                "previous_receipts": {"line_item": 1, "amount": 2060.65, "date": "2026-11-30", "count": None},
                "cash_receipts": {"line_item": 2, "amount": 0, "date": "2026-11-30", "count": 0},
                "inkind_receipts": {"line_item": 3, "amount": 0, "date": "2026-11-30", "count": 0},
                "total_receipts": {"line_item": 4, "amount": 0, "date": "2026-11-30", "count": None},
            },
            "expenditures": {
                "previous_expenditures": {"line_item": 10, "amount": 510, "date": "2026-11-30", "count": None},
                "cash_expenditures": {"line_item": 11, "amount": 55, "date": "2026-11-30", "count": 0},
                "credit_expenditures": {"line_item": "11.1", "amount": 0, "date": "2026-11-30", "count": 0},
                "inkind_expenditures": {"line_item": 12, "amount": 0, "date": "2026-11-30", "count": 0},
                "total_expenditures": {"line_item": 13, "amount": 55, "date": "2026-11-30", "count": None},
            },
            "cash_summary": {
                "cash_on_hand": {"line_item": 18, "amount": 1495.65, "date": "2026-11-30", "count": None},
                "liabilities": {"line_item": 19, "amount": 0, "date": "2026-11-30", "count": None},
                "balance": {"line_item": 20, "amount": 1495.65, "date": "2026-11-30", "count": None},
            },
        }
    }
    meta_110404965 = {
        "sums": {
            "receipts": {
                "previous_receipts": {"line_item": 1, "amount": 2060.65, "date": "2026-11-30", "count": None},
                "cash_receipts": {"line_item": 2, "amount": 0.1, "date": "2026-11-30", "count": 1},
                "inkind_receipts": {"line_item": 3, "amount": 0, "date": "2026-11-30", "count": 0},
                "total_receipts": {"line_item": 4, "amount": 0.1, "date": "2026-11-30", "count": None},
            },
            "expenditures": {
                "previous_expenditures": {"line_item": 10, "amount": 510, "date": "2026-11-30", "count": None},
                "cash_expenditures": {"line_item": 11, "amount": 55, "date": "2026-11-30", "count": 0},
                "credit_expenditures": {"line_item": "11.1", "amount": 0, "date": "2026-11-30", "count": 0},
                "inkind_expenditures": {"line_item": 12, "amount": 0, "date": "2026-11-30", "count": 0},
                "total_expenditures": {"line_item": 13, "amount": 55, "date": "2026-11-30", "count": None},
            },
            "cash_summary": {
                "cash_on_hand": {"line_item": 18, "amount": 1495.75, "date": "2026-11-30", "count": None},
                "liabilities": {"line_item": 19, "amount": 0, "date": "2026-11-30", "count": None},
                "balance": {"line_item": 20, "amount": 1495.75, "date": "2026-11-30", "count": None},
            },
        }
    }

    committees = [
        {
            "committee_id": "41284",
            "filer_id": "TANKD  266",
            "filer_name": 'Donnell "Tank" Tanksley',
            "election_year": "2027",
            "filer_type": "CA",
            "reporting_option": "full",
            "office": "COUNTY SHERIFF",
            "jurisdiction": "WHATCOM CO",
            "committee_address": "888 Private Sheriff Ln",
            "committee_city": "Bellingham",
            "committee_state": "WA",
            "committee_zip": "98228",
            "receipt_date": "2026-06-01T00:00:00.000",
        },
        {
            "committee_id": "49999",
            "filer_id": "MINI-999",
            "filer_name": "Mini Reporting Candidate",
            "election_year": "2027",
            "filer_type": "CA",
            "reporting_option": "mini",
            "committee_city": "Olympia",
            "committee_state": "WA",
        },
    ]
    reports = [
        {
            "report_number": "110404964",
            "amended_by_report": "110404965",
            "origin": "C4",
            "committee_id": "41284",
            "filer_id": "TANKD  266",
            "election_year": "2027",
            "type": "Candidate",
            "filer_name": 'Donnell "Tank" Tanksley',
            "receipt_date": "2026-12-06T18:54:24.000",
            "report_from": "2026-11-01T00:00:00.000",
            "report_through": "2026-11-30T00:00:00.000",
            "metadata": json.dumps(meta_110404964),
        },
        {
            "report_number": "110404965",
            "amends_report": "110404964",
            "origin": "C4",
            "committee_id": "41284",
            "filer_id": "TANKD  266",
            "election_year": "2027",
            "type": "Candidate",
            "filer_name": 'Donnell "Tank" Tanksley',
            "receipt_date": "2026-12-06T18:55:52.000",
            "report_from": "2026-11-01T00:00:00.000",
            "report_through": "2026-11-30T00:00:00.000",
            "metadata": json.dumps(meta_110404965),
        },
    ]
    # Simulate Socrata tijg-9zyp removing 110404964 rows once amended, keeping only active 110404965's row
    expend = [
        {
            "id": "22000001",
            "report_number": "110404965",
            "origin": "A/GT50",
            "amount": "55.00",
            "expenditure_date": "2026-11-01T00:00:00.000",
            "recipient_name": "EXPENSES OF $200.00 OR LESS",
        }
    ]
    userdata = {
        "110404964": {
            "version": "1.1",
            "metadata": meta_110404964,
            "categorylist": [],
            "user_data": {
                "report_type": "c4",
                "period_start": "2026-11-01",
                "period_end": "2026-11-30",
                "contacts": [
                    {
                        "contact_key": "7591446",
                        "name": 'Donnell "Tank" Tanksley',
                        "address": "777 Hidden Userdata Rd",
                        "city": "Bellingham",
                        "state": "WA",
                    }
                ],
                "expenses": [],
                "contributions_inkind": None,
                "misc_receipts": None,
                "sums": {
                    "previous_receipts": {"amount": 2060.65},
                    "previous_expenditures": {"amount": 510},
                    "non_itemized_cash_expenses": {"date": "2026-11-01", "count": 1, "amount": 55},
                    "non_itemized_credit_expenses": {"date": None, "count": 0, "amount": 0},
                },
            },
        },
        "110404965": {
            "version": "1.1",
            "metadata": meta_110404965,
            "categorylist": [],
            "user_data": {
                "report_type": "c4",
                "period_start": "2026-11-01",
                "period_end": "2026-11-30",
                "contacts": [],
                "expenses": [],
                "contributions_inkind": None,
                "misc_receipts": [{"date": "2026-11-30", "amount": 0.1}],
                "sums": {
                    "previous_receipts": {"amount": 2060.65},
                    "previous_expenditures": {"amount": 510},
                    "non_itemized_cash_expenses": {"date": "2026-11-01", "count": 1, "amount": 55},
                    "non_itemized_credit_expenses": {"date": None, "count": 0, "amount": 0},
                },
            },
        },
    }

    for fname, data in (
        ("committees.json", committees),
        ("reports.json", reports),
        ("contribs.json", []),
        ("expend.json", expend),
        ("ies.json", []),
        ("loans.json", []),
        ("userdata.json", userdata),
    ):
        (snap_dir / fname).write_text(json.dumps(data), encoding="utf-8")

    adapter = WaPdcAdapter(local_dir_override=snap_dir)
    try:
        result = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2027,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
        cal_rules = adapter.expected_filing_calendar(2027)
    finally:
        adapter.close()

    assert result.status == "committed"
    assert result.reports_ingested == 2

    # Mini-reporting committee 49999 MUST be excluded from expected filing calendar
    cal_committees = {rule.committee_ns_id for rule in cal_rules}
    assert "wa_pdc:committee:41284" in cal_committees
    assert "wa_pdc:committee:49999" not in cal_committees

    summary = verify_reconciliation_invariants(db_conn, source_system="wa_pdc")
    assert summary.our_bug_count == 0

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, superseded_at,
                   raised_cents, spent_cents, cash_on_hand_cents,
                   reconciliation_status, excluded_schedules
            FROM report_versions
            WHERE agency_filing_id IN ('110404964', '110404965')
            ORDER BY agency_filing_id;
            """
        )
        rows = {r["agency_filing_id"]: r for r in cur.fetchall()}

    v_old = rows["110404964"]
    v_new = rows["110404965"]
    assert v_old["logical_report_id"] == v_new["logical_report_id"]
    assert v_old["superseded_at"] is not None
    assert v_new["superseded_at"] is None
    assert v_old["raised_cents"] == 0
    assert v_new["raised_cents"] == 10  # +$0.10 receipt
    assert v_old["spent_cents"] == 5500
    assert v_new["spent_cents"] == 5500
    assert v_old["cash_on_hand_cents"] == 149565  # $1,495.65
    assert v_new["cash_on_hand_cents"] == 149575  # $1,495.75
    assert "wa_superseded_lines_omitted_by_socrata" not in (v_old["excluded_schedules"] or [])
    assert v_old["reconciliation_status"] == "matched"

    # Both versions MUST have restored line items in v_allowlisted_lines_all for amendment diffs!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT rv.agency_filing_id, l.tx_code, l.amount_cents, l.direction, l.tx_date
            FROM v_allowlisted_lines_all l
            JOIN v_report_versions_history rv ON rv.version_id = l.version_id
            WHERE rv.agency_filing_id IN ('110404964', '110404965')
            ORDER BY rv.agency_filing_id, l.tx_code;
            """
        )
        diff_lines = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'wa_pdc';")
        comm_dump = json.dumps(cur.fetchall(), default=str)

    old_lines = [ln for ln in diff_lines if ln["agency_filing_id"] == "110404964"]
    new_lines = [ln for ln in diff_lines if ln["agency_filing_id"] == "110404965"]
    assert len(old_lines) == 1 and old_lines[0]["amount_cents"] == 5500
    assert len(new_lines) == 2
    assert any(ln["tx_code"] == "C3-DEP" and ln["amount_cents"] == 10 for ln in new_lines)
    assert "888 Private Sheriff" not in comm_dump
    assert "777 Hidden Userdata" not in comm_dump


def test_wa_loans_d2ig_r3q4_and_creditor_key_userdata() -> None:
    """Verify d2ig-r3q4 C-3 cash loans, C-3 personal_funds dedup, and C-4 creditor_key/D-PYMT userdata."""
    c3_row = {
        "report_number": "110403315",
        "origin": "C3",
        "committee_id": "41001",
        "filer_id": "CASC-101",
        "filer_name": "Friends of Maya Chen",
        "election_year": "2026",
        "receipt_date": "2026-11-13T00:00:00.000",
        "report_from": "2026-03-02T00:00:00.000",
        "report_through": "2026-03-02T00:00:00.000",
        "metadata": json.dumps(
            {
                "sums": {
                    "itemized_contributions": {"amount": 0},
                    "small": {"amount": 0},
                    "personal": {"amount": 55000},
                    "anonymous": {"amount": 0},
                    "loans": {"amount": 5000},
                    "misc_auction": {"amount": 0},
                }
            }
        ),
    }
    # 1. Socrata kv7h-kjye + d2ig-r3q4 cash loan -> exact $60,000 match!
    bundle_c3, q1 = build_wa_report_bundle_from_row(
        c3_row,
        contrib_rows=[
            {
                "id": "c-pers",
                "report_number": "110403315",
                "origin": "C3",
                "amount": "55000.00",
                "cash_or_in_kind": "Cash",
                "contributor_name": "Maya Chen",
            }
        ],
        loan_rows=[
            {
                "id": "21838357",
                "report_number": "110403315",
                "origin": "L.1",
                "transaction_type": "Received",
                "cash_or_in_kind": "Cash",
                "carry_forward_loan": "No",
                "amount": "5000.00",
                "lenders_name": "Maya Chen",
                "lenders_address": "123 Secret Lender Ln",
            }
        ],
        tier="verified",
    )
    assert q1 is None and bundle_c3 is not None
    rec_c3 = reconcile_report(bundle_c3.version, bundle_c3.lines, logical_report=bundle_c3.logical_report)
    assert rec_c3.reconciliation_status == "matched"
    assert rec_c3.reconciliation_gap_class == "none"

    # 2. Userdata C3 with personal_funds=True in misc AND sums.personal=55000 must NOT double-count!
    ud_c3 = {
        "user_data": {
            "report_type": "c3",
            "period_start": "2026-03-02",
            "contacts": [{"contact_key": "7610522", "name": "Maya Chen"}],
            "contributions": [],
            "misc": [{"date": "2026-03-02", "amount": 55000, "contact_key": "7610522", "personal_funds": True}],
            "loans": [{"date": "2026-03-02", "amount": 5000, "contact_key": "7610522"}],
            "sums": {"small": {"amount": None}, "personal": {"amount": 55000}, "anonymous": {"amount": None}},
        }
    }
    bundle_c3_ud, q2 = build_wa_report_bundle_from_row(c3_row, userdata_payload=ud_c3, tier="verified")
    assert q2 is None and bundle_c3_ud is not None
    rec_c3_ud = reconcile_report(
        bundle_c3_ud.version, bundle_c3_ud.lines, logical_report=bundle_c3_ud.logical_report
    )
    assert rec_c3_ud.reconciliation_status == "matched"
    assert rec_c3_ud.itemized_raised_sum_cents == 6000000

    # 3. Userdata C4 with creditor_key credit expense + D-PYMT debt payment reconciles EXACT!
    c4_row = {
        "report_number": "110382689",
        "origin": "C4",
        "committee_id": "40725",
        "filer_id": "KANGJ--354",
        "filer_name": "Julie Kang",
        "election_year": "2026",
        "receipt_date": "2026-08-21T00:00:00.000",
        "report_from": "2026-05-01T00:00:00.000",
        "report_through": "2026-05-31T00:00:00.000",
        "metadata": json.dumps(
            {
                "sums": {
                    "receipts": {"cash_receipts": {"amount": 0}, "inkind_receipts": {"amount": 0}, "total_receipts": {"amount": 0}},
                    "expenditures": {
                        "cash_expenditures": {"amount": 1500.00, "count": 2},
                        "credit_expenditures": {"amount": 2148.26, "count": 1},
                        "inkind_expenditures": {"amount": 0, "count": 0},
                        "total_expenditures": {"amount": 1500.00},
                    },
                    "cash_summary": {"cash_on_hand": {"amount": 10000}, "liabilities": {"amount": 2148.26}},
                }
            }
        ),
    }
    ud_c4 = {
        "user_data": {
            "report_type": "c4",
            "period_start": "2026-05-01",
            "period_end": "2026-05-31",
            "contacts": [
                {"contact_key": "1", "name": "Overnight Printing"},
                {"contact_key": "2", "name": "Argo Strategies"},
            ],
            "expenses": [
                {"date": "2026-05-11", "amount": 2148.26, "category": "L", "contact_key": "1", "creditor_key": 1},
                {"date": "2026-05-11", "amount": 1000.00, "category": "D-PYMT", "payment_category": "debt", "contact_key": "2"},
                {"date": "2026-05-15", "amount": 500.00, "category": "M", "contact_key": "2"},
            ],
            "sums": {"non_itemized_cash_expenses": {"amount": 0}},
        }
    }
    bundle_c4, q3 = build_wa_report_bundle_from_row(c4_row, userdata_payload=ud_c4, tier="verified")
    assert q3 is None and bundle_c4 is not None
    rec_c4 = reconcile_report(bundle_c4.version, bundle_c4.lines, logical_report=bundle_c4.logical_report)
    assert rec_c4.reconciliation_status == "matched"
    assert rec_c4.itemized_spent_sum_cents == 150000


def test_wa_calendar_uwe8_9un3_holiday_adjusted_due_dates() -> None:
    """Verify official PDC uwe8-9un3 weekend/holiday adjustments, Pacific Time UTC offset, and special-election filtering."""
    from datetime import date, datetime, timezone
    from adapters.wa_pdc.calendar import build_wa_expected_filing_calendar

    sample_uwe8_rows = [
        # Special-election row -> MUST be excluded from statewide calendar!
        {
            "report_type": "C4",
            "reporting_period_type": "TwentyOneDayPreElection",
            "start_date": "2025-12-01T00:00:00.000",
            "end_date": "2026-01-19T00:00:00.000",
            "due_date": "2026-01-20T00:00:00.000",
        },
        # April Monthly shifted from Sunday May 10 -> Monday May 11, 2026 (PDT = UTC-7 -> May 12 06:59:59Z)
        {
            "report_type": "C4",
            "reporting_period_type": "Monthly",
            "start_date": "2026-04-01T00:00:00.000",
            "end_date": "2026-04-30T00:00:00.000",
            "due_date": "2026-05-11T00:00:00.000",
        },
        # September Monthly shifted from Saturday Oct 10 -> Monday Oct 12, 2026
        {
            "report_type": "C4",
            "reporting_period_type": "Monthly",
            "start_date": "2026-09-01T00:00:00.000",
            "end_date": "2026-09-30T00:00:00.000",
            "due_date": "2026-10-12T00:00:00.000",
        },
        # Post-General due Dec 10, 2026 (PST = UTC-8 -> Dec 11 07:59:59Z)
        {
            "report_type": "C4",
            "reporting_period_type": "PostGeneral",
            "start_date": "2026-10-27T00:00:00.000",
            "end_date": "2026-11-30T00:00:00.000",
            "due_date": "2026-12-10T00:00:00.000",
        },
        # December Monthly shifted from Sunday Jan 10, 2027 -> Monday Jan 11, 2027
        {
            "report_type": "C4",
            "reporting_period_type": "Monthly",
            "start_date": "2026-12-01T00:00:00.000",
            "end_date": "2026-12-31T00:00:00.000",
            "due_date": "2027-01-11T00:00:00.000",
        },
        # Non-C4 row (L2 lobbyist) -> MUST be ignored
        {
            "report_type": "L2",
            "reporting_period_type": "Monthly",
            "start_date": "2026-04-01T00:00:00.000",
            "end_date": "2026-04-30T00:00:00.000",
            "due_date": "2026-05-15T00:00:00.000",
        },
    ]

    rules = build_wa_expected_filing_calendar(
        2026,
        active_committee_ns_ids=["wa_pdc:committee:41284"],
        calendar_rows=sample_uwe8_rows,
    )
    assert len(rules) == 4
    by_period = {(r.report_family, r.period_start): r for r in rules}
    assert ("monthly", date(2026, 4, 1)) in by_period
    assert by_period[("monthly", date(2026, 4, 1))].due_at == datetime(
        2026, 5, 12, 6, 59, 59, tzinfo=timezone.utc
    )
    assert ("monthly", date(2026, 9, 1)) in by_period
    assert "uwe8-9un3 due 2026-10-12" in (by_period[("monthly", date(2026, 9, 1))].source_note or "")
    assert ("post_election", date(2026, 10, 27)) in by_period
    assert by_period[("post_election", date(2026, 10, 27))].due_at == datetime(
        2026, 12, 11, 7, 59, 59, tzinfo=timezone.utc
    )
    assert ("monthly", date(2026, 12, 1)) in by_period
    assert "uwe8-9un3 due 2027-01-11" in (by_period[("monthly", date(2026, 12, 1))].source_note or "")

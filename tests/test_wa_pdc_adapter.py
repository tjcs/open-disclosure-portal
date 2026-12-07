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

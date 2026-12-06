"""Adversarial Gate 2 regression tests for real-data MA OCPF reconciliation & backfill bugs."""

from __future__ import annotations

from adapters.ma_ocpf.parser import parse_api_report_detail
from odp.reconciliation import reconcile_report
from tests.conftest import make_line, make_logical_report, make_report_version


def test_api_deposit_report_backfill_uses_merchant_provider_fee_total() -> None:
    """
    Regression test for real MA OCPF backfilled Deposit Report 60 (e.g. 1004387):
    api.ocpf.us/report/{id} returns `merchantProviderFeeTotal` instead of `expenditureTotal`.
    Without mapping merchantProviderFeeTotal -> spent_cents, 15 backfilled Deposit Reports
    in open_disclosure_portal classify as reconciliation_gap_class='our_bug'.
    """
    payload = {
        "reportId": 1004387,
        "cpfId": 15877,
        "guid": "56589101-f7e4-f011-a96d-000d3a1ad608",
        "reportTypeId": 60,
        "reportTypeDescription": "Deposit Report",
        "reportYear": 2026,
        "endDate": "1/1/2026",
        "dateFiledDisplay": "1/2/2026",
        "isAmendment": False,
        "isAmended": True,
        "receiptTotal": "$3,275.00",
        "receiptItemizedTotal": "$3,275.00",
        "receiptUnitemizedTotal": "$0.00",
        "merchantProviderFeeTotal": "$133.10",
        "receipts": [
            {
                "id": 1,
                "recordTypeId": 201,
                "amount": "$3,275.00",
                "name": "Donor",
                "firstName": "A",
                "date": "1/1/2026",
            }
        ],
        "merchantProviderFees": [
            {
                "id": 2,
                "recordTypeId": 319,
                "amount": "$133.10",
                "name": "Anedot",
                "description": "Processing Fee",
                "date": "1/1/2026",
            }
        ],
    }

    bundle = parse_api_report_detail(payload)
    assert bundle is not None
    assert bundle.version.spent_cents == 13310

    rec = reconcile_report(bundle.version, bundle.lines, logical_report=bundle.logical_report)
    assert rec.reconciliation_gap_class == "none"
    assert rec.reconciliation_status == "matched"


def test_credit_card_payoff_statement_not_falsely_flagged_filer_arithmetic() -> None:
    """
    Regression test for real MA OCPF Credit Card Reports (Report_Type_ID = 80, e.g. 1025328):
    Start_Balance > 0 with Payments_Made = Start_Balance, Receipts_Total = 0, Expenditures_Total = 0,
    and End_Balance = 0 is a valid credit-card payoff statement, not a filer_arithmetic error.
    """
    lr = make_logical_report(
        logical_id="cc-1025328",
        filer_id="15830",
        report_family="credit_card",
        agency_report_type_id="80",
        agency_report_type_desc="Credit Card Report",
    )
    rv = make_report_version(
        filing_id="1025328",
        logical_id="cc-1025328",
        beginning_balance_cents=9146,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=0,
        agency_itemized_raised_cents=None,
        agency_itemized_spent_cents=0,
    )

    rec = reconcile_report(rv, [], logical_report=lr)
    assert rec.reconciliation_gap_class == "none"
    assert rec.reconciliation_status == "matched"


def test_unrelated_inkind_schedule_does_not_mask_unexplained_receipts_gap() -> None:
    """
    Regression test for real MA OCPF Late Contribution Report 1049677:
    Cover reports $24,500.00 raised (itemized_total=$24,500.00), while parsed receipts sum to $18,500.00.
    An unrelated $829.25 inkind line (schedule='inkind') must not cause _classify_side(side='raised')
    to short-circuit to out_of_scope_schedule and hide the $6,000.00 receipts discrepancy.
    """
    lr = make_logical_report(
        logical_id="lc-1049677",
        filer_id="95527",
        report_family="late_notice",
        agency_report_type_id="61",
        agency_report_type_desc="Late Contribution Report",
        is_fast_notice=True,
    )
    rv = make_report_version(
        filing_id="1049677",
        logical_id="lc-1049677",
        beginning_balance_cents=None,
        raised_cents=2450000,
        spent_cents=0,
        cash_on_hand_cents=None,
        inkind_cents=82925,
        agency_itemized_raised_cents=2450000,
    )
    lines = [
        make_line(filing_id="1049677", item_id="R1", tx_code="201", amount_cents=1850000, direction="in"),
        make_line(
            filing_id="1049677",
            item_id="IK1",
            schedule="inkind",
            tx_code="403",
            amount_cents=82925,
            direction="info",
            is_excluded_from_cover=True,
        ),
    ]

    rec = reconcile_report(rv, lines, logical_report=lr)
    assert rec.reconciliation_gap_class != "out_of_scope_schedule"

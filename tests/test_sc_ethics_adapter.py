"""Unit and Postgres integration tests for South Carolina Ethics (`sc_ethics`) StateAdapter."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import psycopg

from adapters.base import BulkArchiveSpec
from adapters.sc_ethics import SC_SOURCE_SYSTEM, ScEthicsAdapter
from adapters.sc_ethics.calendar import build_sc_expected_filing_calendar
from adapters.sc_ethics.client import (
    SC_ETHICS_API_BASE,
    SC_MIN_REQUEST_INTERVAL_SECONDS,
    ScEthicsHttpClient,
    filter_sc_cycle_index,
)
from adapters.sc_ethics.parser import (
    classify_sc_report_family,
    official_committee_url,
    official_filing_url,
    parse_sc_cents,
    parse_sc_filing_period,
)
from adapters.sc_ethics.schemas import validate_sc_file_schema
from odp.ingestion import ingest_fast_tier_from_adapter, ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _make_overview(
    *,
    submitted_date: str = "December 07, 2026",
    cash: float = 0.0,
    inkind: float = 0.0,
    debt_setoff: float = 0.0,
    personal: float = 0.0,
    loans: float = 0.0,
    credits: float = 0.0,
    exp: float = 0.0,
    returned: float = 0.0,
    inkind_exp: float = 0.0,
    exp_total_override: float | None = None,
    start_cash: float = 0.0,
    end_cash: float | None = None,
    start_loans: float = 0.0,
    end_loans: float = 0.0,
    is_amendment: bool = False,
) -> dict[str, Any]:
    inc_total = round(cash + inkind + debt_setoff + personal + loans + credits, 2)
    exp_total = (
        round(exp_total_override, 2)
        if exp_total_override is not None
        else round(exp + returned + inkind_exp, 2)
    )
    computed_end = round(start_cash + inc_total - exp_total, 2) if end_cash is None else end_cash
    return {
        "reportSequenceNumber": 1,
        "submittedDate": submitted_date,
        "filingFeeAmount": 0.0,
        "filingFeePaymentMethod": "Personal Funds",
        "income": [
            {"type": "Cash Contributions", "filingPeriod": cash, "electionCycleTotal": cash},
            {"type": "In-kind Contributions", "filingPeriod": inkind, "electionCycleTotal": inkind},
            {"type": "Debt Setoff Funds", "filingPeriod": debt_setoff, "electionCycleTotal": debt_setoff},
            {"type": "Personal Contributions", "filingPeriod": personal, "electionCycleTotal": personal},
            {"type": "Loans", "filingPeriod": loans, "electionCycleTotal": loans},
            {"type": "Account Credits", "filingPeriod": credits, "electionCycleTotal": credits},
            {"type": "Total", "filingPeriod": inc_total, "electionCycleTotal": inc_total},
        ],
        "expenditures": [
            {"type": "Expenditures", "filingPeriod": exp, "electionCycleTotal": exp},
            {"type": "Returned Contributions", "filingPeriod": returned, "electionCycleTotal": returned},
            {"type": "In-Kind Expenditures", "filingPeriod": inkind_exp, "electionCycleTotal": inkind_exp},
            {"type": "Total", "filingPeriod": exp_total, "electionCycleTotal": exp_total},
        ],
        "totals": [
            {"totalType": "Campaign Funds", "startingBalance": start_cash, "endingBalance": computed_end},
            {"totalType": "Loans", "startingBalance": start_loans, "endingBalance": end_loans},
        ],
        "accountCreditTotal": credits,
        "isSystemCreated": False,
        "isAmendment": is_amendment,
    }


def _empty_loans() -> dict[str, Any]:
    return {
        "allLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
        "commercialLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
        "personalLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
    }


def _build_fixture_snapshot(snap_dir: Path) -> Path:
    """
    Create a realistic offline SC Ethics snapshot covering:
      1. 3-version amendment chain (Original 500101 -> Amend 1 500102 -> Amend 2 500103)
         + an unsubmitted future draft (500104, submittedDate='') that MUST be ignored!
         Includes Cash, In-Kind, Personal contributions, Account Credits, Expenditures,
         Returned Contributions, Personal Loan + Commercial Loan, and dirty street addresses.
      2. Overlapping calendar window within same campaign: Q3 & Pre-Election (General)
         7/1-10/14 + Q4 & Final 10/1-12/7 (with loan repayment cash delta in overview.expenditures.Total).
      3. Multi-campaign candidate: SAME candidateFilerId=44236 running in BOTH Primary (campaign 79514)
         and General (campaign 80139) with overlapping Q2/Pre-Primary periods.
    """
    snap_dir.mkdir(parents=True, exist_ok=True)

    # Chain 1: Original 500101 -> Amend 1 500102 -> Amend 2 500103 (+ unsubmitted draft 500104)
    versions_chain1 = [
        {"id": 500104, "name": "Amendment 3", "dateSubmitted": "0001-01-01T00:00:00", "status": False},
        {"id": 500103, "name": "Amendment 2", "dateSubmitted": "0001-01-01T00:00:00", "status": False},
        {"id": 500102, "name": "Amendment 1", "dateSubmitted": "0001-01-01T00:00:00", "status": False},
        {"id": 500101, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False},
    ]

    det_500101 = {
        "reportType": "Quarter 2, 2026 Report",
        "filingPeriod": "4/1/2026 - 6/30/2026",
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "filerName": "Delaney K. Frierson",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(
            submitted_date="July 09, 2026",
            cash=500.0,
            loans=1000.0,
            exp=200.0,
            start_cash=100.0,
            end_loans=1000.0,
            is_amendment=False,
        ),
        "contributions": {
            "contributionsTotal": 500.0,
            "details": [
                {
                    "dateSort": "2026-05-08T04:00:00",
                    "date": "May 08, 2026",
                    "contributorId": 815035,
                    "contributor": "Friends of Palmetto Civic PAC",
                    "amount": 500.0,
                    "address": "742 Secret Palmetto Street",
                    "address2": "Suite 4B",
                    "city": "Columbia,",
                    "state": "SC",
                    "zip": "29203",
                    "occupation": " ",
                    "description": "",
                }
            ],
        },
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {
            "expendituresTotal": 200.0,
            "details": [
                {
                    "dateSort": "0001-01-01T00:00:00",
                    "date": "May 15, 2026",
                    "paidToId": 291540,
                    "paidTo": "Manning Print Shop LLC",
                    "amount": 200.0,
                    "address": "999 Hidden Vendor Blvd",
                    "address2": None,
                    "city": "Greer, SC 29650",
                    "state": "SC",
                    "zip": "29650",
                    "description": "Yard signs",
                }
            ],
        },
        "loans": {
            "allLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
            "commercialLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
            "personalLoans": {
                "newLoans": [
                    {
                        "lender": None,
                        "originationDate": "May 01, 2026",
                        "loanAmount": 1000.0,
                        "term": "12 months",
                        "interestRate": 0.0,
                        "isFullyForgiven": False,
                        "isPartiallyForgiven": False,
                    }
                ],
                "repaidForgivenInFull": [],
                "paymentsThisPeriod": [],
            },
        },
        "versions": versions_chain1,
    }

    det_500102 = {
        **det_500101,
        "isAmendment": True,
        "overview": _make_overview(
            submitted_date="July 15, 2026",
            cash=600.0,
            loans=1000.0,
            exp=200.0,
            start_cash=100.0,
            end_loans=1000.0,
            is_amendment=True,
        ),
        "contributions": {
            "contributionsTotal": 600.0,
            "details": [
                *det_500101["contributions"]["details"],
                {
                    "dateSort": "2026-06-03T04:00:00",
                    "date": "Jun 03, 2026",
                    "contributorId": 861032,
                    "contributor": "Debra Billie",
                    "amount": 100.0,
                    "address": "6580 Secret Sumter Hwy",
                    "address2": "",
                    "city": "PO Box 999",  # Street/PO Box mistakenly entered in city!
                    "state": "SC",
                    "zip": "29001",
                    "occupation": "Retired",
                    "description": "Cash",
                },
            ],
        },
    }

    det_500103 = {
        "reportType": "Quarter 2, 2026 Report",
        "filingPeriod": "4/1/2026 - 6/30/2026",
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "filerName": "Delaney K. Frierson",
        "isSystemCreated": False,
        "isAmendment": True,
        "overview": _make_overview(
            submitted_date="December 08, 2026",
            cash=600.0,
            inkind=140.0,
            personal=250.0,
            loans=1500.0,
            credits=45.50,
            exp=200.0,
            returned=50.0,
            inkind_exp=140.0,
            start_cash=100.0,
            end_loans=1500.0,
            is_amendment=True,
        ),
        "contributions": {
            "contributionsTotal": 990.0,
            "details": [
                *det_500102["contributions"]["details"],
                {
                    "dateSort": "2026-06-04T04:00:00",
                    "date": "Jun 04, 2026",
                    "contributorId": 815067,
                    "contributor": "Amelia Bradshaw",
                    "amount": 140.0,
                    "address": "11190 Secret Brewington Rd",
                    "address2": "",
                    "city": "Greeleyville",
                    "state": "SC",
                    "zip": "29056",
                    "occupation": "Nonprofit Leader",
                    "description": "Food for GOTV event",
                },
                {
                    "dateSort": "2026-06-05T04:00:00",
                    "date": "Jun 05, 2026",
                    "contributorId": 861063,
                    "contributor": "Delaney K Frierson",
                    "amount": 250.0,
                    "address": "203 Secret Home Ln",
                    "address2": "",
                    "city": "Manning",
                    "state": "SC",
                    "zip": "29102",
                    "occupation": "Personal",
                    "description": "Personal Contribution",
                },
            ],
        },
        "accountCredits": {
            "accountCreditsTotal": 45.50,
            "details": [
                {
                    "dateSort": "2026-06-30T04:00:00",
                    "date": "Jun 30, 2026",
                    "paidById": 493,
                    "paidBy": "First Palmetto Bank",
                    "amount": 45.50,
                    "address": "880 Secret Bank Pkwy",
                    "address2": None,
                    "city": "Charleston",
                    "state": "SC",
                    "zip": "29401",
                    "description": "Interest earned",
                }
            ],
        },
        "expenditures": {
            "expendituresTotal": 390.0,
            "details": [
                *det_500101["expenditures"]["details"],
                {
                    "dateSort": "0001-01-01T00:00:00",
                    "date": "Jun 04, 2026",
                    "paidToId": 294716,
                    "paidTo": "Johnny Meats LLC",
                    "amount": 140.0,
                    "address": "1014 Secret Highway 9 E",
                    "address2": None,
                    "city": "Bennettsville",
                    "state": "SC",
                    "zip": "29512",
                    "description": "Food for GOTV event",
                },
                {
                    "dateSort": "0001-01-01T00:00:00",
                    "date": "Jun 10, 2026",
                    "paidToId": 294799,
                    "paidTo": "John Donor",
                    "amount": 50.0,
                    "address": "123 Secret Refund Ave",
                    "address2": None,
                    "city": "Sumter",
                    "state": "SC",
                    "zip": "29150",
                    "description": "Returned contribution over limit",
                },
            ],
        },
        "loans": {
            "allLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
            "commercialLoans": {
                "newLoans": [
                    {
                        "lender": "Palmetto Credit Union",
                        "originationDate": "Jun 01, 2026",
                        "loanAmount": 500.0,
                        "term": "6 months",
                        "interestRate": 5.5,
                        "isFullyForgiven": False,
                        "isPartiallyForgiven": False,
                    }
                ],
                "repaidForgivenInFull": [],
                "paymentsThisPeriod": [],
            },
            "personalLoans": det_500101["loans"]["personalLoans"],
        },
        "versions": versions_chain1,
    }

    # Unsubmitted draft 500104 (MUST be dropped even if present in prior_versions)
    det_500104_draft = {
        **det_500103,
        "overview": _make_overview(submitted_date="", is_amendment=True),
    }

    # Report 500201: Q3 & Pre-Election (General) 7/1/2026 - 10/14/2026 on same campaign 79001
    det_500201 = {
        "reportType": "Quarter 3 & Pre-Election (General) Report 2026",
        "filingPeriod": "7/1/2026 - 10/14/2026",
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "filerName": "Delaney K. Frierson",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(
            submitted_date="October 18, 2026",
            cash=300.0,
            exp=100.0,
            start_cash=2245.50,
            end_loans=1500.0,
        ),
        "contributions": {
            "contributionsTotal": 300.0,
            "details": [
                {
                    "dateSort": "2026-09-15T04:00:00",
                    "date": "Sep 15, 2026",
                    "contributorId": 815999,
                    "contributor": "Alice Voter",
                    "amount": 300.0,
                    "address": "456 Secret Oak St",
                    "address2": "",
                    "city": "Manning",
                    "state": "SC",
                    "zip": "29102",
                    "occupation": "Teacher",
                    "description": "",
                }
            ],
        },
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {
            "expendituresTotal": 100.0,
            "details": [
                {
                    "dateSort": "0001-01-01T00:00:00",
                    "date": "Sep 20, 2026",
                    "paidToId": 291540,
                    "paidTo": "Manning Print Shop LLC",
                    "amount": 100.0,
                    "address": "999 Hidden Vendor Blvd",
                    "address2": None,
                    "city": "Manning",
                    "state": "SC",
                    "zip": "29102",
                    "description": "Brochures",
                }
            ],
        },
        "loans": _empty_loans(),
        "versions": [{"id": 500201, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }

    # Report 500202: Q4 & Final 10/1/2026 - 12/7/2026 on same campaign 79001 (overlaps 10/1-10/14 with Q3+Pre-Election!)
    # Also includes a $50.00 loan repayment cash movement (overview.expenditures.Total = 50.0, exp = 0.0)
    det_500202 = {
        "reportType": "Quarter 4 & Final 2026 Report",
        "filingPeriod": "10/1/2026 - 12/7/2026",
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "filerName": "Delaney K. Frierson",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(
            submitted_date="December 07, 2026",
            exp_total_override=50.0,
            start_cash=50.0,
            end_cash=0.0,
            start_loans=1500.0,
            end_loans=0.0,
        ),
        "contributions": {"contributionsTotal": 0.0, "details": []},
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {"expendituresTotal": 0.0, "details": []},
        "loans": {
            "allLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
            "commercialLoans": {"newLoans": [], "repaidForgivenInFull": [], "paymentsThisPeriod": []},
            "personalLoans": {
                "newLoans": [],
                "repaidForgivenInFull": [
                    {
                        "lender": None,
                        "originationDate": "May 01, 2026",
                        "term": None,
                        "interestRate": None,
                        "principal": 1000.0,
                        "interestPaid": 0.0,
                        "finalPayment": "Dec 04, 2026",
                        "amountPaid": 0.0,
                        "loanFullyForgiven": False,
                        "loanPartiallyForgiven": False,
                    }
                ],
                "paymentsThisPeriod": [],
            },
        },
        "versions": [{"id": 500202, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }

    # Multi-campaign candidate 44236: Primary (79514) and General (80139) BOTH filing Q2 2026!
    det_500301 = {
        "reportType": "Quarter 2, 2026 Report",
        "filingPeriod": "4/1/2026 - 6/30/2026",
        "electionDate": "2026-06-09T04:00:00",
        "electionType": "Primary",
        "filerName": "Robert Berkeley",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(submitted_date="July 10, 2026"),
        "contributions": {"contributionsTotal": 0.0, "details": []},
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {"expendituresTotal": 0.0, "details": []},
        "loans": _empty_loans(),
        "versions": [{"id": 500301, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }
    det_500302 = {
        **det_500301,
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "versions": [{"id": 500302, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }

    idx_500103 = {
        "candidateFilerId": 41001,
        "seiFilerId": 91001,
        "credentialId": 101001,
        "campaignId": 79001,
        "reportId": 500103,
        "office": "Clarendon County Council District 2",
        "reportName": "Quarter 2, 2026 Report",
        "candidateName": "Frierson, Delaney K",
        "electionyear": "2026",
        "electionType": "General",
        "lastUpdated": "2026-12-08T08:58:09.453",
    }
    idx_500201 = {
        **idx_500103,
        "reportId": 500201,
        "reportName": "Quarter 3 & Pre-Election (General) Report 2026",
        "lastUpdated": "2026-10-18T14:20:00.000",
    }
    idx_500202 = {
        **idx_500103,
        "reportId": 500202,
        "reportName": "Quarter 4, 2026 Report",
        "lastUpdated": "2026-12-07T16:00:00.000",
    }
    idx_500301 = {
        "candidateFilerId": 44236,
        "seiFilerId": 94236,
        "credentialId": 104236,
        "campaignId": 79514,
        "reportId": 500301,
        "office": "Berkeley Coroner",
        "reportName": "Quarter 2, 2026 Report",
        "candidateName": "Berkeley, Robert",
        "electionyear": "2026",
        "electionType": "Primary",
        "lastUpdated": "2026-07-10T10:00:00.000",
    }
    idx_500302 = {
        **idx_500301,
        "campaignId": 80139,
        "reportId": 500302,
        "electionType": "General",
        "lastUpdated": "2026-07-10T10:05:00.000",
    }

    index_rows = [idx_500103, idx_500201, idx_500202, idx_500301, idx_500302]
    (snap_dir / "sc_reports_index.json").write_text(json.dumps(index_rows), encoding="utf-8")

    records = [
        {
            "reportId": 500103,
            "index": idx_500103,
            "detail": det_500103,
            "prior_versions": [
                {"reportId": 500101, "detail": det_500101},
                {"reportId": 500102, "detail": det_500102},
                {"reportId": 500104, "detail": det_500104_draft},
            ],
        },
        {"reportId": 500201, "index": idx_500201, "detail": det_500201, "prior_versions": []},
        {"reportId": 500202, "index": idx_500202, "detail": det_500202, "prior_versions": []},
        {"reportId": 500301, "index": idx_500301, "detail": det_500301, "prior_versions": []},
        {"reportId": 500302, "index": idx_500302, "detail": det_500302, "prior_versions": []},
    ]
    with (snap_dir / "sc_report_details.jsonl").open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")

    return snap_dir


def test_sc_schema_validation_fail_closed(tmp_path: Path) -> None:
    snap_dir = _build_fixture_snapshot(tmp_path / "valid")
    res_idx = validate_sc_file_schema("reports_index", snap_dir / "sc_reports_index.json")
    assert res_idx.is_valid
    assert res_idx.row_count == 5

    res_det = validate_sc_file_schema("report_details", snap_dir / "sc_report_details.jsonl")
    assert res_det.is_valid
    assert res_det.row_count == 5

    # Missing required columns fail closed
    bad_idx = tmp_path / "bad_index.json"
    bad_idx.write_text(json.dumps([{"reportId": 1}]), encoding="utf-8")
    res_bad_idx = validate_sc_file_schema("reports_index", bad_idx)
    assert not res_bad_idx.is_valid
    assert any("candidateFilerId" in e for e in res_bad_idx.errors)

    bad_det = tmp_path / "bad_details.jsonl"
    bad_det.write_text(json.dumps({"reportId": 1, "index": {}, "detail": {"reportType": "Q1"}}) + "\n", encoding="utf-8")
    res_bad_det = validate_sc_file_schema("report_details", bad_det)
    assert not res_bad_det.is_valid
    assert any("overview" in e for e in res_bad_det.errors)

    # Unknown role fails closed
    assert not validate_sc_file_schema("unknown_role", bad_det).is_valid


def test_sc_helpers_cents_dates_families_and_urls() -> None:
    assert parse_sc_cents(248.24) == 24824
    assert parse_sc_cents("1,234.565") == 123457
    assert parse_sc_cents("(50.00)") == -5000
    assert parse_sc_cents(None) == 0

    s, e = parse_sc_filing_period("4/23/2026 - 6/30/2026")
    assert str(s) == "2026-04-23" and str(e) == "2026-06-30"

    assert classify_sc_report_family("Quarter 3 & Pre-Election (General) Report 2026") == ("pre_election", False)
    assert classify_sc_report_family("Quarter 3 & Pre-Election & Final 2026 Report") == ("final", False)
    assert classify_sc_report_family("Pre-Election (Primary) 2026 Report") == ("pre_primary", False)
    assert classify_sc_report_family("Quarter 4 & Final 2026 Report") == ("final", False)
    assert classify_sc_report_family("Quarter 4, 2026 Report") == ("quarterly", False)
    assert classify_sc_report_family("Initial Report 2026") == ("initial", False)
    assert classify_sc_report_family("Final Report 2026") == ("final", False)

    assert "personId=41001&officeId=79001" in official_committee_url("41001-79001")
    assert "personId=41001&officeId=79001&reportId=500103" in official_filing_url(
        "500103", person_id=41001, campaign_id=79001
    )


def test_sc_parser_reconciliation_lineage_streaming_and_privacy(tmp_path: Path) -> None:
    snap_dir = _build_fixture_snapshot(tmp_path / "sc_snap")
    adapter = ScEthicsAdapter(local_dir_override=snap_dir)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "dest")
        assert set(dl.extracted_files.keys()) == {"reports_index", "report_details"}

        full_batch = adapter.parse_reports_and_lines(dl.extracted_files, "batch-full")
        streamed_chunks = list(adapter.iter_parsed_batches(dl.extracted_files, "batch-stream", chunk_size=2))
        assert len(streamed_chunks) >= 2
        streamed_versions = [v for ch in streamed_chunks for v in ch.versions]
        streamed_lines = [ln for ch in streamed_chunks for ln in ch.lines]
        assert len(streamed_versions) == len(full_batch.versions) == 7  # 500101, 500102, 500103, 500201, 500202, 500301, 500302
        assert len(streamed_lines) == len(full_batch.lines)
        # Draft 500104 MUST NOT be present
        assert all(v.agency_filing_id != "500104" for v in full_batch.versions)
    finally:
        adapter.close()

    # Check multi-campaign committee separation + related_candidate_ns_id linkage
    by_cns = {c.committee_ns_id: c for c in full_batch.committees}
    assert set(by_cns.keys()) == {
        "sc_ethics:campaign:79001",
        "sc_ethics:campaign:79514",
        "sc_ethics:campaign:80139",
    }
    assert by_cns["sc_ethics:campaign:79514"].related_candidate_ns_id == "sc_ethics:filer:44236"
    assert by_cns["sc_ethics:campaign:80139"].related_candidate_ns_id == "sc_ethics:filer:44236"

    # Verify in-memory BulkLineageIndex resolution: ZERO unresolved, clean amendment supersession!
    lr_by_id = {lr.logical_report_id: lr for lr in full_batch.logical_reports}
    lines_by_vid: dict[str, list[Any]] = {}
    for ln in full_batch.lines:
        lines_by_vid.setdefault(ln.version_id, []).append(ln)

    idx = BulkLineageIndex(SC_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    our_bugs = 0
    unresolved = 0
    for v in full_batch.versions:
        lr = lr_by_id[v.logical_report_id]
        _, _, _, _, lres = idx.resolve_new_version(
            logical_report=lr,
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        if lres.version_status == "unresolved":
            unresolved += 1
        recon = reconcile_report(v, lines_by_vid.get(v.version_id, []), logical_report=lr)
        assert recon.reconciliation_gap_class != "our_bug", f"{v.version_id}: {recon.reconciliation_notes}"
        assert recon.reconciliation_status == "matched", f"{v.version_id}: {recon}"
        if recon.reconciliation_gap_class == "our_bug":
            our_bugs += 1

    assert our_bugs == 0
    assert unresolved == 0
    assert len(idx.pending_unresolved_ids) == 0

    # Verify 3-version amendment chain supersession (500101 -> 500102 -> 500103)
    by_fid = {v.agency_filing_id: v for v in full_batch.versions}
    assert by_fid["500101"].logical_report_id == "sc_ethics:logical:500101"
    assert by_fid["500102"].logical_report_id == "sc_ethics:logical:500101"
    assert by_fid["500103"].logical_report_id == "sc_ethics:logical:500101"
    assert by_fid["500101"].previous_agency_filing_id is None
    assert by_fid["500102"].previous_agency_filing_id == "500101"
    assert by_fid["500103"].previous_agency_filing_id == "500102"
    assert "sc_ethics:report:500101" in idx.pending_supersessions
    assert "sc_ethics:report:500102" in idx.pending_supersessions
    assert "sc_ethics:report:500103" not in idx.pending_supersessions

    # Verify exact cover-sheet totals on 500103 (operating raised = 990 + 45.50 = 1035.50, spent = 390.00, loans = 1500.00)
    v3 = by_fid["500103"]
    assert v3.raised_cents == 103550
    assert v3.spent_cents == 39000
    assert v3.loans_cents == 150000
    assert v3.debts_cents == 150000
    assert v3.inkind_cents == 14000
    assert v3.beginning_balance_cents == 10000
    assert v3.cash_on_hand_cents == 224550

    # STRICT PRIVACY CHECK: zero street addresses outside raw_street_address!
    secrets = (
        "742 Secret Palmetto Street",
        "Suite 4B",
        "999 Hidden Vendor Blvd",
        "6580 Secret Sumter Hwy",
        "PO Box 999",
        "11190 Secret Brewington Rd",
        "203 Secret Home Ln",
        "880 Secret Bank Pkwy",
        "1014 Secret Highway 9 E",
        "123 Secret Refund Ave",
        "456 Secret Oak St",
    )
    for ln in full_batch.lines:
        public_fields = " | ".join(
            str(x or "")
            for x in (
                ln.participant_name,
                ln.city,
                ln.state,
                ln.zip_code,
                ln.purpose_description,
                ln.reported_occupation,
                ln.reported_employer,
            )
        )
        for secret in secrets:
            assert secret not in public_fields, f"Street leak '{secret}' in {public_fields}"

    # Verify dirty city sanitization worked cleanly + real SC city 'Gray Court' preserved vs 'Livingston Road' isolated
    from adapters.sc_ethics.parser import _sanitize_address_fields

    raw_s, c_city, _, _ = _sanitize_address_fields(
        address1="85 Martin Road", address2="", city="Livingston Road", state="NJ", zip_code="07039"
    )
    assert c_city is None and raw_s is not None and "Livingston Road" in raw_s
    _, gc_city, _, _ = _sanitize_address_fields(
        address1="100 Main St", address2="", city="Gray Court", state="SC", zip_code="29645"
    )
    assert gc_city == "Gray Court"

    debra = next(ln for ln in lines_by_vid["sc_ethics:report:500103"] if ln.participant_name == "Debra Billie")
    assert debra.city is None
    assert debra.raw_street_address is not None and "PO Box 999" in debra.raw_street_address
    manning = next(ln for ln in lines_by_vid["sc_ethics:report:500103"] if ln.participant_name == "Manning Print Shop LLC")
    assert manning.city == "Greer"


def test_sc_client_pacing_retries_and_incremental_disk_cache(tmp_path: Path) -> None:
    # Live client (transport=None) strictly enforces <= 4 req/s (min_interval >= 0.26s) and max_workers <= 4
    live_client = ScEthicsHttpClient(min_request_interval_seconds=0.01, max_workers=20)
    assert live_client.min_interval >= SC_MIN_REQUEST_INTERVAL_SECONDS
    assert live_client.max_workers <= 4
    live_client.close()

    # Incremental disk cache keyed by (reportId, lastUpdated) + HTTP 429 retry + superseded index dedup
    snap_dir = _build_fixture_snapshot(tmp_path / "src")
    records = [json.loads(line) for line in (snap_dir / "sc_report_details.jsonl").read_text().splitlines() if line.strip()]
    rec0 = records[0]
    idx_rows = [
        rec0["index"],  # tip 500103
        {**rec0["index"], "reportId": 500102, "lastUpdated": "2026-07-15T10:00:00"},  # superseded in index!
        {**rec0["index"], "reportId": 499999, "reportName": "Quarter 3, 2025 Report", "lastUpdated": "2025-10-10T10:00:00"},  # out of 2026 scope
    ]
    assert [r["reportId"] for r in filter_sc_cycle_index(idx_rows, 2026)] == [500103, 500102]

    detail_map = {
        500103: rec0["detail"],
        500102: rec0["prior_versions"][1]["detail"],
        500101: rec0["prior_versions"][0]["detail"],
    }
    calls: list[str] = []
    flaky_once = {"hit": False}

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(f"{req.method} {req.url.path}")
        if req.url.path.endswith("/Candidate/Report/Public/Campaign/Get/Reports"):
            return httpx.Response(200, json=idx_rows)
        if req.url.path.endswith("/Details/500103"):
            if not flaky_once["hit"]:
                flaky_once["hit"] = True
                return httpx.Response(429, headers={"Retry-After": "0"})
            return httpx.Response(200, json=detail_map[500103])
        for rid, det in detail_map.items():
            if req.url.path.endswith(f"/Details/{rid}"):
                return httpx.Response(200, json=det)
        return httpx.Response(404, json={})

    client = ScEthicsHttpClient(
        base_url=SC_ETHICS_API_BASE,
        min_request_interval_seconds=0.0,
        max_workers=2,
        transport=httpx.MockTransport(handler),
    )
    spec = BulkArchiveSpec(
        archive_name="sc_ethics_2026_snapshot",
        url=f"{SC_ETHICS_API_BASE}/Candidate/Report/Public/Campaign/Get/Reports",
        file_roles=["reports_index", "report_details"],
        expected_format="jsonl",
        cycle_year=2026,
    )
    dest = tmp_path / "run_data"
    try:
        dl1 = client.download_sc_cycle_snapshot(spec, dest, source_system=SC_SOURCE_SYSTEM, cycle_year=2026)
        assert dl1.extracted_files["report_details"].exists()
        # Only 1 chain tip line written (500102 was deduped into 500103's prior_versions)
        lines1 = [json.loads(x) for x in dl1.extracted_files["report_details"].read_text().splitlines() if x.strip()]
        assert len(lines1) == 1
        assert lines1[0]["reportId"] == 500103
        assert [pv["reportId"] for pv in lines1[0]["prior_versions"]] == [500101, 500102]
        # Notice draft 500104 was NEVER requested!
        assert not any("500104" in c for c in calls)

        # Second run with unchanged lastUpdated hits disk cache: ZERO detail GET calls!
        calls.clear()
        client.download_sc_cycle_snapshot(spec, dest, source_system=SC_SOURCE_SYSTEM, cycle_year=2026)
        assert not any("/Details/" in c for c in calls)

        # Third run when 500103 lastUpdated changes: ONLY 500103 is refetched!
        idx_rows[0]["lastUpdated"] = "2026-12-08T15:00:00.000"
        calls.clear()
        client.download_sc_cycle_snapshot(spec, dest, source_system=SC_SOURCE_SYSTEM, cycle_year=2026)
        detail_calls = [c for c in calls if "/Details/" in c]
        assert len(detail_calls) == 1 and detail_calls[0].endswith("/Details/500103")
    finally:
        client.close()


def test_sc_calendar_et_statutory_deadlines() -> None:
    rules = build_sc_expected_filing_calendar(
        2026,
        active_committee_ns_ids=["sc_ethics:campaign:79001"],
    )
    assert len(rules) == 7  # Q4 2025, Q1-Q4 2026, Pre-Primary, Pre-General
    et = ZoneInfo("America/New_York")

    # Jan 10, 2026 (Saturday) rolls to Monday Jan 12, 2026 23:59:59 ET
    q4_prior = next(r for r in rules if r.report_family == "quarterly" and r.period_end and r.period_end.year == 2025)
    assert q4_prior.due_at.astimezone(et).date().isoformat() == "2026-01-12"

    # Pre-Election Primary: 2nd Tue June 2026 = June 9 -> 15 days prior = May 25 (Memorial Day) -> Tue May 26, 2026
    pre_prim = next(r for r in rules if r.report_family == "pre_primary")
    assert pre_prim.due_at.astimezone(et).date().isoformat() == "2026-05-26"
    assert pre_prim.period_end and pre_prim.period_end.isoformat() == "2026-05-20"

    # Pre-Election General: Nov 3, 2026 -> 15 days prior = Mon Oct 19, 2026, period end Oct 14, 2026
    pre_gen = next(r for r in rules if r.report_family == "pre_election")
    assert pre_gen.due_at.astimezone(et).date().isoformat() == "2026-10-19"
    assert pre_gen.period_end and pre_gen.period_end.isoformat() == "2026-10-14"


def test_sc_reopened_duplicate_period_chains_cleanly(tmp_path: Path) -> None:
    """Two unlinked same-campaign reports covering an overlapping period chain chronologically with unresolved=0."""
    snap = tmp_path / "reopened"
    snap.mkdir(parents=True, exist_ok=True)
    idx_base = {
        "candidateFilerId": 257,
        "seiFilerId": 5562,
        "credentialId": 867,
        "campaignId": 73374,
        "office": "Commissioner of Agriculture",
        "reportName": "Quarter 4, 2025 Report",
        "candidateName": "Weathers, Hugh E",
        "electionyear": "2026",
        "electionType": "Primary",
    }
    idx1 = {**idx_base, "reportId": 414506, "lastUpdated": "2026-01-06T12:47:51.373"}
    idx2 = {**idx_base, "reportId": 414507, "lastUpdated": "2026-04-07T12:33:14.213"}
    det1 = {
        "reportType": "Quarter 4, 2025 Report",
        "filingPeriod": "10/1/2025 - 12/31/2025",
        "electionDate": "2026-06-09T04:00:00",
        "electionType": "Primary",
        "filerName": "Hugh E. Weathers",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(submitted_date="January 06, 2026"),
        "contributions": {"contributionsTotal": 0.0, "details": []},
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {"expendituresTotal": 0.0, "details": []},
        "loans": _empty_loans(),
        "versions": [{"id": 414506, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }
    det2 = {
        **det1,
        "overview": _make_overview(submitted_date="April 07, 2026"),
        "versions": [{"id": 414507, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }
    (snap / "sc_reports_index.json").write_text(json.dumps([idx1, idx2]), encoding="utf-8")
    with (snap / "sc_report_details.jsonl").open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"reportId": 414506, "index": idx1, "detail": det1, "prior_versions": []}) + "\n")
        fh.write(json.dumps({"reportId": 414507, "index": idx2, "detail": det2, "prior_versions": []}) + "\n")

    adapter = ScEthicsAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "dest")
        batch = adapter.parse_reports_and_lines(dl.extracted_files, "b-reopen")
    finally:
        adapter.close()

    by_fid = {v.agency_filing_id: v for v in batch.versions}
    assert by_fid["414507"].previous_agency_filing_id == "414506"
    assert by_fid["414507"].logical_report_id == by_fid["414506"].logical_report_id

    lr_map = {lr.logical_report_id: lr for lr in batch.logical_reports}
    lidx = BulkLineageIndex(SC_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    for v in batch.versions:
        _, _, _, _, lres = lidx.resolve_new_version(
            logical_report=lr_map[v.logical_report_id],
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        assert lres.version_status != "unresolved"
    assert len(lidx.pending_unresolved_ids) == 0
    assert "sc_ethics:report:414506" in lidx.pending_supersessions


def test_sc_coverage_exclusions() -> None:
    adapter = ScEthicsAdapter()
    try:
        excls = adapter.coverage_exclusions()
        codes = {e.code for e in excls}
        assert "sc_ethics_non_candidate_committees_legacy_portal" in codes
        assert "sc_ethics_loans_separated_from_operating_totals" in codes
        assert "sc_ethics_unsubmitted_draft_amendments_excluded" in codes
    finally:
        adapter.close()


def test_sc_ethics_end_to_end_reconciliation_lineage_privacy_and_fast(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    """Full Postgres end-to-end test (run sequentially by coordinator against open_disclosure_portal_test)."""
    snap_dir = _build_fixture_snapshot(tmp_path / "sc_snap")
    adapter = ScEthicsAdapter(local_dir_override=snap_dir)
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
    assert result.reports_ingested == 7
    assert result.unresolved_count == 0

    audit = verify_reconciliation_invariants(db_conn, source_system=SC_SOURCE_SYSTEM)
    assert audit.our_bug_count == 0

    with portal_conn.cursor() as pcur:
        pcur.execute(
            """
            SELECT agency_filing_id, previous_agency_filing_id, superseded_at,
                   raised_cents, spent_cents, loans_cents, debts_cents,
                   inkind_cents, cash_on_hand_cents, reconciliation_status
            FROM v_report_versions_history
            WHERE source_system = %s
            ORDER BY agency_filing_id;
            """,
            (SC_SOURCE_SYSTEM,),
        )
        by_fid = {r["agency_filing_id"]: r for r in pcur.fetchall()}
        assert by_fid["500101"]["superseded_at"] is not None
        assert by_fid["500102"]["superseded_at"] is not None
        assert by_fid["500102"]["previous_agency_filing_id"] == "500101"
        assert by_fid["500103"]["superseded_at"] is None
        assert by_fid["500103"]["previous_agency_filing_id"] == "500102"
        assert by_fid["500103"]["raised_cents"] == 103550
        assert by_fid["500103"]["spent_cents"] == 39000
        assert by_fid["500103"]["loans_cents"] == 150000
        assert by_fid["500103"]["inkind_cents"] == 14000
        assert by_fid["500103"]["cash_on_hand_cents"] == 224550
        assert by_fid["500103"]["reconciliation_status"] == "matched"
        assert by_fid["500201"]["superseded_at"] is None
        assert by_fid["500202"]["superseded_at"] is None

        # STRICT PRIVACY CHECK across all public portal views
        for view in ("v_current_reports", "v_allowlisted_lines", "v_committee_profiles", "v_targeted_ies"):
            pcur.execute(f"SELECT * FROM {view} WHERE source_system = %s;", (SC_SOURCE_SYSTEM,))
            blob = repr(pcur.fetchall())
            for secret in (
                "742 Secret Palmetto Street",
                "999 Hidden Vendor Blvd",
                "6580 Secret Sumter Hwy",
                "PO Box 999",
                "11190 Secret Brewington Rd",
                "203 Secret Home Ln",
                "880 Secret Bank Pkwy",
                "1014 Secret Highway 9 E",
                "123 Secret Refund Ave",
                "456 Secret Oak St",
            ):
                assert secret not in blob

    # Fast Tier poll-fast + Verified Tier in-place upgrade test
    fast_idx = [
        {
            "candidateFilerId": 41001,
            "seiFilerId": 91001,
            "credentialId": 101001,
            "campaignId": 79001,
            "reportId": 500999,
            "office": "Clarendon County Council District 2",
            "reportName": "Initial Report 2026",
            "candidateName": "Frierson, Delaney K",
            "electionyear": "2026",
            "electionType": "General",
            "lastUpdated": "2026-12-08T14:00:00.000",
        }
    ]
    fast_det = {
        "reportType": "Initial Report 2026",
        "filingPeriod": "1/1/2026 - 3/15/2026",
        "electionDate": "2026-11-03T05:00:00",
        "electionType": "General",
        "filerName": "Delaney K. Frierson",
        "isSystemCreated": False,
        "isAmendment": False,
        "overview": _make_overview(submitted_date="March 15, 2026", cash=100.0, start_cash=0.0),
        "contributions": {
            "contributionsTotal": 100.0,
            "details": [
                {
                    "dateSort": "2026-03-10T04:00:00",
                    "date": "Mar 10, 2026",
                    "contributorId": 900001,
                    "contributor": "Early Supporter",
                    "amount": 100.0,
                    "address": "777 Secret Fast Lane",
                    "address2": "",
                    "city": "Columbia",
                    "state": "SC",
                    "zip": "29201",
                    "occupation": "Engineer",
                    "description": "",
                }
            ],
        },
        "accountCredits": {"accountCreditsTotal": 0.0, "details": []},
        "expenditures": {"expendituresTotal": 0.0, "details": []},
        "loans": _empty_loans(),
        "versions": [{"id": 500999, "name": "Original Report", "dateSubmitted": "0001-01-01T00:00:00", "status": False}],
    }

    def fast_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/Candidate/Report/Public/Campaign/Get/Reports"):
            return httpx.Response(200, json=fast_idx)
        if req.url.path.endswith("/Details/500999"):
            return httpx.Response(200, json=fast_det)
        return httpx.Response(404, json={})

    fast_client = ScEthicsHttpClient(
        min_request_interval_seconds=0.0,
        transport=httpx.MockTransport(fast_handler),
    )
    fast_adapter = ScEthicsAdapter(client=fast_client, data_dir=tmp_path / "fast_data")
    try:
        fast_res = ingest_fast_tier_from_adapter(db_conn, fast_adapter, limit=10)
        db_conn.commit()
    finally:
        fast_adapter.close()

    assert fast_res.tier == "fast"
    assert fast_res.reports_ingested == 1
    assert fast_res.unresolved_count == 0
    assert verify_reconciliation_invariants(db_conn, source_system=SC_SOURCE_SYSTEM).our_bug_count == 0

"""Unit and Postgres integration tests for the Wisconsin Ethics (`wi_ethics`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from adapters.wi_ethics import WI_SOURCE_SYSTEM, WiEthicsAdapter
from adapters.wi_ethics.calendar import WI_TZ, build_wi_expected_filing_calendar
from adapters.wi_ethics.client import (
    WI_MIN_CRAWL_DELAY_SECONDS,
    WiEthicsHttpClient,
    _assert_robots_allowed,
)
from adapters.wi_ethics.parser import (
    map_wi_committee_type,
    map_wi_report_family,
    parse_wi_cents,
    parse_wi_multiline_address,
    parse_wi_recent_stubs,
)
from adapters.wi_ethics.schemas import WI_REQUIRED_COLUMNS, validate_wi_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in headers})


def _write_wi_snapshot(snapshot_dir: Path, *, chunked_tx: bool = True) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    committees = [
        {
            "Registrant ID": "01072898",
            "Registrant Name": "Duda for State Senate",
            "Registrant Address": "123 Secret Capitol Sq\n#803\nMadison, WI 53703, United States",
            "Registrant Email": "campaign@secret-duda.org",
            "Registrant Phone": "(262) 393-3832",
            "Registrant Registration date": "05/14/2026",
            "Registrant Type": "State Candidate ",
            "Candidate Name": "Sarah Duda",
            "Registrant Party": "Democratic",
            "Registrant Status": "Approved",
            "Reports submitted": "3",
            "Exempt": "No",
            "Has a segregated fund": "No",
            "Ballot events": "2026 Fall General (Date: 11/03/2026, Type: Election) - State Senate / District 11",
        },
        {
            "Registrant ID": "1100065",
            "Registrant Name": "Jobs First Coalition Political Fund",
            "Registrant Address": "456 Hidden Badger Blvd\nMilwaukee, Wisconsin 53202, US",
            "Registrant Email": "treasurer@jobsfirst-private.org",
            "Registrant Phone": "414-555-9876",
            "Registrant Registration date": "01/10/2018",
            "Registrant Type": "Independent Expenditure Committee ",
            "Candidate Name": "",
            "Registrant Party": "'-",
            "Registrant Status": "Approved",
            "Reports submitted": "5",
            "Exempt": "No",
            "Has a segregated fund": "No",
            "Ballot events": "",
        },
        {
            "Registrant ID": "0300059",
            "Registrant Name": "Douglas County Democratic Party",
            "Registrant Address": "PO Box 355 Secret\nSuperior, WI 54880",
            "Registrant Email": "party-treasurer@douglas-hidden.org",
            "Registrant Phone": "7157182048",
            "Registrant Registration date": "01/01/1978",
            "Registrant Type": "Political Party  -> County",
            "Candidate Name": "",
            "Registrant Party": "Democratic",
            "Registrant Status": "Approved",
            "Reports submitted": "2",
            "Exempt": "No",
            "Has a segregated fund": "Yes",
            "Ballot events": "",
        },
    ]
    _write_csv(snapshot_dir / "committees.csv", WI_REQUIRED_COLUMNS["committees"], committees)

    reports = [
        # Candidate July Continuing (primary report with contributions, loans, in-kind, debts)
        {
            "ID": "136001",
            "Updated at": "07/15/2026",
            "Report name": "2026 July Continuing",
            "Filing period": "2026 July Continuing",
            "Period start": "01/01/2026",
            "Period end": "06/30/2026",
            "Registrant ID": "01072898",
            "Registrant Name": "Duda for State Senate",
            "Registrant Address": "123 Secret Capitol Sq\n#803\nMadison, WI 53703, United States",
            "Registrant Email": "campaign@secret-duda.org",
            "Registrant Phone": "(262) 393-3832",
            "Registrant Registration date": "05/14/2026",
            "Registrant Type": "State Candidate ",
            "Registrant Party": "Democratic",
            "Number of transactions": "6",
            "Number of submissions": "2",
            "Amended": "Yes",
        },
        # Candidate Termination Report with WI sentinel dates 01/01/2000..12/31/2099
        {
            "ID": "140088",
            "Updated at": "12/02/2026",
            "Report name": "Termination Report",
            "Filing period": "Termination Report",
            "Period start": "01/01/2000",
            "Period end": "12/31/2099",
            "Registrant ID": "01072898",
            "Registrant Name": "Duda for State Senate",
            "Registrant Address": "123 Secret Capitol Sq\n#803\nMadison, WI 53703, United States",
            "Registrant Email": "campaign@secret-duda.org",
            "Registrant Phone": "(262) 393-3832",
            "Registrant Registration date": "05/14/2026",
            "Registrant Type": "State Candidate ",
            "Registrant Party": "Democratic",
            "Number of transactions": "0",
            "Number of submissions": "1",
            "Amended": "No",
        },
        # IE Committee 72-Hour Independent Expenditure Notice
        {
            "ID": "140076",
            "Updated at": "11/04/2026",
            "Report name": "2026 Fall Election 72-Hour Reporting of Independent Expenditures",
            "Filing period": "2026 Fall Election 72-Hour Reporting of Independent Expenditures",
            "Period start": "06/12/2026",
            "Period end": "11/03/2026",
            "Registrant ID": "1100065",
            "Registrant Name": "Jobs First Coalition Political Fund",
            "Registrant Address": "456 Hidden Badger Blvd\nMilwaukee, Wisconsin 53202, US",
            "Registrant Email": "treasurer@jobsfirst-private.org",
            "Registrant Phone": "414-555-9876",
            "Registrant Registration date": "01/10/2018",
            "Registrant Type": "Independent Expenditure Committee ",
            "Registrant Party": "'-",
            "Number of transactions": "3",
            "Number of submissions": "1",
            "Amended": "No",
        },
        # Segregated-fund county party filing TWO overlapping 2026 July Continuing reports!
        {
            "ID": "135687",
            "Updated at": "07/15/2026",
            "Report name": "2026 July Continuing",
            "Filing period": "2026 July Continuing",
            "Period start": "01/01/2026",
            "Period end": "06/30/2026",
            "Registrant ID": "0300059",
            "Registrant Name": "Douglas County Democratic Party",
            "Registrant Address": "PO Box 355 Secret\nSuperior, WI 54880",
            "Registrant Email": "party-treasurer@douglas-hidden.org",
            "Registrant Phone": "7157182048",
            "Registrant Registration date": "01/01/1978",
            "Registrant Type": "Political Party  -> County",
            "Registrant Party": "Democratic",
            "Number of transactions": "1",
            "Number of submissions": "1",
            "Amended": "No",
        },
        {
            "ID": "137392",
            "Updated at": "09/06/2026",
            "Report name": "2026 July Continuing",
            "Filing period": "2026 July Continuing",
            "Period start": "01/01/2026",
            "Period end": "06/30/2026",
            "Registrant ID": "0300059",
            "Registrant Name": "Douglas County Democratic Party",
            "Registrant Address": "PO Box 355 Secret\nSuperior, WI 54880",
            "Registrant Email": "party-treasurer@douglas-hidden.org",
            "Registrant Phone": "7157182048",
            "Registrant Registration date": "01/01/1978",
            "Registrant Type": "Political Party  -> County",
            "Registrant Party": "Democratic",
            "Number of transactions": "0",
            "Number of submissions": "1",
            "Amended": "No",
        },
    ]
    _write_csv(snapshot_dir / "reports.csv", WI_REQUIRED_COLUMNS["reports"], reports)

    def _base_tx(**kw: str) -> dict[str, str]:
        row = {col: "" for col in WI_REQUIRED_COLUMNS["transactions"]}
        row.update(kw)
        return row

    tx_chunk_1 = [
        # Monetary Contribution
        _base_tx(
            **{
                "ID": "13900001",
                "Date": "06/05/2026",
                "Amount": "500.00",
                "Contributor Name (-> Related Payer Name if applicable)": "Alice Wisconsin",
                "Contributor Entity Type": "Individual",
                "Contributor Address 1": "777 Secret Mendota Rd",
                "Contributor Address 2": "Apt 2B",
                "Contributor City": "Madison",
                "Contributor State": "WI",
                "Contributor Zip": "537051234",
                "Contributor Occupation": "Engineer",
                "Transaction Type ID": "1",
                "Transaction Type": "Contribution",
                "Transaction Category ID": "9",
                "Transaction Category": "Monetary",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # Conduit Contribution (with leaked street + email in city!)
        _base_tx(
            **{
                "ID": "13900002",
                "Date": "06/10/2026",
                "Amount": "250.25",
                "Contributor Name (-> Related Payer Name if applicable)": "Bob Badger",
                "Contributor Entity Type": "Individual",
                "Contributor Address 1": "888 Private State St",
                "Contributor City": "999 Leaked Oak Ln",
                "Contributor State": "WI",
                "Contributor Zip": "53703",
                "Transaction Type ID": "1",
                "Transaction Type": "Contribution",
                "Transaction Category ID": "1",
                "Transaction Category": "Conduit Contribution",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # In-Kind Contribution (excluded from cash raised_cents, tracked in inkind_cents)
        _base_tx(
            **{
                "ID": "13900003",
                "Date": "06/12/2026",
                "Amount": "300.00",
                "Contributor Name (-> Related Payer Name if applicable)": "Lakeshore Print Shop",
                "Contributor Entity Type": "Organization",
                "Contributor Address 1": "101 Hidden Lake Dr",
                "Contributor City": "Milwaukee",
                "Contributor State": "WI",
                "Contributor Zip": "53202",
                "Transaction Type ID": "1",
                "Transaction Type": "Contribution",
                "Transaction Category ID": "5",
                "Transaction Category": "In-Kind",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # Personal Loan (excluded from cash raised_cents, tracked in loans_cents)
        _base_tx(
            **{
                "ID": "13900004",
                "Date": "06/14/2026",
                "Amount": "4000.00",
                "Contributor Name (-> Related Payer Name if applicable)": "Sarah Duda",
                "Contributor Entity Type": "Individual",
                "Contributor Address 1": "123 Secret Capitol Sq",
                "Contributor City": "Madison",
                "Contributor State": "WI",
                "Contributor Zip": "53703",
                "Transaction Type ID": "1",
                "Transaction Type": "Contribution",
                "Transaction Category ID": "12",
                "Transaction Category": "Personal Loan",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # Monetary Disbursement
        _base_tx(
            **{
                "ID": "13900005",
                "Date": "06/18/2026",
                "Amount": "612.50",
                "Payee Name": "Badger Media Buying LLC",
                "Payee Entity Type": "Organization",
                "Payee Address 1": "555 Secret Willy St",
                "Payee Address 2": "Suite 400",
                "Payee City": "Madison",
                "Payee State": "WI",
                "Payee Zip": "53704",
                "Transaction Type ID": "2",
                "Transaction Type": "Disbursement",
                "Transaction Category ID": "43",
                "Transaction Category": "Monetary",
                "Transaction Purpose": "Media - TV",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # Incurred Obligation (excluded from spent_cents, tracked in debts_cents)
        _base_tx(
            **{
                "ID": "13900006",
                "Date": "06/28/2026",
                "Amount": "1250.00",
                "Payee Name": "Dairy State Consulting",
                "Payee Entity Type": "Organization",
                "Payee Address 1": "222 Hidden Mifflin St",
                "Payee City": "Madison",
                "Payee State": "WI",
                "Payee Zip": "53703",
                "Transaction Type ID": "2",
                "Transaction Type": "Disbursement",
                "Transaction Category ID": "37",
                "Transaction Category": "Incurred Obligation",
                "Registrant ID": "01072898",
                "Registrant Name": "Duda for State Senate",
                "Registrant Type": "State Candidate",
                "Reports": "2026 July Continuing (ID: 136001)",
            }
        ),
        # Party General Account contribution
        _base_tx(
            **{
                "ID": "13900007",
                "Date": "05/01/2026",
                "Amount": "150.00",
                "Contributor Name (-> Related Payer Name if applicable)": "Northwoods Donor",
                "Contributor Entity Type": "Individual",
                "Contributor Address 1": "333 Private Tower Ave",
                "Contributor City": "Superior",
                "Contributor State": "WI",
                "Contributor Zip": "54880",
                "Transaction Type ID": "1",
                "Transaction Type": "Contribution",
                "Transaction Category ID": "9",
                "Transaction Category": "Monetary",
                "Registrant ID": "0300059",
                "Registrant Name": "Douglas County Democratic Party",
                "Registrant Type": "Political Party",
                "Reports": "2026 July Continuing (ID: 135687)",
            }
        ),
    ]

    tx_chunk_2 = [
        # Duplicate tx ID from chunk 1 (MUST deduplicate cleanly!)
        tx_chunk_1[0],
        # Independent Expenditure AGAINST Duda for State Senate (with Related Entity Address PII!)
        _base_tx(
            **{
                "ID": "13969883",
                "Date": "11/03/2026",
                "Amount": "17300.00",
                "Payee Name": "Campaign Now LLC",
                "Payee Entity Type": "Organization",
                "Payee Address 1": "444 Secret Water St",
                "Payee City": "Milwaukee",
                "Payee State": "WI",
                "Payee Zip": "53202",
                "Transaction Type ID": "2",
                "Transaction Type": "Disbursement",
                "Transaction Category ID": "33",
                "Transaction Category": "Independent Expenditure",
                "Transaction Purpose": "Media - TV",
                "Related Entity": "Duda for State Senate",
                "Related Entity Type": "Registrant",
                "Related Entity Address 1": "900 Secret Related Ave",
                "Related Entity City": "Madison",
                "Related Entity State": "WI",
                "Related Entity Zip": "53703",
                "Support Stance": "AGAINST",
                "Related Office": "State Senate",
                "Registrant ID": "1100065",
                "Registrant Name": "Jobs First Coalition Political Fund",
                "Registrant Type": "Independent Expenditure Committee",
                "Reports": "2026 Fall Election 72-Hour Reporting of Independent Expenditures (ID: 140076)",
            }
        ),
        # Independent Expenditure FOR candidate
        _base_tx(
            **{
                "ID": "13969884",
                "Date": "11/03/2026",
                "Amount": "5000.00",
                "Payee Name": "Scale-to-Win",
                "Payee Entity Type": "Organization",
                "Payee Address 1": "500 Private Sunset Blvd",
                "Payee City": "Los Angeles",
                "Payee State": "CA",
                "Payee Zip": "90028",
                "Transaction Type ID": "2",
                "Transaction Type": "Disbursement",
                "Transaction Category ID": "33",
                "Transaction Category": "Independent Expenditure",
                "Transaction Purpose": "Media - Phones / Texting",
                "Related Entity": "Crowley for Wisconsin",
                "Related Entity Type": "Registrant",
                "Support Stance": "FOR",
                "Related Office": "Governor",
                "Registrant ID": "1100065",
                "Registrant Name": "Jobs First Coalition Political Fund",
                "Registrant Type": "Independent Expenditure Committee",
                "Reports": "2026 Fall Election 72-Hour Reporting of Independent Expenditures (ID: 140076)",
            }
        ),
        # Incurred Independent Expenditure (unpaid debt, still visible in v_targeted_ies, excluded from cash spent_cents!)
        _base_tx(
            **{
                "ID": "13969885",
                "Date": "11/02/2026",
                "Amount": "2000.00",
                "Payee Name": "Midwest Radio Partners",
                "Payee Entity Type": "Organization",
                "Payee Address 1": "600 Private Park St",
                "Payee City": "Madison",
                "Payee State": "WI",
                "Payee Zip": "53715",
                "Transaction Type ID": "2",
                "Transaction Type": "Disbursement",
                "Transaction Category ID": "34",
                "Transaction Category": "Incurred Independent Expenditure",
                "Transaction Purpose": "Media - Radio",
                "Related Entity": "Crowley for Wisconsin",
                "Related Entity Type": "Registrant",
                "Support Stance": "FOR",
                "Registrant ID": "1100065",
                "Registrant Name": "Jobs First Coalition Political Fund",
                "Registrant Type": "Independent Expenditure Committee",
                "Reports": "2026 Fall Election 72-Hour Reporting of Independent Expenditures (ID: 140076)",
            }
        ),
    ]

    if chunked_tx:
        chunks_dir = snapshot_dir / "chunks"
        _write_csv(chunks_dir / "tx_2026-06-01_2026-06-30.csv", WI_REQUIRED_COLUMNS["transactions"], tx_chunk_1)
        _write_csv(chunks_dir / "tx_2026-11-01_2026-11-15.csv", WI_REQUIRED_COLUMNS["transactions"], tx_chunk_2)
    else:
        _write_csv(snapshot_dir / "transactions.csv", WI_REQUIRED_COLUMNS["transactions"], tx_chunk_1 + tx_chunk_2)

    return snapshot_dir


def test_wi_ethics_adapter_metadata_robots_and_statutory_notice() -> None:
    adapter = WiEthicsAdapter()
    try:
        assert adapter.source_system == WI_SOURCE_SYSTEM == "wi_ethics"
        # Crawl-delay >= 10.5s MUST be enforced on campaignfinance.wi.gov even if caller requests lower
        c_strict = WiEthicsHttpClient(min_request_interval_seconds=1.0)
        try:
            assert c_strict.min_interval >= WI_MIN_CRAWL_DELAY_SECONDS
            assert c_strict.min_interval >= 10.5
        finally:
            c_strict.close()

        # Disallowed robots.txt paths MUST fail closed
        with pytest.raises(ValueError, match="robots.txt"):
            _assert_robots_allowed("https://campaignfinance.wi.gov/browse-data/report/140105")
        with pytest.raises(ValueError, match="robots.txt"):
            _assert_robots_allowed("https://campaignfinance.wi.gov/admin/users")

        # Official URLs MUST NEVER reference disallowed /browse-data/report/
        assert "/browse-data/report/" not in adapter.official_filing_url("140105")
        assert "/browse-data/report/" not in adapter.official_committee_url("01072898")
        assert adapter.fetch_filing_detail("140105") is None

        # Statutory Wis. Stat. § 11.1304(12) non-commercial use notice MUST be present
        exclusions = adapter.coverage_exclusions()
        assert len(exclusions) >= 4
        assert any("11.1304(12)" in (ex.statutory_citation or "") for ex in exclusions)
        assert any("commercial" in ex.description.lower() for ex in exclusions)

        # Helper checks
        assert parse_wi_cents("96359.46") == 9635946
        assert map_wi_committee_type("Independent Expenditure Committee ") == "ie_pac"
        assert map_wi_committee_type("Political Party  -> County") == "party"
        assert map_wi_committee_type("Conduit ") == "pac"
        assert map_wi_report_family("2026 Fall Election 72-Hour Reporting of Independent Expenditures") == ("ie_misc", True)
        assert map_wi_report_family("2026 Fall Election - 72-Hour Contributions") == ("late_notice", True)
        assert map_wi_report_family("2026 July Continuing") == ("semiannual", False)

        # Multiline Registrant Address parsing
        raw_st, city, st, z = parse_wi_multiline_address(
            "2776 S. Arlington Mill Dr. \n#803\nArlington, VA 22206, United States"
        )
        assert raw_st == "2776 S. Arlington Mill Dr., #803"
        assert city == "Arlington"
        assert st == "VA"
        assert z == "22206"
    finally:
        adapter.close()


def test_wi_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_wi_csv_schema("committees", empty).is_valid

    bad = tmp_path / "bad_tx.csv"
    bad.write_text("ID,Amount\n1,100\n", encoding="utf-8")
    res_bad = validate_wi_csv_schema("transactions", bad)
    assert not res_bad.is_valid
    assert any("Support Stance" in err for err in res_bad.errors)

    assert not validate_wi_csv_schema("unknown_role", bad).is_valid

    snap = _write_wi_snapshot(tmp_path / "good", chunked_tx=True)
    assert validate_wi_csv_schema("committees", snap / "committees.csv").is_valid
    assert validate_wi_csv_schema("reports", snap / "reports.csv").is_valid
    tx_res = validate_wi_csv_schema("transactions", snap / "chunks")
    assert tx_res.is_valid
    assert tx_res.row_count == 11  # 7 in chunk 1 + 4 in chunk 2 (incl. 1 dup deduplicated by parser)


def test_wi_parser_reconciliation_segregated_ie_and_privacy_unit(tmp_path: Path) -> None:
    snap = _write_wi_snapshot(tmp_path / "wi_unit", chunked_tx=True)
    adapter = WiEthicsAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 3
        extracted: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "work")
            assert dl.deduplicated is True
            for role, fp in dl.extracted_files.items():
                val = adapter.validate_file_schema(role, fp)
                assert val.is_valid, f"{role}: {val.errors}"
                extracted[role] = fp
        batch = adapter.parse_reports_and_lines(extracted, "batch-wi-unit")
    finally:
        adapter.close()

    assert len(batch.committees) == 3
    by_comm = {c.agency_filer_id: c for c in batch.committees}
    assert by_comm["01072898"].committee_type == "candidate"
    assert by_comm["01072898"].candidate_first_name == "Sarah"
    assert by_comm["01072898"].candidate_last_name == "Duda"
    assert by_comm["01072898"].office_sought == "State Senate"
    assert by_comm["01072898"].district_name == "District 11"
    assert by_comm["01072898"].city == "Madison"
    assert by_comm["01072898"].raw_street_address == "123 Secret Capitol Sq, #803"
    assert by_comm["1100065"].committee_type == "ie_pac"
    assert by_comm["0300059"].committee_type == "party"

    assert len(batch.versions) == 5
    by_fid = {v.agency_filing_id: v for v in batch.versions}
    lr_by_id = {lr.logical_report_id: lr for lr in batch.logical_reports}

    # Candidate July Continuing (136001): Monetary 500 + Conduit 250.25 = 750.25; In-Kind 300; Loan 4000;
    # Monetary Spend 612.50; Incurred Obligation (Debt) 1250
    v_cand = by_fid["136001"]
    assert v_cand.raised_cents == 75025
    assert v_cand.inkind_cents == 30000
    assert v_cand.loans_cents == 400000
    assert v_cand.spent_cents == 61250
    assert v_cand.debts_cents == 125000
    assert v_cand.cash_on_hand_cents is None

    # Termination report sentinel dates (2000..2099) clamped cleanly to 2026-12-02!
    lr_term = lr_by_id[by_fid["140088"].logical_report_id]
    assert lr_term.report_family == "dissolution"
    assert lr_term.period_start == date(2026, 12, 2)
    assert lr_term.period_end == date(2026, 12, 2)

    # Segregated fund party reports: 135687 = semiannual, 137392 = segregated_fund -> ZERO overlap!
    assert lr_by_id[by_fid["135687"].logical_report_id].report_family == "semiannual"
    assert lr_by_id[by_fid["137392"].logical_report_id].report_family == "segregated_fund"

    # IE 72-Hour notice (140076): Paid IE = 17300 + 5000 = 22300; Incurred IE = 2000 in debts_cents
    v_ie = by_fid["140076"]
    assert v_ie.spent_cents == 2230000
    assert v_ie.debts_cents == 200000

    # Deduplication invariant: 10 unique transactions (dup ID 13900001 across chunks deduplicated!)
    assert len(batch.lines) == 10
    line_keys = [(ln.version_id, ln.schedule, ln.agency_item_id) for ln in batch.lines]
    assert len(line_keys) == len(set(line_keys))

    # Strict in-memory reconciliation + BulkLineageIndex check: our_bug=0, unresolved=0
    lineage_idx = BulkLineageIndex(WI_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    for v in batch.versions:
        lr = lr_by_id[v.logical_report_id]
        vlines = [ln for ln in batch.lines if ln.version_id == v.version_id]
        _, _, _, _, lres = lineage_idx.resolve_new_version(
            logical_report=lr, version=v, release_id=1, observed_at=now_ts
        )
        assert lres.version_status != "unresolved"
        recon = reconcile_report(v, vlines, logical_report=lr)
        assert recon.reconciliation_status == "matched"
        assert recon.reconciliation_gap_class == "none"
        assert recon.reconciliation_gap_cents == 0
    assert len(lineage_idx.pending_unresolved_ids) == 0

    # Verify targeted IEs (3 rows: 1 AGAINST linked to Duda committee_ns_id + 2 FOR Crowley)
    ie_lines = [ln for ln in batch.lines if ln.schedule == "ie_direct"]
    assert len(ie_lines) == 3
    against_duda = [ln for ln in ie_lines if ln.targeted_candidate_name == "Duda for State Senate"][0]
    assert against_duda.is_supported is False
    assert against_duda.targeted_candidate_ns_id == "wi_ethics:committee:01072898"
    assert against_duda.amount_cents == 1730000

    # CRITICAL PRIVACY CHECK: zero street addresses, emails, or phones leak into allowlisted fields!
    forbidden_tokens = (
        "123 Secret Capitol",
        "#803",
        "456 Hidden Badger",
        "PO Box 355 Secret",
        "777 Secret Mendota",
        "Apt 2B",
        "888 Private State",
        "999 Leaked Oak",
        "101 Hidden Lake",
        "555 Secret Willy",
        "Suite 400",
        "222 Hidden Mifflin",
        "333 Private Tower",
        "444 Secret Water",
        "900 Secret Related",
        "500 Private Sunset",
        "600 Private Park",
        "campaign@secret-duda.org",
        "treasurer@jobsfirst-private.org",
        "party-treasurer@douglas-hidden.org",
        "393-3832",
        "555-9876",
        "7157182048",
    )
    for c in batch.committees:
        comm_blob = " ".join(
            str(x)
            for x in (
                c.name,
                c.candidate_first_name,
                c.candidate_last_name,
                c.office_sought,
                c.district_name,
                c.city,
                c.state,
                c.zip_code,
            )
            if x
        )
        for token in forbidden_tokens:
            assert token not in comm_blob, f"Leaked PII {token!r} in committee {comm_blob!r}"
    for ln in batch.lines:
        line_blob = " ".join(
            str(x)
            for x in (
                ln.participant_name,
                ln.city,
                ln.state,
                ln.zip_code,
                ln.purpose_description,
                ln.targeted_candidate_name,
                ln.reported_occupation,
            )
            if x
        )
        for token in forbidden_tokens:
            assert token not in line_blob, f"Leaked PII {token!r} in line {line_blob!r}"
        if ln.city:
            assert not any(ch.isdigit() for ch in ln.city)


def test_wi_fast_tier_trpc_stub_parsing() -> None:
    stubs = parse_wi_recent_stubs(
        [
            {
                "id": 140105,
                "name": "2026 Fall Election - 72-Hour Contributions",
                "latestSubmissionAt": "2026-12-08T16:50:15.141Z",
                "reportSubmissions": [
                    {
                        "id": 144850,
                        "reportType": {"code": "CF-3", "isSegregatedFund": False},
                    }
                ],
                "committee": {
                    "assignedCommitteeId": "01072898",
                    "entity": {"name": "Duda for State Senate"},
                },
            },
            {
                "id": 137392,
                "name": "2026 July Continuing",
                "latestSubmissionAt": "2026-09-06T12:00:00.000Z",
                "reportSubmissions": [
                    {"id": 141001, "reportType": {"code": "CF-2S", "isSegregatedFund": True}},
                    {"id": 141000, "reportType": {"code": "CF-2S", "isSegregatedFund": True}},
                ],
                "committee": {
                    "assignedCommitteeId": "0300059",
                    "entity": {"name": "Douglas County Democratic Party"},
                },
            },
        ],
        cycle_year=2026,
    )
    assert len(stubs) == 2
    assert stubs[0].agency_filing_id == "140105"
    assert stubs[0].report_family == "late_notice"
    assert stubs[0].is_fast_notice is True
    assert stubs[0].is_amendment is False
    assert "/browse-data/report/" not in stubs[0].official_url

    assert stubs[1].agency_filing_id == "137392"
    assert stubs[1].report_family == "segregated_fund"
    assert stubs[1].is_amendment is True
    assert stubs[1].agency_amendment_id == ""


def test_wi_expected_filing_calendar_ct_rollover() -> None:
    rules = build_wi_expected_filing_calendar(
        2026, active_committee_ns_ids=["wi_ethics:committee:01072898"]
    )
    assert len(rules) == 8
    # Jan 15, 2026 (Thu) CST -> Jan 16 05:59:59 UTC
    assert rules[0].due_at.astimezone(WI_TZ).date() == date(2026, 1, 15)
    assert rules[0].due_at == datetime(2026, 1, 16, 5, 59, 59, tzinfo=timezone.utc)
    # 2026 Fall Primary is 2nd Tue in Aug = Aug 11 -> 8 days before = Aug 3, 2026 (Mon CDT)
    fall_pre_prim = [r for r in rules if r.report_family == "pre_primary" and r.due_at.month == 8][0]
    assert fall_pre_prim.due_at.astimezone(WI_TZ).date() == date(2026, 8, 3)
    # 2026 September Report is 4th Monday in September = Sep 28, 2026 CDT
    sept = [r for r in rules if r.report_family == "quarterly"][0]
    assert sept.due_at.astimezone(WI_TZ).date() == date(2026, 9, 28)
    # 2026 General is Nov 3 -> 8 days before = Oct 26, 2026 (Mon CDT)
    fall_pre_elec = [r for r in rules if r.report_family == "pre_election" and r.due_at.month == 10][0]
    assert fall_pre_elec.due_at.astimezone(WI_TZ).date() == date(2026, 10, 26)
    assert ZoneInfo("America/Chicago") == WI_TZ


def test_wi_ethics_end_to_end_reconciliation_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_wi_snapshot(tmp_path / "wi_e2e", chunked_tx=True)
    adapter = WiEthicsAdapter(local_dir_override=snap)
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

    assert res.source_system == "wi_ethics"
    assert res.status == "committed"
    assert res.committees_upserted == 3
    assert res.reports_ingested == 5
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="wi_ethics")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == 5

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, targeted_candidate_ns_id, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'wi_ethics'
            ORDER BY amount_cents DESC;
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'wi_ethics';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'wi_ethics';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 3
    assert ie_rows[0]["targeted_candidate_name"] == "Duda for State Senate"
    assert ie_rows[0]["targeted_candidate_ns_id"] == "wi_ethics:committee:01072898"
    assert ie_rows[0]["is_supported"] is False
    assert ie_rows[0]["amount_cents"] == 1730000
    assert ie_rows[1]["targeted_candidate_name"] == "Crowley for Wisconsin"
    assert ie_rows[1]["is_supported"] is True
    assert ie_rows[1]["amount_cents"] == 500000

    # CRITICAL PRIVACY CHECK: zero street addresses, emails, or phones leak into odp_portal_ro views!
    for forbidden in (
        "123 Secret Capitol",
        "#803",
        "456 Hidden Badger",
        "PO Box 355 Secret",
        "777 Secret Mendota",
        "888 Private State",
        "999 Leaked Oak",
        "555 Secret Willy",
        "444 Secret Water",
        "900 Secret Related",
        "campaign@secret-duda.org",
        "treasurer@jobsfirst-private.org",
        "party-treasurer@douglas-hidden.org",
        "393-3832",
        "555-9876",
        "7157182048",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump

"""Unit and Postgres integration tests for Nebraska NADC (`ne_nadc`) StateAdapter."""

from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.ne_nadc import NE_SOURCE_SYSTEM, NeNadcAdapter
from adapters.ne_nadc.client import NeNadcHttpClient
from adapters.ne_nadc.parser import parse_ne_cents
from adapters.ne_nadc.schemas import (
    NE_REQUIRED_COLUMNS,
    iter_ne_lenient_csv_rows,
    validate_ne_csv_schema,
)
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

CONTRIB_HEADERS = list(NE_REQUIRED_COLUMNS["contributions"])
EXPEND_HEADERS = list(NE_REQUIRED_COLUMNS["expenditures"])


def _qrow(headers: list[str], data: dict[str, str]) -> str:
    return ",".join(f'"{data.get(h, "")}"' for h in headers)


def _write_ne_snapshot(
    snapshot_dir: Path,
    *,
    as_zip: bool = True,
    include_malformed: bool = False,
) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    contrib_lines = [_qrow(CONTRIB_HEADERS, {h: h for h in CONTRIB_HEADERS})]
    # 1. Monetary individual contribution ($500) + residential street
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "140487",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Monetary",
                "Receipt Date": "01/15/2026",
                "Receipt Amount": "500",
                "Contributor or Transaction Source Type": "Individual",
                "Contributor or Source Name (Individual Last Name)": "BISHOP",
                "First Name": 'MICHAEL "MIKE"',
                "Address 1": "223 Secret Jackson Ave",
                "Address 2": "Apt 2",
                "City": "SEWARD",
                "State": "NE",
                "Zip": "68434",
                "Filed Date": "04/13/2026",
                "Amended": "Y",
                "Employer": "ACME AG",
                "Occupation": "FARMER",
            },
        )
    )
    # 2. FirstTuesday unitemized placeholder ($250 or less) with '.' City/Addr and '00000' Zip
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "139291",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Monetary",
                "Receipt Date": "02/01/2026",
                "Receipt Amount": "100",
                "Contributor or Transaction Source Type": "Individual",
                "Contributor or Source Name (Individual Last Name)": "FOR THE CALENDAR YEAR < 250.01",
                "First Name": "INDIVIDUALS WHO HAVE CONTRIBUTED DURING THE REPORTING PERIOD, BUT EACH $250 OR LESS",
                "Address 1": ".",
                "City": ".",
                "State": "NE",
                "Zip": "00000",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 3. Loan ($5,000 -> excluded from operating raised_cents, tracked in loans_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "130190",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Loan",
                "Receipt Date": "02/10/2026",
                "Receipt Amount": "5000",
                "Contributor or Transaction Source Type": "Self (Candidate)",
                "Contributor or Source Name (Individual Last Name)": "PILLEN",
                "First Name": "JIM",
                "Address 1": "58125 Hidden Hwy 4",
                "City": "COLUMBUS",
                "State": "NE",
                "Zip": "68601",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 4. In-Kind contribution ($250 -> excluded from cash raised_cents, tracked in inkind_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "130195",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "In-Kind Contribution",
                "Receipt Date": "02/12/2026",
                "Receipt Amount": "250",
                "Description": "EVENT CATERING",
                "Contributor or Transaction Source Type": "Business (For-Profit and Non-Profit entities)",
                "Contributor or Source Name (Individual Last Name)": "CORNHUSKER CATERING LLC",
                "Address 1": "700 Private R Street",
                "City": "LINCOLN",
                "State": "NE",
                "Zip": "68508",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 5. Adjustment to cash (+$750 -> excluded from operating raised_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "130198",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Other Funds Received (Miscellaneous Receipts)",
                "Other Funds Type": "Adjustment to cash",
                "Receipt Date": "02/20/2026",
                "Receipt Amount": "750",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 6. Interest income ($12.50 -> included in operating raised_cents as OTHER_RECEIPT)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "130199",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Other Funds Received (Miscellaneous Receipts)",
                "Other Funds Type": "Interest Income from Campaign Checking Account",
                "Receipt Date": "02/28/2026",
                "Receipt Amount": "12.50",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 7. Ledger-offset update on later Filed Date (05/04/2026): -$500 offset only -> delta_amendment
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "141000",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Receipt Transaction/Contribution Type": "Monetary",
                "Receipt Date": "01/15/2026",
                "Receipt Amount": "-500",
                "Description": "Offset due to update of filed item",
                "Contributor or Transaction Source Type": "Individual",
                "Contributor or Source Name (Individual Last Name)": "BISHOP",
                "First Name": "MICHAEL",
                "City": "SEWARD",
                "State": "NE",
                "Zip": "68434",
                "Filed Date": "05/04/2026",
                "Amended": "N",
            },
        )
    )
    if include_malformed:
        contrib_lines.append('"999999","9999","Candidate Committee","BROKEN","ROW"')

    expend_lines = [_qrow(EXPEND_HEADERS, {h: h for h in EXPEND_HEADERS})]
    # 1. Campaign Expense ($11,000) to consulting firm + Principal Place of Business street address (MUST NOT LEAK!)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99473",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "Campaign Expense",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "03/10/2026",
                "Expenditure Amount": "11000",
                "Description": "REIMBURSEMENT FOR RESEARCH",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "ONE HOUSE STRATEGIES",
                "Address 1": "9789 Secret Otter Trail",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68127",
                "Filed Date": "04/13/2026",
                "Amended": "N",
                "Principal Place of Business": "4810 W SECRET PRAIRIE LAKE RD HASTINGS NE",
            },
        )
    )
    # 2. Third Party Expenditure subvendor ($11,000 -> is_subitem=True, excluded from spent_cents so NO double counting!)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99474",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "Third Party Expenditure",
                "Expenditure Sub Type": "Third Party Expenditure",
                "Expenditure Date": "03/10/2026",
                "Expenditure Amount": "11000",
                "Description": "RESEARCH",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "PUBLIC POLICY POLLING",
                "City": "RALEIGH",
                "State": "NC",
                "Zip": "27601",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 3. Mirrored In-Kind Contribution (Exp) ($250 -> excluded from cash spent_cents)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99475",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "In-Kind Contribution (Exp)",
                "Expenditure Sub Type": "Other",
                "Expenditure Date": "02/12/2026",
                "Expenditure Amount": "250",
                "Description": "EVENT CATERING",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "CORNHUSKER CATERING LLC",
                "City": "LINCOLN",
                "State": "NE",
                "Zip": "68508",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 4. Loan Payment ($1,500) + Debt Payment ($600) + Adjustment to cash ($5,000) -> all excluded from cash spent_cents
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99476",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "Loan Payment",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "03/15/2026",
                "Expenditure Amount": "1500",
                "Payee or Recipient or In-Kind Contributor Type": "Self (Candidate)",
                "Payee or Recipient or In-Kind Contributor Name": "PILLEN",
                "First Name": "JIM",
                "City": "COLUMBUS",
                "State": "NE",
                "Zip": "68601",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99477",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "Debt Payment",
                "Expenditure Sub Type": "Debt Payment",
                "Expenditure Date": "03/20/2026",
                "Expenditure Amount": "600",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "FLYOVER STRATEGIES LLC",
                "City": "LINCOLN",
                "State": "NE",
                "Zip": "68508",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "99478",
                "Org ID": "7688",
                "Filer Type": "Candidate Committee",
                "Filer Name": "JIM PILLEN FOR GOVERNOR",
                "Candidate Name": "JIM PILLEN",
                "Expenditure Transaction Type": "Miscellaneous Expenses",
                "Expenditure Sub Type": "Adjustment to cash",
                "Expenditure Date": "03/25/2026",
                "Expenditure Amount": "5000",
                "Description": "LEGACY SYSTEM OFFSET",
                "Filed Date": "04/13/2026",
                "Amended": "N",
            },
        )
    )
    # 5-6. Explicit Targeted Independent Expenditures with SUPPORT & OPPOSE on PAC-Independent
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "84471",
                "Org ID": "7800",
                "Filer Type": "PAC-Independent",
                "Filer Name": "PRESERVE THE GOOD LIFE",
                "Expenditure Transaction Type": "Independent Expenditure",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "04/01/2026",
                "Expenditure Amount": "6990.50",
                "Description": "DESIGN AND MAIL",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "RED STATE STRATEGIES",
                "Address 1": "300 Hidden Strategy Ln",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68102",
                "Filed Date": "04/13/2026",
                "Support Or Oppose": "SUPPORT",
                "Candidate Name or Ballot Issue": "JOHN FREDRICKSON",
                "Jurisdiction - Office - District or Ballot Description": "NEBRASKA - STATE LEGISLATURE - 20",
                "Amended": "N",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "84472",
                "Org ID": "7800",
                "Filer Type": "PAC-Independent",
                "Filer Name": "PRESERVE THE GOOD LIFE",
                "Expenditure Transaction Type": "Independent Expenditure",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "04/02/2026",
                "Expenditure Amount": "3271.16",
                "Description": "PHONE AND TEXT SERVICE",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "RED STATE STRATEGIES",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68102",
                "Filed Date": "04/13/2026",
                "Support Or Oppose": "OPPOSE",
                "Candidate Name or Ballot Issue": "RICK HOLDCROFT",
                "Jurisdiction - Office - District or Ballot Description": "NEBRASKA - STATE LEGISLATURE - 36",
                "Amended": "N",
            },
        )
    )
    # 7-8. Multi-candidate IE split sharing Expenditure ID 76999 across 2 candidates ($111.11 each)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "76999",
                "Org ID": "7730",
                "Filer Type": "Political Party Committee",
                "Filer Name": "DOUGLAS COUNTY REPUBLICAN PARTY",
                "Expenditure Transaction Type": "Independent Expenditure",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "01/15/2026",
                "Expenditure Amount": "111.11",
                "Description": "PALM CARDS",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "PETERSEN PRINTING",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68127",
                "Filed Date": "01/21/2026",
                "Support Or Oppose": "SUPPORT",
                "Candidate Name or Ballot Issue": "GILBERT AYALA",
                "Jurisdiction - Office - District or Ballot Description": "NEBRASKA - STATE LEGISLATURE - 5",
                "Amended": "N",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "76999",
                "Org ID": "7730",
                "Filer Type": "Political Party Committee",
                "Filer Name": "DOUGLAS COUNTY REPUBLICAN PARTY",
                "Expenditure Transaction Type": "Independent Expenditure",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "01/15/2026",
                "Expenditure Amount": "111.11",
                "Description": "PALM CARDS",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "PETERSEN PRINTING",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68127",
                "Filed Date": "01/21/2026",
                "Support Or Oppose": "SUPPORT",
                "Candidate Name or Ballot Issue": "JULIA PALZER",
                "Jurisdiction - Office - District or Ballot Description": "NEBRASKA - STATE LEGISLATURE - 9",
                "Amended": "N",
            },
        )
    )
    # 9. Non-targeted 'Independent Expenditure' with blank Support Or Oppose & blank Candidate -> stays in 'expenditures'
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "97221",
                "Org ID": "7730",
                "Filer Type": "Political Party Committee",
                "Filer Name": "DOUGLAS COUNTY REPUBLICAN PARTY",
                "Expenditure Transaction Type": "Independent Expenditure",
                "Expenditure Sub Type": "Unknown",
                "Expenditure Date": "01/18/2026",
                "Expenditure Amount": "101.80",
                "Description": "PARADE CANDY",
                "Payee or Recipient or In-Kind Contributor Type": "Business (For-Profit and Non-Profit entities)",
                "Payee or Recipient or In-Kind Contributor Name": "SAM'S CLUB",
                "City": "OMAHA",
                "State": "NE",
                "Zip": "68127",
                "Filed Date": "01/21/2026",
                "Amended": "N",
            },
        )
    )
    # 10. Ind. Expend. Contributor Source over $250 (blank amount -> is_subitem=True, schedule='ie_funding')
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "82159",
                "Org ID": "10340",
                "Filer Type": "Individual Supplemental Filer",
                "Filer Name": "KEVIN HORN",
                "Expenditure Transaction Type": "Ind. Expend. Contributor Source over $250",
                "Expenditure Sub Type": "",
                "Expenditure Date": "03/20/2026",
                "Expenditure Amount": "",
                "Payee or Recipient or In-Kind Contributor Type": "Individual",
                "Payee or Recipient or In-Kind Contributor Name": "HORN",
                "First Name": "KEVIN",
                "City": "YORK1",
                "State": "NE",
                "Zip": "68467",
                "Filed Date": "03/23/2026",
                "Amended": "N",
            },
        )
    )

    for fname, lines in (
        ("2026_ContributionLoanExtract.csv", contrib_lines),
        ("2026_ExpenditureExtract.csv", expend_lines),
    ):
        csv_path = snapshot_dir / fname
        csv_path.write_bytes(("\r\n".join(lines) + "\r\n").encode("cp1252"))
        if as_zip:
            with zipfile.ZipFile(snapshot_dir / f"{fname}.zip", "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(csv_path, arcname=fname)
            csv_path.unlink()

    return snapshot_dir


def test_ne_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "2026_ExpenditureExtract.csv"
    bad_csv.write_text('"Expenditure ID","Org ID"\r\n"1","2"\r\n', encoding="cp1252")
    res = validate_ne_csv_schema("expenditures", bad_csv)
    assert res.is_valid is False
    assert any("Support Or Oppose" in e for e in res.errors)

    bad_role = validate_ne_csv_schema("loans", bad_csv)
    assert bad_role.is_valid is False


def test_ne_lenient_csv_and_cents(tmp_path: Path) -> None:
    csv_path = tmp_path / "ne_lenient.csv"
    csv_path.write_bytes(
        (
            '"A","B","C"\r\n'
            '"He said ""yes"", then left","OMAHA","1"\r\n'
            '"MICHAEL "MIKE" BISHOP","LINCOLN \u2013 NE","2"\r\n'
            '"Line 1\nLine 2","""","3"\r\n'
        ).encode("cp1252")
    )
    rows = list(iter_ne_lenient_csv_rows(csv_path))
    assert rows == [
        ["A", "B", "C"],
        ['He said "yes", then left', "OMAHA", "1"],
        ['MICHAEL "MIKE" BISHOP', "LINCOLN \u2013 NE", "2"],
        ["Line 1\nLine 2", '"', "3"],
    ]

    assert parse_ne_cents("6990.5") == 699050
    assert parse_ne_cents("-785.39") == -78539
    assert parse_ne_cents("($10.05)") == -1005
    assert parse_ne_cents("") == 0


def test_ne_parser_reconciliation_ie_subvendor_privacy_and_calendar(tmp_path: Path) -> None:
    snap = _write_ne_snapshot(tmp_path / "ne_snap", as_zip=True, include_malformed=True)
    adapter = NeNadcAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 2
        file_paths: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "dl")
            file_paths.update(dl.extracted_files)
        for role, fp in file_paths.items():
            assert adapter.validate_file_schema(role, fp).is_valid

        batches = list(adapter.iter_parsed_batches(file_paths, "ne-unit-batch", chunk_size=2))
        assert len(batches) >= 2
        committees = {c.agency_filer_id: c for b in batches for c in b.committees}
        lrs = {lr.logical_report_id: lr for b in batches for lr in b.logical_reports}
        versions = {rv.agency_filing_id: rv for b in batches for rv in b.versions}
        all_lines = [ln for b in batches for ln in b.lines]
        lines_by_vid: dict[str, list] = {}
        for ln in all_lines:
            lines_by_vid.setdefault(ln.version_id, []).append(ln)
        quarantined: dict[str, str] = {}
        for b in batches:
            quarantined.update(b.quarantined_filings)

        assert len(quarantined) == 1
        assert any("9999:malformed:contributions" in k for k in quarantined)

        # Committee types
        assert committees["7688"].committee_type == "candidate"
        assert committees["7800"].committee_type == "ie_pac"
        assert committees["7730"].committee_type == "party"
        assert committees["10340"].committee_type == "other"

        # 7688 on 2026-04-13:
        # Raised: $500 + $100 unitemized + $12.50 interest = $612.50 (Loan $5000, In-Kind $250, Cash Adj $750 excluded)
        # Spent: $11,000 Campaign Expense ONLY (Third Party $11,000 subitem, In-Kind $250, Loan Pay $1500, Debt Pay $600, Cash Adj $5000 excluded)
        v_7688 = versions["7688:2026-04-13"]
        assert v_7688.raised_cents == 61250
        assert v_7688.unitemized_raised_cents == 10000
        assert v_7688.loans_cents == 500000
        assert v_7688.inkind_cents == 25000
        assert v_7688.spent_cents == 1100000
        assert v_7688.agency_amendment_id == "amended"

        # Pure offset batch on 2026-05-04 -> delta_amendment (-$500)
        v_7688_may = versions["7688:2026-05-04"]
        assert v_7688_may.version_status == "delta_amendment"
        assert v_7688_may.raised_cents == -50000

        # Unitemized placeholder normalized cleanly ('.' -> None, '00000' -> None)
        unitem = next(ln for ln in all_lines if ln.agency_item_id == "ne:c:139291")
        assert unitem.tx_code == "CONTRIB_UNITEM"
        assert unitem.participant_name == "Unitemized Individual Contributions ($250 or Less)"
        assert unitem.city is None
        assert unitem.zip_code is None
        assert unitem.raw_street_address is None

        # Third Party Expenditure flagged as subitem
        subv = next(ln for ln in all_lines if ln.agency_item_id == "ne:e:99474")
        assert subv.schedule == "subvendor"
        assert subv.tx_code == "SUBVENDOR"
        assert subv.is_subitem is True
        assert subv.is_excluded_from_cover is True

        # Explicit Support/Oppose IEs + multi-candidate split sharing Expenditure ID 76999
        ie_lines = [ln for ln in all_lines if ln.schedule == "ie_misc"]
        assert len(ie_lines) == 4  # 84471, 84472, 76999 (Ayala), 76999:2 (Palzer) — NOT 97221 (Parade Candy)
        by_iid = {ln.agency_item_id: ln for ln in ie_lines}
        assert by_iid["ne:e:84471"].targeted_candidate_name == "JOHN FREDRICKSON"
        assert by_iid["ne:e:84471"].is_supported is True
        assert by_iid["ne:e:84472"].targeted_candidate_name == "RICK HOLDCROFT"
        assert by_iid["ne:e:84472"].is_supported is False
        assert by_iid["ne:e:76999"].targeted_candidate_name == "GILBERT AYALA"
        assert by_iid["ne:e:76999:2"].targeted_candidate_name == "JULIA PALZER"
        assert versions["7730:2026-01-21"].spent_cents == 11111 + 11111 + 10180

        # Non-targeted IE stays in regular expenditures
        candy = next(ln for ln in all_lines if ln.agency_item_id == "ne:e:97221")
        assert candy.schedule == "expenditures"

        # IE contributor source over $250 -> subitem, schedule='ie_funding'
        ie_src = next(ln for ln in all_lines if ln.agency_item_id == "ne:e:82159")
        assert ie_src.schedule == "ie_funding"
        assert ie_src.is_subitem is True
        assert ie_src.city is None
        assert "YORK1" in (ie_src.raw_street_address or "")

        # Privacy check: zero street leaks in allowlisted fields & Principal Place of Business never leaked
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
            blob = " ".join(
                str(v or "")
                for v in (ln.participant_name, ln.city, ln.state, ln.zip_code, ln.purpose_description)
            )
            assert "4810 W SECRET PRAIRIE" not in blob

        # Lineage & reconciliation: 0 unresolved, 0 our_bug
        idx = BulkLineageIndex(NE_SOURCE_SYSTEM)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        for rv in versions.values():
            lr = lrs[rv.logical_report_id]
            res_lr, _, _, _, lres = idx.resolve_new_version(
                logical_report=lr,
                version=rv,
                release_id=1,
                observed_at=now,
            )
            assert lres.version_status != "unresolved"
            rec = reconcile_report(
                rv.model_copy(update={"version_status": lres.version_status}),
                lines_by_vid.get(rv.version_id, []),
                logical_report=res_lr,
            )
            assert rec.reconciliation_gap_class == "none"
            assert rec.reconciliation_status == "matched"
        assert not idx.pending_unresolved_ids

        # Statutory calendar (America/Chicago CT with weekend & holiday rollovers)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == len(committees) * 8
        sample_rules = rules[:8]
        # 2026-01-31 (Sat) -> Mon Feb 2, 2026 23:59:59 CST = 2026-02-03 05:59:59Z
        assert sample_rules[0].due_at == datetime(2026, 2, 3, 5, 59, 59, tzinfo=timezone.utc)
        # 1st Pre-Primary: Apr 12 (Sun) -> Mon Apr 13, 2026 23:59:59 CDT = 2026-04-14 04:59:59Z
        assert sample_rules[1].due_at == datetime(2026, 4, 14, 4, 59, 59, tzinfo=timezone.utc)
        # 2nd Pre-Primary: May 2 (Sat) -> Mon May 4, 2026 23:59:59 CDT = 2026-05-05 04:59:59Z
        assert sample_rules[2].due_at == datetime(2026, 5, 5, 4, 59, 59, tzinfo=timezone.utc)
        # Post-Primary: Jun 21 (Sun) -> Mon Jun 22, 2026 23:59:59 CDT = 2026-06-23 04:59:59Z
        assert sample_rules[3].due_at == datetime(2026, 6, 23, 4, 59, 59, tzinfo=timezone.utc)
        # 1st Pre-General: Oct 4 (Sun) -> Mon Oct 5, 2026 23:59:59 CDT = 2026-10-06 04:59:59Z
        assert sample_rules[4].due_at == datetime(2026, 10, 6, 4, 59, 59, tzinfo=timezone.utc)
        # 2nd Pre-General: Oct 24 (Sat) -> Mon Oct 26, 2026 23:59:59 CDT = 2026-10-27 04:59:59Z
        assert sample_rules[5].due_at == datetime(2026, 10, 27, 4, 59, 59, tzinfo=timezone.utc)
        # Post-General: Dec 13 (Sun) -> Mon Dec 14, 2026 23:59:59 CST = 2026-12-15 05:59:59Z
        assert sample_rules[6].due_at == datetime(2026, 12, 15, 5, 59, 59, tzinfo=timezone.utc)

        assert adapter.official_committee_url("7688").endswith("OrganizationDetail.aspx?OrgID=7688")
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("7688:2026-04-13") is None
        assert len(adapter.coverage_exclusions()) >= 3
    finally:
        adapter.close()


def test_ne_http_client_head_and_dedup_cache(tmp_path: Path) -> None:
    snap = _write_ne_snapshot(tmp_path / "src", as_zip=True)
    zip_bytes = (snap / "2026_ContributionLoanExtract.csv.zip").read_bytes()
    get_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_count
        hdrs = {
            "Last-Modified": "Tue, 08 Dec 2026 08:26:07 GMT",
            "Content-Length": str(len(zip_bytes)),
            "ETag": '"ne-etag-1"',
        }
        if req.method == "HEAD":
            return httpx.Response(200, headers=hdrs)
        get_count += 1
        return httpx.Response(200, content=zip_bytes, headers=hdrs)

    client = NeNadcHttpClient(transport=httpx.MockTransport(handler))
    adapter = NeNadcAdapter(client=client)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert manifest.archives[0].remote_size_bytes == len(zip_bytes)
        dl1 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl1.deduplicated is False
        assert get_count == 1
        dl2 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl2.deduplicated is True
        assert get_count == 1
    finally:
        adapter.close()


def test_ne_nadc_end_to_end_ingest_privacy_ie_and_reconciliation(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap = _write_ne_snapshot(tmp_path / "ne_snap_pg", as_zip=True, include_malformed=False)
    adapter = NeNadcAdapter(local_dir_override=snap)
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
    assert res.unresolved_count == 0
    assert verify_reconciliation_invariants(db_conn, source_system=NE_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (NE_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) == 19
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in (
                "223 Secret Jackson",
                "58125 Hidden Hwy",
                "700 Private R Street",
                "9789 Secret Otter",
                "4810 W SECRET PRAIRIE",
                "300 Hidden Strategy",
                "YORK1",
            ):
                assert secret not in blob

        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents DESC;
            """,
            (NE_SOURCE_SYSTEM,),
        )
        ies = cur.fetchall()
        assert len(ies) == 4
        by_target = {r["targeted_candidate_name"]: r for r in ies}
        assert by_target["JOHN FREDRICKSON"]["is_supported"] is True
        assert by_target["JOHN FREDRICKSON"]["amount_cents"] == 699050
        assert by_target["RICK HOLDCROFT"]["is_supported"] is False
        assert by_target["RICK HOLDCROFT"]["amount_cents"] == 327116
        assert by_target["GILBERT AYALA"]["amount_cents"] == 11111
        assert by_target["JULIA PALZER"]["amount_cents"] == 11111

        cur.execute(
            """
            SELECT raised_cents, spent_cents, loans_cents, inkind_cents
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id = '7688:2026-04-13';
            """,
            (NE_SOURCE_SYSTEM,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row["raised_cents"] == 61250
        assert row["spent_cents"] == 1100000
        assert row["loans_cents"] == 500000
        assert row["inkind_cents"] == 25000

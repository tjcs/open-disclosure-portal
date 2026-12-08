"""Unit and Postgres integration tests for Alabama FCPA (`al_fcpa`) StateAdapter."""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.al_fcpa import AL_SOURCE_SYSTEM, AlFcpaAdapter
from adapters.al_fcpa.client import AlFcpaHttpClient, parse_al_catalog_timestamp
from adapters.al_fcpa.parser import parse_al_cents
from adapters.al_fcpa.schemas import (
    AL_REQUIRED_COLUMNS,
    iter_al_fcpa_rows,
    validate_al_csv_schema,
)
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

CASH_HDR = list(AL_REQUIRED_COLUMNS["cash_contributions"])
INKIND_HDR = list(AL_REQUIRED_COLUMNS["inkind_contributions"])
OTHER_HDR = list(AL_REQUIRED_COLUMNS["other_receipts"])
EXPEND_HDR = list(AL_REQUIRED_COLUMNS["expenditures"])


def _row(headers: list[str], data: dict[str, str]) -> str:
    return ",".join(data.get(h, "") for h in headers)


def _write_al_snapshot(
    snapshot_dir: Path,
    *,
    as_zip: bool = True,
    include_malformed: bool = False,
) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Cash contributions (note: AL duplicates In-Kind rows inside CashContributionsExtract!)
    cash_lines = [",".join(CASH_HDR)]
    # Row 1: Itemized Cash ($500) + residential street + Pike Rd municipality normalization
    cash_lines.append(
        _row(
            CASH_HDR,
            {
                "CommitteeId": "31526",
                "ContributionAmount": "500.00",
                "ContributionDate": "03/10/2026",
                "LastName": "Williamson",
                "FirstName": "Warren",
                "MI": "A",
                "Suffix": "Jr.",
                "Address1": "729 Secret Wagon Wheel Rd",
                "City": "PIKE RD",
                "State": "AL",
                "Zip": "36064",
                "ContributionID": "1401186",
                "FiledDate": "04/02/2026",
                "ContributionType": "Cash (Itemized)",
                "ContributorType": "Individual",
                "CommitteeType": "Principal Campaign Committee",
                "CommitteeName": "",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    # Row 2: Unquoted embedded newline in Address1 + stray literal quote in City (`"Forest Park`)
    cash_lines.append(
        "31526,200.00,03/12/2026,Smith,Patrick,, ,402 Hidden Commons St.\n"
        '#4,"Forest Park,GA,30297,1584609,04/02/2026,Cash (Non-Itemized),Individual,'
        "Principal Campaign Committee,,AARON ROPER,Y"
    )
    # Row 3: In-Kind row duplicated in InKindContributionsExtract (ID 1386065 -> enriched with Advertising, NOT double-counted!)
    cash_lines.append(
        _row(
            CASH_HDR,
            {
                "CommitteeId": "31526",
                "ContributionAmount": "326.40",
                "ContributionDate": "03/15/2026",
                "LastName": "ROPER",
                "FirstName": "AARON",
                "MI": "L",
                "Suffix": " ",
                "Address1": "608 Private Furniss Ave",
                "City": "SELMA",
                "State": "AL",
                "Zip": "36701",
                "ContributionID": "1386065",
                "FiledDate": "04/02/2026",
                "ContributionType": "In-Kind (Itemized)",
                "ContributorType": "Individual",
                "CommitteeType": "Principal Campaign Committee",
                "CommitteeName": "",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    # Row 4: Returned (Cash Only) -> excluded from operating raised_cents + dirty street in City
    cash_lines.append(
        _row(
            CASH_HDR,
            {
                "CommitteeId": "31526",
                "ContributionAmount": "40.00",
                "ContributionDate": "03/18/2026",
                "LastName": "ActBlue",
                "Address1": "112 Industrial Pkwy",
                "City": "655 Old Big Cove Rd SE",
                "State": "AL",
                "Zip": "36571",
                "ContributionID": "1589960",
                "FiledDate": "04/02/2026",
                "ContributionType": "Cash (Itemized)",
                "ContributorType": "Returned (Cash Only)",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    # Row 5: Non-Itemized Employee Payroll Contribution ($150) + Owens Cross Rd municipality
    cash_lines.append(
        _row(
            CASH_HDR,
            {
                "CommitteeId": "34387",
                "ContributionAmount": "150.00",
                "ContributionDate": "05/05/2026",
                "City": "Owens Cross Rd",
                "State": "AL",
                "Zip": "35763",
                "ContributionID": "1600100",
                "FiledDate": "06/02/2026",
                "ContributionType": "Non-Itemized Employee Payroll Contribution",
                "ContributorType": "Individual",
                "CommitteeType": "Political Action Committee",
                "CommitteeName": "Forge the Future Project",
                "Amended": "N",
            },
        )
    )
    if include_malformed:
        cash_lines.append("99999,10.00,01/01/2026,only,few,cols")

    # 2. In-Kind Contributions (ID 1386065 duplicates cash row 3; ID 1999999 is ik-only with numeric State='2' -> AL)
    inkind_lines = [",".join(INKIND_HDR)]
    inkind_lines.append(
        _row(
            INKIND_HDR,
            {
                "CommitteeId": "31526",
                "ContributionAmount": "326.40",
                "ContributionDate": "03/15/2026",
                "LastName": "ROPER",
                "FirstName": "AARON",
                "MI": "L",
                "Address1": "608 Private Furniss Ave",
                "City": "SELMA",
                "State": "2",
                "Zip": "36701",
                "InKindContributionID": "1386065",
                "FiledDate": "04/02/2026",
                "ContributionType": "In-Kind (Itemized)",
                "ContributorType": "Individual",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
                "NatureOfInKindContribution": "Advertising",
            },
        )
    )
    inkind_lines.append(
        _row(
            INKIND_HDR,
            {
                "CommitteeId": "31526",
                "ContributionAmount": "75.00",
                "ContributionDate": "03/20/2026",
                "LastName": "Delta Printing",
                "Address1": "55 Secret Print Way",
                "City": "Montgomery",
                "State": "2",
                "Zip": "36104",
                "InKindContributionID": "1999999",
                "FiledDate": "04/02/2026",
                "ContributionType": "In-Kind (Itemized)",
                "ContributorType": "Group/Business/Corporation",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
                "NatureOfInKindContribution": "Printing",
            },
        )
    )

    # 3. Other Receipts (Loan w/ EndorserAddress that must NEVER leak + Interest + Return Contribution / Check)
    other_lines = [",".join(OTHER_HDR)]
    other_lines.append(
        _row(
            OTHER_HDR,
            {
                "CommitteeId": "31526",
                "ReceiptAmount": "10000.00",
                "ReceiptDate": "03/02/2026",
                "LastName": "Roper",
                "FirstName": "Aaron",
                "Address1": "608 Private Furniss Ave",
                "City": "Selma",
                "State": "AL",
                "Zip": "36701",
                "ReceiptID": "1447478",
                "FiledDate": "04/02/2026",
                "ReceiptType": "Loan",
                "ReceiptSourceType": "Individual",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
                "EndorserName1": "Cody Nugent",
                "EndorserAddress1": "155 Secret Endorser Circle Boaz AL 35957",
                "EndorserGuaranteedAMT1": "10000.00",
            },
        )
    )
    other_lines.append(
        _row(
            OTHER_HDR,
            {
                "CommitteeId": "31526",
                "ReceiptAmount": "12.50",
                "ReceiptDate": "03/28/2026",
                "LastName": "First Alabama Bank",
                "Address1": "200 Bank Plaza",
                "City": "Montgomery",
                "State": "AL",
                "Zip": "36104",
                "ReceiptID": "1474057",
                "FiledDate": "04/02/2026",
                "ReceiptType": "Interest",
                "ReceiptSourceType": "Group / Business / Corporation",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    other_lines.append(
        _row(
            OTHER_HDR,
            {
                "CommitteeId": "31526",
                "ReceiptAmount": "250.00",
                "ReceiptDate": "03/29/2026",
                "LastName": "Bad Check Donor",
                "Address1": "99 Bounce Rd",
                "City": "Mobile",
                "State": "AL",
                "Zip": "36602",
                "ReceiptID": "1474058",
                "FiledDate": "04/02/2026",
                "ReceiptType": "Return Contribution / Check",
                "ReceiptSourceType": "Individual",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )

    # 4. Expenditures (embedded newline, business w/ stray Jr., Loan Repayment, Refund, PAC IEs, non-IE PCC)
    expend_lines = [",".join(EXPEND_HDR)]
    # Row 1: Business with stray Jr. suffix (must NOT become 'AT&T Jr.') + embedded newline in Explanation
    expend_lines.append(
        "31526,382.82,03/14/2026,AT&T,,,Jr.,4419 Secret Rangeline Rd Ste D,MOBILE,AL,36619,Campaign phone\n"
        "Monthly plan purchase,1421413,04/02/2026,Administrative,Itemized,"
        "Principal Campaign Committee, ,AARON ROPER,N"
    )
    # Row 2: Loan Repayment -> excluded from operating spent_cents
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "31526",
                "ExpenditureAmount": "1000.00",
                "ExpenditureDate": "03/25/2026",
                "LastName": "Roper",
                "FirstName": "Aaron",
                "Address1": "608 Private Furniss Ave",
                "City": "Selma",
                "State": "AL",
                "Zip": "36701",
                "Explanation": "Partial loan repayment",
                "ExpenditureID": "1421414",
                "FiledDate": "04/02/2026",
                "Purpose": "Loan Repayment",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    # Row 3: PCC mentioning electioneering disclosure rules -> NOT an IE!
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "31526",
                "ExpenditureAmount": "339.70",
                "ExpenditureDate": "03/26/2026",
                "LastName": "Local Print Shop",
                "Address1": "10 Main St",
                "City": "Selma",
                "State": "AL",
                "Zip": "36701",
                "Explanation": "Order for 2 000 leaflets that comply with electioneering disclosure rules",
                "ExpenditureID": "1421415",
                "FiledDate": "04/02/2026",
                "Purpose": "Advertising",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Principal Campaign Committee",
                "CandidateName": "AARON ROPER",
                "Amended": "N",
            },
        )
    )
    # Row 4: PAC IE supporting Garlan Gudger (SD-04) -> schedule='ie_misc', is_supported=True
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "34387",
                "ExpenditureAmount": "40834.00",
                "ExpenditureDate": "05/08/2026",
                "LastName": "FP1 Strategies LLC",
                "Address1": "3001 Secret Washington Blvd",
                "City": "Arlington",
                "State": "VA",
                "Zip": "22201",
                "Explanation": "Digital Ads Supporting Garlan Gudger (SD-04)",
                "ExpenditureID": "1700001",
                "FiledDate": "06/02/2026",
                "Purpose": "Other",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Political Action Committee",
                "CommitteeName": "Forge the Future Project",
                "Amended": "N",
            },
        )
    )
    # Row 5: PAC IE district-first form ("Supporting SD-21 (Gerald Allen)")
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "34387",
                "ExpenditureAmount": "3758.37",
                "ExpenditureDate": "05/10/2026",
                "LastName": "FP1 Strategies LLC",
                "Address1": "3001 Secret Washington Blvd",
                "City": "Arlington",
                "State": "VA",
                "Zip": "22201",
                "Explanation": "Phone Calls Supporting SD-21 (Gerald Allen)",
                "ExpenditureID": "1700002",
                "FiledDate": "06/02/2026",
                "Purpose": "Other",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Political Action Committee",
                "CommitteeName": "Forge the Future Project",
                "Amended": "N",
            },
        )
    )
    # Row 6: PAC IE opposing Aaron Thomas HD-10 -> is_supported=False
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "34561",
                "ExpenditureAmount": "29299.10",
                "ExpenditureDate": "05/12/2026",
                "LastName": "Majority Strategies",
                "Address1": "900 Private Media Ln",
                "City": "Ponte Vedra",
                "State": "FL",
                "Zip": "32082",
                "Explanation": "Direct Mail Oppose Aaron Thomas HD-10",
                "ExpenditureID": "1700003",
                "FiledDate": "06/02/2026",
                "Purpose": "Other",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Political Action Committee",
                "CommitteeName": "American Future",
                "Amended": "N",
            },
        )
    )
    # Row 7: PAC "Opposition Research" -> NOT an IE!
    expend_lines.append(
        _row(
            EXPEND_HDR,
            {
                "CommitteeId": "34561",
                "ExpenditureAmount": "5000.00",
                "ExpenditureDate": "05/13/2026",
                "LastName": "Research Associates",
                "Address1": "800 Secret Research Ave",
                "City": "Birmingham",
                "State": "AL",
                "Zip": "35203",
                "Explanation": "Opposition Research",
                "ExpenditureID": "1700004",
                "FiledDate": "06/02/2026",
                "Purpose": "Consultants/Polling",
                "ExpenditureType": "Itemized",
                "CommitteeType": "Political Action Committee",
                "CommitteeName": "American Future",
                "Amended": "N",
            },
        )
    )

    files = [
        ("2026_CashContributionsExtract1.csv", "2026_CashContributionsExtract.csv.zip", cash_lines),
        ("2026_InKindContributionsExtract1.csv", "2026_InKindContributionsExtract.csv.zip", inkind_lines),
        ("2026_OtherReceiptsExtract1.csv", "2026_OtherReceiptsExtract.csv.zip", other_lines),
        ("2026_ExpendituresExtract1.csv", "2026_ExpendituresExtract.csv.zip", expend_lines),
    ]

    for csv_name, zip_name, lines in files:
        content = ("\n".join(lines) + "\n").encode("utf-8")
        if as_zip:
            with zipfile.ZipFile(snapshot_dir / zip_name, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(csv_name, content)
        else:
            (snapshot_dir / csv_name).write_bytes(content)

    return snapshot_dir


def test_al_lenient_csv_stitching_and_cents(tmp_path: Path) -> None:
    snap = _write_al_snapshot(tmp_path / "raw", as_zip=False)
    cash_rows = list(iter_al_fcpa_rows(snap / "2026_CashContributionsExtract1.csv"))
    assert len(cash_rows) == 6  # 1 header + 5 logical rows (stitched embedded newline!)
    assert cash_rows[2][1][7] == "402 Hidden Commons St. #4"
    assert cash_rows[2][1][8] == '"Forest Park'

    exp_rows = list(iter_al_fcpa_rows(snap / "2026_ExpendituresExtract1.csv"))
    assert len(exp_rows) == 8  # 1 header + 7 logical rows
    assert exp_rows[1][1][11] == "Campaign phone Monthly plan purchase"

    assert parse_al_cents("326.40") == 32640
    assert parse_al_cents("-50.00") == -5000
    assert parse_al_cents("($12.34)") == -1234
    assert parse_al_cents("") == 0

    ts = parse_al_catalog_timestamp("DEC 08, 2026 02:34 AM")
    assert ts == datetime(2026, 12, 8, 8, 34, 0, tzinfo=timezone.utc)


def test_al_schema_validation_fail_closed(tmp_path: Path) -> None:
    snap = _write_al_snapshot(tmp_path / "raw", as_zip=False)
    for role, fname, expected_rows in (
        ("cash_contributions", "2026_CashContributionsExtract1.csv", 5),
        ("inkind_contributions", "2026_InKindContributionsExtract1.csv", 2),
        ("other_receipts", "2026_OtherReceiptsExtract1.csv", 3),
        ("expenditures", "2026_ExpendituresExtract1.csv", 7),
    ):
        res = validate_al_csv_schema(role, snap / fname)
        assert res.is_valid is True
        assert res.row_count == expected_rows

    bad_csv = tmp_path / "broken.csv"
    bad_csv.write_text("CommitteeId,ContributionAmount\n1,10.00\n", encoding="utf-8")
    res_bad = validate_al_csv_schema("cash_contributions", bad_csv)
    assert res_bad.is_valid is False
    assert any("Missing required columns" in e for e in res_bad.errors)

    res_unknown = validate_al_csv_schema("unknown_role", bad_csv)
    assert res_unknown.is_valid is False

    res_missing = validate_al_csv_schema("expenditures", tmp_path / "nope.csv")
    assert res_missing.is_valid is False


def test_al_parse_dedup_inkind_accounting_privacy_ie_and_reconciliation(tmp_path: Path) -> None:
    snap = _write_al_snapshot(tmp_path / "snap", as_zip=True, include_malformed=True)
    adapter = AlFcpaAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 4
        file_paths: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "cache")
            for role, path in dl.extracted_files.items():
                assert adapter.validate_file_schema(role, path).is_valid
                file_paths[role] = path

        chunks = list(adapter.iter_parsed_batches(file_paths, "al-test-batch", chunk_size=2))
        assert len(chunks) >= 2

        committees = {c.committee_ns_id: c for ch in chunks for c in ch.committees}
        lrs = {lr.logical_report_id: lr for ch in chunks for lr in ch.logical_reports}
        versions = {rv.version_id: rv for ch in chunks for rv in ch.versions}
        all_lines = [ln for ch in chunks for ln in ch.lines]
        quarantined: dict[str, str] = {}
        for ch in chunks:
            quarantined.update(ch.quarantined_filings)

        # Malformed row quarantined cleanly
        assert len(quarantined) == 1
        assert len(committees) == 3

        # Duplicate In-Kind ID 1386065 emitted ONCE (total 16 valid lines, NOT 17!)
        assert len(all_lines) == 16
        ik_1386065 = [ln for ln in all_lines if ln.agency_item_id == "C:1386065"]
        assert len(ik_1386065) == 1
        assert ik_1386065[0].schedule == "inkind"
        assert ik_1386065[0].purpose_description == "Advertising"
        assert ik_1386065[0].state == "AL"

        # ik-only row 1999999 resolved numeric State='2' -> 'AL'
        ik_only = next(ln for ln in all_lines if ln.agency_item_id == "C:1999999")
        assert ik_only.state == "AL"
        assert ik_only.schedule == "inkind"

        # Monthly ledger 31526:2026-03 accounting:
        # raised = $500 (cash) + $200 (non-itemized) + $12.50 (interest) = $712.50 (71250c)
        # excluded: $326.40 + $75.00 inkind (40140c), $10,000 loan (1000000c), $40 returned, $250 return check
        # spent = $382.82 (AT&T) + $339.70 (print shop) = $722.52 (72252c); $1,000 loan repayment excluded
        v_mar = versions["al_fcpa:report:31526:2026-03"]
        assert v_mar.raised_cents == 71250
        assert v_mar.unitemized_raised_cents == 20000
        assert v_mar.inkind_cents == 40140
        assert v_mar.loans_cents == 1000000
        assert v_mar.spent_cents == 72252
        assert v_mar.agency_amendment_id == "amended"

        # Stray 'Jr.' suffix NOT appended to business row AT&T, kept on Warren A Williamson Jr.
        att_line = next(ln for ln in all_lines if ln.agency_item_id == "E:1421413")
        assert att_line.participant_name == "AT&T"
        warren_line = next(ln for ln in all_lines if ln.agency_item_id == "C:1401186")
        assert warren_line.participant_name == "Warren A Williamson Jr."
        assert warren_line.city == "Pike Road"

        # Municipality normalization & strict address privacy isolation (0 leaks, EndorserAddress never exposed)
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
            for pub_field in (ln.participant_name, ln.city, ln.state, ln.zip_code, ln.purpose_description):
                if pub_field:
                    assert "Secret" not in pub_field
                    assert "Hidden" not in pub_field
                    assert "Private" not in pub_field
                    assert "Endorser" not in pub_field
        ret_line = next(ln for ln in all_lines if ln.agency_item_id == "C:1589960")
        assert ret_line.city is None
        assert "655 Old Big Cove Rd SE" in (ret_line.raw_street_address or "")
        stitched = next(ln for ln in all_lines if ln.agency_item_id == "C:1584609")
        assert stitched.city == "Forest Park"
        assert stitched.raw_street_address == "402 Hidden Commons St. #4"
        payroll = next(ln for ln in all_lines if ln.agency_item_id == "C:1600100")
        assert payroll.city == "Owens Cross Roads"

        # Targeted IEs: exactly 3 PAC IEs (excludes PCC self-spending and Opposition Research)
        ie_lines = [ln for ln in all_lines if ln.schedule == "ie_misc"]
        assert len(ie_lines) == 3
        ie_by_id = {ln.agency_item_id: ln for ln in ie_lines}
        assert ie_by_id["E:1700001"].targeted_candidate_name == "Garlan Gudger"
        assert ie_by_id["E:1700001"].is_supported is True
        assert ie_by_id["E:1700002"].targeted_candidate_name == "Gerald Allen"
        assert ie_by_id["E:1700002"].is_supported is True
        assert ie_by_id["E:1700003"].targeted_candidate_name == "Aaron Thomas"
        assert ie_by_id["E:1700003"].is_supported is False

        # Lineage & reconciliation: 0 unresolved, 0 our_bug, 100% matched
        lines_by_vid: dict[str, list] = {}
        for ln in all_lines:
            lines_by_vid.setdefault(ln.version_id, []).append(ln)
        idx = BulkLineageIndex(AL_SOURCE_SYSTEM)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        for rv in versions.values():
            lr = lrs[rv.logical_report_id]
            res_lr, _, _, _, lres = idx.resolve_new_version(
                logical_report=lr, version=rv, release_id=1, observed_at=now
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

        # Calendar (America/Chicago CT, 13 deadlines in even election year: prior annual + 11 monthly + year-end)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == len(committees) * 13
        jan_monthly = next(
            r for r in rules if r.report_family == "monthly" and r.period_start.month == 1  # type: ignore[union-attr]
        )
        # 2nd business day of Feb 2026 = Tue Feb 3, 2026 23:59:59 CST -> Feb 4 05:59:59 UTC
        assert jan_monthly.due_at == datetime(2026, 2, 4, 5, 59, 59, tzinfo=timezone.utc)
        assert adapter.official_committee_url("31526").endswith("committeeIdStr=31526")
        assert adapter.official_filing_url("31526:2026-03").endswith("committeeIdStr=31526")
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("31526:2026-03") is None
        assert len(adapter.coverage_exclusions()) >= 3
    finally:
        adapter.close()


def test_al_http_client_dynamic_catalog_and_cache(tmp_path: Path) -> None:
    snap = _write_al_snapshot(tmp_path / "src", as_zip=True)
    zip_bytes_by_id = {
        "54": (snap / "2026_CashContributionsExtract.csv.zip").read_bytes(),
        "53": (snap / "2026_InKindContributionsExtract.csv.zip").read_bytes(),
        "56": (snap / "2026_OtherReceiptsExtract.csv.zip").read_bytes(),
        "55": (snap / "2026_ExpendituresExtract.csv.zip").read_bytes(),
    }
    catalog_payload = {
        "success": True,
        "data": {
            "list": [
                {"DATATYPE": "Cash Contribution", "YEAR": 2026, "LASTUPDATED": "DEC 08, 2026 02:34 AM", "LASTUPDATEDRAW": "Dec 8, 2026, 2:34:00 AM", "DOWNLOAD": 54},
                {"DATATYPE": "In-Kind Contribution", "YEAR": 2026, "LASTUPDATED": "DEC 08, 2026 02:34 AM", "LASTUPDATEDRAW": "Dec 8, 2026, 2:34:00 AM", "DOWNLOAD": 53},
                {"DATATYPE": "Other Receipts", "YEAR": 2026, "LASTUPDATED": "DEC 08, 2026 02:34 AM", "LASTUPDATEDRAW": "Dec 8, 2026, 2:34:00 AM", "DOWNLOAD": 56},
                {"DATATYPE": "Expenditure", "YEAR": 2026, "LASTUPDATED": "DEC 08, 2026 02:34 AM", "LASTUPDATEDRAW": "Dec 8, 2026, 2:34:00 AM", "DOWNLOAD": 55},
                {"DATATYPE": "Expenditure", "YEAR": 2025, "LASTUPDATED": "DEC 08, 2026 02:34 AM", "LASTUPDATEDRAW": "Dec 8, 2026, 2:34:00 AM", "DOWNLOAD": 11},
            ]
        },
    }
    dl_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal dl_calls
        page = req.url.params.get("page", "")
        if "transactiondatadownloadsresults" in page:
            return httpx.Response(200, text=json.dumps(catalog_payload))
        if page == "getTransactionData":
            dl_calls += 1
            dl_id = req.url.params.get("id", "")
            return httpx.Response(200, content=zip_bytes_by_id[dl_id])
        return httpx.Response(404)

    client = AlFcpaHttpClient(transport=httpx.MockTransport(handler))
    adapter = AlFcpaAdapter(client=client)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 4
        assert manifest.metadata["catalog_download_ids"]["cash_contributions"] == 54
        assert "id=54" in manifest.archives[0].url

        dl1 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl1.deduplicated is False
        assert dl_calls == 1
        dl2 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl2.deduplicated is True
        assert dl_calls == 1  # Reused cached ZIP on matching catalog LASTUPDATED
    finally:
        adapter.close()


def test_al_fcpa_end_to_end_ingest_privacy_ie_and_reconciliation(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap = _write_al_snapshot(tmp_path / "al_snap_pg", as_zip=True, include_malformed=False)
    adapter = AlFcpaAdapter(local_dir_override=snap)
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
    assert verify_reconciliation_invariants(db_conn, source_system=AL_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        # Privacy check: zero residential streets or endorser addresses in allowlisted views
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (AL_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) == 16
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in (
                "729 Secret Wagon",
                "402 Hidden Commons",
                "608 Private Furniss",
                "155 Secret Endorser",
                "4419 Secret Rangeline",
                "3001 Secret Washington",
                "900 Private Media",
                "655 Old Big Cove",
            ):
                assert secret not in blob

        # Targeted IEs surfaced in v_targeted_ies
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents DESC;
            """,
            (AL_SOURCE_SYSTEM,),
        )
        ies = cur.fetchall()
        assert len(ies) == 3
        assert ies[0]["targeted_candidate_name"] == "Garlan Gudger"
        assert ies[0]["is_supported"] is True
        assert ies[0]["amount_cents"] == 4083400
        assert ies[1]["targeted_candidate_name"] == "Aaron Thomas"
        assert ies[1]["is_supported"] is False
        assert ies[2]["targeted_candidate_name"] == "Gerald Allen"
        assert ies[2]["is_supported"] is True

        # Reconciled monthly ledger totals for 31526:2026-03
        cur.execute(
            """
            SELECT raised_cents, spent_cents, loans_cents, inkind_cents
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id = '31526:2026-03';
            """,
            (AL_SOURCE_SYSTEM,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row["raised_cents"] == 71250
        assert row["spent_cents"] == 72252
        assert row["loans_cents"] == 1000000
        assert row["inkind_cents"] == 40140

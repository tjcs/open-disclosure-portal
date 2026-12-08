"""Unit and Postgres integration tests for Louisiana Board of Ethics (`la_ethics`) StateAdapter."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.la_ethics import LA_SOURCE_SYSTEM, LaEthicsAdapter
from adapters.la_ethics.client import LaEthicsHttpClient, la_cycle_window
from adapters.la_ethics.parser import parse_la_cents, parse_la_date
from adapters.la_ethics.schemas import LA_REQUIRED_COLUMNS, validate_la_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

CONTRIB_HDR = list(LA_REQUIRED_COLUMNS["contributions"])
EXPEND_HDR = list(LA_REQUIRED_COLUMNS["expenditures"])
LOAN_HDR = list(LA_REQUIRED_COLUMNS["loans"])


def _csv_text(headers: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([r.get(h, "") for h in headers])
    return buf.getvalue()


def _write_la_snapshot(
    snapshot_dir: Path,
    *,
    include_malformed: bool = False,
) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Contributions_2024_to_2027.csv (uses live upstream double-'r' typo `ContributorrState`)
    contrib_rows: list[dict[str, str]] = [
        # Pure 2024 report -> MUST be excluded from 2026 cycle!
        {
            "FilerNumber": "5950",
            "FilerLastName": "Broussard",
            "FilerFirstName": "Linton",
            "ReportCode": "F102",
            "ReportType": "SUP",
            "ReportNumber": "LA-118402",
            "ContributorTypeCode": "IND",
            "ContributorName": "Old Cycle Donor",
            "ContributorAddr1": "319 Old Mill Pond Dr",
            "ContributorCity": "Youngsville",
            "ContributorrState": "LA",
            "ContributorZip": "70592",
            "ContributionType": "CONTRIB",
            "ContributionDate": "1/17/2024 12:00:00 AM",
            "ContributionAmt": "100.00",
        },
        # Multi-year 2026-active report LA-135001 (has a Dec 2025 line + Jan 2026 line -> keep BOTH!)
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F102",
            "ReportType": "10P",
            "ReportNumber": "LA-135001",
            "ContributorTypeCode": "IND",
            "ContributorName": "Early Donor",
            "ContributorAddr1": "101 Secret Bay St",
            "ContributorAddr2": "Apt 2B",
            "ContributorCity": "441 West Roslyn Place, Apt 1E",
            "ContributorrState": "70",  # Bad numeric ZIP prefix -> stripped to None
            "ContributorZip": "70115",
            "ContributionType": "CONTRIB",
            "ContributionDate": "12/28/2025 12:00:00 AM",
            "ContributionAmt": "250.00",
        },
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F102",
            "ReportType": "10P",
            "ReportNumber": "LA-135001",
            "ContributorTypeCode": "BUS",
            "ContributorName": "Bayou Media LLC",
            "ContributorAddr1": "202 Hidden River Rd",
            "ContributorCity": "St, Louis",  # Normalized to St. Louis
            "ContributorrState": "MO",
            "ContributorZip": "63101",
            "ContributionType": "IN-KIND",
            "ContributionDescription": "Studio space",
            "ContributionDate": "1/15/2026 12:00:00 AM",
            "ContributionAmt": "500.00",
        },
        # 48-hour special notice F103/SPCL during LA-135001 window (covered by LA-135001!)
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F103",
            "ReportType": "SPCL",
            "ReportNumber": "LA-135002",
            "ContributorTypeCode": "BUS",
            "ContributorName": "Late Notice Corp",
            "ContributorAddr1": "PO Box 5014",
            "ContributorCity": "Alexandria",
            "ContributorrState": "LA",
            "ContributorZip": "71307",
            "ContributionType": "CONTRIB",
            "ContributionDate": "1/10/2026 12:00:00 AM",
            "ContributionAmt": "2500.00",
        },
        # Original 10G report LA-138469 + full-replacement amendment LA-138473 (supersedes LA-138469!)
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F102",
            "ReportType": "10G",
            "ReportNumber": "LA-138469",
            "ContributorTypeCode": "IND",
            "ContributorName": "Alice Supporter",
            "ContributorAddr1": "10 Private Oak Ln",
            "ContributorCity": "Baton Rouge",
            "ContributorrState": "LA",
            "ContributorZip": "70808",
            "ContributionType": "CONTRIB",
            "ContributionDate": "10/20/2026 12:00:00 AM",
            "ContributionAmt": "1000.00",
        },
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F102",
            "ReportType": "10G",
            "ReportNumber": "LA-138473",
            "ContributorTypeCode": "IND",
            "ContributorName": "Alice Supporter",
            "ContributorAddr1": "10 Private Oak Ln",
            "ContributorCity": "Baton Rouge",
            "ContributorrState": "LA",
            "ContributorZip": "70808",
            "ContributionType": "CONTRIB",
            "ContributionDate": "10/20/2026 12:00:00 AM",
            "ContributionAmt": "1000.00",
        },
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "F102",
            "ReportType": "10G",
            "ReportNumber": "LA-138473",
            "ContributorTypeCode": "IND",
            "ContributorName": "Bob Late-Added Donor",
            "ContributorAddr1": "11 Private Pine Ln",
            "ContributorCity": "Baton Rouge",
            "ContributorrState": "LA",
            "ContributorZip": "70808",
            "ContributionType": "CONTRIB",
            "ContributionDate": "10/25/2026 12:00:00 AM",
            "ContributionAmt": "500.00",
        },
        # Monthly PAC reports where Feb report has 1 backdated 2025 typo date (must NOT conflict with Jan!)
        {
            "FilerNumber": "1408",
            "FilerLastName": "La. Realtors PAC",
            "FilerFirstName": "",
            "ReportCode": "F202",
            "ReportType": "MON",
            "ReportNumber": "LA-131762",
            "ContributorTypeCode": "IND",
            "ContributorName": "Jan Member",
            "ContributorAddr1": "12 Secret Elm St",
            "ContributorCity": "Metairie",
            "ContributorrState": "LA",
            "ContributorZip": "70001",
            "ContributionType": "CONTRIB",
            "ContributionDate": "1/15/2026 12:00:00 AM",
            "ContributionAmt": "100.00",
        },
        *[
            {
                "FilerNumber": "1408",
                "FilerLastName": "La. Realtors PAC",
                "FilerFirstName": "",
                "ReportCode": "F202",
                "ReportType": "MON",
                "ReportNumber": "LA-133200",
                "ContributorTypeCode": "IND",
                "ContributorName": f"Feb Member {k}",
                "ContributorAddr1": f"{k} Private Cypress Ave",
                "ContributorCity": "Metairie",
                "ContributorrState": "LA",
                "ContributorZip": "70001",
                "ContributionType": "CONTRIB",
                "ContributionDate": f"2/{10 + k}/2026 12:00:00 AM",
                "ContributionAmt": "50.00",
            }
            for k in range(1, 6)
        ],
        {
            "FilerNumber": "1408",
            "FilerLastName": "La. Realtors PAC",
            "FilerFirstName": "",
            "ReportCode": "F202",
            "ReportType": "MON",
            "ReportNumber": "LA-133200",
            "ContributorTypeCode": "IND",
            "ContributorName": "Backdated Typo Member",
            "ContributorAddr1": "99 Private Cypress Ave",
            "ContributorCity": "Metairie",
            "ContributorrState": "LA",
            "ContributorZip": "70001",
            "ContributionType": "CONTRIB",
            "ContributionDate": "2/28/2025 12:00:00 AM",
            "ContributionAmt": "50.00",
        },
    ]

    contrib_txt = _csv_text(CONTRIB_HDR, contrib_rows)
    if include_malformed:
        contrib_txt += '7714,Seuzeneau,Daniel,F102,10P,LA-135001,broken,short,row\n'

    # 2. Expenditures_2024_to_2027.csv (trailing spaces, HTML NUL entity `&#x00;`, F305/F306/F202 IEs vs E-3)
    expend_rows: list[dict[str, str]] = [
        # Trailing-space Election Day report F104 / EDAY / B
        {
            "FilerNumber": "975",
            "FilerLastName": "Carter",
            "FilerFirstName": "James",
            "ReportCode": "F104    ",
            "ReportType": "EDAY      ",
            "ReportNumber": "LA-9995",
            "Schedule": "B  ",
            "RecipientName": "BILANTA AARON",
            "RecipientAddr1": "10 Secret Natchez Chase Drive                       ",
            "RecipientCity": "Harvey                        ",
            "RecipientState": "LA",
            "RecipientZip": "70058     ",
            "ExpenditureDate": "5/20/2026 12:00:00 AM",
            "ExpenditureAmt": "75.00",
        },
        # Official IE Report F305 Schedule D opposing William Burris
        {
            "FilerNumber": "7250",
            "FilerLastName": "Defend and Protect Louisiana",
            "FilerFirstName": "",
            "ReportCode": "F305",
            "ReportType": "30P",
            "ReportNumber": "LA-134000",
            "Schedule": "D",
            "RecipientName": "OURSO BEYCHOK, INC",
            "RecipientAddr1": "500 Secret Media Way",
            "RecipientCity": "Baton Rouge",
            "RecipientState": "LA",
            "RecipientZip": "70801",
            "ExpenditureDescription": 'IE - Mail - Oppose William "Billy" Burris',
            "CandidateBeneficiary": "William Burris",
            "ExpenditureDate": "3/26/2026 12:00:00 AM",
            "ExpenditureAmt": "47550.00",
        },
        # Official Special 48-hr IE Report F306 Schedule C targeting Dana Henry (HTML &amp;)
        {
            "FilerNumber": "3700",
            "FilerLastName": "Education Reform Now Advocacy",
            "FilerFirstName": "",
            "ReportCode": "F306",
            "ReportType": "SPCL",
            "ReportNumber": "LA-130838",
            "Schedule": "C",
            "RecipientName": "BERNI CONSULTING",
            "RecipientAddr1": "600 Private Canal St",
            "RecipientCity": "New Orleans",
            "RecipientState": "LA",
            "RecipientZip": "70130",
            "ExpenditureDescription": "Digital &amp; Social Media Support",
            "CandidateBeneficiary": "Dana Henry",
            "ExpenditureDate": "1/28/2026 12:00:00 AM",
            "ExpenditureAmt": "15595.00",
        },
        # PAC F202 Schedule E-1 third-party vendor IE opposing Mark Wright -> schedule='ie_misc', is_supported=False
        {
            "FilerNumber": "7276",
            "FilerLastName": "Fair Rates First",
            "FilerFirstName": "",
            "ReportCode": "F202",
            "ReportType": "10G",
            "ReportNumber": "LA-138500",
            "Schedule": "E-1",
            "RecipientName": "RMGSGR, LLC",
            "RecipientAddr1": "700 Private Ad Blvd",
            "RecipientCity": "Baton Rouge",
            "RecipientState": "LA",
            "RecipientZip": "70809",
            "ExpenditureDescription": "Media Placement TV - Mark Wright - Oppose",
            "CandidateBeneficiary": "Mark Wright",
            "ExpenditureDate": "10/22/2026 12:00:00 AM",
            "ExpenditureAmt": "118665.00",
        },
        # PAC F202 Schedule E-1 coordinated In-Kind with NUL HTML entity `&#x00;` -> NOT an IE!
        {
            "FilerNumber": "7276",
            "FilerLastName": "Fair Rates First",
            "FilerFirstName": "",
            "ReportCode": "F202",
            "ReportType": "10G",
            "ReportNumber": "LA-138500",
            "Schedule": "E-1",
            "RecipientName": "EDGE FLORAL DESIGNERS",
            "RecipientAddr1": "800 Secret Flower Ln",
            "RecipientCity": "Baton Rouge",
            "RecipientState": "LA",
            "RecipientZip": "70809",
            "ExpenditureDescription": "In-Kind; Florals for Protect Louisiana Values PAC Event",
            "CandidateBeneficiary": "PROTECT LOUISIANA VALUES &#x00;",
            "ExpenditureDate": "10/23/2026 12:00:00 AM",
            "ExpenditureAmt": "675.00",
        },
        # PAC F202 Schedule E-3 direct PAC contribution to candidate -> NOT an IE!
        {
            "FilerNumber": "7276",
            "FilerLastName": "Fair Rates First",
            "FilerFirstName": "",
            "ReportCode": "F202",
            "ReportType": "10G",
            "ReportNumber": "LA-138500",
            "Schedule": "E-3",
            "RecipientName": "SENATE CANDIDATE FUND",
            "RecipientAddr1": "900 Hidden Campaign Rd",
            "RecipientCity": "Lafayette",
            "RecipientState": "LA",
            "RecipientZip": "70501",
            "ExpenditureDescription": "Campaign Contribution",
            "CandidateBeneficiary": "SENATE CANDIDATE FUND",
            "ExpenditureDate": "10/24/2026 12:00:00 AM",
            "ExpenditureAmt": "1000.00",
        },
    ]
    expend_txt = _csv_text(EXPEND_HDR, expend_rows)

    # 3. Loans_2024_to_2027.csv (UPSTREAM SWAPPED ReportCode='10P' / ReportType='F102'!)
    loan_rows: list[dict[str, str]] = [
        # Old 2024 loan -> excluded
        {
            "FilerNumber": "5950",
            "FilerLastName": "Broussard",
            "FilerFirstName": "Linton",
            "ReportCode": "SUP",
            "ReportType": "F102",
            "ReportNumber": "LA-118402",
            "ContributorTypeCode": "LOAN",
            "LoanHolderName": "LINTON BROUSSARD",
            "LoanHolderAddr1": "319 Old Mill Pond Dr",
            "LoanHolderCity": "Youngsville",
            "LoanHolderState": "LA",
            "LoanHolderZip": "70592",
            "LoanDate": "1/10/2024 12:00:00 AM",
            "LoanAmt": "5000.00",
            "LoanRate": "0.00",
        },
        # 2026 loan attached to LA-135001 -> tracked in loans_cents outside operating raised_cents
        {
            "FilerNumber": "7714",
            "FilerLastName": "Seuzeneau",
            "FilerFirstName": "Daniel",
            "ReportCode": "10P",    # Swapped!
            "ReportType": "F102",   # Swapped!
            "ReportNumber": "LA-135001",
            "ContributorTypeCode": "LOAN",
            "LoanHolderName": "DANIEL SEUZENEAU",
            "LoanHolderAddr1": "443 Private Plantation Crest Ct",
            "LoanHolderCity": "Baton Rouge",
            "LoanHolderState": "LA",
            "LoanHolderZip": "70810",
            "LoanDate": "1/12/2026 12:00:00 AM",
            "LoanAmt": "4000.00",
            "LoanRate": "0.00",
        },
    ]
    loan_txt = _csv_text(LOAN_HDR, loan_rows)

    (snapshot_dir / "Contributions_2024_to_2027.csv").write_text(contrib_txt, encoding="utf-8")
    (snapshot_dir / "Expenditures_2024_to_2027.csv").write_text(expend_txt, encoding="utf-8")
    (snapshot_dir / "Loans_2024_to_2027.csv").write_text(loan_txt, encoding="utf-8")
    return snapshot_dir


def test_la_schema_validation_fail_closed(tmp_path: Path) -> None:
    snap = _write_la_snapshot(tmp_path / "la_raw")
    assert validate_la_csv_schema("contributions", snap / "Contributions_2024_to_2027.csv").is_valid
    assert validate_la_csv_schema("expenditures", snap / "Expenditures_2024_to_2027.csv").is_valid
    assert validate_la_csv_schema("loans", snap / "Loans_2024_to_2027.csv").is_valid

    # Also accepts upstream-corrected `ContributorState` (single 'r')
    fixed_hdr = [c.replace("ContributorrState", "ContributorState") for c in CONTRIB_HDR]
    fixed_csv = tmp_path / "fixed_contrib.csv"
    fixed_csv.write_text(_csv_text(fixed_hdr, []), encoding="utf-8")
    assert validate_la_csv_schema("contributions", fixed_csv).is_valid

    # Rejects missing state column
    broken_csv = tmp_path / "broken_contrib.csv"
    broken_csv.write_text("FilerNumber,ReportNumber\n1,LA-1\n", encoding="utf-8")
    res_bad = validate_la_csv_schema("contributions", broken_csv)
    assert res_bad.is_valid is False
    assert any("Missing required columns" in e for e in res_bad.errors)

    assert validate_la_csv_schema("unknown", broken_csv).is_valid is False
    assert validate_la_csv_schema("loans", tmp_path / "missing.csv").is_valid is False

    assert la_cycle_window(2026) == (2024, 2027)
    assert la_cycle_window(2024) == (2024, 2027)
    assert parse_la_cents("2500.00") == 250000
    assert parse_la_cents("-10.25") == -1025
    assert parse_la_date("9/26/2026 12:00:00 AM").isoformat() == "2026-09-26"  # type: ignore[union-attr]


def test_la_parse_4year_filter_swapped_loans_amendments_privacy_ie_and_reconciliation(
    tmp_path: Path,
) -> None:
    snap = _write_la_snapshot(tmp_path / "la_snap", include_malformed=True)
    adapter = LaEthicsAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 3
        file_paths: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "cache")
            for role, path in dl.extracted_files.items():
                assert adapter.validate_file_schema(role, path).is_valid
                file_paths[role] = path

        chunks = list(adapter.iter_parsed_batches(file_paths, "la-test-batch", chunk_size=3))
        committees = {c.committee_ns_id: c for ch in chunks for c in ch.committees}
        lrs = {lr.logical_report_id: lr for ch in chunks for lr in ch.logical_reports}
        versions = {rv.version_id: rv for ch in chunks for rv in ch.versions}
        all_lines = [ln for ch in chunks for ln in ch.lines]
        quarantined: dict[str, str] = {}
        for ch in chunks:
            quarantined.update(ch.quarantined_filings)

        # Malformed row quarantined cleanly
        assert len(quarantined) == 1

        # Pure-2024 report LA-118402 excluded; 2026-active reports included
        assert "la_ethics:report:LA-118402" not in versions
        assert "la_ethics:committee:5950" not in committees

        # Multi-year 2026-active LA-135001 retains BOTH Dec 2025 contribution ($250) + Jan 2026 in-kind ($500) + Loan ($4,000)
        v_135001 = versions["la_ethics:report:LA-135001"]
        assert v_135001.raised_cents == 25000
        assert v_135001.inkind_cents == 50000
        assert v_135001.loans_cents == 400000
        assert v_135001.spent_cents == 0

        # Full-replacement amendment LA-138473 links to LA-138469
        v_orig = versions["la_ethics:report:LA-138469"]
        v_amend = versions["la_ethics:report:LA-138473"]
        assert v_amend.previous_agency_filing_id == "LA-138469"
        assert v_amend.version_status == "full_replacement"
        assert v_amend.logical_report_id == v_orig.logical_report_id
        assert v_amend.raised_cents == 150000

        # Special 48-hour notices (F103/SPCL, F306/SPCL, F104/EDAY) marked is_fast_notice=True
        assert lrs[versions["la_ethics:report:LA-135002"].logical_report_id].is_fast_notice is True
        assert lrs[versions["la_ethics:report:LA-130838"].logical_report_id].is_fast_notice is True
        assert lrs[versions["la_ethics:report:LA-9995"].logical_report_id].is_fast_notice is True

        # Trailing spaces stripped cleanly on F104/EDAY/B
        eday_line = next(ln for ln in all_lines if ln.version_id == "la_ethics:report:LA-9995")
        assert eday_line.tx_code == "EXPEND_B"
        assert eday_line.city == "Harvey"
        assert eday_line.zip_code == "70058"

        # Strict address privacy, numeric state rejection, St, Louis normalization, and NUL scrubbing
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
            if ln.state:
                assert len(ln.state) == 2 and ln.state.isalpha()
            for pub in (ln.participant_name, ln.city, ln.state, ln.zip_code, ln.purpose_description, ln.targeted_candidate_name):
                if pub:
                    assert "\x00" not in pub
                    assert "&#x00;" not in pub
                    assert "Secret" not in pub
                    assert "Hidden" not in pub
                    assert "Private" not in pub

        early_donor = next(ln for ln in all_lines if ln.participant_name == "Early Donor")
        assert early_donor.city is None
        assert early_donor.state is None  # '70' rejected
        assert "101 Secret Bay St, Apt 2B" in (early_donor.raw_street_address or "")
        assert "441 West Roslyn Place" in (early_donor.raw_street_address or "")
        bayou = next(ln for ln in all_lines if ln.participant_name == "Bayou Media LLC")
        assert bayou.city == "St. Louis"

        # Targeted IEs: F305 (Burris, Oppose), F306 (Dana Henry, Support), F202 E-1 (Mark Wright, Oppose)
        # Excludes F202 E-1 In-Kind and F202 E-3 direct PAC contribution!
        ie_lines = [ln for ln in all_lines if ln.schedule == "ie_misc"]
        assert len(ie_lines) == 3
        ie_by_target = {ln.targeted_candidate_name: ln for ln in ie_lines}
        assert ie_by_target["William Burris"].is_supported is False
        assert ie_by_target["William Burris"].tx_code == "IE_EXPEND"
        assert ie_by_target["Dana Henry"].is_supported is True
        assert ie_by_target["Dana Henry"].tx_code == "IE_SPECIAL"
        assert ie_by_target["Mark Wright"].is_supported is False
        assert ie_by_target["Mark Wright"].tx_code == "EXPEND_IE"

        # Lineage & reconciliation: 0 unresolved (including modal-month Feb PAC report w/ 2025 typo!), 0 our_bug
        lines_by_vid: dict[str, list] = {}
        for ln in all_lines:
            lines_by_vid.setdefault(ln.version_id, []).append(ln)
        idx = BulkLineageIndex(LA_SOURCE_SYSTEM)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        superseded: set[str] = set()
        for rv in versions.values():
            lr = lrs[rv.logical_report_id]
            res_lr, _, _, _, lres = idx.resolve_new_version(
                logical_report=lr, version=rv, release_id=1, observed_at=now
            )
            assert lres.version_status != "unresolved"
            superseded.update(lres.superseded_version_ids)
            rec = reconcile_report(
                rv.model_copy(update={"version_status": lres.version_status}),
                lines_by_vid.get(rv.version_id, []),
                logical_report=res_lr,
            )
            assert rec.reconciliation_gap_class == "none"
            assert rec.reconciliation_status == "matched"
        assert not idx.pending_unresolved_ids
        assert "la_ethics:report:LA-138469" in superseded

        # Calendar (America/Chicago CT: Feb 15, 2026 is Sun + Feb 16 Presidents' Day -> Tue Feb 17 23:59:59 CST)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == len(committees) * 5
        prior_ann = next(r for r in rules if r.report_family == "year_end" and r.period_end.year == 2025)  # type: ignore[union-attr]
        assert prior_ann.due_at == datetime(2026, 2, 18, 5, 59, 59, tzinfo=timezone.utc)
        assert adapter.official_filing_url("LA-138473").endswith("ShowEForm.aspx?ReportID=138473")
        assert adapter.official_committee_url("7714").endswith("SearchByName.aspx")
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("LA-138473") is None
        assert len(adapter.coverage_exclusions()) >= 3
    finally:
        adapter.close()


def test_la_http_client_head_and_dedup_cache(tmp_path: Path) -> None:
    snap = _write_la_snapshot(tmp_path / "src")
    csv_bytes = (snap / "Loans_2024_to_2027.csv").read_bytes()
    get_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_count
        hdrs = {
            "Last-Modified": "Tue, 08 Dec 2026 07:02:12 GMT",
            "Content-Length": str(len(csv_bytes)),
            "ETag": '"la-etag-1"',
        }
        if req.method == "HEAD":
            return httpx.Response(200, headers=hdrs)
        get_count += 1
        return httpx.Response(200, content=csv_bytes, headers=hdrs)

    client = LaEthicsHttpClient(transport=httpx.MockTransport(handler))
    adapter = LaEthicsAdapter(client=client)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert manifest.archives[2].archive_name == "Loans_2024_to_2027.csv"
        assert manifest.archives[2].remote_size_bytes == len(csv_bytes)
        dl1 = adapter.download_bulk_archive(manifest.archives[2], tmp_path / "cache")
        assert dl1.deduplicated is False
        assert get_count == 1
        dl2 = adapter.download_bulk_archive(manifest.archives[2], tmp_path / "cache")
        assert dl2.deduplicated is True
        assert get_count == 1  # Reused cached CSV on matching Last-Modified
    finally:
        adapter.close()


def test_la_ethics_end_to_end_ingest_privacy_ie_and_reconciliation(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap = _write_la_snapshot(tmp_path / "la_snap_pg", include_malformed=False)
    adapter = LaEthicsAdapter(local_dir_override=snap)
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
    assert res.covered_notices_marked >= 1  # LA-135002 (SPCL) covered by LA-135001 (10P)
    assert verify_reconciliation_invariants(db_conn, source_system=LA_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        # Privacy check: zero residential street addresses or NUL bytes in allowlisted views
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (LA_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) > 0
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in (
                "101 Secret Bay",
                "441 West Roslyn",
                "202 Hidden River",
                "10 Private Oak",
                "443 Private Plantation",
                "500 Secret Media",
                "700 Private Ad",
                "800 Secret Flower",
            ):
                assert secret not in blob

        # Targeted IEs surfaced in v_targeted_ies (3 IEs; excludes E-3 & In-Kind)
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents DESC;
            """,
            (LA_SOURCE_SYSTEM,),
        )
        ies = cur.fetchall()
        assert len(ies) == 3
        assert ies[0]["targeted_candidate_name"] == "Mark Wright"
        assert ies[0]["is_supported"] is False
        assert ies[0]["amount_cents"] == 11866500
        assert ies[1]["targeted_candidate_name"] == "William Burris"
        assert ies[1]["is_supported"] is False
        assert ies[2]["targeted_candidate_name"] == "Dana Henry"
        assert ies[2]["is_supported"] is True

        # Amended LA-138473 superseded LA-138469 in v_current_reports
        cur.execute(
            """
            SELECT agency_filing_id, raised_cents, loans_cents, inkind_cents
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id IN ('LA-138469', 'LA-138473', 'LA-135001')
            ORDER BY agency_filing_id;
            """,
            (LA_SOURCE_SYSTEM,),
        )
        cur_reports = {r["agency_filing_id"]: r for r in cur.fetchall()}
        assert "LA-138469" not in cur_reports  # Superseded!
        assert cur_reports["LA-138473"]["raised_cents"] == 150000
        assert cur_reports["LA-135001"]["raised_cents"] == 25000
        assert cur_reports["LA-135001"]["loans_cents"] == 400000
        assert cur_reports["LA-135001"]["inkind_cents"] == 50000

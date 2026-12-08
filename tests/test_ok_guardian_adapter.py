"""Unit and Postgres integration tests for Oklahoma Ethics Commission The Guardian (`ok_guardian`) StateAdapter."""

from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.ok_guardian import OK_SOURCE_SYSTEM, OkGuardianAdapter
from adapters.ok_guardian.client import OkGuardianHttpClient
from adapters.ok_guardian.parser import parse_ok_cents
from adapters.ok_guardian.schemas import (
    OK_REQUIRED_COLUMNS,
    iter_ok_lenient_csv_rows,
    validate_ok_csv_schema,
)
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

CONTRIB_HEADERS = list(OK_REQUIRED_COLUMNS["contributions"])
EXPEND_HEADERS = list(OK_REQUIRED_COLUMNS["expenditures"])


def _qrow(headers: list[str], data: dict[str, str]) -> str:
    return ",".join(f'"{data.get(h, "")}"' for h in headers)


def _write_ok_snapshot(
    snapshot_dir: Path,
    *,
    as_zip: bool = True,
    include_malformed: bool = False,
) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    contrib_lines = [_qrow(CONTRIB_HEADERS, {h: h for h in CONTRIB_HEADERS})]
    # 1. Registered Candidate Committee (blank Committee Name, populated Candidate Name) + residential street + dirty street-in-City
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364821",
                "Org ID": "11954",
                "Receipt Type": "Monetary",
                "Receipt Date": "01/05/2026",
                "Receipt Amount": "2500",
                "Description": "PRIMARY CONTRIBUTION",
                "Receipt Source Type": "Individual",
                "Last Name": "GIDDENS",
                "First Name": 'JARED "JD"',
                "Address 1": "15408 Secret Red Coach Rd",
                "Address 2": "Apt 4B",
                "City": "4730 S YORKTOWN AVE, TULSA, OK 74105",
                "State": "OK",
                "Zip": "73013",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Committee Name": "",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "Y",
                "Employer": "CONNER WINTERS LLP",
                "Occupation": "ATTORNEY",
            },
        )
    )
    # 2. Non-itemized contribution ($200) -> CONTRIB_UNITEM + unitemized_raised_cents
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364818",
                "Org ID": "11954",
                "Receipt Type": "Monetary",
                "Receipt Date": "01/10/2026",
                "Receipt Amount": "200",
                "Last Name": "NON-ITEMIZED CONTRIBUTOR",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 3. Contribution refund (-$500 -> reduces operating raised_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364900",
                "Org ID": "11954",
                "Receipt Type": "Refund",
                "Receipt Date": "02/14/2026",
                "Receipt Amount": "-500",
                "Description": "REFUND - OVER LIMITS",
                "Receipt Source Type": "Individual",
                "Last Name": "GIDDENS",
                "First Name": "JARED",
                "Address 1": "15408 Secret Red Coach Rd",
                "City": "ST,LOUIS",
                "State": "MO",
                "Zip": "63101",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 4. In-Kind contribution ($300 -> excluded from cash raised_cents, tracked in inkind_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364910",
                "Org ID": "11954",
                "Receipt Type": "In-Kind",
                "Receipt Date": "03/01/2026",
                "Receipt Amount": "300",
                "Description": "EVENT FOOD \u2013 FUNDRAISER",
                "Receipt Source Type": "Business",
                "Last Name": "SOONER CATERING LLC",
                "Address 1": "99 Hidden Catering Blvd",
                "City": "OAKMONT VALLEY DR",
                "State": "OK",
                "Zip": "73102",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 5. Loan ($10,000 -> excluded from cash raised_cents, tracked in loans_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364920",
                "Org ID": "11954",
                "Receipt Type": "Loan",
                "Receipt Date": "03/05/2026",
                "Receipt Amount": "10000",
                "Receipt Source Type": "Candidate (Self)",
                "Last Name": "DISHMAN",
                "First Name": "C. BRENT",
                "Address 1": "44 Private Candidate Ln",
                "City": "EDMOND",
                "State": "OK",
                "Zip": "73034",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 6-7. Loan Forgiveness (+$1,000) + paired Loan Balance Decrease (-$1,000) -> both excluded
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364930",
                "Org ID": "11954",
                "Receipt Type": "Loan Forgiveness",
                "Receipt Date": "03/20/2026",
                "Receipt Amount": "1000",
                "Description": "LOAN FORGIVENESS",
                "Receipt Source Type": "Candidate (Self)",
                "Last Name": "DISHMAN",
                "First Name": "C. BRENT",
                "City": "EDMOND",
                "State": "OK",
                "Zip": "73034",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2364931",
                "Org ID": "11954",
                "Receipt Type": "Loan Balance Decrease due to Loan Forgiveness",
                "Receipt Date": "03/20/2026",
                "Receipt Amount": "-1000",
                "Receipt Source Type": "Candidate (Self)",
                "Last Name": "DISHMAN",
                "First Name": "C. BRENT",
                "City": "EDMOND",
                "State": "OK",
                "Zip": "73034",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 8. Pure ledger-offset amendment on later Filed Date (05/08/2026) -> delta_amendment (-$2500)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "2531050",
                "Org ID": "11954",
                "Receipt Type": "Monetary",
                "Receipt Date": "01/05/2026",
                "Receipt Amount": "-2500",
                "Description": "Offset due to update of filed item",
                "Receipt Source Type": "Individual",
                "Last Name": "GIDDENS",
                "First Name": "JARED",
                "City": "EDMOND",
                "State": "OK",
                "Zip": "73013",
                "Filed Date": "05/08/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "Y",
            },
        )
    )
    # 9. Non-OK PAC contribution with blank Org ID & blank Receipt ID
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "Receipt ID": "",
                "Org ID": "",
                "Receipt Type": "Monetary",
                "Receipt Date": "01/15/2026",
                "Receipt Amount": "120",
                "Receipt Source Type": "Individual",
                "Last Name": "COONCE",
                "First Name": "JOHN",
                "Address 1": "2627 Secret 33rd Street",
                "City": "TULSA",
                "State": "OK",
                "Zip": "74105",
                "Filed Date": "04/28/2026",
                "Committee Type": "",
                "Committee Name": "TARGA RESOURCES CORP. TEXAS PAC",
                "Amended": "N",
            },
        )
    )
    if include_malformed:
        contrib_lines.append('"9999999","77777","Monetary","01/01/2026","50","truncated"')

    expend_lines = [_qrow(EXPEND_HEADERS, {h: h for h in EXPEND_HEADERS})]
    # 1. Ordinary campaign expense ($250) + embedded newline
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "393866",
                "Org ID": "11954",
                "Expenditure Type": "Ordinary and Necessary Campaign Expense",
                "Expenditure Date": "02/01/2026",
                "Expenditure Amount": "250",
                "Description": "DOOR KNOCKING APP\nSUBSCRIPTION",
                "Purpose": "Unknown",
                "Last Name": "CAMP POLITICAL LLC",
                "Address 1": "401 Secret NE 46th St",
                "City": "OKLAHOMA CITY",
                "State": "OK",
                "Zip": "73105",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 2. Loan Payment ($2,000 -> excluded from cash spent_cents)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "393867",
                "Org ID": "11954",
                "Expenditure Type": "Loan Payment",
                "Expenditure Date": "03/25/2026",
                "Expenditure Amount": "2000",
                "Purpose": "Loan Payment",
                "Last Name": "DISHMAN",
                "First Name": "C. BRENT",
                "City": "EDMOND",
                "State": "OK",
                "Zip": "73034",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 3. In-Kind Expenditure ($300 -> excluded from cash spent_cents)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "393868",
                "Org ID": "11954",
                "Expenditure Type": "In-Kind",
                "Expenditure Date": "03/01/2026",
                "Expenditure Amount": "300",
                "Purpose": "Unknown",
                "Last Name": "SOONER CATERING LLC",
                "City": "OKLAHOMA CITY",
                "State": "OK",
                "Zip": "73102",
                "Filed Date": "04/30/2026",
                "Committee Type": "Candidate Committee",
                "Candidate Name": "C. BRENT DISHMAN",
                "Amended": "N",
            },
        )
    )
    # 4. Registered PAC Independent Expenditure opposing ANTHONY DEVORE -> schedule='ie_misc'
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "415001",
                "Org ID": "11336",
                "Expenditure Type": "Independent Expenditure",
                "Expenditure Date": "08/10/2026",
                "Expenditure Amount": "4996",
                "Description": "MAILING IN OPPOSITION TO THE CANDIDACY OF ANTHONY DEVORE IN DISTRICT 19",
                "Purpose": "Unknown",
                "Last Name": "DIRECT MAIL SYSTEMS",
                "Address 1": "555 Private Mail Way",
                "City": "TULSA",
                "State": "OK",
                "Zip": "74103",
                "Filed Date": "08/12/2026",
                "Committee Type": "Political Action Committee",
                "Committee Name": "ANIMAL WELLNESS ACTION OKLAHOMA PAC",
                "Amended": "N",
            },
        )
    )
    # 5. Registered PAC Independent Expenditure supporting MARK LAWSON
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "405621",
                "Org ID": "12092",
                "Expenditure Type": "Independent Expenditure",
                "Expenditure Date": "04/15/2026",
                "Expenditure Amount": "500",
                "Description": "THE PAC GAVE TO MARK LAWSON TO SUPPORT HIS REPRESENTATIVE RACE.",
                "Purpose": "Unknown",
                "Last Name": "LAWSON",
                "First Name": "MARK",
                "City": "OKLAHOMA CITY",
                "State": "OK",
                "Zip": "73105",
                "Filed Date": "04/30/2026",
                "Committee Type": "Political Action Committee",
                "Committee Name": "OKLAHOMA MENTAL HEALTH PAC",
                "Amended": "N",
            },
        )
    )
    # 6. Unregistered outside spender Independent Expenditure (blank Org ID & blank Expenditure ID)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "",
                "Org ID": "",
                "Expenditure Type": "Independent Expenditure",
                "Expenditure Date": "04/25/2026",
                "Expenditure Amount": "50000",
                "Last Name": "NON-ITEMIZED RECIPIENT",
                "Filed Date": "04/27/2026",
                "Committee Type": "",
                "Committee Name": "OKLAHOMA STATE MEDICAL ASSOCIATION",
                "Amended": "N",
            },
        )
    )
    # 7. State Question Communication (YES ON SQ 832 -> schedule='ie_misc', target='SQ 832', is_supported=True)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "Expenditure ID": "419001",
                "Org ID": "11411",
                "Expenditure Type": "State Question Communication",
                "Expenditure Date": "07/30/2026",
                "Expenditure Amount": "3968.34",
                "Description": "DOORHANGERS",
                "Purpose": "Unknown",
                "Last Name": "THE PRINTERS OF OKLAHOMA",
                "City": "OKLAHOMA CITY",
                "State": "OK",
                "Zip": "73106",
                "Filed Date": "07/31/2026",
                "Committee Type": "Political Action Committee",
                "Committee Name": "YES ON SQ 832 - RAISE THE WAGE OKLAHOMA",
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


def test_ok_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "2026_ContributionLoanExtract.csv"
    bad_csv.write_text('"Receipt ID","Org ID"\r\n"1","2"\r\n', encoding="cp1252")
    res = validate_ok_csv_schema("contributions", bad_csv)
    assert res.is_valid is False
    assert any("Missing required columns" in e for e in res.errors)

    bad_role = validate_ok_csv_schema("loans", bad_csv)
    assert bad_role.is_valid is False

    missing_res = validate_ok_csv_schema("contributions", tmp_path / "missing.csv")
    assert missing_res.is_valid is False


def test_ok_lenient_csv_cp1252_and_cents(tmp_path: Path) -> None:
    csv_path = tmp_path / "ok_lenient.csv"
    csv_path.write_bytes(
        (
            '"A","B","C"\r\n'
            '"He said ""yes"", then left","TULSA","1"\r\n'
            '"JARED "JD" GIDDENS","EVENT \u2013 TABLE","2"\r\n'
            '"Line 1\nLine 2","""","3"\r\n'
        ).encode("cp1252")
    )
    rows = list(iter_ok_lenient_csv_rows(csv_path))
    assert rows == [
        ["A", "B", "C"],
        ['He said "yes", then left', "TULSA", "1"],
        ['JARED "JD" GIDDENS', "EVENT \u2013 TABLE", "2"],
        ["Line 1\nLine 2", '"', "3"],
    ]

    assert parse_ok_cents("2500") == 250000
    assert parse_ok_cents("-5452.16") == -545216
    assert parse_ok_cents("($25.50)") == -2550
    assert parse_ok_cents("") == 0


def test_ok_parser_reconciliation_ie_external_filers_privacy_and_calendar(tmp_path: Path) -> None:
    snap = _write_ok_snapshot(tmp_path / "ok_snap", as_zip=True, include_malformed=True)
    adapter = OkGuardianAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 2
        file_paths: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "dl")
            file_paths.update(dl.extracted_files)
        for role, fp in file_paths.items():
            assert adapter.validate_file_schema(role, fp).is_valid

        batches = list(adapter.iter_parsed_batches(file_paths, "ok-unit-batch", chunk_size=2))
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
        assert any("77777:malformed:contributions" in k for k in quarantined)

        # Registered Candidate Committee with blank Committee Name uses Candidate Name cleanly
        assert committees["11954"].name == "C. BRENT DISHMAN Candidate Committee"
        assert committees["11954"].committee_type == "candidate"
        assert committees["11954"].candidate_first_name == "C."
        assert committees["11954"].candidate_last_name == "DISHMAN"

        # 11954 on 2026-04-30: $2500 + $200 unitemized - $500 refund = $2,200 cash raised
        # In-kind $300 -> inkind_cents; Loan $10,000 -> loans_cents; Loan Forgiveness & Decrease -> excluded
        # Spent: $250 ordinary only (Loan Payment $2000 & In-Kind $300 excluded)
        v_apr = versions["11954:2026-04-30"]
        assert v_apr.raised_cents == 220000
        assert v_apr.unitemized_raised_cents == 20000
        assert v_apr.inkind_cents == 30000
        assert v_apr.loans_cents == 1000000
        assert v_apr.spent_cents == 25000
        assert v_apr.agency_amendment_id == "amended"

        # 11954 on 2026-05-08: pure offset batch -> delta_amendment, raised_cents = -$2,500
        v_may = versions["11954:2026-05-08"]
        assert v_may.version_status == "delta_amendment"
        assert v_may.raised_cents == -250000

        # Unregistered outside IE spender (blank Org ID) preserved with ext:<hash> ID & ie_pac type
        ext_ie_comms = [
            c for c in committees.values() if c.name == "OKLAHOMA STATE MEDICAL ASSOCIATION"
        ]
        assert len(ext_ie_comms) == 1
        assert ext_ie_comms[0].agency_filer_id.startswith("ext:")
        assert ext_ie_comms[0].committee_type == "ie_pac"

        # Non-OK PAC contribution with blank Org ID preserved
        ext_pac = [c for c in committees.values() if c.name == "TARGA RESOURCES CORP. TEXAS PAC"]
        assert len(ext_pac) == 1
        assert ext_pac[0].committee_type == "pac"

        # Independent Expenditures & State Question Communication surfaced in ie_misc
        ie_lines = [ln for ln in all_lines if ln.schedule == "ie_misc"]
        assert len(ie_lines) == 4
        opp_line = next(ln for ln in ie_lines if ln.agency_item_id == "ok:e:415001")
        assert opp_line.targeted_candidate_name == "ANTHONY DEVORE"
        assert opp_line.is_supported is False
        sup_line = next(ln for ln in ie_lines if ln.agency_item_id == "ok:e:405621")
        assert sup_line.targeted_candidate_name == "MARK LAWSON"
        assert sup_line.is_supported is True
        sq_line = next(ln for ln in ie_lines if ln.agency_item_id == "ok:e:419001")
        assert sq_line.tx_code == "EXPEND_SQC"
        assert sq_line.targeted_candidate_name == "SQ 832"
        assert sq_line.is_supported is True
        assert sq_line.participant_role == "ballot_question"

        # Privacy check: zero street leaks in city; dirty cities extracted/isolated cleanly
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
        giddens = next(ln for ln in all_lines if ln.agency_item_id == "ok:c:2364821")
        assert giddens.city == "TULSA"
        assert "4730 S YORKTOWN AVE" in (giddens.raw_street_address or "")
        assert "15408 Secret Red Coach Rd" in (giddens.raw_street_address or "")
        st_louis = next(ln for ln in all_lines if ln.agency_item_id == "ok:c:2364900")
        assert st_louis.city == "ST. LOUIS"
        inkind = next(ln for ln in all_lines if ln.agency_item_id == "ok:c:2364910")
        assert inkind.city is None
        assert "OAKMONT VALLEY DR" in (inkind.raw_street_address or "")

        # Lineage & reconciliation: 0 unresolved, 0 our_bug
        idx = BulkLineageIndex(OK_SOURCE_SYSTEM)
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

        # Statutory calendar (America/Chicago CT with weekend rollover)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == len(committees) * 7
        # Jan 31, 2026 (Sat) -> Mon Feb 2, 2026 23:59:59 CST (UTC-6) = 2026-02-03 05:59:59Z
        prior_ye = [r for r in rules if r.report_family == "year_end" and r.period_end.year == 2025][0]
        assert prior_ye.due_at == datetime(2026, 2, 3, 5, 59, 59, tzinfo=timezone.utc)
        # Pre-Primary 2026-06-08 23:59:59 CDT (UTC-5) = 2026-06-09 04:59:59Z
        pre_pri = next(r for r in rules if r.report_family == "pre_primary")
        assert pre_pri.due_at == datetime(2026, 6, 9, 4, 59, 59, tzinfo=timezone.utc)
        # Pre-Runoff 2026-08-17 23:59:59 CDT = 2026-08-18 04:59:59Z
        runoff = next(r for r in rules if r.report_family == "runoff")
        assert runoff.due_at == datetime(2026, 8, 18, 4, 59, 59, tzinfo=timezone.utc)
        # Pre-General 2026-10-26 23:59:59 CDT = 2026-10-27 04:59:59Z
        pre_gen = next(r for r in rules if r.report_family == "pre_election")
        assert pre_gen.due_at == datetime(2026, 10, 27, 4, 59, 59, tzinfo=timezone.utc)

        assert "OrgID=11954" in adapter.official_committee_url("11954")
        assert "3FF86095" in adapter.official_committee_url("ext:abcdef123456")
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("11954:2026-04-30") is None
        assert len(adapter.coverage_exclusions()) >= 3
    finally:
        adapter.close()


def test_ok_http_client_head_and_dedup_cache(tmp_path: Path) -> None:
    snap = _write_ok_snapshot(tmp_path / "src", as_zip=True)
    zip_bytes = (snap / "2026_ContributionLoanExtract.csv.zip").read_bytes()
    get_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_count
        hdrs = {
            "Last-Modified": "Fri, 04 Dec 2026 06:09:22 GMT",
            "Content-Length": str(len(zip_bytes)),
            "ETag": '"ok-etag-1"',
        }
        if req.method == "HEAD":
            return httpx.Response(200, headers=hdrs)
        get_count += 1
        return httpx.Response(200, content=zip_bytes, headers=hdrs)

    client = OkGuardianHttpClient(transport=httpx.MockTransport(handler))
    adapter = OkGuardianAdapter(client=client)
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


def test_ok_guardian_end_to_end_ingest_privacy_ie_and_reconciliation(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap = _write_ok_snapshot(tmp_path / "ok_snap_pg", as_zip=True, include_malformed=False)
    adapter = OkGuardianAdapter(local_dir_override=snap)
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
    assert verify_reconciliation_invariants(db_conn, source_system=OK_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (OK_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) == 16
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in (
                "15408 Secret Red Coach",
                "4730 S YORKTOWN",
                "99 Hidden Catering",
                "OAKMONT VALLEY DR",
                "44 Private Candidate",
                "2627 Secret 33rd",
                "401 Secret NE 46th",
                "555 Private Mail",
            ):
                assert secret not in blob

        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY amount_cents DESC;
            """,
            (OK_SOURCE_SYSTEM,),
        )
        ies = cur.fetchall()
        assert len(ies) == 4
        by_target = {r["targeted_candidate_name"]: r for r in ies}
        assert by_target["ANTHONY DEVORE"]["is_supported"] is False
        assert by_target["MARK LAWSON"]["is_supported"] is True
        assert by_target["SQ 832"]["is_supported"] is True

        cur.execute(
            """
            SELECT raised_cents, spent_cents, loans_cents, inkind_cents
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id = '11954:2026-04-30';
            """,
            (OK_SOURCE_SYSTEM,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row["raised_cents"] == 220000
        assert row["spent_cents"] == 25000
        assert row["loans_cents"] == 1000000
        assert row["inkind_cents"] == 30000

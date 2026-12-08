"""Unit and Postgres integration tests for Indiana Election Division (`in_ied`) StateAdapter."""

from __future__ import annotations

import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg

from adapters._ethics_portal.address import _CITY_STREET_LEAK_RE
from adapters.in_ied import IN_SOURCE_SYSTEM, InIedAdapter
from adapters.in_ied.client import InIedHttpClient
from adapters.in_ied.parser import parse_in_cents
from adapters.in_ied.schemas import (
    IN_REQUIRED_COLUMNS,
    iter_in_lenient_csv_rows,
    validate_in_csv_schema,
)
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

CONTRIB_HEADERS = list(IN_REQUIRED_COLUMNS["contributions"])
EXPEND_HEADERS = list(IN_REQUIRED_COLUMNS["expenditures"])


def _qrow(headers: list[str], data: dict[str, str]) -> str:
    return ",".join(f'"{data.get(h, "")}"' for h in headers)


def _write_in_snapshot(
    snapshot_dir: Path,
    *,
    as_zip: bool = True,
    include_malformed: bool = False,
) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    contrib_lines = [_qrow(CONTRIB_HEADERS, {h: h for h in CONTRIB_HEADERS})]
    # Row 1: Direct contribution ($500) + residential street
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "FileNumber": "17",
                "CommitteeType": "Regular Party",
                "Committee": "Indiana Republican State Committee, Inc",
                "ContributorType": "Corporation",
                "Name": "Anthem Blue Cross Blue Shield",
                "Address": "3075 Secret Vandercar Way",
                "City": "Cincinnati",
                "State": "OH",
                "Zip": "45209",
                "Occupation": "Other",
                "Type": "Direct",
                "Amount": "500.0000",
                "ContributionDate": "2026-02-15 00:00:00",
                "Received_By": "Treasurer",
                "Amended": "0",
            },
        )
    )
    # Row 2: Unitemized contribution ($200) + dirty street token inside City + 'D.' state
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "FileNumber": "17",
                "CommitteeType": "Regular Party",
                "Committee": "Indiana Republican State Committee, Inc",
                "Type": "Unitemized",
                "City": "1128 Evison Street",
                "State": "D.",
                "Zip": "20001",
                "Amount": "200.0000",
                "ContributionDate": "2026-03-10 00:00:00",
                "Amended": "0",
            },
        )
    )
    # Row 3: In-Kind contribution ($150 -> excluded from cash raised_cents, tracked in inkind_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "FileNumber": "17",
                "CommitteeType": "Regular Party",
                "Committee": "Indiana Republican State Committee, Inc",
                "ContributorType": "Individual",
                "Name": 'Jane "JJ" Donor',
                "Address": "999 Private Oak Ln\nApt 3",
                "City": ", San Francisco",
                "State": "CA",
                "Zip": "94105",
                "Type": "In-Kind",
                "Description": "Venue rental",
                "Amount": "150.0000",
                "ContributionDate": "2026-03-15 00:00:00",
                "Amended": "0",
            },
        )
    )
    # Row 4: Loan ($2,000 -> excluded from cash raised_cents, tracked in loans_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ContributorType": "Individual",
                "Name": "Alex Rivera",
                "Address": "44 Hidden Candidate Rd",
                "City": "Indianapolis",
                "State": "IN",
                "Zip": "46204",
                "Type": "Loan",
                "Amount": "2000.0000",
                "ContributionDate": "2026-07-10 00:00:00",
                "Amended": "0",
            },
        )
    )
    # Row 5: Debt owed by committee ($750 -> excluded from cash raised_cents, tracked in debts_cents)
    contrib_lines.append(
        _qrow(
            CONTRIB_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ContributorType": "Creditor",
                "Name": "Baxter Printing",
                "Address": "100 Print Ave",
                "City": "Carmel",
                "State": "IN",
                "Zip": "46032",
                "Type": "Debt - Debts Owed by this Committee",
                "Amount": "750.0000",
                "ContributionDate": "2026-07-20 00:00:00",
                "Amended": "0",
            },
        )
    )
    if include_malformed:
        contrib_lines.append('"9999","Candidate","Broken Row","too","few","cols"')

    expend_lines = [_qrow(EXPEND_HEADERS, {h: h for h in EXPEND_HEADERS})]
    # Rows 1-3: Indiana ledger-offset amendment (+$1,498 Amended='0', -$1,498 Amended='1', +$1,600 Amended='1') -> net $1,600!
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ExpenditureCode": "Advertising",
                "Name": "Baxter Printing",
                "Address": "100 Secret Print Ave",
                "City": "Carmel",
                "State": "IN",
                "Zip": "46032",
                "OfficeSought": "State Representative",
                "ExpenditureType": "Direct - Advertising",
                "Purpose": "Printing",
                "Amount": "1498.0000",
                "Expenditure_Date": "2026-08-24 00:00:00",
                "Amended": "0",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ExpenditureCode": "Advertising",
                "Name": "Baxter Printing",
                "Address": "100 Secret Print Ave",
                "City": "Carmel",
                "State": "IN",
                "Zip": "46032",
                "ExpenditureType": "Direct - Advertising",
                "Purpose": "",
                "Amount": "-1498.0000",
                "Expenditure_Date": "2026-08-24 00:00:00",
                "Amended": "1",
            },
        )
    )
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ExpenditureCode": "Advertising",
                "Name": "Baxter Printing",
                "Address": "100 Secret Print Ave",
                "City": "Carmel",
                "State": "IN",
                "Zip": "46032",
                "ExpenditureType": "Direct - Advertising",
                "Purpose": "Corrected printing invoice",
                "Amount": "1600.0000",
                "Expenditure_Date": "2026-08-24 00:00:00",
                "Amended": "1",
            },
        )
    )
    # Row 4: Live Indiana triple-quote literal Address field (`"""`) + `*City omitted on report*`
    expend_lines.append(
        '"7436","Political Action","Hoosier Conservative Voices","","Advertising","GoDaddy LLC",'
        '""","*City omitted on report*","","","","","Direct - Advertising","","Web Services",'
        '"431.7600","2026-08-06 00:00:00","0"'
    )
    # Row 5: PAC targeted IE opposing candidate -> schedule='ie_misc', targeted_candidate_name='Becky Cash', is_supported=False
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "4957",
                "CommitteeType": "Political Action",
                "Committee": "Planned Parenthood Advocates of Indiana PAC",
                "ExpenditureCode": "Advertising",
                "Name": "Midwest Mailers LLC",
                "Address": "555 Private Mailer Blvd",
                "City": "Indianapolis",
                "State": "IN",
                "Zip": "46202",
                "ExpenditureType": "Direct - Advertising",
                "Purpose": "Campaign Literature Oppose Becky Cash",
                "Amount": "825.0000",
                "Expenditure_Date": "2026-10-12 00:00:00",
                "Amended": "0",
            },
        )
    )
    # Row 6: Legislative Caucus "Opposition Research" -> NOT an IE!
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "374",
                "CommitteeType": "Legislative Caucus",
                "Committee": "House Republican Campaign Committee",
                "ExpenditureCode": "Operations",
                "Name": "Capitol Research Group",
                "Address": "200 Capitol Sq",
                "City": "Indianapolis",
                "State": "46",
                "Zip": "46204",
                "ExpenditureType": "Direct - Operations",
                "Purpose": "Opposition Research",
                "Amount": "900.0000",
                "Expenditure_Date": "2026-10-15 00:00:00",
                "Amended": "0",
            },
        )
    )
    # Row 7: Loan Payment (excluded from operating spent_cents)
    expend_lines.append(
        _qrow(
            EXPEND_HEADERS,
            {
                "FileNumber": "8115",
                "CommitteeType": "Candidate",
                "Committee": "Hoosiers for Alex Rivera",
                "CandidateName": "Alex Rivera",
                "ExpenditureCode": "Loan Payment",
                "Name": "Alex Rivera",
                "Address": "44 Hidden Candidate Rd",
                "City": "Indianapolis",
                "State": "IN",
                "Zip": "46204",
                "ExpenditureType": "Debt Payment - Loan Payment",
                "Amount": "500.0000",
                "Expenditure_Date": "2026-09-01 00:00:00",
                "Amended": "0",
            },
        )
    )

    for fname, lines in (
        ("2026_ContributionData.csv", contrib_lines),
        ("2026_ExpenditureData.csv", expend_lines),
    ):
        csv_path = snapshot_dir / fname
        csv_path.write_bytes(("\r\n".join(lines) + "\r\n").encode("latin-1"))
        if as_zip:
            with zipfile.ZipFile(snapshot_dir / f"{fname}.zip", "w", zipfile.ZIP_DEFLATED) as zf:
                zf.write(csv_path, arcname=fname)
            csv_path.unlink()

    return snapshot_dir


def test_in_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_csv = tmp_path / "2026_ContributionData.csv"
    bad_csv.write_text('"FileNumber","Amount"\r\n"1","100.00"\r\n', encoding="latin-1")
    res = validate_in_csv_schema("contributions", bad_csv)
    assert res.is_valid is False
    assert any("Missing required columns" in e for e in res.errors)

    bad_role = validate_in_csv_schema("loans", bad_csv)
    assert bad_role.is_valid is False


def test_in_lenient_csv_triple_quote_rfc4180_and_cents(tmp_path: Path) -> None:
    csv_path = tmp_path / "in_lenient.csv"
    csv_path.write_text(
        '"A","B","C","D"\r\n'
        '"He said ""yes"", then left","Indianapolis","IN","1"\r\n'
        '"GoDaddy LLC",""","*City omitted on report*","2"\r\n'
        '"PERVAIZ "PK"","","Carmel","3"\r\n'
        '"Line 1\nLine 2","""","Fort Wayne","4"\r\n'
        '"RFC4180 quote","""""","South Bend","5"\r\n',
        encoding="latin-1",
    )
    rows = list(iter_in_lenient_csv_rows(csv_path))
    assert rows == [
        ["A", "B", "C", "D"],
        ['He said "yes", then left', "Indianapolis", "IN", "1"],
        ["GoDaddy LLC", '"', "*City omitted on report*", "2"],
        ['PERVAIZ "PK"', "", "Carmel", "3"],
        ["Line 1\nLine 2", '"', "Fort Wayne", "4"],
        ["RFC4180 quote", '""', "South Bend", "5"],
    ]

    assert parse_in_cents("5000.0000") == 500000
    assert parse_in_cents("-1498.0000") == -149800
    assert parse_in_cents("($25.50)") == -2550
    assert parse_in_cents("(100.00)") == -10000
    assert parse_in_cents("") == 0


def test_in_parser_ledger_netting_ie_privacy_quarantine_and_calendar(tmp_path: Path) -> None:
    snap = _write_in_snapshot(tmp_path / "in_snap", as_zip=True, include_malformed=True)
    adapter = InIedAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert len(manifest.archives) == 2
        file_paths: dict[str, Path] = {}
        for arch in manifest.archives:
            dl = adapter.download_bulk_archive(arch, tmp_path / "dl")
            file_paths.update(dl.extracted_files)
        for role, fp in file_paths.items():
            assert adapter.validate_file_schema(role, fp).is_valid

        batches = list(adapter.iter_parsed_batches(file_paths, "in-unit-batch", chunk_size=2))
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

        # Malformed row captured cleanly in quarantined_filings without crashing
        assert len(quarantined) == 1
        assert any("9999:malformed:contributions" in k for k in quarantined)

        # Committee 17 Q1: $500 direct + $200 unitemized = $700 cash raised ($150 in-kind excluded)
        v_17_q1 = versions["17:2026-Q1"]
        assert v_17_q1.raised_cents == 70000
        assert v_17_q1.unitemized_raised_cents == 20000
        assert v_17_q1.inkind_cents == 15000

        # Committee 8115 Q3: ledger-offset (+$1498 - $1498 + $1600 = $1600 spent; Loan $2000, Debt $750, Loan Payment $500 excluded)
        v_8115_q3 = versions["8115:2026-Q3"]
        assert v_8115_q3.raised_cents == 0
        assert v_8115_q3.loans_cents == 200000
        assert v_8115_q3.debts_cents == 75000
        assert v_8115_q3.spent_cents == 160000
        assert v_8115_q3.agency_amendment_id == "amended"
        assert committees["8115"].office_sought == "State Representative"

        # Committee 7436 Q3: repaired triple-quote GoDaddy LLC ($431.76) + omitted city -> None
        v_7436_q3 = versions["7436:2026-Q3"]
        assert v_7436_q3.spent_cents == 43176
        gd = lines_by_vid[v_7436_q3.version_id][0]
        assert gd.participant_name == "GoDaddy LLC"
        assert gd.city is None
        assert gd.purpose_description == "Web Services"

        # Committee 4957 Q4: PAC targeted IE opposing Becky Cash -> schedule='ie_misc'
        v_4957_q4 = versions["4957:2026-Q4"]
        assert lrs[v_4957_q4.logical_report_id].report_family == "year_end"
        ie_line = lines_by_vid[v_4957_q4.version_id][0]
        assert ie_line.schedule == "ie_misc"
        assert ie_line.tx_code == "EXPEND_IE"
        assert ie_line.targeted_candidate_name == "Becky Cash"
        assert ie_line.is_supported is False

        # Committee 374 Q4: "Opposition Research" NOT falsely flagged as IE; invalid state '46' -> None
        v_374_q4 = versions["374:2026-Q4"]
        op_line = lines_by_vid[v_374_q4.version_id][0]
        assert op_line.schedule == "expenditures"
        assert op_line.tx_code == "EXPEND"
        assert op_line.targeted_candidate_name is None
        assert op_line.state is None

        # Privacy check: zero street leaks in city, `, San Francisco` cleaned, `D.` -> `DC`
        for ln in all_lines:
            if ln.city:
                assert not _CITY_STREET_LEAK_RE.search(ln.city), f"Street leaked in city: {ln.city}"
        unitem = next(ln for ln in all_lines if ln.tx_code == "CONTRIB_UNITEM")
        assert unitem.city is None
        assert unitem.raw_street_address == "1128 Evison Street"
        assert unitem.state == "DC"
        inkind_line = next(ln for ln in all_lines if ln.tx_code == "CONTRIB_INKIND")
        assert inkind_line.city == "San Francisco"
        assert inkind_line.raw_street_address == "999 Private Oak Ln Apt 3"

        # Lineage & reconciliation: 0 unresolved, 0 our_bug
        idx = BulkLineageIndex(IN_SOURCE_SYSTEM)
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

        # Statutory calendar (America/Indianapolis ET, noon deadlines)
        rules = adapter.expected_filing_calendar(2026)
        assert len(rules) == len(committees) * 4
        pre_pri = next(r for r in rules if r.report_family == "pre_primary")
        assert pre_pri.due_at == datetime(2026, 4, 17, 16, 0, 0, tzinfo=timezone.utc)
        pre_gen = next(r for r in rules if r.report_family == "pre_election")
        assert pre_gen.due_at == datetime(2026, 10, 16, 16, 0, 0, tzinfo=timezone.utc)
        assert adapter.official_committee_url("17").endswith("CommitteeDetail.aspx?OrgID=17")
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("17:2026-Q1") is None
        assert len(adapter.coverage_exclusions()) >= 3
    finally:
        adapter.close()


def test_in_http_client_head_and_dedup_cache(tmp_path: Path) -> None:
    snap = _write_in_snapshot(tmp_path / "src", as_zip=True)
    zip_bytes = (snap / "2026_ContributionData.csv.zip").read_bytes()
    get_count = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_count
        hdrs = {
            "Last-Modified": "Sat, 21 Nov 2026 06:03:26 GMT",
            "Content-Length": str(len(zip_bytes)),
            "ETag": '"abc123"',
        }
        if req.method == "HEAD":
            return httpx.Response(200, headers=hdrs)
        get_count += 1
        return httpx.Response(200, content=zip_bytes, headers=hdrs)

    client = InIedHttpClient(transport=httpx.MockTransport(handler))
    adapter = InIedAdapter(client=client)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        assert manifest.archives[0].remote_size_bytes == len(zip_bytes)
        dl1 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl1.deduplicated is False
        assert get_count == 1
        dl2 = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "cache")
        assert dl2.deduplicated is True
        assert get_count == 1  # Reused cached ZIP on matching Last-Modified
    finally:
        adapter.close()


def test_in_ied_end_to_end_ingest_privacy_ie_and_reconciliation(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
) -> None:
    snap = _write_in_snapshot(tmp_path / "in_snap_pg", as_zip=True, include_malformed=False)
    adapter = InIedAdapter(local_dir_override=snap)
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
    assert verify_reconciliation_invariants(db_conn, source_system=IN_SOURCE_SYSTEM).our_bug_count == 0

    with portal_conn.cursor() as cur:
        # Privacy check: zero residential streets in allowlisted views
        cur.execute(
            """
            SELECT participant_name, city, state, zip_code, purpose_description
            FROM v_allowlisted_lines
            WHERE source_system = %s;
            """,
            (IN_SOURCE_SYSTEM,),
        )
        rows = cur.fetchall()
        assert len(rows) == 12
        for r in rows:
            blob = " ".join(str(v or "") for v in r.values())
            for secret in ("3075 Secret Vandercar", "1128 Evison", "999 Private Oak", "44 Hidden Candidate", "100 Secret Print", "555 Private Mailer"):
                assert secret not in blob

        # Targeted IE surfaced in v_targeted_ies (and "Opposition Research" excluded)
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = %s;
            """,
            (IN_SOURCE_SYSTEM,),
        )
        ies = cur.fetchall()
        assert len(ies) == 1
        assert ies[0]["targeted_candidate_name"] == "Becky Cash"
        assert ies[0]["is_supported"] is False
        assert ies[0]["amount_cents"] == 82500

        # Ledger-offset amendment netted cleanly to $1,600.00 on 8115:2026-Q3
        cur.execute(
            """
            SELECT raised_cents, spent_cents, loans_cents, debts_cents
            FROM v_current_reports
            WHERE source_system = %s AND agency_filing_id = '8115:2026-Q3';
            """,
            (IN_SOURCE_SYSTEM,),
        )
        row = cur.fetchone()
        assert row is not None
        assert row["raised_cents"] == 0
        assert row["spent_cents"] == 160000
        assert row["loans_cents"] == 200000
        assert row["debts_cents"] == 75000

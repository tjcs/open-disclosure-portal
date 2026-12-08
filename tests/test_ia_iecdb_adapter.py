"""Unit and Postgres integration tests for the Iowa IECDB (`ia_iecdb`) StateAdapter."""

from __future__ import annotations

import csv
import json
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from adapters.ia_iecdb import IA_SOURCE_SYSTEM, IaIecdbAdapter
from adapters.ia_iecdb.calendar import IA_TZ, build_ia_expected_filing_calendar
from adapters.ia_iecdb.parser import map_ia_committee_type, parse_ia_cents
from adapters.ia_iecdb.schemas import IA_REQUIRED_COLUMNS, validate_ia_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({h: row.get(h, "") for h in headers})


def _write_ia_snapshot(snapshot_dir: Path, *, as_zips: bool = False) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    contrib_rows = [
        # Monetary contribution with street address in address_line_1/2
        {
            "contribution_received_date": "2026-02-14",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "CON",
            "first_nm": "Sandra",
            "last_nm": "Eskin",
            "address_line_1": "1047 Secret Woodlawn Ave",
            "address_line_2": "Apt 4C",
            "city": "Iowa City",
            "state": "IA",
            "zip_code": "52245",
            "amount": "240.50",
            "check_number": "1552",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
        # Contribution with street address leaked into city AND email leaked into city
        {
            "contribution_received_date": "2026-02-20",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "CON",
            "first_nm": "Andrew",
            "last_nm": "Peterson",
            "address_line_1": "6614 Hidden Cottage Hill Ct",
            "address_line_2": "",
            "city": "3232 Leaked Crestline Dr",
            "state": "IA",
            "zip_code": "52411",
            "amount": "100.00",
            "check_number": "",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
        # Unitemized contribution (blank names, state='NA')
        {
            "contribution_received_date": "2026-03-01",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "CON",
            "first_nm": "",
            "last_nm": "",
            "address_line_1": "",
            "address_line_2": "",
            "city": "secret.donor@gmail.com",
            "state": "NA",
            "zip_code": "",
            "amount": "75.00",
            "check_number": "",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
        # In-kind contribution (INK -> tracked in inkind_cents, excluded from cash raised_cents)
        {
            "contribution_received_date": "2026-03-10",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "INK",
            "first_nm": "Jennifer",
            "last_nm": "Donahue",
            "address_line_1": "8809 Private Dibble Ave",
            "address_line_2": "",
            "city": "Des Moines",
            "state": "IA",
            "zip_code": "50309",
            "amount": "1200.00",
            "check_number": "",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
        # Loan received (LOANREC -> tracked in loans_cents, excluded from cash raised_cents)
        {
            "contribution_received_date": "2026-03-15",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "LOANREC",
            "first_nm": "Rob",
            "last_nm": "Sand",
            "address_line_1": "500 Secret Capitol Ln",
            "address_line_2": "",
            "city": "Des Moines",
            "state": "IA",
            "zip_code": "50312",
            "amount": "5000.00",
            "check_number": "",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
        # Prior-year row (2025) MUST be filtered out for cycle_year=2026
        {
            "contribution_received_date": "2025-12-30",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "transaction_type": "CON",
            "first_nm": "Legacy",
            "last_nm": "Donor",
            "address_line_1": "111 Old St",
            "address_line_2": "",
            "city": "Ames",
            "state": "IA",
            "zip_code": "50010",
            "amount": "999.00",
            "check_number": "",
            "contr_committee_cd": "",
            "organization_nm": "",
        },
    ]

    expend_rows = [
        # Operating expenditure
        {
            "calendar_date": "2026-03-18",
            "transaction_type": "EXP",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "organization_nm": "Heartland Media LLC",
            "address_line_1": "900 Private Grand Ave",
            "city": "West Des Moines",
            "state_cd": "IA",
            "zip_code": "50265",
            "amount": "612.25",
            "check_number": "2041",
            "first_nm": "",
            "last_nm": "",
            "address_line_2": "Suite 210",
            "rec_committee_cd": "",
        },
        # Loan repayment (LOANREP -> excluded from operating spent_cents)
        {
            "calendar_date": "2026-03-25",
            "transaction_type": "LOANREP",
            "committee_cd": "5185",
            "committee_type": "Governor",
            "committee_nm": "Rob Sand for Iowa",
            "organization_nm": "",
            "address_line_1": "500 Secret Capitol Ln",
            "city": "Des Moines",
            "state_cd": "IA",
            "zip_code": "50312",
            "amount": "1000.00",
            "check_number": "2050",
            "first_nm": "Rob",
            "last_nm": "Sand",
            "address_line_2": "",
            "rec_committee_cd": "",
        },
        # Committee-to-committee contribution expenditure by PAC
        {
            "calendar_date": "2026-08-12",
            "transaction_type": "EXP",
            "committee_cd": "6282",
            "committee_type": "Iowa PAC",
            "committee_nm": "Hy-Vee Employees PAC",
            "organization_nm": "Rob Sand for Iowa",
            "address_line_1": "PO Box 999 Secret",
            "city": "366 Summer St",
            "state_cd": "IA",
            "zip_code": "50309",
            "amount": "2500.00",
            "check_number": "8104",
            "first_nm": "",
            "last_nm": "",
            "address_line_2": "",
            "rec_committee_cd": "5185",
        },
    ]

    ie_rows = [
        # Independent Expenditure supporting candidate (with #CODE - Name & email PII!)
        {
            "organization_name": "Building Together",
            "organization_city": "Los Angeles",
            "organization_state": "CA",
            "organization_zip": "90029",
            "organization_email": "compliance@secret-ie-org.com",
            "contact_first_name": "Saul",
            "contact_last_name": "Cunow",
            "expenditure_date": "2026-10-28",
            "amount": "792.50",
            "type_of_communication": "Text Messaging",
            "vendor": "Movement Labs LLC",
            "dist_date": "2026-10-29",
            "for_candidate": "#SWGA51468 - Mandy Newton Rosenow for Iowa",
            "signed_date": "2026-10-29",
            "contact_email": "saul.private@secret-ie-org.com",
            "position": "",
            "is_corp": "",
            "description_of_communication": "GOTV SMS push",
            "against_candidate": "",
            "for_ballot": "",
            "against_ballot": "",
        },
        # Independent Expenditure opposing candidate
        {
            "organization_name": "Americans For Prosperity",
            "organization_city": "Arlington",
            "organization_state": "VA",
            "organization_zip": "22201",
            "organization_email": "legal@afp-private.org",
            "contact_first_name": "Jane",
            "contact_last_name": "Doe",
            "expenditure_date": "2026-10-30",
            "amount": "14500.00",
            "type_of_communication": "MAILER",
            "vendor": "Direct Mail Partners Inc",
            "dist_date": "2026-10-30",
            "for_candidate": "",
            "signed_date": "2026-10-31",
            "contact_email": "jane@afp-private.org",
            "position": "",
            "is_corp": "Y",
            "description_of_communication": "",
            "against_candidate": "#5185 - Rob Sand for Iowa",
            "for_ballot": "",
            "against_ballot": "",
        },
        # Independent Expenditure supporting ballot issue
        {
            "organization_name": "Iowans for Tax Relief",
            "organization_city": "Muscatine",
            "organization_state": "IA",
            "organization_zip": "52761",
            "organization_email": "info@itr-hidden.org",
            "contact_first_name": "Chris",
            "contact_last_name": "Hagenow",
            "expenditure_date": "2026-10-15",
            "amount": "3200.00",
            "type_of_communication": "DIGITAL ADVERTISING",
            "vendor": "Heartland Digital LLC",
            "dist_date": "2026-10-15",
            "for_candidate": "",
            "signed_date": "2026-10-16",
            "contact_email": "",
            "position": "",
            "is_corp": "",
            "description_of_communication": "",
            "against_candidate": "",
            "for_ballot": "Iowa Amendment 1",
            "against_ballot": "",
        },
    ]

    if as_zips:
        raw_dir = snapshot_dir / "raw"
        raw_dir.mkdir(parents=True, exist_ok=True)
        # Split contributions across 2 CSV parts to verify multi-part ZIP streaming!
        p1 = snapshot_dir / "part1.csv"
        p2 = snapshot_dir / "part2.csv"
        _write_csv(p1, IA_REQUIRED_COLUMNS["contributions"], contrib_rows[:3])
        _write_csv(p2, IA_REQUIRED_COLUMNS["contributions"], contrib_rows[3:])
        with zipfile.ZipFile(raw_dir / "contributions_917.zip", "w") as zf:
            zf.write(p1, arcname="iowa_campaign_contributions_received_917_rows_part_0001.csv")
            zf.write(p2, arcname="iowa_campaign_contributions_received_917_rows_part_0002.csv")
        p1.unlink()
        p2.unlink()

        exp_tmp = snapshot_dir / "exp.csv"
        _write_csv(exp_tmp, IA_REQUIRED_COLUMNS["expenditures"], expend_rows)
        with zipfile.ZipFile(raw_dir / "expenditures_918.zip", "w") as zf:
            zf.write(exp_tmp, arcname="iowa_campaign_expenditures_918_rows.csv")
        exp_tmp.unlink()

        ie_tmp = snapshot_dir / "ie.csv"
        _write_csv(ie_tmp, IA_REQUIRED_COLUMNS["independent_expenditures"], ie_rows)
        with zipfile.ZipFile(raw_dir / "ies_966.zip", "w") as zf:
            zf.write(ie_tmp, arcname="independent_expenditures_966_rows.csv")
        ie_tmp.unlink()
        return raw_dir

    _write_csv(snapshot_dir / "contributions.csv", IA_REQUIRED_COLUMNS["contributions"], contrib_rows)
    _write_csv(snapshot_dir / "expenditures.csv", IA_REQUIRED_COLUMNS["expenditures"], expend_rows)
    _write_csv(
        snapshot_dir / "independent_expenditures.csv",
        IA_REQUIRED_COLUMNS["independent_expenditures"],
        ie_rows,
    )
    return snapshot_dir


def test_ia_iecdb_adapter_metadata_and_exclusions() -> None:
    adapter = IaIecdbAdapter()
    try:
        assert adapter.source_system == IA_SOURCE_SYSTEM == "ia_iecdb"
        assert adapter.fetch_recent_index() == []
        assert adapter.fetch_filing_detail("5185:2026-Q1") is None
        exclusions = adapter.coverage_exclusions()
        assert len(exclusions) >= 4
        assert "iecdb.iowa.gov" in adapter.official_committee_url("5185")
        assert "data.iowa.gov/catalog/dataset/966" in adapter.official_committee_url("IE-ABC1234567")
        assert "data.iowa.gov/catalog/dataset/966" in adapter.official_filing_url(
            "IE-ABC1234567:IE:2026-10-28", is_misc=True
        )
        assert parse_ia_cents("($125.5)") == -12550
        assert map_ia_committee_type("Governor") == ("candidate", "Governor")
        assert map_ia_committee_type("Iowa PAC") == ("pac", None)
        assert map_ia_committee_type("State Central Committee") == ("party", None)
        assert map_ia_committee_type("Local Ballot Issue") == ("ballot_question", None)
    finally:
        adapter.close()


def test_ia_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_ia_csv_schema("contributions", empty).is_valid

    bad = tmp_path / "bad_ie.csv"
    bad.write_text("organization_name,amount\nTest Org,100\n", encoding="utf-8")
    res_bad = validate_ia_csv_schema("independent_expenditures", bad)
    assert not res_bad.is_valid
    assert any("for_candidate" in err for err in res_bad.errors)

    assert not validate_ia_csv_schema("unknown_role", bad).is_valid

    snap = _write_ia_snapshot(tmp_path / "good")
    for role in IA_REQUIRED_COLUMNS:
        res = validate_ia_csv_schema(role, snap / f"{role}.csv")
        assert res.is_valid, f"{role} failed: {res.errors}"
        assert res.row_count >= 1


def test_ia_parser_multipart_zip_reconciliation_ie_and_privacy_unit(tmp_path: Path) -> None:
    raw_dir = _write_ia_snapshot(tmp_path / "ia_zip_unit", as_zips=True)
    adapter = IaIecdbAdapter(local_dir_override=raw_dir)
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
        batch = adapter.parse_reports_and_lines(extracted, "batch-ia-unit")
    finally:
        adapter.close()

    # 2 registered committees (5185, 6282) + 3 IE orgs = 5 committees
    assert len(batch.committees) == 5
    by_comm = {c.agency_filer_id: c for c in batch.committees}
    assert by_comm["5185"].committee_type == "candidate"
    assert by_comm["5185"].office_sought == "Governor"
    assert by_comm["6282"].committee_type == "pac"
    ie_comms = [c for c in batch.committees if c.agency_filer_id.startswith("IE-")]
    assert len(ie_comms) == 3
    assert all(c.committee_type == "ie_pac" for c in ie_comms)

    # 2 quarterly committee reports (5185:2026-Q1, 6282:2026-Q3) + 3 IE notices = 5 versions
    assert len(batch.versions) == 5
    by_fid = {v.agency_filing_id: v for v in batch.versions}
    lr_by_id = {lr.logical_report_id: lr for lr in batch.logical_reports}

    v_gov = by_fid["5185:2026-Q1"]
    # Monetary CON = 240.50 + 100.00 + 75.00 = 415.50 (2025 row excluded; INK & LOANREC excluded!)
    assert v_gov.raised_cents == 41550
    assert v_gov.unitemized_raised_cents == 7500
    assert v_gov.inkind_cents == 120000
    assert v_gov.loans_cents == 500000
    # Operating EXP = 612.25 (LOANREP 1000.00 excluded!)
    assert v_gov.spent_cents == 61225
    assert v_gov.cash_on_hand_cents is None

    v_pac = by_fid["6282:2026-Q3"]
    assert v_pac.spent_cents == 250000

    # Unique (version_id, schedule, agency_item_id) invariant
    line_keys = [(ln.version_id, ln.schedule, ln.agency_item_id) for ln in batch.lines]
    assert len(line_keys) == len(set(line_keys))

    # Strict in-memory reconciliation + BulkLineageIndex check: our_bug=0, unresolved=0
    lineage_idx = BulkLineageIndex(IA_SOURCE_SYSTEM)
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

    # Verify targeted IE attribution (Support/Oppose + committee_ns_id + ballot)
    ie_lines = [ln for ln in batch.lines if ln.schedule == "ie_direct"]
    assert len(ie_lines) == 3
    by_target = {ln.targeted_candidate_name: ln for ln in ie_lines}
    assert by_target["Mandy Newton Rosenow for Iowa"].is_supported is True
    assert by_target["Mandy Newton Rosenow for Iowa"].targeted_candidate_ns_id == "ia_iecdb:committee:SWGA51468"
    assert by_target["Rob Sand for Iowa"].is_supported is False
    assert by_target["Rob Sand for Iowa"].targeted_candidate_ns_id == "ia_iecdb:committee:5185"
    assert by_target["Iowa Amendment 1"].is_supported is True
    assert by_target["Iowa Amendment 1"].tx_code == "IE_BALLOT"

    # CRITICAL PRIVACY CHECK: zero street addresses & zero emails leak into allowlisted fields!
    forbidden_tokens = (
        "1047 Secret Woodlawn",
        "Apt 4C",
        "6614 Hidden Cottage",
        "3232 Leaked Crestline",
        "8809 Private Dibble",
        "500 Secret Capitol",
        "900 Private Grand",
        "Suite 210",
        "PO Box 999 Secret",
        "366 Summer St",
        "secret.donor@gmail.com",
        "compliance@secret-ie-org.com",
        "saul.private@secret-ie-org.com",
        "legal@afp-private.org",
        "jane@afp-private.org",
        "info@itr-hidden.org",
    )
    for ln in batch.lines:
        public_blob = " ".join(
            str(x)
            for x in (
                ln.participant_name,
                ln.city,
                ln.state,
                ln.zip_code,
                ln.purpose_description,
                ln.targeted_candidate_name,
            )
            if x
        )
        for token in forbidden_tokens:
            assert token not in public_blob, f"Leaked PII token {token!r} in {public_blob!r}"
        if ln.city:
            assert not any(ch.isdigit() for ch in ln.city)
        assert ln.state != "NA"

    # Verify raw_street_address still isolated street tokens properly
    eskin = [ln for ln in batch.lines if ln.participant_name == "Sandra Eskin"][0]
    assert eskin.raw_street_address == "1047 Secret Woodlawn Ave, Apt 4C"
    peterson = [ln for ln in batch.lines if ln.participant_name == "Andrew Peterson"][0]
    assert peterson.city is None
    assert peterson.raw_street_address is not None and "3232 Leaked Crestline Dr" in peterson.raw_street_address


def test_ia_expected_filing_calendar_ct_rollover() -> None:
    rules = build_ia_expected_filing_calendar(
        2026, active_committee_ns_ids=["ia_iecdb:committee:5185"]
    )
    assert len(rules) == 5
    # Jan 19, 2026 is MLK Jr. Day -> rolls to Tue Jan 20, 2026 23:59:59 CST (= Jan 21 05:59:59 UTC)
    jan_rule = rules[0]
    assert jan_rule.due_at.astimezone(IA_TZ).date() == date(2026, 1, 20)
    assert jan_rule.due_at == datetime(2026, 1, 21, 5, 59, 59, tzinfo=timezone.utc)

    # May 19, 2026 is Tuesday (CDT UTC-5) -> May 20 04:59:59 UTC
    may_rule = rules[1]
    assert may_rule.report_family == "pre_primary"
    assert may_rule.due_at.astimezone(IA_TZ).date() == date(2026, 5, 19)
    assert may_rule.due_at == datetime(2026, 5, 20, 4, 59, 59, tzinfo=timezone.utc)

    # Jul 19, 2026 is Sunday -> rolls to Mon Jul 20, 2026 CDT
    jul_rule = rules[2]
    assert jul_rule.due_at.astimezone(IA_TZ).date() == date(2026, 7, 20)

    # Oct 19, 2026 is Monday CDT
    oct_rule = rules[3]
    assert oct_rule.report_family == "pre_election"
    assert oct_rule.due_at.astimezone(IA_TZ).date() == date(2026, 10, 19)
    assert ZoneInfo("America/Chicago") == IA_TZ


def test_ia_iecdb_end_to_end_reconciliation_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_ia_snapshot(tmp_path / "ia_e2e")
    adapter = IaIecdbAdapter(local_dir_override=snap)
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

    assert res.source_system == "ia_iecdb"
    assert res.status == "committed"
    assert res.committees_upserted == 5
    assert res.reports_ingested == 5
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="ia_iecdb")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == 5

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, targeted_candidate_ns_id, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'ia_iecdb'
            ORDER BY amount_cents DESC;
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'ia_iecdb';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'ia_iecdb';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 3
    assert ie_rows[0]["targeted_candidate_name"] == "Rob Sand for Iowa"
    assert ie_rows[0]["targeted_candidate_ns_id"] == "ia_iecdb:committee:5185"
    assert ie_rows[0]["is_supported"] is False
    assert ie_rows[0]["amount_cents"] == 1450000
    assert ie_rows[1]["targeted_candidate_name"] == "Iowa Amendment 1"
    assert ie_rows[1]["is_supported"] is True
    assert ie_rows[2]["targeted_candidate_name"] == "Mandy Newton Rosenow for Iowa"
    assert ie_rows[2]["is_supported"] is True

    # CRITICAL PRIVACY CHECK: zero street addresses or emails leak into odp_portal_ro views!
    for forbidden in (
        "1047 Secret Woodlawn",
        "6614 Hidden Cottage",
        "3232 Leaked Crestline",
        "8809 Private Dibble",
        "500 Secret Capitol",
        "900 Private Grand",
        "366 Summer St",
        "secret.donor@gmail.com",
        "compliance@secret-ie-org.com",
        "saul.private@secret-ie-org.com",
        "legal@afp-private.org",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump

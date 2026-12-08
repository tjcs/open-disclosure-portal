"""Unit and Postgres integration tests for the Hawaii CSC (`hi_csc`) StateAdapter."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from adapters.hi_csc import HI_SOURCE_SYSTEM, HiCscAdapter
from adapters.hi_csc.calendar import HI_TZ, build_hi_expected_filing_calendar
from adapters.hi_csc.parser import (
    build_hi_report_bundle,
    parse_hi_cents,
    parse_hi_recent_stubs,
)
from adapters.hi_csc.schemas import HI_REQUIRED_COLUMNS, validate_hi_csv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants


def _write_csv(path: Path, headers: list[str], rows: list[dict[str, str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=headers, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({h: r.get(h, "") for h in headers})


def _write_hi_snapshot(snapshot_dir: Path) -> Path:
    snapshot_dir.mkdir(parents=True, exist_ok=True)

    # 1. Candidate Contributions (jexd-xbcg) — monetary + non-monetary in-kind + street + mapping_address
    cc_headers = list(HI_REQUIRED_COLUMNS["cand_contributions"]) + [
        "aggregate",
        "employer",
        "occupation",
        "non_monetary_category",
        "non_monetary_description",
        "mapping_address",
    ]
    _write_csv(
        snapshot_dir / "cand_contributions.csv",
        cc_headers,
        [
            {
                "candidate_name": "Kawakami, Derek",
                "contributor_type": "Individual",
                "contributor_name": "Tanaka, Keiko",
                "date": "2026-07-15T10:30:00.000",
                "amount": "1500.00",
                "aggregate": "1500.00",
                "employer": "Aloha Health",
                "occupation": "Physician",
                "street_address_1": "4412 Secret Kalakaua Ave",
                "street_address_2": "Apt 8B",
                "city": "Honolulu",
                "state": "HI",
                "zip_code": "96815",
                "non_monetary_yes_or_no": "N",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "mapping_address": '4412 Secret Kalakaua Ave\nHonolulu, HI 96815\n(21.276, -157.826)',
            },
            {
                "candidate_name": "Kawakami, Derek",
                "contributor_type": "Other Entity",
                "contributor_name": "Island Print Works LLC",
                "date": "2026-07-20T14:00:00.000",
                "amount": "250.50",
                "aggregate": "250.50",
                "street_address_1": "901 Hidden Nimitz Hwy",
                "street_address_2": "",
                "city": "Lihue",
                "state": "HI",
                "zip_code": "96766",
                "non_monetary_yes_or_no": "Y",
                "non_monetary_category": "Printing",
                "non_monetary_description": "Campaign palm cards",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "mapping_address": '901 Hidden Nimitz Hwy\nLihue, HI 96766',
            },
        ],
    )

    # 2. Candidate Expenditures (3maa-4fgr)
    ce_headers = list(HI_REQUIRED_COLUMNS["cand_expenditures"]) + ["location_1"]
    _write_csv(
        snapshot_dir / "cand_expenditures.csv",
        ce_headers,
        [
            {
                "candidate_name": "Kawakami, Derek",
                "vendor_type": "Vendor / Business",
                "vendor_name": "Pacific Media Partners LLC",
                "date": "2026-07-25T09:00:00.000",
                "amount": "612.25",
                "expenditure_category": "Advertising",
                "purpose_of_expenditure": "Radio spot buy",
                "address_1": "700 Private Bishop St",
                "address_2": "Ste 1200",
                "city": "Honolulu",
                "state": "HI",
                "zip_code": "96813",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "location_1": "700 Private Bishop St\nHonolulu, HI 96813",
            }
        ],
    )

    # 3. Candidate Loans (yf4f-x3r4) — MUST be in loans_cents & excluded from operating raised_cents
    cl_headers = list(HI_REQUIRED_COLUMNS["cand_loans"]) + ["location_1"]
    _write_csv(
        snapshot_dir / "cand_loans.csv",
        cl_headers,
        [
            {
                "candidate_name": "Kawakami, Derek",
                "lender_type": "Candidate",
                "lender_name": "Kawakami, Derek",
                "date": "2026-02-01T12:00:00.000",
                "amount": "5000.00",
                "loan_type": "CAN",
                "loan_source": "Candidate",
                "purpose_of_loan": "Seed loan for campaign launch",
                "repay_amount": "0",
                "loan_id": "99001",
                "forgiven": "N",
                "address_1": "111 Secret Candidate Ln",
                "address_2": "",
                "city": "Lihue",
                "state": "HI",
                "zip_code": "96766",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "location_1": "111 Secret Candidate Ln\nLihue, HI 96766",
            },
            {
                "candidate_name": "Kawakami, Derek",
                "lender_type": "Candidate",
                "lender_name": "Kawakami, Derek",
                "date": "2026-06-15T12:00:00.000",
                "amount": "0",
                "loan_type": "",
                "loan_source": "Candidate",
                "purpose_of_loan": "",
                "repay_amount": "1000.00",
                "loan_id": "99001",
                "forgiven": "N",
                "address_1": "111 Secret Candidate Ln",
                "address_2": "",
                "city": "Lihue",
                "state": "HI",
                "zip_code": "96766",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "location_1": "111 Secret Candidate Ln\nLihue, HI 96766",
            },
        ],
    )

    # 4. Candidate Other Receipts (ue3d-efjr) — included in raised_cents
    co_headers = list(HI_REQUIRED_COLUMNS["cand_other_receipts"]) + ["location_1"]
    _write_csv(
        snapshot_dir / "cand_other_receipts.csv",
        co_headers,
        [
            {
                "candidate_name": "Kawakami, Derek",
                "source_type": "Candidate",
                "source_name": "Kawakami, Derek",
                "date": "2026-01-10T08:00:00.000",
                "amount": "100.00",
                "other_receipt_category": "Candidate's Own Funds",
                "other_receipt_description": "Bank account opening deposit",
                "address_1": "111 Secret Candidate Ln",
                "address_2": "",
                "city": "Lihue",
                "state": "HI",
                "zip_code": "96766",
                "office": "Kauai Mayor",
                "district": "",
                "county": "Kauai",
                "party": "Nonpartisan",
                "reg_no": "CC12001",
                "election_period": "2024-2026",
                "location_1": "111 Secret Candidate Ln\nLihue, HI 96766",
            }
        ],
    )

    # 5. Noncandidate Contributions (rajm-32md)
    nc_headers = list(HI_REQUIRED_COLUMNS["nc_contributions"]) + [
        "employer",
        "occupation",
        "non_monetary_category",
        "non_monetary_description",
        "location_1",
    ]
    _write_csv(
        snapshot_dir / "nc_contributions.csv",
        nc_headers,
        [
            {
                "noncandidate_committee_name": "For a Better Tomorrow PAC",
                "contributor_type": "Other Entity",
                "contributor_name": "Aloha Hospitality Association",
                "date": "2026-03-01T11:00:00.000",
                "amount": "50000.00",
                "address_1": "888 Hidden Ala Moana Blvd",
                "address_2": "",
                "city": "Honolulu",
                "state": "HI",
                "zip_code": "96814",
                "non_monetary_yes_or_no": "N",
                "reg_no": "NC21137",
                "election_period": "2024-2026",
                "location_1": "888 Hidden Ala Moana Blvd\nHonolulu, HI 96814",
            }
        ],
    )

    # 6. Noncandidate Expenditures (riiu-7d4b) — regular + IE Support + IE Oppose!
    ne_headers = list(HI_REQUIRED_COLUMNS["nc_expenditures"]) + ["location_1"]
    _write_csv(
        snapshot_dir / "nc_expenditures.csv",
        ne_headers,
        [
            {
                "noncandidate_committee_name": "For a Better Tomorrow PAC",
                "vendor_type": "Vendor / Business",
                "vendor_name": "Compliance Accounting Inc",
                "date": "2026-03-15T12:00:00.000",
                "amount": "1200.00",
                "expenditure_category": "Professional Services",
                "purpose_of_expenditure": "Treasury compliance",
                "independent_expenditure": "N",
                "candidate_name_s": "",
                "support_oppose": "",
                "address_1": "200 Secret Fort Street Mall",
                "address_2": "",
                "city": "Honolulu",
                "state": "HI",
                "zip_code": "96813",
                "reg_no": "NC21137",
                "election_period": "2024-2026",
                "location_1": "200 Secret Fort Street Mall\nHonolulu, HI 96813",
            },
            {
                "noncandidate_committee_name": "For a Better Tomorrow PAC",
                "vendor_type": "Vendor / Business",
                "vendor_name": "Ampersand Media LLC",
                "date": "2026-04-23T13:26:38.000",
                "amount": "25000.00",
                "expenditure_category": "Advertising, Media & Collateral Materials",
                "purpose_of_expenditure": "Cable TV ad buy",
                "independent_expenditure": "Y",
                "candidate_name_s": "Kawakami, Derek*",
                "support_oppose": "Support",
                "address_1": "7501 Hidden Wisconsin Ave",
                "address_2": "Ste 800",
                "city": "Bethesda",
                "state": "MD",
                "zip_code": "20814",
                "reg_no": "NC21137",
                "election_period": "2024-2026",
                "location_1": "7501 Hidden Wisconsin Ave\nBethesda, MD 20814",
            },
            {
                "noncandidate_committee_name": "For a Better Tomorrow PAC",
                "vendor_type": "Vendor / Business",
                "vendor_name": "Digital Pulse LLC",
                "date": "2026-10-05T16:15:00.000",
                "amount": "8500.00",
                "expenditure_category": "Advertising",
                "purpose_of_expenditure": "Digital video ads",
                "independent_expenditure": "Y",
                "candidate_name_s": "Bissen, Richard",
                "support_oppose": "Oppose",
                "address_1": "555 Private Ward Ave",
                "address_2": "",
                "city": "Honolulu",
                "state": "HI",
                "zip_code": "96814",
                "reg_no": "NC21137",
                "election_period": "2024-2026",
                "location_1": "555 Private Ward Ave\nHonolulu, HI 96814",
            },
        ],
    )

    return snapshot_dir


def test_hi_csc_adapter_metadata_and_exclusions() -> None:
    adapter = HiCscAdapter()
    try:
        assert adapter.source_system == HI_SOURCE_SYSTEM == "hi_csc"
        assert len(adapter.coverage_exclusions()) >= 3
        assert "jexd-xbcg" in adapter.official_committee_url("CC12001")
        assert "rajm-32md" in adapter.official_committee_url("NC21137")
        assert "riiu-7d4b" in adapter.official_filing_url("NC21137:2024-2026:2026", is_misc=True)
    finally:
        adapter.close()


def test_hi_csv_schema_validation_fail_closed(tmp_path: Path) -> None:
    empty = tmp_path / "empty.csv"
    empty.write_text("", encoding="utf-8")
    assert not validate_hi_csv_schema("cand_contributions", empty).is_valid

    bad = tmp_path / "bad_ne.csv"
    bad.write_text("reg_no,amount\nNC21137,100\n", encoding="utf-8")
    res_bad = validate_hi_csv_schema("nc_expenditures", bad)
    assert not res_bad.is_valid
    assert any("independent_expenditure" in e for e in res_bad.errors)

    assert not validate_hi_csv_schema("unknown_role", bad).is_valid

    snap = _write_hi_snapshot(tmp_path / "good")
    for role in HI_REQUIRED_COLUMNS:
        fname = f"{role}.csv"
        res = validate_hi_csv_schema(role, snap / fname)
        assert res.is_valid, f"{role} failed: {res.errors}"
        assert res.row_count >= 1


def test_hi_parser_reconciliation_loans_ie_and_privacy_unit(tmp_path: Path) -> None:
    snap = _write_hi_snapshot(tmp_path / "hi_unit")
    adapter = HiCscAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "data")
        assert dl.deduplicated is True
        batch = adapter.parse_reports_and_lines(dl.extracted_files, "batch-hi-unit")
    finally:
        adapter.close()

    assert len(batch.committees) == 2
    by_comm = {c.agency_filer_id: c for c in batch.committees}
    assert by_comm["CC12001"].committee_type == "candidate"
    assert by_comm["CC12001"].candidate_first_name == "Derek"
    assert by_comm["CC12001"].candidate_last_name == "Kawakami"
    assert by_comm["CC12001"].office_sought == "Kauai Mayor"
    assert by_comm["NC21137"].committee_type == "ie_pac"

    assert len(batch.versions) == 2
    by_fid = {v.agency_filing_id: v for v in batch.versions}
    lr_by_id = {lr.logical_report_id: lr for lr in batch.logical_reports}

    v_cc = by_fid["CC12001:2024-2026:2026"]
    v_nc = by_fid["NC21137:2024-2026:2026"]

    # Candidate: $1500 contrib + $250.50 in-kind + $100 other receipt = $1850.50; $5000 loan excluded from raised_cents!
    assert v_cc.raised_cents == 185050
    assert v_cc.inkind_cents == 25050
    assert v_cc.spent_cents == 61225
    assert v_cc.loans_cents == 500000
    assert v_cc.cash_on_hand_cents is None
    loan_pay_lines = [ln for ln in batch.lines if ln.schedule == "loan_payments"]
    assert len(loan_pay_lines) == 1
    assert loan_pay_lines[0].tx_code == "LOAN_PAYMENT"
    assert loan_pay_lines[0].amount_cents == 100000
    assert loan_pay_lines[0].is_excluded_from_cover is True
    # Zero duplicate (version_id, schedule, agency_item_id) keys
    line_keys = [(ln.version_id, ln.schedule, ln.agency_item_id) for ln in batch.lines]
    assert len(line_keys) == len(set(line_keys))

    # Noncandidate: $50,000 contrib; $1200 + $25,000 IE + $8500 IE = $34,700 spent
    assert v_nc.raised_cents == 5000000
    assert v_nc.spent_cents == 3470000

    # Strict in-memory reconciliation + BulkLineageIndex check: our_bug=0, unresolved=0
    lineage_idx = BulkLineageIndex(HI_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    for v in batch.versions:
        lr = lr_by_id[v.logical_report_id]
        vlines = [ln for ln in batch.lines if ln.version_id == v.version_id]
        _, _, _, _, lres = lineage_idx.resolve_new_version(
            logical_report=lr,
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        assert lres.version_status != "unresolved"
        recon = reconcile_report(v, vlines, logical_report=lr)
        assert recon.reconciliation_status == "matched"
        assert recon.reconciliation_gap_class == "none"
        assert recon.reconciliation_gap_cents == 0

    # IE target & Support/Oppose check
    ie_lines = [ln for ln in batch.lines if ln.schedule == "ie_direct"]
    assert len(ie_lines) == 2
    by_target = {ln.targeted_candidate_name: ln for ln in ie_lines}
    assert by_target["Kawakami, Derek"].is_supported is True
    assert by_target["Kawakami, Derek"].amount_cents == 2500000
    assert by_target["Bissen, Richard"].is_supported is False
    assert by_target["Bissen, Richard"].amount_cents == 850000

    # CRITICAL PRIVACY CHECK: street addresses isolated strictly in raw_street_address!
    forbidden_streets = (
        "4412 Secret Kalakaua",
        "901 Hidden Nimitz",
        "700 Private Bishop",
        "111 Secret Candidate",
        "888 Hidden Ala Moana",
        "200 Secret Fort Street",
        "7501 Hidden Wisconsin",
        "555 Private Ward",
    )
    for ln in batch.lines:
        assert ln.raw_street_address is not None
        public_fields = " ".join(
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
        for street in forbidden_streets:
            assert street not in public_fields
        assert "21.276" not in public_fields


def test_hi_fast_tier_stub_parsing_and_bundle() -> None:
    stubs = parse_hi_recent_stubs(
        {
            "cand_contributions": [
                {
                    ":id": "row-1",
                    ":updated_at": "2026-10-31T02:12:21.405Z",
                    "reg_no": "CC12212",
                    "candidate_name": "Yokouchi, Jon",
                    "election_period": "2024-2026",
                    "date": "2026-10-15T00:00:00.000",
                    "amount": "2000.00",
                }
            ],
            "nc_expenditures": [
                {
                    ":id": "row-2",
                    ":updated_at": "2026-10-31T03:00:00.000Z",
                    "reg_no": "NC21137",
                    "noncandidate_committee_name": "For a Better Tomorrow",
                    "election_period": "2024-2026",
                    "date": "2026-10-19T22:43:22.000",
                    "amount": "1600.00",
                    "independent_expenditure": "Y",
                    "support_oppose": "Support",
                    "candidate_name_s": "Sugimura, Yuki",
                }
            ],
        },
        cycle_year=2026,
    )
    assert len(stubs) == 2
    # Ordered newest :updated_at first
    assert stubs[0].agency_filer_id == "NC21137"
    assert stubs[0].spent_cents == 160000
    assert stubs[1].agency_filer_id == "CC12212"
    assert stubs[1].raised_cents == 200000

    bundle = build_hi_report_bundle(
        "CC12212",
        "2024-2026",
        {
            "cand_contributions": [
                {
                    "candidate_name": "Yokouchi, Jon",
                    "contributor_type": "Individual",
                    "contributor_name": "Smith, Jane",
                    "date": "2026-10-15T00:00:00.000",
                    "amount": "2000.00",
                    "street_address_1": "999 Secret Way",
                    "city": "Kahului",
                    "state": "HI",
                    "zip_code": "96732",
                    "non_monetary_yes_or_no": "N",
                    "reg_no": "CC12212",
                    "election_period": "2024-2026",
                }
            ]
        },
        cycle_year=2026,
        tier="fast",
    )
    assert bundle.version.tier == "fast"
    assert bundle.version.raised_cents == 200000
    assert bundle.lines[0].raw_street_address == "999 Secret Way"
    assert parse_hi_cents("($12.34)") == -1234


def test_hi_expected_filing_calendar_hst_rollover() -> None:
    rules = build_hi_expected_filing_calendar(
        2026,
        active_committee_ns_ids=["hi_csc:committee:CC12001"],
    )
    assert len(rules) == 6
    # Jan 31, 2026 is Saturday -> must roll to Monday Feb 2, 2026 23:59:59 HST (= Feb 3 09:59:59 UTC)
    jan_rule = rules[0]
    assert jan_rule.due_at.astimezone(HI_TZ).date() == date(2026, 2, 2)
    assert jan_rule.due_at == datetime(2026, 2, 3, 9, 59, 59, tzinfo=timezone.utc)

    # 2026 Hawaii Primary is 2nd Sat in Aug = Aug 8, 2026 -> Preliminary Primary 10 days prior = Jul 29, 2026
    pre_prim = [r for r in rules if r.report_family == "pre_primary"][0]
    assert pre_prim.due_at.astimezone(HI_TZ).date() == date(2026, 7, 29)

    # 2026 General is Nov 3 -> 10 days prior = Oct 24 (Sat) -> rolls to Mon Oct 26, 2026 HST
    pre_gen = [r for r in rules if r.report_family == "pre_election"][0]
    assert pre_gen.due_at.astimezone(HI_TZ).date() == date(2026, 10, 26)
    assert pre_gen.due_at.tzinfo == timezone.utc
    assert ZoneInfo("Pacific/Honolulu") == HI_TZ


def test_hi_csc_end_to_end_reconciliation_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_hi_snapshot(tmp_path / "hi_e2e")
    adapter = HiCscAdapter(local_dir_override=snap)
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

    assert res.source_system == "hi_csc"
    assert res.status == "committed"
    assert res.committees_upserted == 2
    assert res.reports_ingested == 2
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="hi_csc")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == 2

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'hi_csc'
            ORDER BY amount_cents DESC;
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'hi_csc';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'hi_csc';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 2
    assert ie_rows[0]["targeted_candidate_name"] == "Kawakami, Derek"
    assert ie_rows[0]["is_supported"] is True
    assert ie_rows[0]["amount_cents"] == 2500000
    assert ie_rows[1]["targeted_candidate_name"] == "Bissen, Richard"
    assert ie_rows[1]["is_supported"] is False
    assert ie_rows[1]["amount_cents"] == 850000

    # CRITICAL PRIVACY CHECK: zero street addresses leak into odp_portal_ro views!
    for forbidden in (
        "4412 Secret Kalakaua",
        "901 Hidden Nimitz",
        "700 Private Bishop",
        "111 Secret Candidate",
        "888 Hidden Ala Moana",
        "200 Secret Fort Street",
        "7501 Hidden Wisconsin",
        "555 Private Ward",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump

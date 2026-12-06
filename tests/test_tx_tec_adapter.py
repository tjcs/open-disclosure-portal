"""Unit and Postgres integration tests for the Texas Ethics Commission (`tx_tec`) StateAdapter."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from adapters import get_adapter, list_adapters
from adapters.tx_tec import TX_SOURCE_SYSTEM, TxTecAdapter
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants


def _csv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _build_sample_tx_zip(zip_path: Path) -> Path:
    filers_hdr = [
        "recordType",
        "filerIdent",
        "filerTypeCd",
        "filerName",
        "filerStreetAddr1",
        "filerStreetAddr2",
        "filerStreetCity",
        "filerStreetStateCd",
        "filerStreetPostalCode",
        "filerFilerpersStatusCd",
        "committeeStatusCd",
        "filerEffStartDt",
        "filerEffStopDt",
        "contestSeekOfficeCd",
        "contestSeekOfficeDistrict",
        "filerNameFirst",
        "filerNameLast",
    ]
    filers_rows = [
        [
            "FILER",
            "00088111",
            "COH",
            "Rivera, Elena",
            "999 Private Home Ln",
            "Apt 4B",
            "Austin",
            "TX",
            "78701",
            "CURRENT",
            "",
            "20260110",
            "",
            "STATEREP",
            "49",
            "Elena",
            "Rivera",
        ],
        [
            "FILER",
            "00099222",
            "GPAC",
            "Lone Star Civic PAC",
            "400 Congress Ave",
            "Suite 200",
            "Austin",
            "TX",
            "78701",
            "CURRENT",
            "ACTIVE",
            "20240201",
            "",
            "",
            "",
            "",
            "",
        ],
    ]

    cover_hdr = [
        "recordType",
        "formTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "filerTypeCd",
        "filerName",
        "reportTypeCd1",
        "filedDt",
        "periodStartDt",
        "periodEndDt",
        "unitemizedContribAmount",
        "totalContribAmount",
        "unitemizedExpendAmount",
        "totalExpendAmount",
        "loanBalanceAmount",
        "contribsMaintainedAmount",
        "politicalPartyCd",
        "timelyCorrectionFlag",
    ]
    cover_rows = [
        # Original July Semiannual (superseded by CORCOH below)
        [
            "CVR1",
            "COH",
            "101050001",
            "20260715",
            "Y",
            "00088111",
            "COH",
            "Rivera, Elena",
            "SEMIJUL",
            "20260715",
            "20260101",
            "20260630",
            "50.00",
            "550.00",
            "0.00",
            "200.00",
            "1000.00",
            "1350.00",
            "DEM",
            "N",
        ],
        # Correction Affidavit replacing 101050001 (+$250 raised, +$250 COH)
        [
            "CVR1",
            "CORCOH",
            "101050099",
            "20260722",
            "N",
            "00088111",
            "COH",
            "Rivera, Elena",
            "SEMIJUL",
            "20260722",
            "20260101",
            "20260630",
            "50.00",
            "800.00",
            "0.00",
            "200.00",
            "1000.00",
            "1600.00",
            "DEM",
            "Y",
        ],
        # GPAC report with DCE beneficiary + Schedule I non-political expenditure
        [
            "CVR1",
            "GPAC",
            "101060010",
            "20260714",
            "N",
            "00099222",
            "GPAC",
            "Lone Star Civic PAC",
            "SEMIJUL",
            "20260714",
            "20260101",
            "20260630",
            "0.00",
            "5000.00",
            "0.00",
            "1200.00",
            "0.00",
            "3800.00",
            "",
            "N",
        ],
    ]

    cover_t_hdr = [
        "recordType",
        "formTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "filerTypeCd",
        "filerName",
        "reportTypeCd1",
        "filedDt",
        "periodStartDt",
        "periodEndDt",
    ]
    cover_t_rows = [
        # Daily Pre-Election notice inside Jan 1 - Jun 30 -> covered by 101050099
        [
            "CVR1",
            "DAILYCCOH",
            "101040555",
            "20260226",
            "N",
            "00088111",
            "COH",
            "Rivera, Elena",
            "DAILYCCOH",
            "20260226",
            "20260225",
            "20260225",
        ]
    ]

    contribs_hdr = [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "contributionInfoId",
        "contributionDt",
        "contributionAmount",
        "contributionDescr",
        "contributorPersentTypeCd",
        "contributorNameOrganization",
        "contributorNameFirst",
        "contributorNameLast",
        "contributorNameSuffixCd",
        "contributorStreetCity",
        "contributorStreetStateCd",
        "contributorStreetPostalCode",
        "contributorEmployer",
        "contributorOccupation",
    ]
    contribs_rows = [
        # Original 101050001 itemized = $500 (+ $50 unitemized = $550)
        [
            "RCPT",
            "COH",
            "A1",
            "101050001",
            "20260715",
            "Y",
            "00088111",
            "50001",
            "20260225",
            "500.00",
            "",
            "INDIVIDUAL",
            "",
            "Jordan",
            "Alvarez",
            "",
            "Austin",
            "TX",
            "78704",
            "Capitol Health",
            "Nurse",
        ],
        # Correction 101050099 itemized = $750 (+ $50 unitemized = $800)
        [
            "RCPT",
            "CORCOH",
            "A1",
            "101050099",
            "20260722",
            "N",
            "00088111",
            "50001",
            "20260225",
            "500.00",
            "",
            "INDIVIDUAL",
            "",
            "Jordan",
            "Alvarez",
            "",
            "Austin",
            "TX",
            "78704",
            "Capitol Health",
            "Nurse",
        ],
        [
            "RCPT",
            "CORCOH",
            "A1",
            "101050099",
            "20260722",
            "N",
            "00088111",
            "50002",
            "20260615",
            "250.00",
            "",
            "INDIVIDUAL",
            "",
            "Samira",
            "Patel",
            "",
            "Houston",
            "TX",
            "77002",
            "Bayou Solar",
            "Engineer",
        ],
        # GPAC 101060010 itemized = $5000
        [
            "RCPT",
            "GPAC",
            "A1",
            "101060010",
            "20260714",
            "N",
            "00099222",
            "60001",
            "20260501",
            "5000.00",
            "",
            "ENTITY",
            "Texas Builders Assoc PAC",
            "",
            "",
            "",
            "Austin",
            "TX",
            "78701",
            "",
            "",
        ],
    ]

    cont_t_rows = [
        [
            "RCPT",
            "DAILYCCOH",
            "A1",
            "101040555",
            "20260226",
            "N",
            "00088111",
            "40001",
            "20260225",
            "500.00",
            "",
            "INDIVIDUAL",
            "",
            "Jordan",
            "Alvarez",
            "",
            "Austin",
            "TX",
            "78704",
            "Capitol Health",
            "Nurse",
        ]
    ]

    expend_hdr = [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "expendInfoId",
        "expendDt",
        "expendAmount",
        "expendDescr",
        "expendCatCd",
        "expendCatDescr",
        "payeePersentTypeCd",
        "payeeNameOrganization",
        "payeeNameFirst",
        "payeeNameLast",
        "payeeNameSuffixCd",
        "payeeStreetAddr1",
        "payeeStreetAddr2",
        "payeeStreetCity",
        "payeeStreetStateCd",
        "payeeStreetPostalCode",
    ]
    expend_rows = [
        [
            "EXPN",
            "COH",
            "F1",
            "101050001",
            "20260715",
            "Y",
            "00088111",
            "70001",
            "20260301",
            "200.00",
            "Yard signs",
            "PRINTING",
            "Printing Expense",
            "ENTITY",
            "Travis Print Shop",
            "",
            "",
            "",
            "123 Secret Payee St",
            "",
            "Austin",
            "TX",
            "78702",
        ],
        [
            "EXPN",
            "CORCOH",
            "F1",
            "101050099",
            "20260722",
            "N",
            "00088111",
            "70001",
            "20260301",
            "200.00",
            "Yard signs",
            "PRINTING",
            "Printing Expense",
            "ENTITY",
            "Travis Print Shop",
            "",
            "",
            "",
            "123 Secret Payee St",
            "",
            "Austin",
            "TX",
            "78702",
        ],
        [
            "EXPN",
            "GPAC",
            "F1",
            "101060010",
            "20260714",
            "N",
            "00099222",
            "80001",
            "20260520",
            "1200.00",
            "Digital mailer",
            "ADVERTISE",
            "Advertising Expense",
            "ENTITY",
            "Hill Country Media",
            "",
            "",
            "",
            "777 Private Media Blvd",
            "",
            "Dallas",
            "TX",
            "75201",
        ],
        # Schedule I non-political expenditure (excluded from political totalExpendAmount)
        [
            "EXPN",
            "GPAC",
            "I",
            "101060010",
            "20260714",
            "N",
            "00099222",
            "80002",
            "20260601",
            "75.00",
            "Bank maintenance fee",
            "FEES",
            "Fees",
            "ENTITY",
            "Frost Bank",
            "",
            "",
            "",
            "100 Main St",
            "",
            "San Antonio",
            "TX",
            "78205",
        ],
    ]

    cand_hdr = [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "expendInfoId",
        "expendPersentId",
        "expendDt",
        "expendAmount",
        "expendDescr",
        "candidatePersentTypeCd",
        "candidateNameOrganization",
        "candidateNameFirst",
        "candidateNameLast",
        "candidateNameSuffixCd",
        "candidateSeekOfficeCd",
        "candidateSeekOfficeDescr",
    ]
    cand_rows = [
        [
            "CAND",
            "GPAC",
            "F1",
            "101060010",
            "20260714",
            "N",
            "00099222",
            "80001",
            "9001",
            "20260520",
            "1200.00",
            "Direct campaign digital mailer",
            "INDIVIDUAL",
            "",
            "Elena",
            "Rivera",
            "",
            "STATEREP",
            "State Representative",
        ]
    ]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("filers.csv", _csv_bytes(filers_hdr, filers_rows))
        zf.writestr("cover.csv", _csv_bytes(cover_hdr, cover_rows))
        zf.writestr("cover_t.csv", _csv_bytes(cover_t_hdr, cover_t_rows))
        zf.writestr("contribs_113.csv", _csv_bytes(contribs_hdr, contribs_rows))
        zf.writestr("cont_t.csv", _csv_bytes(contribs_hdr, cont_t_rows))
        zf.writestr("expend_13.csv", _csv_bytes(expend_hdr, expend_rows))
        zf.writestr("cand.csv", _csv_bytes(cand_hdr, cand_rows))

    return zip_path


def test_tx_tec_adapter_registered():
    assert TX_SOURCE_SYSTEM in list_adapters()
    adapter = get_adapter(TX_SOURCE_SYSTEM)
    assert isinstance(adapter, TxTecAdapter)
    assert len(adapter.coverage_exclusions()) >= 3
    adapter.close()


def test_tx_tec_schema_validation_fail_closed(tmp_path: Path):
    bad_csv = tmp_path / "cover.csv"
    bad_csv.write_text("recordType,filerIdent\nCVR1,0001\n", encoding="utf-8")
    adapter = TxTecAdapter()
    try:
        res = adapter.validate_file_schema("cover", bad_csv)
        assert not res.is_valid
        assert any("Missing required columns" in e for e in res.errors)
    finally:
        adapter.close()


def test_tx_tec_end_to_end_reconciliation_lineage_ie_and_privacy(
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
    tmp_path: Path,
):
    sample_zip = _build_sample_tx_zip(tmp_path / "TEC_CF_CSV.zip")
    adapter = TxTecAdapter(local_zip_override=sample_zip, data_dir=tmp_path / "data")
    try:
        result = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()

        assert result.source_system == "tx_tec"
        assert result.committees_upserted == 2
        assert result.reports_ingested == 4  # original + correction + GPAC + daily notice
        assert result.covered_notices_marked == 1  # Daily notice covered by SEMIJUL
        assert result.unresolved_count == 0
        assert not result.quarantined_files

        # Verify reconciliation our_bug == 0 across all TX reports
        audit = verify_reconciliation_invariants(db_conn, source_system="tx_tec")
        assert audit.our_bug_count == 0, audit.model_dump_json()
        assert audit.total_published_versions == 4
        assert audit.total_active_versions == 3  # original 101050001 superseded by 101050099

        # Verify via least-privilege odp_portal_ro role:
        with portal_conn.cursor() as cur:
            # 1. Cover-sheet-first active report & Cash on Hand for Rivera
            cur.execute(
                """
                SELECT agency_filing_id, version_status, previous_agency_filing_id,
                       raised_cents, spent_cents, cash_on_hand_cents, loans_cents,
                       reconciliation_gap_class
                FROM v_current_reports
                WHERE source_system = 'tx_tec' AND committee_ns_id = 'tx_tec:filer:00088111'
                  AND NOT is_fast_notice;
                """
            )
            active_rows = cur.fetchall()
            assert len(active_rows) == 1
            row = active_rows[0]
            assert row["agency_filing_id"] == "101050099"
            assert row["version_status"] == "full_replacement"
            assert row["previous_agency_filing_id"] == "101050001"
            assert row["raised_cents"] == 80000
            assert row["spent_cents"] == 20000
            assert row["cash_on_hand_cents"] == 160000
            assert row["loans_cents"] == 100000
            assert row["reconciliation_gap_class"] == "unitemized"

            # 2. Superseded original preserved in v_report_versions_history
            cur.execute(
                """
                SELECT agency_filing_id, superseded_at, raised_cents
                FROM v_report_versions_history
                WHERE source_system = 'tx_tec' AND agency_filing_id = '101050001';
                """
            )
            orig = cur.fetchone()
            assert orig is not None
            assert orig["superseded_at"] is not None
            assert orig["raised_cents"] == 55000

            # 3. Direct Campaign Expenditure appears in v_targeted_ies without double-counting spent_cents
            cur.execute(
                """
                SELECT targeted_candidate_name, amount_cents, is_supported
                FROM v_targeted_ies
                WHERE source_system = 'tx_tec';
                """
            )
            ies = cur.fetchall()
            assert len(ies) == 1
            assert ies[0]["targeted_candidate_name"] == "Elena Rivera"
            assert ies[0]["amount_cents"] == 120000
            assert ies[0]["is_supported"] is True

            # 4. Zero residential street addresses in allowlisted views
            cur.execute(
                """
                SELECT * FROM v_allowlisted_lines WHERE source_system = 'tx_tec';
                """
            )
            lines = cur.fetchall()
            assert len(lines) > 0
            for ln in lines:
                assert "raw_street_address" not in ln
                row_blob = " ".join(str(v) for v in ln.values())
                assert "123 Secret Payee St" not in row_blob
                assert "999 Private Home Ln" not in row_blob
                assert "777 Private Media Blvd" not in row_blob
    finally:
        adapter.close()


def test_tx_tec_reconciliation_edge_cases_and_detectors(
    db_conn: psycopg.Connection,
    tmp_path: Path,
):
    """
    Verify real-world TEC reconciliation rules discovered on 2026 live data:
    - F2/F4 with politicalExpendCd='N' excluded as nonpolitical; F2 with 'Y' included in totalExpendAmount
    - Non-contribution schedFormTypeCd='F1' in contribs & 'A1' in expend excluded from cover totals
    - Paper-filed KEYED reports classified as out_of_scope_schedule (paper_keyed_only)
    - LEG Legislative Caucus reports classify raised as out_of_scope_schedule while strictly verifying spent (FL)
    - Superseded filer arithmetic error fixed by a subsequent COR* filing classified as filer_arithmetic
    - run_all_detectors hydrates active TX committees in a fresh adapter process
    """
    from odp.detectors import run_all_detectors

    zip_path = tmp_path / "TEC_EDGE_CASES.zip"
    filers_hdr = [
        "recordType", "filerIdent", "filerTypeCd", "filerName",
        "filerStreetCity", "filerStreetStateCd", "filerStreetPostalCode",
        "filerFilerpersStatusCd", "committeeStatusCd", "filerEffStartDt",
    ]
    filers_rows = [
        ["FILER", "00011111", "COH", "Edge Candidate", "Austin", "TX", "78701", "CURRENT", "", "20250101"],
        ["FILER", "00022222", "LEG", "Texas Civic Caucus", "Austin", "TX", "78701", "CURRENT", "ACTIVE", "20240101"],
        ["FILER", "00033333", "GPAC", "Paper Keyed PAC", "Dallas", "TX", "75201", "CURRENT", "ACTIVE", "20250101"],
    ]
    cover_hdr = [
        "recordType", "formTypeCd", "reportInfoIdent", "receivedDt", "infoOnlyFlag",
        "filerIdent", "filerTypeCd", "filerName", "reportTypeCd1", "sourceCategoryCd",
        "filedDt", "periodStartDt", "periodEndDt",
        "unitemizedContribAmount", "totalContribAmount",
        "unitemizedExpendAmount", "totalExpendAmount",
        "loanBalanceAmount", "contribsMaintainedAmount",
    ]
    cover_rows = [
        # 1. Original with filer arithmetic error ($999.00 cover spent vs $500.00 actual F1+F2(Y)),
        #    plus F4(N) $57.50, F2(N) $25.00, rogue F1 in contribs $75.00, rogue A1 in expend $10.00
        [
            "CVR1", "COH", "101090001", "20261026", "Y", "00011111", "COH", "Edge Candidate",
            "E08DAYBEF", "ELECTRONIC", "20261026", "20260925", "20261024",
            "0.00", "1000.00", "0.00", "999.00", "0.00", "500.00",
        ],
        # 2. Correction fixing cover spent to $500.00 (F1 $300 + F2(pol=Y) $200)
        [
            "CVR1", "CORCOH", "101090002", "20261027", "N", "00011111", "COH", "Edge Candidate",
            "E08DAYBEF", "ELECTRONIC", "20261027", "20260925", "20261024",
            "0.00", "1000.00", "0.00", "500.00", "0.00", "500.00",
        ],
        # 3. Legislative Caucus (LEG): cover raised $5000 (only $1000 AL non-caucus), spent $400 exact FL
        [
            "CVR1", "LEG", "101090010", "20260715", "N", "00022222", "LEG", "Texas Civic Caucus",
            "SEMIJUL", "ELECTRONIC", "20260715", "20260101", "20260630",
            "0.00", "5000.00", "0.00", "400.00", "0.00", "4600.00",
        ],
        # 4. Paper-filed KEYED report (no itemized schedules exported)
        [
            "CVR1", "GPAC", "101090020", "20260715", "N", "00033333", "GPAC", "Paper Keyed PAC",
            "SEMIJUL", "KEYED", "20260715", "20260101", "20260630",
            "0.00", "3500.00", "0.00", "1200.00", "0.00", "2300.00",
        ],
    ]
    contribs_hdr = [
        "recordType", "formTypeCd", "schedFormTypeCd", "reportInfoIdent", "receivedDt",
        "infoOnlyFlag", "filerIdent", "contributionInfoId", "contributionDt",
        "contributionAmount", "contributorPersentTypeCd", "contributorNameOrganization",
    ]
    contribs_rows = [
        ["RCPT", "COH", "A1", "101090001", "20261026", "Y", "00011111", "1", "20261001", "1000.00", "ENTITY", "Alpha Donor"],
        ["RCPT", "COH", "F1", "101090001", "20261026", "Y", "00011111", "2", "20261002", "75.00", "ENTITY", "Rogue Vendor Row"],
        ["RCPT", "CORCOH", "A1", "101090002", "20261027", "N", "00011111", "3", "20261001", "1000.00", "ENTITY", "Alpha Donor"],
        ["RCPT", "CORCOH", "F1", "101090002", "20261027", "N", "00011111", "4", "20261002", "75.00", "ENTITY", "Rogue Vendor Row"],
        ["RCPT", "LEG", "AL", "101090010", "20260715", "N", "00022222", "5", "20260501", "1000.00", "ENTITY", "Non-Caucus Supporter"],
    ]
    expend_hdr = [
        "recordType", "formTypeCd", "schedFormTypeCd", "reportInfoIdent", "receivedDt",
        "infoOnlyFlag", "filerIdent", "expendInfoId", "expendDt", "expendAmount",
        "politicalExpendCd", "payeePersentTypeCd", "payeeNameOrganization",
    ]
    expend_rows = [
        # Original 101090001
        ["EXPN", "COH", "F1", "101090001", "20261026", "Y", "00011111", "11", "20261005", "300.00", "Y", "ENTITY", "Print Co"],
        ["EXPN", "COH", "F2", "101090001", "20261026", "Y", "00011111", "12", "20261006", "200.00", "Y", "ENTITY", "Media Co"],
        ["EXPN", "COH", "F2", "101090001", "20261026", "Y", "00011111", "13", "20261006", "25.00", "N", "ENTITY", "NonPol Oblig"],
        ["EXPN", "COH", "F4", "101090001", "20261026", "Y", "00011111", "14", "20261007", "57.50", "N", "ENTITY", "Mail Hub"],
        ["EXPN", "COH", "A1", "101090001", "20261026", "Y", "00011111", "15", "20261008", "10.00", "", "ENTITY", "Rogue A1"],
        # Correction 101090002
        ["EXPN", "CORCOH", "F1", "101090002", "20261027", "N", "00011111", "21", "20261005", "300.00", "Y", "ENTITY", "Print Co"],
        ["EXPN", "CORCOH", "F2", "101090002", "20261027", "N", "00011111", "22", "20261006", "200.00", "Y", "ENTITY", "Media Co"],
        ["EXPN", "CORCOH", "F2", "101090002", "20261027", "N", "00011111", "23", "20261006", "25.00", "N", "ENTITY", "NonPol Oblig"],
        ["EXPN", "CORCOH", "F4", "101090002", "20261027", "N", "00011111", "24", "20261007", "57.50", "N", "ENTITY", "Mail Hub"],
        # Caucus 101090010
        ["EXPN", "LEG", "FL", "101090010", "20260715", "N", "00022222", "31", "20260601", "400.00", "", "ENTITY", "Caucus Venue"],
    ]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("filers.csv", _csv_bytes(filers_hdr, filers_rows))
        zf.writestr("cover.csv", _csv_bytes(cover_hdr, cover_rows))
        zf.writestr("contribs_113.csv", _csv_bytes(contribs_hdr, contribs_rows))
        zf.writestr("expend_13.csv", _csv_bytes(expend_hdr, expend_rows))

    adapter = TxTecAdapter(local_zip_override=zip_path, data_dir=tmp_path / "data")
    try:
        ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()

        audit = verify_reconciliation_invariants(db_conn, source_system="tx_tec")
        assert audit.our_bug_count == 0, audit.model_dump_json()

        with db_conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT agency_filing_id, reconciliation_status, reconciliation_gap_class
                FROM report_versions
                WHERE source_system = 'tx_tec' AND NOT is_rolled_back
                ORDER BY agency_filing_id;
                """
            )
            by_id = {r["agency_filing_id"]: (r["reconciliation_status"], r["reconciliation_gap_class"]) for r in cur.fetchall()}

        assert by_id["101090001"] == ("classified_gap", "filer_arithmetic")
        assert by_id["101090002"] == ("matched", "none")
        assert by_id["101090010"] == ("classified_gap", "out_of_scope_schedule")
        assert by_id["101090020"] == ("classified_gap", "out_of_scope_schedule")
    finally:
        adapter.close()

    # Fresh adapter instance (simulating separate CLI run-detectors invocation)
    fresh_adapter = TxTecAdapter()
    try:
        det = run_all_detectors(
            db_conn,
            source_system="tx_tec",
            adapter=fresh_adapter,
            cycle_year=2026,
            queue_alerts=False,
        )
        db_conn.commit()
        assert det.expected_filings_updated >= 3
    finally:
        fresh_adapter.close()

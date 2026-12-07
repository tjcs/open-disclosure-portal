"""Unit and Postgres integration tests for California SOS CAL-ACCESS (`ca_calaccess`)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import psycopg

from adapters import get_adapter, list_adapters
from adapters.ca_calaccess import CA_SOURCE_SYSTEM, CaCalAccessAdapter
from adapters.ca_calaccess.schemas import validate_ca_tsv_schema
from odp.ingestion import ingest_verified_from_adapter
from odp.reconciliation import verify_reconciliation_invariants


def _tsv_bytes(headers: list[str], rows: list[list[str]]) -> bytes:
    lines = ["\t".join(headers)]
    for row in rows:
        lines.append("\t".join(row))
    return ("\n".join(lines) + "\n").encode("latin-1")


def _build_sample_ca_zip(zip_path: Path) -> Path:
    cvr_hdr = [
        "FILING_ID", "AMEND_ID", "REC_TYPE", "FORM_TYPE", "FILER_ID", "ENTITY_CD",
        "FILER_NAML", "FILER_NAMF", "FILER_NAMT", "FILER_NAMS", "REPORT_NUM",
        "RPT_DATE", "STMT_TYPE", "LATE_RPTNO", "FROM_DATE", "THRU_DATE", "ELECT_DATE",
        "FILER_CITY", "FILER_ST", "FILER_ZIP4", "CMTTE_TYPE",
        "AMENDEXP_1", "AMENDEXP_2", "AMENDEXP_3",
        "CAND_NAML", "CAND_NAMF", "CAND_NAMS", "BAL_NAME", "BAL_NUM",
        "OFFICE_CD", "OFFIC_DSCR", "JURIS_DSCR", "DIST_NO", "SUP_OPP_CD",
    ]
    cvr_rows = [
        # Original Form 460 (AMEND_ID=0)
        [
            "3100001", "0", "CVR", "F460", "1460001", "CTL",
            "Elena Morales for Governor 2026", "", "", "", "001",
            "7/31/2026 12:00:00 AM", "SA", "", "1/1/2026 12:00:00 AM", "6/30/2026 12:00:00 AM", "",
            "Sacramento", "CA", "95814", "C",
            "", "", "",
            "Morales", "Elena", "", "", "",
            "GOV", "Governor", "Statewide", "", "",
        ],
        # Amended Form 460 (AMEND_ID=1) replacing 3100001 with Schedule D, G, Memo X, and unitemized
        [
            "3100001", "1", "CVR", "F460", "1460001", "CTL",
            "Elena Morales for Governor 2026", "", "", "", "001",
            "8/14/2026 12:00:00 AM", "SA", "", "1/1/2026 12:00:00 AM", "6/30/2026 12:00:00 AM", "",
            "Sacramento", "CA", "95814", "C",
            "Added omitted in-kind and Schedule D breakdown", "", "",
            "Morales", "Elena", "", "", "",
            "GOV", "Governor", "Statewide", "", "",
        ],
        # Form 497 24-hr Contribution Notice during 1/1/2026..6/30/2026 -> covered by F460 3100001!
        [
            "3100097", "0", "CVR", "F497", "1460001", "CTL",
            "Elena Morales for Governor 2026", "", "", "", "",
            "5/20/2026 12:00:00 AM", "", "", "", "", "",
            "Sacramento", "CA", "95814", "C",
            "", "", "",
            "Morales", "Elena", "", "", "",
            "GOV", "Governor", "Statewide", "", "",
        ],
        # Form 496 24-hr Independent Expenditure opposing Elena Morales
        [
            "3100096", "0", "CVR", "F496", "1469999", "RCP",
            "Golden State Independent PAC", "", "", "", "",
            "10/18/2026 12:00:00 AM", "", "", "", "", "",
            "Los Angeles", "CA", "90012", "G",
            "", "", "",
            "Morales", "Elena", "", "", "",
            "GOV", "Governor", "Statewide", "", "O",
        ],
        # Form 460 demonstrating genuine filer_arithmetic detection (A1+A2 != F1 while parsed_A == A1)
        [
            "3100005", "0", "CVR", "F460", "1469999", "RCP",
            "Golden State Independent PAC", "", "", "", "001",
            "7/31/2026 12:00:00 AM", "SA", "", "1/1/2026 12:00:00 AM", "6/30/2026 12:00:00 AM", "",
            "Los Angeles", "CA", "90012", "G",
            "", "", "",
            "", "", "", "", "",
            "", "", "", "", "",
        ],
    ]

    smry_hdr = ["FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "AMOUNT_A", "AMOUNT_B", "AMOUNT_C", "ELEC_DT"]
    smry_rows = [
        # 3100001 amend 0: $1000 raised ($900 item + $100 unitem), $400 spent, $600 COH
        ["3100001", "0", "1", "SMRY", "F460", "1000.00", "1000.00", "", ""],
        ["3100001", "0", "6", "SMRY", "F460", "400.00", "400.00", "", ""],
        ["3100001", "0", "16", "SMRY", "F460", "600.00", "", "", ""],
        ["3100001", "0", "1", "SMRY", "A", "900.00", "", "", ""],
        ["3100001", "0", "2", "SMRY", "A", "100.00", "", "", ""],
        ["3100001", "0", "3", "SMRY", "A", "1000.00", "", "", ""],
        ["3100001", "0", "1", "SMRY", "E", "400.00", "", "", ""],
        ["3100001", "0", "4", "SMRY", "E", "400.00", "", "", ""],
        # 3100001 amend 1: $1000 mon + $250 inkind + $50 misc = $1300 raised; $400 spent; $650 COH
        ["3100001", "1", "1", "SMRY", "F460", "1000.00", "1000.00", "", ""],
        ["3100001", "1", "4", "SMRY", "F460", "250.00", "250.00", "", ""],
        ["3100001", "1", "6", "SMRY", "F460", "400.00", "400.00", "", ""],
        ["3100001", "1", "14", "SMRY", "F460", "50.00", "", "", ""],
        ["3100001", "1", "16", "SMRY", "F460", "650.00", "", "", ""],
        ["3100001", "1", "19", "SMRY", "F460", "120.00", "", "", ""],
        ["3100001", "1", "1", "SMRY", "A", "900.00", "", "", ""],
        ["3100001", "1", "2", "SMRY", "A", "100.00", "", "", ""],
        ["3100001", "1", "1", "SMRY", "C", "250.00", "", "", ""],
        ["3100001", "1", "1", "SMRY", "I", "50.00", "", "", ""],
        ["3100001", "1", "1", "SMRY", "E", "400.00", "", "", ""],
        ["3100001", "1", "4", "SMRY", "E", "400.00", "", "", ""],
        # 3100005 amend 0: filer wrote F460 Line 1 = $600 even though A1=$500 and A2=$0 -> filer_arithmetic!
        ["3100005", "0", "1", "SMRY", "F460", "600.00", "600.00", "", ""],
        ["3100005", "0", "6", "SMRY", "F460", "0.00", "0.00", "", ""],
        ["3100005", "0", "16", "SMRY", "F460", "600.00", "", "", ""],
        ["3100005", "0", "1", "SMRY", "A", "500.00", "", "", ""],
        ["3100005", "0", "2", "SMRY", "A", "0.00", "", "", ""],
    ]

    rcpt_hdr = [
        "FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID", "ENTITY_CD",
        "CTRIB_NAML", "CTRIB_NAMF", "CTRIB_NAMS", "CTRIB_CITY", "CTRIB_ST", "CTRIB_ZIP4",
        "CTRIB_EMP", "CTRIB_OCC", "RCPT_DATE", "AMOUNT", "CTRIB_DSCR", "MEMO_CODE",
    ]
    rcpt_rows = [
        ["3100001", "0", "1", "RCPT", "A", "T1", "IND", "Nguyen", "Linh", "", "Oakland", "CA", "94612", "Bay Bio", "Scientist", "5/15/2026 12:00:00 AM", "900.00", "", ""],
        ["3100001", "1", "1", "RCPT", "A", "T1", "IND", "Nguyen", "Linh", "", "Oakland", "CA", "94612", "Bay Bio", "Scientist", "5/15/2026 12:00:00 AM", "900.00", "", ""],
        ["3100001", "1", "2", "RCPT", "C", "T2", "OTH", "Sierra Graphics", "", "", "Sacramento", "CA", "95814", "", "", "6/1/2026 12:00:00 AM", "250.00", "In-kind signs", ""],
        ["3100001", "1", "3", "RCPT", "C", "T2M", "OTH", "Memo Duplicate", "", "", "Sacramento", "CA", "95814", "", "", "6/1/2026 12:00:00 AM", "250.00", "Memo row", "X"],
        ["3100001", "1", "4", "RCPT", "I", "T3", "OTH", "Bank Interest", "", "", "Sacramento", "CA", "95814", "", "", "6/25/2026 12:00:00 AM", "50.00", "Interest", ""],
        ["3100005", "0", "1", "RCPT", "A", "T9", "COM", "Civic Union PAC", "", "", "San Diego", "CA", "92101", "", "", "4/10/2026 12:00:00 AM", "500.00", "", ""],
    ]

    expn_hdr = [
        "FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID", "ENTITY_CD",
        "PAYEE_NAML", "PAYEE_NAMF", "PAYEE_NAMS", "PAYEE_CITY", "PAYEE_ST", "PAYEE_ZIP4",
        "EXPN_DATE", "AMOUNT", "EXPN_CODE", "EXPN_DSCR",
        "CAND_NAML", "CAND_NAMF", "CAND_NAMS", "BAL_NAME", "BAL_NUM",
        "OFFICE_CD", "OFFIC_DSCR", "SUP_OPP_CD", "MEMO_CODE",
    ]
    expn_rows = [
        ["3100001", "0", "1", "EXPN", "E", "E1", "OTH", "Pacific Digital", "", "", "San Francisco", "CA", "94105", "6/10/2026 12:00:00 AM", "400.00", "WEB", "Digital media", "", "", "", "", "", "", "", "", ""],
        ["3100001", "1", "1", "EXPN", "E", "E1", "OTH", "Pacific Digital", "", "", "San Francisco", "CA", "94105", "6/10/2026 12:00:00 AM", "400.00", "WEB", "Digital media", "", "", "", "", "", "", "", "", ""],
        # Schedule G subvendor payment -> subitem excluded from cover total!
        ["3100001", "1", "2", "EXPN", "G", "G1", "OTH", "Bay Subvendor", "", "", "Oakland", "CA", "94607", "6/11/2026 12:00:00 AM", "150.00", "WEB", "Subvendor ad buy", "", "", "", "", "", "", "", "", ""],
        # Schedule D support detail -> subitem excluded from cover total AND flows to v_targeted_ies!
        ["3100001", "1", "3", "EXPN", "D", "D1", "OTH", "Yes on Prop 99", "", "", "Sacramento", "CA", "95814", "6/12/2026 12:00:00 AM", "200.00", "IND", "Slate mailer", "", "", "", "Clean Water Bond", "Prop 99", "", "", "S", ""],
    ]

    s496_hdr = ["FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID", "AMOUNT", "EXP_DATE", "EXPN_DSCR", "MEMO_CODE"]
    s496_rows = [
        ["3100096", "0", "1", "S496", "F496", "IE1", "15000.00", "10/17/2026 12:00:00 AM", "Television broadcast ad opposing Morales", ""],
    ]

    s497_hdr = [
        "FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID", "ENTITY_CD",
        "ENTY_NAML", "ENTY_NAMF", "ENTY_NAMS", "ENTY_CITY", "ENTY_ST", "ENTY_ZIP4",
        "CTRIB_EMP", "CTRIB_OCC", "CTRIB_DATE", "AMOUNT", "MEMO_CODE",
    ]
    s497_rows = [
        ["3100097", "0", "1", "S497", "F497P1", "N1", "IND", "Nguyen", "Linh", "", "Oakland", "CA", "94612", "Bay Bio", "Scientist", "5/15/2026 12:00:00 AM", "900.00", ""],
    ]

    cvr_so_hdr = [
        "FILING_ID", "AMEND_ID", "REC_TYPE", "FORM_TYPE", "FILER_ID", "ENTITY_CD",
        "FILER_NAML", "FILER_NAMF", "FILER_NAMS", "RPT_DATE", "QUALFY_DT", "TERM_DATE",
        "CITY", "ST", "ZIP4", "BANK_ADR1", "BANK_ADR2",
    ]
    cvr_so_rows = [
        ["3099001", "0", "CVR", "F410", "1460001", "CTL", "Elena Morales for Governor 2026", "", "", "1/15/2026 12:00:00 AM", "1/10/2026 12:00:00 AM", "", "Sacramento", "CA", "95814", "888 Confidential Bank Blvd", "Vault 9"],
    ]

    loan_hdr = ["FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID"]
    debt_hdr = ["FILING_ID", "AMEND_ID", "LINE_ITEM", "REC_TYPE", "FORM_TYPE", "TRAN_ID"]

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("CalAccess/DATA/CVR_CAMPAIGN_DISCLOSURE_CD.TSV", _tsv_bytes(cvr_hdr, cvr_rows))
        zf.writestr("CalAccess/DATA/SMRY_CD.TSV", _tsv_bytes(smry_hdr, smry_rows))
        zf.writestr("CalAccess/DATA/RCPT_CD.TSV", _tsv_bytes(rcpt_hdr, rcpt_rows))
        zf.writestr("CalAccess/DATA/EXPN_CD.TSV", _tsv_bytes(expn_hdr, expn_rows))
        zf.writestr("CalAccess/DATA/S496_CD.TSV", _tsv_bytes(s496_hdr, s496_rows))
        zf.writestr("CalAccess/DATA/S497_CD.TSV", _tsv_bytes(s497_hdr, s497_rows))
        zf.writestr("CalAccess/DATA/LOAN_CD.TSV", _tsv_bytes(loan_hdr, []))
        zf.writestr("CalAccess/DATA/DEBT_CD.TSV", _tsv_bytes(debt_hdr, []))
        zf.writestr("CalAccess/DATA/CVR_SO_CD.TSV", _tsv_bytes(cvr_so_hdr, cvr_so_rows))

    return zip_path


def test_ca_calaccess_adapter_registered() -> None:
    assert CA_SOURCE_SYSTEM in list_adapters()
    adapter = get_adapter(CA_SOURCE_SYSTEM)
    assert isinstance(adapter, CaCalAccessAdapter)
    assert adapter.source_system == "ca_calaccess"
    assert len(adapter.coverage_exclusions()) >= 3
    adapter.close()


def test_ca_tsv_schema_validation_fail_closed(tmp_path: Path) -> None:
    bad_tsv = tmp_path / "rcpt.tsv"
    bad_tsv.write_text("FILING_ID\tAMOUNT\n1\t10.00\n", encoding="latin-1")
    res_bad = validate_ca_tsv_schema("rcpt", bad_tsv)
    assert not res_bad.is_valid
    assert any("TRAN_ID" in err for err in res_bad.errors)

    good_tsv = tmp_path / "smry.tsv"
    good_tsv.write_text("FILING_ID\tAMEND_ID\tFORM_TYPE\tLINE_ITEM\tAMOUNT_A\n1\t0\tF460\t1\t100.00\n", encoding="latin-1")
    res_good = validate_ca_tsv_schema("smry", good_tsv)
    assert res_good.is_valid
    assert res_good.row_count == 1


def test_ca_calaccess_end_to_end_reconciliation_lineage_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    zip_path = _build_sample_ca_zip(tmp_path / "dbwebexport.zip")
    adapter = CaCalAccessAdapter(local_zip_override=zip_path)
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

    assert result.source_system == "ca_calaccess"
    assert result.status == "committed"
    assert result.reports_ingested == 5  # F460 orig, F460 amend 1, F497, F496, F460 filer_arithmetic
    assert result.covered_notices_marked == 1  # F497 3100097 covered by F460 3100001!

    summary = verify_reconciliation_invariants(db_conn, source_system="ca_calaccess")
    assert summary.our_bug_count == 0, f"Unexpected our_bug: {summary.our_bug_version_ids}"
    assert summary.total_published_versions == 5
    assert summary.total_active_versions == 4

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT agency_filing_id, logical_report_id, version_status, superseded_at,
                   raised_cents, spent_cents, reconciliation_status, reconciliation_gap_class,
                   amendment_reason
            FROM report_versions
            WHERE source_system = 'ca_calaccess'
            ORDER BY agency_filing_id;
            """
        )
        by_fid = {row["agency_filing_id"]: row for row in cur.fetchall()}

    # Original superseded by AMEND_ID=1
    assert by_fid["3100001"]["logical_report_id"] == by_fid["3100001-A1"]["logical_report_id"]
    assert by_fid["3100001"]["superseded_at"] is not None
    assert by_fid["3100001-A1"]["superseded_at"] is None
    assert by_fid["3100001-A1"]["version_status"] == "full_replacement"
    assert by_fid["3100001-A1"]["raised_cents"] == 130000  # $1000 + $250 + $50
    assert by_fid["3100001-A1"]["spent_cents"] == 40000    # Schedule G ($150) & D ($200) NOT double-counted!
    assert by_fid["3100001-A1"]["reconciliation_gap_class"] == "unitemized"
    assert "omitted in-kind" in (by_fid["3100001-A1"]["amendment_reason"] or "")

    # Filer arithmetic cleanly detected on 3100005
    assert by_fid["3100005"]["reconciliation_gap_class"] == "filer_arithmetic"

    # F496 & F497 matched exact
    assert by_fid["3100096"]["reconciliation_status"] == "matched"
    assert by_fid["3100097"]["reconciliation_status"] == "matched"

    # Notice Coverage Rule linked F497 3100097 -> F460 3100001
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT covered_by_report_id FROM logical_reports WHERE logical_report_id = 'ca_calaccess:logical:3100097';"
        )
        cov = cur.fetchone()
    assert cov is not None and cov["covered_by_report_id"] == "ca_calaccess:logical:3100001"

    # Both Schedule D (Prop 99 Support) and Form 496 (Morales Oppose) appear in v_targeted_ies!
    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'ca_calaccess'
            ORDER BY amount_cents ASC;
            """
        )
        ies = cur.fetchall()
    assert len(ies) == 2
    assert ies[0]["targeted_candidate_name"] == "Clean Water Bond"
    assert ies[0]["is_supported"] is True
    assert ies[0]["amount_cents"] == 20000
    assert ies[1]["targeted_candidate_name"] == "Elena Morales"
    assert ies[1]["is_supported"] is False
    assert ies[1]["amount_cents"] == 1500000

    # CRITICAL PRIVACY CHECK: BANK_ADR1 isolated in raw_street_address, NEVER exposed in portal views!
    with portal_conn.cursor() as cur:
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'ca_calaccess';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines WHERE source_system = 'ca_calaccess';")
        line_dump = json.dumps(cur.fetchall(), default=str)
    assert "888 Confidential Bank Blvd" not in comm_dump
    assert "888 Confidential Bank Blvd" not in line_dump
    assert "Vault 9" not in comm_dump

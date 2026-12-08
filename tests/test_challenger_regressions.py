"""Adversarial Gate 2 regression tests for ODP adapters & reconciliation."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path

from adapters._ethics_portal.address import sanitize_city_field
from adapters._ethics_portal.schemas import iter_ethics_csv_rows
from adapters.co_tracer.parser import parse_co_cents
from adapters.co_tracer.schemas import iter_lenient_csv_rows
from adapters.ct_seec.parser import iter_ct_seec_parsed_batches, parse_ct_cents
from adapters.ct_seec.schemas import CT_REQUIRED_COLUMNS
from adapters.il_isbe.parser import iter_il_isbe_parsed_batches, parse_il_cents
from adapters.il_isbe.schemas import IL_REQUIRED_COLUMNS
from adapters.ma_ocpf.parser import parse_api_report_detail
from adapters.nm_cfis.parser import iter_nm_cfis_parsed_batches, parse_nm_cents
from adapters.nm_cfis.schemas import NM_REQUIRED_COLUMNS
from adapters.pa_dos.parser import parse_pa_cents
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report
from tests.conftest import make_line, make_logical_report, make_report_version


def test_api_deposit_report_backfill_uses_merchant_provider_fee_total() -> None:
    """
    Regression test for real MA OCPF backfilled Deposit Report 60 (e.g. 1004387):
    api.ocpf.us/report/{id} returns `merchantProviderFeeTotal` instead of `expenditureTotal`.
    Without mapping merchantProviderFeeTotal -> spent_cents, 15 backfilled Deposit Reports
    in open_disclosure_portal classify as reconciliation_gap_class='our_bug'.
    """
    payload = {
        "reportId": 1004387,
        "cpfId": 15877,
        "guid": "56589101-f7e4-f011-a96d-000d3a1ad608",
        "reportTypeId": 60,
        "reportTypeDescription": "Deposit Report",
        "reportYear": 2026,
        "endDate": "1/1/2026",
        "dateFiledDisplay": "1/2/2026",
        "isAmendment": False,
        "isAmended": True,
        "receiptTotal": "$3,275.00",
        "receiptItemizedTotal": "$3,275.00",
        "receiptUnitemizedTotal": "$0.00",
        "merchantProviderFeeTotal": "$133.10",
        "receipts": [
            {
                "id": 1,
                "recordTypeId": 201,
                "amount": "$3,275.00",
                "name": "Donor",
                "firstName": "A",
                "date": "1/1/2026",
            }
        ],
        "merchantProviderFees": [
            {
                "id": 2,
                "recordTypeId": 319,
                "amount": "$133.10",
                "name": "Anedot",
                "description": "Processing Fee",
                "date": "1/1/2026",
            }
        ],
    }

    bundle = parse_api_report_detail(payload)
    assert bundle is not None
    assert bundle.version.spent_cents == 13310

    rec = reconcile_report(bundle.version, bundle.lines, logical_report=bundle.logical_report)
    assert rec.reconciliation_gap_class == "none"
    assert rec.reconciliation_status == "matched"


def test_credit_card_payoff_statement_not_falsely_flagged_filer_arithmetic() -> None:
    """
    Regression test for real MA OCPF Credit Card Reports (Report_Type_ID = 80, e.g. 1025328):
    Start_Balance > 0 with Payments_Made = Start_Balance, Receipts_Total = 0, Expenditures_Total = 0,
    and End_Balance = 0 is a valid credit-card payoff statement, not a filer_arithmetic error.
    """
    lr = make_logical_report(
        logical_id="cc-1025328",
        filer_id="15830",
        report_family="credit_card",
        agency_report_type_id="80",
        agency_report_type_desc="Credit Card Report",
    )
    rv = make_report_version(
        filing_id="1025328",
        logical_id="cc-1025328",
        beginning_balance_cents=9146,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=0,
        agency_itemized_raised_cents=None,
        agency_itemized_spent_cents=0,
    )

    rec = reconcile_report(rv, [], logical_report=lr)
    assert rec.reconciliation_gap_class == "none"
    assert rec.reconciliation_status == "matched"


def test_unrelated_inkind_schedule_does_not_mask_unexplained_receipts_gap() -> None:
    """
    Regression test for real MA OCPF Late Contribution Report 1049677:
    Cover reports $24,500.00 raised (itemized_total=$24,500.00), while parsed receipts sum to $18,500.00.
    An unrelated $829.25 inkind line (schedule='inkind') must not cause _classify_side(side='raised')
    to short-circuit to out_of_scope_schedule and hide the $6,000.00 receipts discrepancy.
    """
    lr = make_logical_report(
        logical_id="lc-1049677",
        filer_id="95527",
        report_family="late_notice",
        agency_report_type_id="61",
        agency_report_type_desc="Late Contribution Report",
        is_fast_notice=True,
    )
    rv = make_report_version(
        filing_id="1049677",
        logical_id="lc-1049677",
        beginning_balance_cents=None,
        raised_cents=2450000,
        spent_cents=0,
        cash_on_hand_cents=None,
        inkind_cents=82925,
        agency_itemized_raised_cents=2450000,
    )
    lines = [
        make_line(filing_id="1049677", item_id="R1", tx_code="201", amount_cents=1850000, direction="in"),
        make_line(
            filing_id="1049677",
            item_id="IK1",
            schedule="inkind",
            tx_code="403",
            amount_cents=82925,
            direction="info",
            is_excluded_from_cover=True,
        ),
    ]

    rec = reconcile_report(rv, lines, logical_report=lr)
    assert rec.reconciliation_gap_class != "out_of_scope_schedule"


def _assert_no_unresolved_lineage(batches: list, source_system: str) -> None:
    idx = BulkLineageIndex(source_system)
    now = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
    lrs_by_id = {}
    lines_by_vid = {}
    for batch in batches:
        for lr in batch.logical_reports:
            lrs_by_id[lr.logical_report_id] = lr
        for ln in batch.lines:
            lines_by_vid.setdefault(ln.version_id, []).append(ln)
        for rv in batch.versions:
            lr = lrs_by_id[rv.logical_report_id]
            res_lr, _, _, _, lres = idx.resolve_new_version(
                logical_report=lr,
                version=rv,
                release_id=1,
                observed_at=now,
            )
            assert lres.version_status != "unresolved", (
                f"{source_system} emitted unlinked overlapping periodic report {rv.agency_filing_id} "
                f"conflicting with {lres.conflicting_version_ids}"
            )
            rec = reconcile_report(
                rv.model_copy(update={"version_status": lres.version_status}),
                lines_by_vid.get(rv.version_id, []),
                logical_report=res_lr,
            )
            assert rec.reconciliation_gap_class != "our_bug"
    assert not idx.pending_unresolved_ids


def test_co_and_ethics_lenient_csv_preserve_rfc4180_escaped_quote_before_comma(
    tmp_path: Path,
) -> None:
    """
    Lenient CSV parsers in `co_tracer` and `_ethics_portal` (`ga_peachfile` / `ar_sos`)
    must not prematurely close a quoted field on valid RFC 4180 `\"\",` inside a quoted value
    (e.g. `\"He said \"\"yes\"\", then left\"`).
    """
    co_csv = tmp_path / "co_rfc4180.csv"
    co_csv.write_text(
        '"A","B","C"\r\n'
        '"He said ""yes"", then left","Denver","CO"\r\n',
        encoding="latin-1",
    )
    co_rows = list(iter_lenient_csv_rows(co_csv))
    assert len(co_rows) == 2
    assert co_rows[1] == ['He said "yes", then left', "Denver", "CO"]

    eth_csv = tmp_path / "eth_rfc4180.csv"
    eth_csv.write_text(
        '"A","B","C"\r\n'
        '"He said ""yes"", then left","Little Rock","AR"\r\n',
        encoding="utf-8",
    )
    malformed: list[tuple[int, int, str]] = []
    eth_rows = list(iter_ethics_csv_rows(eth_csv, malformed_collector=malformed))
    assert not malformed
    assert len(eth_rows) == 1
    assert eth_rows[0]["A"] == 'He said "yes", then left'


def test_parenthesized_negative_dollar_amounts_across_new_adapters() -> None:
    """
    Accounting-style parenthesized dollar strings like `($25.50)` and `(100.00)` must parse
    as negative cents across all new adapters, not silently become `0`.
    """
    for fn in (parse_co_cents, parse_pa_cents, parse_il_cents, parse_nm_cents, parse_ct_cents):
        assert fn("($25.50)") == -2550
        assert fn("(100.00)") == -10000


def test_ethics_sanitize_city_preserves_ste_saint_town_names() -> None:
    """Real US town names like `Ste. Genevieve` must not be stripped as suite numbers."""
    city, leaked = sanitize_city_field("Ste. Genevieve")
    assert city == "Ste. Genevieve"
    assert leaked is None


def test_il_isbe_embedded_tab_in_description_does_not_corrupt_d2part(tmp_path: Path) -> None:
    """
    An embedded tab in Receipts.txt `Description` (after `D2Part`) must not shift `City`
    into `Address2` and overwrite `D2Part='5A'` (In-Kind) with `Description` text.
    """
    def write_tsv(name: str, cols: tuple[str, ...], rows: list[dict[str, str]]) -> Path:
        p = tmp_path / name
        lines = ["\t".join(cols)]
        for r in rows:
            lines.append("\t".join(r.get(c, "") for c in cols))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    files = {
        "committees": write_tsv(
            "Committees.txt",
            IL_REQUIRED_COLUMNS["committees"],
            [{"ID": "10", "TypeOfCommittee": "Political Action", "Name": "Test PAC", "Status": "A"}],
        ),
        "candidates": write_tsv("Candidates.txt", IL_REQUIRED_COLUMNS["candidates"], []),
        "cmte_cand_links": write_tsv("CmteCandidateLinks.txt", IL_REQUIRED_COLUMNS["cmte_cand_links"], []),
        "filed_docs": write_tsv(
            "FiledDocs.txt",
            IL_REQUIRED_COLUMNS["filed_docs"],
            [{
                "ID": "1001", "CommitteeID": "10", "FiledDocType": "D-2", "DocName": "Quarterly",
                "Amend": "False", "ElectionYear": "2026", "RptPdBegDate": "2026-01-01 00:00:00",
                "RptPdEndDate": "2026-03-31 00:00:00", "RcvdDateTime": "2026-04-15 10:00:00",
                "Archived": "False", "RedactionRequested": "False",
            }],
        ),
        "d2_totals": write_tsv(
            "D2Totals.txt",
            IL_REQUIRED_COLUMNS["d2_totals"],
            [{
                "ID": "1", "CommitteeID": "10", "FiledDocID": "1001",
                "BegFundsAvail": "0.00", "TotalReceipts": "0.00", "InKindI": "50.00",
                "TotalInKind": "50.00", "TotalExpend": "0.00", "EndFundsAvail": "0.00",
                "Archived": "False",
            }],
        ),
        "investments": write_tsv("Investments.txt", IL_REQUIRED_COLUMNS["investments"], []),
        "receipts": write_tsv(
            "Receipts.txt",
            IL_REQUIRED_COLUMNS["receipts"],
            [{
                "ID": "403", "CommitteeID": "10", "FiledDocID": "1001",
                "LastOnlyName": "Print Shop", "RcvDate": "2026-02-06", "Amount": "50.00",
                "Address1": "555 Print Ave", "City": "Rockford", "State": "IL", "Zip": "61101",
                "D2Part": "5A", "Description": "Signs\tBanners",
                "Archived": "False", "RedactionRequested": "False",
            }],
        ),
        "expenditures": write_tsv("Expenditures.txt", IL_REQUIRED_COLUMNS["expenditures"], []),
    }
    batches = list(iter_il_isbe_parsed_batches(files, "il-tab-test", num_buckets=2))
    all_lines = [ln for b in batches for ln in b.lines]
    assert len(all_lines) == 1
    assert all_lines[0].tx_code == "5A"
    assert all_lines[0].schedule == "inkind"
    assert all_lines[0].city == "Rockford"
    _assert_no_unresolved_lineage(batches, "il_isbe")


def test_no_unresolved_overlapping_periodic_reports_in_il_nm_ct(tmp_path: Path) -> None:
    """
    Regression check against BulkLineageIndex Rule 3:
    `il_isbe`, `nm_cfis`, and `ct_seec` must not emit unlinked non-notice reports sharing
    `(committee, report_family, period_start, period_end)` without `previous_agency_filing_id`.
    """
    # 1. IL ISBE: same committee & period under DocName='Quarterly' then 'D-2'
    il_dir = tmp_path / "il"
    il_dir.mkdir()
    def w_tsv(name: str, cols: tuple[str, ...], rows: list[dict[str, str]]) -> Path:
        p = il_dir / name
        lines = ["\t".join(cols)]
        for r in rows:
            lines.append("\t".join(r.get(c, "") for c in cols))
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    il_batches = list(iter_il_isbe_parsed_batches({
        "committees": w_tsv("Committees.txt", IL_REQUIRED_COLUMNS["committees"], [
            {"ID": "20", "TypeOfCommittee": "Political Action", "Name": "Overlap PAC", "Status": "A"}
        ]),
        "candidates": w_tsv("Candidates.txt", IL_REQUIRED_COLUMNS["candidates"], []),
        "cmte_cand_links": w_tsv("CmteCandidateLinks.txt", IL_REQUIRED_COLUMNS["cmte_cand_links"], []),
        "filed_docs": w_tsv("FiledDocs.txt", IL_REQUIRED_COLUMNS["filed_docs"], [
            {
                "ID": "1002", "CommitteeID": "20", "FiledDocType": "D-2", "DocName": "Quarterly",
                "Amend": "False", "ElectionYear": "2026", "RptPdBegDate": "2026-01-01 00:00:00",
                "RptPdEndDate": "2026-03-31 00:00:00", "RcvdDateTime": "2026-04-15 10:00:00",
                "Archived": "False", "RedactionRequested": "False",
            },
            {
                "ID": "1003", "CommitteeID": "20", "FiledDocType": "D-2", "DocName": "D-2",
                "Amend": "True", "ElectionYear": "2026", "RptPdBegDate": "2026-01-01 00:00:00",
                "RptPdEndDate": "2026-03-31 00:00:00", "RcvdDateTime": "2026-04-20 10:00:00",
                "Archived": "False", "RedactionRequested": "False",
            },
        ]),
        "d2_totals": w_tsv("D2Totals.txt", IL_REQUIRED_COLUMNS["d2_totals"], [
            {"ID": "1", "CommitteeID": "20", "FiledDocID": "1002", "TotalReceipts": "0", "TotalExpend": "0", "EndFundsAvail": "0", "Archived": "False"},
            {"ID": "2", "CommitteeID": "20", "FiledDocID": "1003", "TotalReceipts": "0", "TotalExpend": "0", "EndFundsAvail": "0", "Archived": "False"},
        ]),
        "investments": w_tsv("Investments.txt", IL_REQUIRED_COLUMNS["investments"], []),
        "receipts": w_tsv("Receipts.txt", IL_REQUIRED_COLUMNS["receipts"], []),
        "expenditures": w_tsv("Expenditures.txt", IL_REQUIRED_COLUMNS["expenditures"], []),
    }, "il-overlap", num_buckets=2))
    _assert_no_unresolved_lineage(il_batches, "il_isbe")

    # 2. NM CFIS: same committee & period under two Report Names in same report_family
    nm_con = tmp_path / "CON_2026.csv"
    nm_exp = tmp_path / "EXP_2026.csv"
    con_hdr = list(NM_REQUIRED_COLUMNS["contributions"])
    exp_hdr = list(NM_REQUIRED_COLUMNS["expenditures"])
    with nm_con.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=con_hdr)
        w.writeheader()
        for tid, rname, fd in (
            ("T1", "First Primary", "05/10/2026"),
            ("T2", "First Primary Supplemental", "05/12/2026"),
        ):
            row = {h: "" for h in con_hdr}
            row.update({
                "OrgID": "500", "Transaction Amount": "100.00", "Transaction Date": "05/01/2026",
                "Last Name": "Donor", "First Name": "A", "Transaction ID": tid, "Filed Date": fd,
                "Election": "2026 Primary", "Report Name": rname,
                "Start of Period": "01/01/2026", "End of Period": "05/05/2026",
                "Contribution Type": "Monetary", "Report Entity Type": "Candidate Committee",
                "Committee Name": "NM Test Cmte", "Amended": "N",
            })
            w.writerow(row)
    with nm_exp.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=exp_hdr)
        w.writeheader()
    nm_batches = list(iter_nm_cfis_parsed_batches({"contributions": nm_con, "expenditures": nm_exp}, "nm-overlap"))
    _assert_no_unresolved_lineage(nm_batches, "nm_cfis")

    # 3. CT SEEC: same committee & period under two Report Names in same report_family
    ct_rc = tmp_path / "ct_rc.csv"
    rc_hdr = list(CT_REQUIRED_COLUMNS["receipts_cand"])
    with ct_rc.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=rc_hdr)
        w.writeheader()
        for rid, rname, fts in (
            ("9001", "April 10 Quarterly", "04/10/2026"),
            ("9002", "April 10 Quarterly - Corrected", "04/12/2026"),
        ):
            row = {h: "" for h in rc_hdr}
            row.update({
                "Committee": "CT Test Cmte", "Contributor Name": "Alice CT", "Committee Type": "Candidate",
                "Transaction Date": "04/01/2026", "File To State": fts, "Amount": "100.00",
                "Receipt State": "Original", "City": "Hartford", "State": "CT   ", "zip": "06103",
                "Report Name": rname, "Committee ID": "CT1", "Section Letter": "B",
                "Section Name": "Individual Contributions", "Period Start": "01/01/2026",
                "Period End": "03/31/2026", "Report ID": rid,
            })
            w.writerow(row)
    ct_batches = list(iter_ct_seec_parsed_batches({"receipts_cand": ct_rc}, "ct-overlap"))
    _assert_no_unresolved_lineage(ct_batches, "ct_seec")


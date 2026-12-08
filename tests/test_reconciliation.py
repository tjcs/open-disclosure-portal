"""Tests for cover-sheet reconciliation, gap classification precedence, Notice Coverage Rule, and real OCPF pair 1048407 -> 1056204."""

from __future__ import annotations

from datetime import date, datetime, timezone

from pathlib import Path

from adapters.base import (
    BulkArchiveSpec,
    BulkManifest,
    CoverageExclusion,
    DownloadedArchive,
    ExpectedFilingRule,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    SchemaValidationResult,
    StateAdapter,
)
from odp.ingestion import (
    ingest_fast_tier_from_adapter,
    ingest_parsed_batch,
    ingest_verified_from_adapter,
)
from odp.reconciliation import (
    PERIODIC_COVERING_FAMILIES,
    apply_line_classification_rules,
    reconcile_report,
    verify_reconciliation_invariants,
)
from tests.conftest import (
    make_batch,
    make_committee,
    make_line,
    make_logical_report,
    make_report_version,
)


def test_notice_coverage_rule_no_fuzzy_row_dedupe(db_conn) -> None:
    """Fast-tier deposit notice links via covered_by_report_id without merging lines into periodic totals."""
    committee = make_committee(filer_id="76219", name="Hanover REPTC")
    t1 = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc)

    # 1. Fast-tier Deposit Report (Report_Type_ID = 60, is_fast_notice = True)
    notice_lr = make_logical_report(
        logical_id="notice-9001",
        filer_id="76219",
        report_family="deposit_notice",
        agency_report_type_id="60",
        agency_report_type_desc="Deposit Report",
        is_fast_notice=True,
        period_start=None,
        period_end=None,
    )
    notice_rv = make_report_version(
        filing_id="9001",
        logical_id="notice-9001",
        agency_filed_at=datetime(2026, 9, 2, 10, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    notice_line = make_line(
        filing_id="9001",
        item_id="N1",
        tx_date=date(2026, 9, 1),
        amount_cents=10000,
        participant_name="Alice Donor",
    )

    # Also a deposit notice outside the periodic window (should NOT be marked covered)
    outside_lr = make_logical_report(
        logical_id="notice-9002",
        filer_id="76219",
        report_family="deposit_notice",
        agency_report_type_id="60",
        agency_report_type_desc="Deposit Report",
        is_fast_notice=True,
        period_start=None,
        period_end=None,
    )
    outside_rv = make_report_version(
        filing_id="9002",
        logical_id="notice-9002",
        agency_filed_at=datetime(2026, 11, 15, 10, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=5000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )

    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[notice_lr, outside_lr],
            versions=[notice_rv, outside_rv],
            lines=[notice_line],
        ),
        tier="fast",
        observed_at=t1,
    )

    # 2. Verified periodic Pre-Election report covering 2026-08-15 .. 2026-10-16
    periodic_lr = make_logical_report(
        logical_id="periodic-9100",
        filer_id="76219",
        report_family="pre_election",
        agency_report_type_id="51",
        agency_report_type_desc="Pre-election Report",
        is_fast_notice=False,
        period_start=date(2026, 8, 15),
        period_end=date(2026, 10, 16),
    )
    periodic_rv = make_report_version(
        filing_id="9100",
        logical_id="periodic-9100",
        agency_filed_at=datetime(2026, 10, 22, 10, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=0,
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=10000,
    )
    periodic_line = make_line(
        filing_id="9100",
        item_id="P1",
        tx_date=date(2026, 9, 1),
        amount_cents=10000,
        participant_name="Alice Donor",
    )

    res = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[periodic_lr],
            versions=[periodic_rv],
            lines=[periodic_line],
        ),
        tier="verified",
        observed_at=t2,
    )
    assert res.covered_notices_marked == 1

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT covered_by_report_id, coverage_marked_at FROM logical_reports WHERE logical_report_id = %s;",
            (notice_lr.logical_report_id,),
        )
        cov = cur.fetchone()
        assert cov["covered_by_report_id"] == periodic_lr.logical_report_id
        assert cov["coverage_marked_at"] is not None

        cur.execute(
            "SELECT covered_by_report_id FROM logical_reports WHERE logical_report_id = %s;",
            (outside_lr.logical_report_id,),
        )
        assert cur.fetchone()["covered_by_report_id"] is None

        # Notice lines remain untouched on the notice version (zero fuzzy row deletion/merging)
        cur.execute(
            "SELECT count(*)::int AS cnt FROM reported_lines WHERE version_id = %s;",
            (notice_rv.version_id,),
        )
        assert cur.fetchone()["cnt"] == 1


def test_classified_unitemized_gap_and_220_320_dedupe() -> None:
    """Unitemized gap classifies cleanly and aggregated 220/320 rows do not double-count."""
    lr = make_logical_report(logical_id="u-1")
    rv = make_report_version(
        filing_id="2001",
        logical_id="u-1",
        beginning_balance_cents=0,
        raised_cents=25000,
        spent_cents=5000,
        cash_on_hand_cents=20000,
        unitemized_raised_cents=15000,
        unitemized_spent_cents=5000,
    )
    lines = [
        make_line(filing_id="2001", item_id="1", tx_code="201", amount_cents=10000, direction="in"),
        # 220 & 320 aggregated unitemized lines matching unitemized_raised/spent_cents: must NOT double-count!
        make_line(
            filing_id="2001",
            item_id="2",
            tx_code="220",
            tx_code_desc="Aggregated Unitemized Receipts",
            amount_cents=15000,
            direction="in",
        ),
        make_line(
            filing_id="2001",
            item_id="3",
            schedule="expenditures",
            tx_code="320",
            tx_code_desc="Aggregated Unitemized Expenditures",
            amount_cents=5000,
            direction="out",
            participant_role="payee",
        ),
    ]
    res = reconcile_report(rv, lines, logical_report=lr)
    assert res.reconciliation_status == "classified_gap"
    assert res.reconciliation_gap_class == "unitemized"
    assert res.itemized_raised_sum_cents == 10000
    assert res.itemized_spent_sum_cents == 0
    assert res.reconciliation_gap_cents == 20000


def test_out_of_scope_deposit_refunds_subitems_and_carried_loans() -> None:
    """MA OCPF rules: 212/305 on Report 60, subitems 351/951, and loans 517-520 classify cleanly."""
    # Deposit report 60 with 212 & 305 refunds excluded from cover totals
    dep_lr = make_logical_report(
        logical_id="dep-60",
        report_family="deposit_notice",
        agency_report_type_id="60",
        agency_report_type_desc="Deposit Report",
    )
    dep_rv = make_report_version(
        filing_id="1008445",
        logical_id="dep-60",
        beginning_balance_cents=None,
        raised_cents=10000,
        spent_cents=400,
        cash_on_hand_cents=None,
    )
    dep_lines = [
        make_line(filing_id="1008445", item_id="1", tx_code="201", amount_cents=10000, direction="in"),
        make_line(
            filing_id="1008445",
            item_id="2",
            tx_code="212",
            tx_code_desc="Refunded Merchant Provider Fee",
            amount_cents=350,
            direction="in",
        ),
        make_line(
            filing_id="1008445",
            item_id="3",
            schedule="expenditures",
            tx_code="319",
            tx_code_desc="Merchant Provider Fee",
            amount_cents=400,
            direction="out",
            participant_role="payee",
        ),
        make_line(
            filing_id="1008445",
            item_id="4",
            schedule="expenditures",
            tx_code="305",
            tx_code_desc="Refunded Credit Card Contribution",
            amount_cents=5000,
            direction="out",
            participant_role="payee",
        ),
    ]
    dep_res = reconcile_report(dep_rv, dep_lines, logical_report=dep_lr)
    assert dep_res.reconciliation_status == "matched"
    assert dep_res.reconciliation_gap_class == "none"
    assert dep_res.itemized_raised_sum_cents == 10000
    assert dep_res.itemized_spent_sum_cents == 400

    # Subvendor report with 951 subitems & carried-over loan 519 + 310
    sub_lr = make_logical_report(
        logical_id="sub-1",
        report_family="subvendor",
        agency_report_type_id="41",
        agency_report_type_desc="Subvendor Report",
    )
    sub_rv = make_report_version(
        filing_id="1008305",
        logical_id="sub-1",
        beginning_balance_cents=None,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    sub_lines = [
        make_line(
            filing_id="1008305",
            item_id="S1",
            schedule="subvendor",
            tx_code="951",
            tx_code_desc="Subvendor Item",
            amount_cents=25000,
            direction="out",
            participant_role="payee",
        ),
        make_line(
            filing_id="1008305",
            item_id="L1",
            schedule="liabilities",
            tx_code="519",
            tx_code_desc="Carried-over Loan",
            amount_cents=50000,
            direction="info",
            participant_role="lender",
        ),
    ]
    sub_res = reconcile_report(sub_rv, sub_lines, logical_report=sub_lr)
    assert sub_res.reconciliation_status == "matched"
    assert sub_res.reconciliation_gap_class == "none"
    assert sub_res.itemized_spent_sum_cents == 0


def test_filer_arithmetic_requires_our_itemized_equals_agency_itemized_and_precedence() -> None:
    """
    Verify our_itemized_sum == agency_itemized_total BEFORE classifying filer_arithmetic,
    and enforce strict worst-case precedence: our_bug > filer_arithmetic > out_of_scope_schedule > unitemized > none.
    """
    lr = make_logical_report(logical_id="arith-1")

    # 1. Genuine filer arithmetic error (like OCPF 1011072): cover=$0.00, agency_itemized=$507.82, our_sum=$507.82
    rv_filer = make_report_version(
        filing_id="1011072",
        logical_id="arith-1",
        beginning_balance_cents=0,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=0,
        agency_itemized_spent_cents=50782,
    )
    lines_ok = [
        make_line(
            filing_id="1011072",
            item_id="1",
            schedule="expenditures",
            tx_code="301",
            amount_cents=50782,
            direction="out",
            participant_role="payee",
        )
    ]
    res_filer = reconcile_report(rv_filer, lines_ok, logical_report=lr)
    assert res_filer.reconciliation_status == "classified_gap"
    assert res_filer.reconciliation_gap_class == "filer_arithmetic"

    # 2. Parser bug: agency_itemized=$507.82, cover=$0.00, but our parsed sum=$400.00 -> MUST be our_bug!
    lines_bug = [
        make_line(
            filing_id="1011072",
            item_id="1",
            schedule="expenditures",
            tx_code="301",
            amount_cents=40000,
            direction="out",
            participant_role="payee",
        )
    ]
    res_bug = reconcile_report(rv_filer, lines_bug, logical_report=lr)
    assert res_bug.reconciliation_gap_class == "our_bug"

    # 3. Precedence check: raised is unitemized, spent is our_bug -> overall MUST be our_bug
    rv_prec = make_report_version(
        filing_id="3001",
        logical_id="arith-1",
        beginning_balance_cents=0,
        raised_cents=15000,
        spent_cents=5000,
        cash_on_hand_cents=10000,
        unitemized_raised_cents=5000,
        agency_itemized_raised_cents=10000,
        agency_itemized_spent_cents=5000,
    )
    prec_lines = [
        make_line(filing_id="3001", item_id="R1", amount_cents=10000, direction="in"),
        make_line(
            filing_id="3001",
            item_id="E1",
            schedule="expenditures",
            tx_code="301",
            amount_cents=2000,
            direction="out",
            participant_role="payee",
        ),
    ]
    res_prec = reconcile_report(rv_prec, prec_lines, logical_report=lr)
    assert res_prec.raised_detail is not None and res_prec.raised_detail.gap_class == "unitemized"
    assert res_prec.spent_detail is not None and res_prec.spent_detail.gap_class == "our_bug"
    assert res_prec.reconciliation_gap_class == "our_bug"


def test_real_ocpf_pair_1048407_to_1056204_reconciles_with_zero_our_bug(db_conn) -> None:
    """Real MA OCPF Hanover REPTC pair 1048407 -> 1056204 reconciles to $0.00 (our_bug = 0)."""
    committee = make_committee(filer_id="76219", name="Hanover REPTC", committee_type="lpc")
    lr_orig = make_logical_report(
        logical_id="1048407",
        filer_id="76219",
        report_family="pre_election",
        agency_report_type_id="51",
        agency_report_type_desc="Pre-election Report",
        period_start=date(2026, 8, 15),
        period_end=date(2026, 10, 16),
    )
    rv_orig = make_report_version(
        filing_id="1048407",
        logical_id="1048407",
        agency_filed_at=datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc),
        beginning_balance_cents=360711,
        raised_cents=15000,
        spent_cents=152143,
        cash_on_hand_cents=223568,
        agency_itemized_raised_cents=15000,
        agency_itemized_spent_cents=152143,
    )
    orig_lines = [
        make_line(
            filing_id="1048407",
            item_id="18602418",
            tx_date=date(2026, 8, 18),
            amount_cents=10000,
            participant_name="DeNicola",
        ),
        make_line(
            filing_id="1048407",
            item_id="18602429",
            tx_date=date(2026, 9, 25),
            amount_cents=5000,
            participant_name="Foster",
        ),
        *[
            make_line(
                filing_id="1048407",
                item_id=f"186024{19 + idx}",
                schedule="expenditures",
                tx_code="301",
                tx_date=date(2026, 9, 16),
                amount_cents=amt,
                direction="out",
                participant_role="payee",
                participant_name=("Oliver Committee" if idx == 9 else f"Payee {idx}"),
            )
            for idx, amt in enumerate([2143, 25000, 25000, 20000, 20000, 20000, 10000, 10000, 10000, 10000])
        ],
    ]

    t1 = datetime(2026, 10, 22, 13, 0, tzinfo=timezone.utc)
    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[lr_orig],
            versions=[rv_orig],
            lines=orig_lines,
        ),
        tier="verified",
        observed_at=t1,
    )

    # Full-replacement amendment 1056204 with regenerated Item_IDs and Check #194 ($100) removed
    lr_amd = make_logical_report(
        logical_id="1056204",
        filer_id="76219",
        report_family="pre_election",
        agency_report_type_id="51",
        agency_report_type_desc="Pre-election Report",
        period_start=date(2026, 8, 15),
        period_end=date(2026, 10, 16),
    )
    rv_amd = make_report_version(
        filing_id="1056204",
        logical_id="1056204",
        previous_filing_id="1048407",
        version_status="full_replacement",
        amendment_reason="Check #194 to Oliver campaign was returned undeliverable by USPS",
        agency_filed_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        beginning_balance_cents=360711,
        raised_cents=15000,
        spent_cents=142143,
        cash_on_hand_cents=233568,
        agency_itemized_raised_cents=15000,
        agency_itemized_spent_cents=142143,
    )
    amd_lines = [
        make_line(
            filing_id="1056204",
            item_id="18701814",
            tx_date=date(2026, 8, 18),
            amount_cents=10000,
            participant_name="DeNicola",
        ),
        make_line(
            filing_id="1056204",
            item_id="18701815",
            tx_date=date(2026, 9, 25),
            amount_cents=5000,
            participant_name="Foster",
        ),
        *[
            make_line(
                filing_id="1056204",
                item_id=f"187018{16 + idx}",
                schedule="expenditures",
                tx_code="301",
                tx_date=date(2026, 9, 16),
                amount_cents=amt,
                direction="out",
                participant_role="payee",
                participant_name=f"Payee {idx}",
            )
            for idx, amt in enumerate([2143, 25000, 25000, 20000, 20000, 20000, 10000, 10000, 10000])
        ],
    ]

    t2 = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)
    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[lr_amd],
            versions=[rv_amd],
            lines=amd_lines,
        ),
        tier="verified",
        observed_at=t2,
    )

    audit = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert audit.total_active_versions == 1
    assert audit.total_published_versions == 2
    assert audit.our_bug_count == 0
    assert audit.by_status.get("matched") == 2

    # Verify deterministic row_fingerprint matches for unchanged lines despite regenerated Item_IDs
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT row_fingerprint FROM reported_lines WHERE version_id = 'ma_ocpf:report:1048407';"
        )
        orig_fps = {r["row_fingerprint"] for r in cur.fetchall()}
        cur.execute(
            "SELECT row_fingerprint FROM reported_lines WHERE version_id = 'ma_ocpf:report:1056204';"
        )
        amd_fps = {r["row_fingerprint"] for r in cur.fetchall()}
        assert amd_fps.issubset(orig_fps)
        assert len(orig_fps - amd_fps) == 1


def test_subcent_four_decimal_rounding_tolerance_deposit_reports() -> None:
    """
    4-decimal sub-cent amounts (e.g. OCPF DECIMAL(19,4) merchant fees) within <= 0.5c * lines
    and <= 5c classify cleanly without false our_bug, while larger/unbounded diffs remain our_bug.
    """
    dep_lr = make_logical_report(
        logical_id="1030346",
        report_family="deposit_notice",
        agency_report_type_id="60",
        agency_report_type_desc="Deposit Report",
    )
    # 1030346: cover=268903, 2 lines rounding to 268904 (diff=1c <= 0.5*2)
    dep_rv = make_report_version(
        filing_id="1030346",
        logical_id="1030346",
        beginning_balance_cents=None,
        raised_cents=268903,
        spent_cents=0,
        cash_on_hand_cents=None,
        agency_itemized_raised_cents=268903,
    )
    dep_lines = [
        make_line(filing_id="1030346", item_id="1", amount_cents=134452),
        make_line(filing_id="1030346", item_id="2", amount_cents=134452),
    ]
    res = reconcile_report(dep_rv, dep_lines, logical_report=dep_lr)
    assert res.reconciliation_status == "matched"
    assert res.reconciliation_gap_class == "none"

    # 1029885: cover=1175582, 6 lines rounding to 1175585 (diff=3c <= 0.5*6)
    dep_rv2 = make_report_version(
        filing_id="1029885",
        logical_id="1029885",
        beginning_balance_cents=None,
        raised_cents=1175582,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    dep_lines2 = [
        make_line(filing_id="1029885", item_id=str(i), amount_cents=(195931 if i < 5 else 195930))
        for i in range(6)
    ]
    assert sum(ln.amount_cents for ln in dep_lines2) == 1175585
    res2 = reconcile_report(dep_rv2, dep_lines2, logical_report=dep_lr)
    assert res2.reconciliation_status == "matched"
    assert res2.reconciliation_gap_class == "none"

    # Exceeding half-cent-per-line bound (3c across only 2 lines) must STILL be our_bug!
    bad_rv = make_report_version(
        filing_id="999999",
        logical_id="1030346",
        beginning_balance_cents=None,
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    bad_lines = [
        make_line(filing_id="999999", item_id="1", amount_cents=5001),
        make_line(filing_id="999999", item_id="2", amount_cents=5002),
    ]
    res_bad = reconcile_report(bad_rv, bad_lines, logical_report=dep_lr)
    assert res_bad.reconciliation_gap_class == "our_bug"


def test_non_ma_source_system_ignores_ma_tx_code_rules() -> None:
    """
    Non-MA jurisdictions rely purely on canonical is_subitem / is_excluded_from_cover flags
    and never trigger MA OCPF numeric Record_Type_ID rules (60/212/305/351/519/220).
    """
    ny_lr = make_logical_report(
        logical_id="ny-1",
        source_system="ny_nysboe",
        filer_id="C00123",
        report_family="pre_election",
        agency_report_type_id="60",
        agency_report_type_desc="NY Periodic",
    )
    ny_rv = make_report_version(
        filing_id="NY-101",
        logical_id="ny-1",
        source_system="ny_nysboe",
        beginning_balance_cents=0,
        raised_cents=15000,
        spent_cents=5000,
        cash_on_hand_cents=10000,
    )
    # Use tx_codes 212, 220, 351 with canonical flags False -> all MUST be included in NY sums!
    ny_lines = [
        make_line(
            filing_id="NY-101",
            item_id="1",
            source_system="ny_nysboe",
            tx_code="212",
            amount_cents=10000,
            direction="in",
        ),
        make_line(
            filing_id="NY-101",
            item_id="2",
            source_system="ny_nysboe",
            tx_code="220",
            amount_cents=5000,
            direction="in",
        ),
        make_line(
            filing_id="NY-101",
            item_id="3",
            source_system="ny_nysboe",
            schedule="expenditures",
            tx_code="351",
            amount_cents=5000,
            direction="out",
            participant_role="payee",
        ),
    ]
    res = reconcile_report(ny_rv, ny_lines, logical_report=ny_lr)
    assert res.reconciliation_status == "matched"
    assert res.reconciliation_gap_class == "none"
    assert res.itemized_raised_sum_cents == 15000
    assert res.itemized_spent_sum_cents == 5000


def test_verify_reconciliation_invariants_catches_superseded_our_bug(db_conn) -> None:
    """
    verify_reconciliation_invariants audits ALL published non-rolled-back versions
    (including superseded/backfilled rows), catching any superseded our_bug version.
    """
    c = make_committee(filer_id="44001", name="Bug Audit Committee")
    lr = make_logical_report(logical_id="bug-1", filer_id="44001")
    rv_bug = make_report_version(
        filing_id="44001-ORIG",
        logical_id="bug-1",
        raised_cents=50000,
        spent_cents=0,
        cash_on_hand_cents=50000,
    )
    # Deliberate discrepancy (10000 itemized vs 50000 cover) -> our_bug
    bug_line = make_line(filing_id="44001-ORIG", item_id="1", amount_cents=10000)

    t1 = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c], logical_reports=[lr], versions=[rv_bug], lines=[bug_line]),
        tier="verified",
        observed_at=t1,
    )

    # Supersede with a clean amendment
    rv_clean = make_report_version(
        filing_id="44001-AMD",
        logical_id="bug-1",
        previous_filing_id="44001-ORIG",
        version_status="full_replacement",
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=10000,
    )
    clean_line = make_line(filing_id="44001-AMD", item_id="2", amount_cents=10000)
    t2 = datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc)
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c], logical_reports=[lr], versions=[rv_clean], lines=[clean_line]),
        tier="verified",
        observed_at=t2,
    )

    audit = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert audit.total_active_versions == 1
    assert audit.total_published_versions == 2
    assert audit.our_bug_count == 1
    assert rv_bug.version_id in audit.our_bug_version_ids


def test_notice_coverage_supports_quarterly_and_periodic_families(db_conn) -> None:
    """Fast-tier notices link to verified quarterly and periodic reports via PERIODIC_COVERING_FAMILIES."""
    assert "quarterly" in PERIODIC_COVERING_FAMILIES
    assert "periodic" in PERIODIC_COVERING_FAMILIES

    c_il = make_committee(filer_id="IL-777", source_system="il_isbe", name="IL Quarterly Committee")
    c_ga = make_committee(filer_id="GA-888", source_system="ga_peachfile", name="GA Periodic Committee")
    t1 = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 4, 15, 12, 0, tzinfo=timezone.utc)

    il_notice_lr = make_logical_report(
        logical_id="il-a1-1",
        source_system="il_isbe",
        filer_id="IL-777",
        report_family="deposit_notice",
        agency_report_type_id="A-1",
        agency_report_type_desc="Schedule A-1",
        is_fast_notice=True,
        period_start=None,
        period_end=None,
    )
    il_notice_rv = make_report_version(
        filing_id="il-70003",
        logical_id="il-a1-1",
        source_system="il_isbe",
        agency_filed_at=datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=150000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    ga_notice_lr = make_logical_report(
        logical_id="ga-tdr-1",
        source_system="ga_peachfile",
        filer_id="GA-888",
        report_family="deposit_notice",
        agency_report_type_id="TDR",
        agency_report_type_desc="Two Business Day Report",
        is_fast_notice=True,
        period_start=None,
        period_end=None,
    )
    ga_notice_rv = make_report_version(
        filing_id="ga-90003",
        logical_id="ga-tdr-1",
        source_system="ga_peachfile",
        agency_filed_at=datetime(2026, 3, 12, 10, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=100000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )

    ingest_parsed_batch(
        db_conn,
        make_batch(
            source_system="il_isbe",
            committees=[c_il],
            logical_reports=[il_notice_lr],
            versions=[il_notice_rv],
            lines=[],
        ),
        tier="fast",
        observed_at=t1,
    )
    ingest_parsed_batch(
        db_conn,
        make_batch(
            source_system="ga_peachfile",
            committees=[c_ga],
            logical_reports=[ga_notice_lr],
            versions=[ga_notice_rv],
            lines=[],
        ),
        tier="fast",
        observed_at=t1,
    )

    il_qtr_lr = make_logical_report(
        logical_id="il-q1",
        source_system="il_isbe",
        filer_id="IL-777",
        report_family="quarterly",
        agency_report_type_id="D-2",
        agency_report_type_desc="Quarterly D-2",
        is_fast_notice=False,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
    )
    il_qtr_rv = make_report_version(
        filing_id="il-70001",
        logical_id="il-q1",
        source_system="il_isbe",
        agency_filed_at=datetime(2026, 4, 15, 10, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=0,
        raised_cents=150000,
        spent_cents=0,
        cash_on_hand_cents=150000,
    )
    il_qtr_line = make_line(
        filing_id="il-70001",
        item_id="1",
        source_system="il_isbe",
        tx_code="1A",
        amount_cents=150000,
        direction="in",
    )

    ga_per_lr = make_logical_report(
        logical_id="ga-per-1",
        source_system="ga_peachfile",
        filer_id="GA-888",
        report_family="periodic",
        agency_report_type_id="CCDR",
        agency_report_type_desc="Periodic CCDR",
        is_fast_notice=False,
        period_start=date(2026, 2, 1),
        period_end=date(2026, 3, 31),
    )
    ga_per_rv = make_report_version(
        filing_id="ga-90001",
        logical_id="ga-per-1",
        source_system="ga_peachfile",
        agency_filed_at=datetime(2026, 4, 10, 10, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=None,
        raised_cents=100000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    ga_per_line = make_line(
        filing_id="ga-90001",
        item_id="1",
        source_system="ga_peachfile",
        tx_code="TCON",
        amount_cents=100000,
        direction="in",
    )

    res_il = ingest_parsed_batch(
        db_conn,
        make_batch(
            source_system="il_isbe",
            committees=[c_il],
            logical_reports=[il_qtr_lr],
            versions=[il_qtr_rv],
            lines=[il_qtr_line],
        ),
        tier="verified",
        observed_at=t2,
    )
    res_ga = ingest_parsed_batch(
        db_conn,
        make_batch(
            source_system="ga_peachfile",
            committees=[c_ga],
            logical_reports=[ga_per_lr],
            versions=[ga_per_rv],
            lines=[ga_per_line],
        ),
        tier="verified",
        observed_at=t2,
    )
    assert res_il.covered_notices_marked == 1
    assert res_ga.covered_notices_marked == 1

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT logical_report_id, covered_by_report_id FROM logical_reports WHERE logical_report_id IN (%s, %s);",
            (il_notice_lr.logical_report_id, ga_notice_lr.logical_report_id),
        )
        cov_map = {r["logical_report_id"]: r["covered_by_report_id"] for r in cur.fetchall()}
    assert cov_map[il_notice_lr.logical_report_id] == il_qtr_lr.logical_report_id
    assert cov_map[ga_notice_lr.logical_report_id] == ga_per_lr.logical_report_id


def test_superseded_lines_omitted_in_bulk_export_classifies_out_of_scope() -> None:
    """Historical superseded versions lacking bulk CSV lines classify as out_of_scope_schedule, never our_bug."""
    lr = make_logical_report(
        logical_id="ga-hist-1",
        source_system="ga_peachfile",
        filer_id="104125",
        report_family="quarterly",
    )
    rv = make_report_version(
        filing_id="ga-guid-v1",
        logical_id="ga-hist-1",
        source_system="ga_peachfile",
        beginning_balance_cents=None,
        raised_cents=50000,
        spent_cents=20000,
        cash_on_hand_cents=None,
    ).model_copy(update={"excluded_schedules": ["superseded_lines_omitted_in_bulk_export"]})
    res = reconcile_report(rv, [], logical_report=lr)
    assert res.reconciliation_status == "classified_gap"
    assert res.reconciliation_gap_class == "out_of_scope_schedule"
    assert res.raised_detail is not None and res.raised_detail.gap_class == "out_of_scope_schedule"
    assert res.spent_detail is not None and res.spent_detail.gap_class == "out_of_scope_schedule"


def test_seven_new_state_line_classification_rules() -> None:
    """Verify apply_line_classification_rules for CO, PA, IL, GA, AR, NM, and CT without breaking cover math."""
    # 1. CO TRACER: LOAN, LOAN_PAYMENT, AMENDED_SUPERSEDED excluded; inkind stays included
    co_lines = apply_line_classification_rules(
        [
            make_line(filing_id="co1", item_id="1", source_system="co_tracer", schedule="loans", tx_code="LOAN", amount_cents=50000),
            make_line(filing_id="co1", item_id="2", source_system="co_tracer", schedule="loan_payments", tx_code="LOAN_PAYMENT", amount_cents=10000, direction="out", participant_role="lender"),
            make_line(filing_id="co1", item_id="3", source_system="co_tracer", schedule="receipts", tx_code="AMENDED_SUPERSEDED", amount_cents=2500),
            make_line(filing_id="co1", item_id="4", source_system="co_tracer", schedule="inkind", tx_code="CONTRIB_NONMON", amount_cents=7500),
        ],
        source_system="co_tracer",
    )
    assert [ln.is_excluded_from_cover for ln in co_lines] == [True, True, True, False]

    # 2. PA DOS: debts & inkind excluded; receipts_other stays included
    pa_lines = apply_line_classification_rules(
        [
            make_line(filing_id="pa1", item_id="1", source_system="pa_dos", schedule="debts", tx_code="PA_DEBT", amount_cents=65000, direction="info"),
            make_line(filing_id="pa1", item_id="2", source_system="pa_dos", schedule="inkind", tx_code="PA_IIF", amount_cents=14000),
            make_line(filing_id="pa1", item_id="3", source_system="pa_dos", schedule="receipts_other", tx_code="PA_RECEIPT", amount_cents=425),
        ],
        source_system="pa_dos",
    )
    assert [ln.is_excluded_from_cover for ln in pa_lines] == [True, True, False]

    # 3. IL ISBE: 5A/10A/10B/INV excluded; 3A LoanRcvI MUST stay included in TotalReceipts
    il_lines = apply_line_classification_rules(
        [
            make_line(filing_id="il1", item_id="1", source_system="il_isbe", schedule="receipts", tx_code="3A", amount_cents=20000),
            make_line(filing_id="il1", item_id="2", source_system="il_isbe", schedule="inkind", tx_code="5A", amount_cents=12500),
            make_line(filing_id="il1", item_id="3", source_system="il_isbe", schedule="debts", tx_code="10A", amount_cents=40000, direction="info"),
            make_line(filing_id="il1", item_id="4", source_system="il_isbe", schedule="investments", tx_code="INV", amount_cents=100000, direction="info"),
        ],
        source_system="il_isbe",
    )
    assert [ln.is_excluded_from_cover for ln in il_lines] == [False, True, True, True]

    # 4. GA PeachFile: subvendor/ie_direct -> subitem+excluded; TLOAN/TRCON/TINK/TINVT -> excluded; TIE -> included
    ga_lines = apply_line_classification_rules(
        [
            make_line(filing_id="ga1", item_id="1", source_system="ga_peachfile", schedule="subvendor", tx_code="TSUBV", amount_cents=20000, direction="out", participant_role="payee"),
            make_line(filing_id="ga1", item_id="2", source_system="ga_peachfile", schedule="ie_direct", tx_code="TIE_SPLIT", amount_cents=0, direction="out", participant_role="targeted_candidate"),
            make_line(filing_id="ga1", item_id="3", source_system="ga_peachfile", schedule="loans", tx_code="TLOAN", amount_cents=500000),
            make_line(filing_id="ga1", item_id="4", source_system="ga_peachfile", schedule="investments", tx_code="TINVT", amount_cents=5000000, direction="info"),
            make_line(filing_id="ga1", item_id="5", source_system="ga_peachfile", schedule="ie_misc", tx_code="TIE", amount_cents=1000000, direction="out", participant_role="payee"),
        ],
        source_system="ga_peachfile",
    )
    assert [(ln.is_subitem, ln.is_excluded_from_cover) for ln in ga_lines] == [
        (True, True),
        (True, True),
        (False, True),
        (False, True),
        (False, False),
    ]

    # 5. AR SOS: TLOAN, TDEBT, TINK excluded; TIE included
    ar_lines = apply_line_classification_rules(
        [
            make_line(filing_id="ar1", item_id="1", source_system="ar_sos", schedule="loans", tx_code="TLOAN", amount_cents=100000),
            make_line(filing_id="ar1", item_id="2", source_system="ar_sos", schedule="debts", tx_code="TDEBT", amount_cents=30000, direction="info"),
            make_line(filing_id="ar1", item_id="3", source_system="ar_sos", schedule="inkind", tx_code="TINKE", amount_cents=5000, direction="out", participant_role="payee"),
            make_line(filing_id="ar1", item_id="4", source_system="ar_sos", schedule="ie_misc", tx_code="TIE", amount_cents=250000, direction="out", participant_role="payee"),
        ],
        source_system="ar_sos",
    )
    assert [ln.is_excluded_from_cover for ln in ar_lines] == [True, True, True, False]

    # 6. NM CFIS: LOAN excluded; CON_INKIND stays included in raised_cents
    nm_lines = apply_line_classification_rules(
        [
            make_line(filing_id="nm1", item_id="1", source_system="nm_cfis", schedule="loans", tx_code="LOAN", amount_cents=200000),
            make_line(filing_id="nm1", item_id="2", source_system="nm_cfis", schedule="inkind", tx_code="CON_INKIND", amount_cents=12550),
        ],
        source_system="nm_cfis",
    )
    assert [ln.is_excluded_from_cover for ln in nm_lines] == [True, False]

    # 7. CT SEEC: LOAN, INKIND, CAND_EXP excluded
    ct_lines = apply_line_classification_rules(
        [
            make_line(filing_id="ct1", item_id="1", source_system="ct_seec", schedule="loans", tx_code="LOAN", amount_cents=100000),
            make_line(filing_id="ct1", item_id="2", source_system="ct_seec", schedule="inkind", tx_code="INKIND", amount_cents=7500),
            make_line(filing_id="ct1", item_id="3", source_system="ct_seec", schedule="candidate_expenses", tx_code="CAND_EXP", amount_cents=3000),
            make_line(filing_id="ct1", item_id="4", source_system="ct_seec", schedule="receipts", tx_code="B", amount_cents=50000),
        ],
        source_system="ct_seec",
    )
    assert [ln.is_excluded_from_cover for ln in ct_lines] == [True, True, True, False]


def test_fast_tier_poll_never_downgrades_or_overwrites_verified_version(db_conn, tmp_path: Path) -> None:
    """
    Regression test for Gate 2 Shard 3 defect:
    Running `ingest_fast_tier_from_adapter` (cover-only stub with $0/no lines) after
    `ingest_verified_from_adapter` for the same filing MUST leave tier='verified',
    is_verified=True, reconciliation_status='matched', totals, and reported_lines intact.
    Also verifies Fast -> Verified upgrade updates previous_agency_filing_id / version_status.
    """
    source = "ga_peachfile"
    filer_id = "104125"
    comm_ns = f"{source}:filer:{filer_id}"

    class _StubAdapter(StateAdapter):
        source_system = source

        def __init__(self, *, batch: ParsedBatch, stubs: list[RecentFilingStub], bundles: dict[str, ParsedReportBundle]) -> None:
            self._batch = batch
            self._stubs = stubs
            self._bundles = bundles

        def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
            return self._stubs[:limit]

        def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
            return self._bundles.get(agency_filing_id)

        def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
            return BulkManifest(
                source_system=source,
                cycle_year=cycle_year,
                fetched_at=datetime(2026, 5, 5, 12, 0, tzinfo=timezone.utc),
                source_data_through_at=datetime(2026, 5, 5, 12, 0, tzinfo=timezone.utc),
                archives=[
                    BulkArchiveSpec(
                        archive_name="stub_bulk",
                        url="https://example.invalid/bulk.csv",
                        file_roles=["reports"],
                        expected_format="csv",
                        cycle_year=cycle_year,
                    )
                ],
            )

        def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
            p = dest_dir / "reports.csv"
            p.write_text("id\n1\n", encoding="utf-8")
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source,
                local_path=p,
                file_sha256="a" * 64,
                size_bytes=5,
                extracted_files={"reports": p},
            )

        def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
            return SchemaValidationResult(
                is_valid=True,
                file_role=file_role,
                file_path=file_path,
                schedule="reports",
                row_count=1,
            )

        def parse_reports_and_lines(self, file_paths: dict[str, Path], batch_id: str) -> ParsedBatch:
            return self._batch.model_copy(update={"batch_id": batch_id})

        def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
            return []

        def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
            return f"https://peachfile.ethics.ga.gov/public/report/{agency_filing_id}"

        def official_committee_url(self, agency_filer_id: str) -> str:
            return f"https://peachfile.ethics.ga.gov/public/filer/{agency_filer_id}"

        def coverage_exclusions(self) -> list[CoverageExclusion]:
            return []

    comm = make_committee(filer_id=filer_id, source_system=source, name="Harris Committee").model_copy(
        update={"committee_ns_id": comm_ns}
    )
    lr_v1 = make_logical_report(
        logical_id=f"{source}:logical:cal-v1",
        source_system=source,
        filer_id=filer_id,
        report_family="quarterly",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
    ).model_copy(update={"committee_ns_id": comm_ns})
    rv_v1 = make_report_version(
        filing_id="ga-guid-v1",
        logical_id=lr_v1.logical_report_id,
        source_system=source,
        agency_filed_at=datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=None,
        raised_cents=100000,
        spent_cents=50000,
        cash_on_hand_cents=None,
    ).model_copy(update={"agency_amendment_id": "1"})
    lines_v1 = [
        make_line(
            filing_id="ga-guid-v1",
            item_id="tcon:1",
            source_system=source,
            schedule="receipts",
            tx_code="TCON",
            amount_cents=100000,
            direction="in",
        ),
        make_line(
            filing_id="ga-guid-v1",
            item_id="texp:1",
            source_system=source,
            schedule="expenditures",
            tx_code="TEXP",
            amount_cents=50000,
            direction="out",
            participant_role="payee",
        ),
    ]

    # Fast Tier stub for the EXACT SAME filing (ga-guid-v1, amendment_id='1') with $0 / no lines
    fast_stub_v1 = RecentFilingStub(
        source_system=source,
        agency_filing_id="ga-guid-v1",
        agency_amendment_id="1",
        agency_filer_id=filer_id,
        committee_ns_id=comm_ns,
        committee_name=comm.name,
        agency_report_type_id="CCDR",
        agency_report_type_desc="2026 Q1 CCDR",
        report_family="quarterly",
        is_fast_notice=False,
        filing_year=2026,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
        agency_filed_at=datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc),
        raised_cents=0,
        spent_cents=0,
        official_url="https://peachfile.ethics.ga.gov/public/report/ga-guid-v1",
    )
    fast_bundle_v1 = ParsedReportBundle(
        committee=comm,
        logical_report=lr_v1,
        version=rv_v1.model_copy(
            update={
                "tier": "fast",
                "is_verified": False,
                "raised_cents": 0,
                "spent_cents": 0,
                "dataset_name": "fast_index",
            }
        ),
        lines=[],
    )

    verified_batch = make_batch(
        source_system=source,
        committees=[comm],
        logical_reports=[lr_v1],
        versions=[rv_v1],
        lines=lines_v1,
    )
    ad1 = _StubAdapter(batch=verified_batch, stubs=[fast_stub_v1], bundles={"ga-guid-v1": fast_bundle_v1})

    # 1. Ingest Verified Tier first
    res_ver = ingest_verified_from_adapter(
        db_conn,
        ad1,
        cycle_year=2026,
        data_dir=tmp_path / "data1",
        backfill_amendments=0,
    )
    assert res_ver.reports_ingested == 1

    # 2. Run Fast Tier poll for the same filing — MUST NOT downgrade or erase lines!
    res_fast = ingest_fast_tier_from_adapter(db_conn, ad1, limit=10)
    assert res_fast.reports_ingested == 0

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT tier, is_verified, raised_cents, spent_cents, reconciliation_status
            FROM report_versions
            WHERE version_id = %s;
            """,
            (rv_v1.version_id,),
        )
        row_v1 = cur.fetchone()
        cur.execute(
            "SELECT count(*)::int AS cnt FROM reported_lines WHERE version_id = %s;",
            (rv_v1.version_id,),
        )
        line_cnt = cur.fetchone()["cnt"]

    assert row_v1["tier"] == "verified"
    assert row_v1["is_verified"] is True
    assert row_v1["raised_cents"] == 100000
    assert row_v1["spent_cents"] == 50000
    assert row_v1["reconciliation_status"] == "matched"
    assert line_cnt == 2

    # 3. Also test Fast -> Verified upgrade when Fast stub omitted previous_agency_filing_id
    lr_v2 = make_logical_report(
        logical_id=f"{source}:logical:cal-v2",
        source_system=source,
        filer_id=filer_id,
        report_family="quarterly",
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
    ).model_copy(update={"committee_ns_id": comm_ns})
    fast_stub_v2 = RecentFilingStub(
        source_system=source,
        agency_filing_id="ga-guid-v2",
        agency_amendment_id="2",
        agency_filer_id=filer_id,
        committee_ns_id=comm_ns,
        committee_name=comm.name,
        agency_report_type_id="CCDR",
        agency_report_type_desc="2026 Q2 CCDR",
        report_family="quarterly",
        is_fast_notice=False,
        filing_year=2026,
        period_start=date(2026, 4, 1),
        period_end=date(2026, 6, 30),
        agency_filed_at=datetime(2026, 4, 20, 12, 0, tzinfo=timezone.utc),
        is_amendment=False,
        previous_agency_filing_id=None,
        raised_cents=0,
        spent_cents=0,
        official_url="https://peachfile.ethics.ga.gov/public/report/ga-guid-v2",
    )
    rv_v2_fast = make_report_version(
        filing_id="ga-guid-v2",
        logical_id=lr_v2.logical_report_id,
        source_system=source,
        agency_filed_at=datetime(2026, 4, 20, 12, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=None,
    ).model_copy(update={"agency_amendment_id": "2", "previous_agency_filing_id": None, "version_status": "original"})
    fast_bundle_v2 = ParsedReportBundle(
        committee=comm,
        logical_report=lr_v2,
        version=rv_v2_fast,
        lines=[],
    )
    ad2_fast = _StubAdapter(batch=verified_batch, stubs=[fast_stub_v2], bundles={"ga-guid-v2": fast_bundle_v2})
    ingest_fast_tier_from_adapter(db_conn, ad2_fast, limit=10)

    # Now Verified Tier arrives with full totals, lines, and previous_agency_filing_id="ga-guid-v1"
    rv_v2_ver = rv_v2_fast.model_copy(
        update={
            "tier": "verified",
            "is_verified": True,
            "previous_agency_filing_id": "ga-guid-v1",
            "version_status": "full_replacement",
            "raised_cents": 125000,
            "spent_cents": 50000,
        }
    )
    lines_v2 = [
        make_line(
            filing_id="ga-guid-v2",
            item_id="tcon:2",
            source_system=source,
            schedule="receipts",
            tx_code="TCON",
            amount_cents=125000,
            direction="in",
        ),
        make_line(
            filing_id="ga-guid-v2",
            item_id="texp:2",
            source_system=source,
            schedule="expenditures",
            tx_code="TEXP",
            amount_cents=50000,
            direction="out",
            participant_role="payee",
        ),
    ]
    ver_batch_2 = make_batch(
        source_system=source,
        committees=[comm],
        logical_reports=[lr_v2],
        versions=[rv_v2_ver],
        lines=lines_v2,
    )
    ad2_ver = _StubAdapter(batch=ver_batch_2, stubs=[], bundles={})
    res_up = ingest_verified_from_adapter(
        db_conn,
        ad2_ver,
        cycle_year=2026,
        data_dir=tmp_path / "data2",
        backfill_amendments=0,
    )
    assert res_up.reports_ingested == 1

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT tier, is_verified, previous_agency_filing_id, version_status,
                   raised_cents, spent_cents, reconciliation_status
            FROM report_versions
            WHERE version_id = %s;
            """,
            (rv_v2_ver.version_id,),
        )
        row_v2 = cur.fetchone()
        cur.execute(
            "SELECT superseded_at FROM report_versions WHERE version_id = %s;",
            (rv_v1.version_id,),
        )
        v1_sup = cur.fetchone()["superseded_at"]

    assert row_v2["tier"] == "verified"
    assert row_v2["is_verified"] is True
    assert row_v2["previous_agency_filing_id"] == "ga-guid-v1"
    assert row_v2["version_status"] == "full_replacement"
    assert row_v2["raised_cents"] == 125000
    assert row_v2["reconciliation_status"] == "matched"
    assert v1_sup is not None

    audit = verify_reconciliation_invariants(db_conn, source_system=source)
    assert audit.our_bug_count == 0

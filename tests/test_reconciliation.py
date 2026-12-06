"""Tests for cover-sheet reconciliation, gap classification precedence, Notice Coverage Rule, and real OCPF pair 1048407 -> 1056204."""

from __future__ import annotations

from datetime import date, datetime, timezone

from odp.ingestion import ingest_parsed_batch
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants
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

"""Independent black-box acceptance tests for Open Disclosure Portal v3.0.

Tests observable behavior against the isolated `open_disclosure_portal_test` database
via public entrypoints (`odp.*`, `odp.cli.main`, allowlisted `v_*` views, and `odp_portal_ro`).
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import psycopg
import pytest

from odp.cli import main as cli_main
from odp.detectors import run_all_detectors
from odp.digests import enqueue_alert, preview_digests, render_digest_bundle
from odp.ingestion import ingest_parsed_batch
from odp.lineage import rollback_release
from odp.models import line_suppression_target_id, participant_mention_key
from odp.reconciliation import verify_reconciliation_invariants
from odp.suppression import suppress_record
from tests.conftest import (
    TEST_ADMIN_URL,
    TEST_PORTAL_URL,
    make_batch,
    make_committee,
    make_line,
    make_logical_report,
    make_report_version,
)

ALL_PORTAL_VIEWS = (
    "v_portal_status",
    "v_quarantine_status",
    "v_current_reports",
    "v_report_versions_history",
    "v_allowlisted_lines",
    "v_allowlisted_lines_all",
    "v_committee_profiles",
    "v_missing_late_filers",
    "v_new_committees",
    "v_targeted_ies",
    "v_watchlist_feed",
    "v_corrections_log",
    "v_digests_preview",
)


def test_case_a_notice_coverage_unitemized_gap_and_full_replacement_amendment(
    db_conn, portal_conn
) -> None:
    """
    Worked Example Case A (End-to-End):
      1. Day 1: 48-hour/deposit notice N-200 ($100 Donor A) is ingested in Fast Tier.
      2. Day 3: Q1 periodic report F-9001 ($210 raised = $100 Donor A + $50 Donor B + $60 unitemized;
         $40 spent; $170 COH) sets N-200.covered_by_report_id without fuzzy row dedupe and
         classifies the $60 gap as 'unitemized' with our_bug = 0.
      3. Day 7: Full-replacement amendment F-9001-A1 ($185 raised, Donor A revised to $75,
         Donor B $50 unchanged with regenerated agency_item_id) sets superseded_at on F-9001
         and preserves historical v_reports_as_of / v_lines_as_of Day 4 totals.
    """
    committee = make_committee(
        filer_id="91001",
        name="Bay State Reform Committee",
        city="Cambridge",
        state="MA",
        zip_code="02139",
    )
    t_day1 = datetime(2026, 4, 1, 14, 0, tzinfo=timezone.utc)
    t_day3 = datetime(2026, 4, 3, 14, 0, tzinfo=timezone.utc)
    t_day4 = datetime(2026, 4, 4, 12, 0, tzinfo=timezone.utc)
    t_day7 = datetime(2026, 4, 7, 14, 0, tzinfo=timezone.utc)

    # Day 1: Fast-tier 48-hour / deposit notice
    lr_notice = make_logical_report(
        logical_id="N-200",
        filer_id="91001",
        report_family="deposit_notice",
        agency_report_type_id="60",
        agency_report_type_desc="Deposit Report",
        is_fast_notice=True,
        period_start=None,
        period_end=None,
    )
    rv_notice = make_report_version(
        filing_id="N-200",
        logical_id="N-200",
        agency_filed_at=datetime(2026, 3, 26, 10, 0, tzinfo=timezone.utc),
        tier="fast",
        is_verified=False,
        beginning_balance_cents=None,
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=None,
    )
    line_notice = make_line(
        filing_id="N-200",
        item_id="N-ITEM-1",
        tx_date=date(2026, 3, 25),
        amount_cents=10000,
        participant_name="Donor A",
        city="Cambridge",
        state="MA",
        zip_code="02139",
    )

    res1 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[lr_notice],
            versions=[rv_notice],
            lines=[line_notice],
        ),
        tier="fast",
        observed_at=t_day1,
    )
    assert res1.reports_ingested == 1
    assert res1.alerts_queued == 1

    # Day 3: Verified Q1 periodic report with $60 unitemized gap
    lr_periodic = make_logical_report(
        logical_id="F-9001",
        filer_id="91001",
        report_family="pre_primary",
        agency_report_type_id="51",
        agency_report_type_desc="Pre-primary Report",
        is_fast_notice=False,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
    )
    rv_periodic = make_report_version(
        filing_id="F-9001",
        logical_id="F-9001",
        agency_filed_at=datetime(2026, 4, 3, 11, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=0,
        raised_cents=21000,
        spent_cents=4000,
        cash_on_hand_cents=17000,
        unitemized_raised_cents=6000,
        agency_itemized_raised_cents=15000,
        agency_itemized_spent_cents=4000,
    )
    lines_periodic = [
        make_line(
            filing_id="F-9001",
            item_id="ORIG-A",
            tx_date=date(2026, 3, 25),
            amount_cents=10000,
            participant_name="Donor A",
            city="Cambridge",
            state="MA",
            zip_code="02139",
        ),
        make_line(
            filing_id="F-9001",
            item_id="ORIG-B",
            tx_date=date(2026, 3, 28),
            amount_cents=5000,
            participant_name="Donor B",
            city="Somerville",
            state="MA",
            zip_code="02144",
        ),
        make_line(
            filing_id="F-9001",
            item_id="ORIG-E1",
            schedule="expenditures",
            tx_code="301",
            tx_date=date(2026, 3, 29),
            amount_cents=4000,
            direction="out",
            participant_role="payee",
            entity_kind="organization",
            participant_name="Civic Print Shop",
            city="Boston",
            state="MA",
            zip_code="02108",
        ),
    ]

    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[lr_periodic],
            versions=[rv_periodic],
            lines=lines_periodic,
        ),
        tier="verified",
        observed_at=t_day3,
    )
    assert res2.covered_notices_marked == 1
    db_conn.commit()

    # Check notice coverage (no fuzzy row dedupe), unitemized gap classification, and our_bug = 0
    audit_day3 = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert audit_day3.our_bug_count == 0

    with portal_conn.cursor() as pcur:
        pcur.execute(
            """
            SELECT version_id, covered_by_report_id, raised_cents, spent_cents, cash_on_hand_cents,
                   reconciliation_status, reconciliation_gap_cents, reconciliation_gap_class
            FROM v_current_reports
            ORDER BY version_id;
            """
        )
        curr_day3 = {r["version_id"]: r for r in pcur.fetchall()}
        assert curr_day3[rv_notice.version_id]["covered_by_report_id"] == lr_periodic.logical_report_id
        periodic_view = curr_day3[rv_periodic.version_id]
        assert periodic_view["raised_cents"] == 21000
        assert periodic_view["spent_cents"] == 4000
        assert periodic_view["cash_on_hand_cents"] == 17000
        assert periodic_view["reconciliation_status"] == "classified_gap"
        assert periodic_view["reconciliation_gap_class"] == "unitemized"
        assert periodic_view["reconciliation_gap_cents"] == 6000

        # Notice's own line remains untouched (zero fuzzy row deletion/merging)
        pcur.execute(
            "SELECT count(*)::int AS cnt FROM v_allowlisted_lines WHERE version_id = %s;",
            (rv_notice.version_id,),
        )
        assert pcur.fetchone()["cnt"] == 1

    # Day 7: Full-replacement amendment F-9001-A1 with regenerated agency_item_ids
    lr_amd = make_logical_report(
        logical_id="F-9001-A1",
        filer_id="91001",
        report_family="pre_primary",
        agency_report_type_id="51",
        agency_report_type_desc="Pre-primary Report",
        is_fast_notice=False,
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
    )
    rv_amd = make_report_version(
        filing_id="F-9001-A1",
        logical_id="F-9001-A1",
        previous_filing_id="F-9001",
        version_status="full_replacement",
        amendment_reason="Donor A check adjusted from $100 to $75",
        agency_filed_at=datetime(2026, 4, 7, 11, 0, tzinfo=timezone.utc),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=0,
        raised_cents=18500,
        spent_cents=4000,
        cash_on_hand_cents=14500,
        unitemized_raised_cents=6000,
        agency_itemized_raised_cents=12500,
        agency_itemized_spent_cents=4000,
    )
    lines_amd = [
        make_line(
            filing_id="F-9001-A1",
            item_id="REGEN-901",
            tx_date=date(2026, 3, 25),
            amount_cents=7500,
            participant_name="Donor A",
            city="Cambridge",
            state="MA",
            zip_code="02139",
        ),
        make_line(
            filing_id="F-9001-A1",
            item_id="REGEN-902",
            tx_date=date(2026, 3, 28),
            amount_cents=5000,
            participant_name="Donor B",
            city="Somerville",
            state="MA",
            zip_code="02144",
        ),
        make_line(
            filing_id="F-9001-A1",
            item_id="REGEN-903",
            schedule="expenditures",
            tx_code="301",
            tx_date=date(2026, 3, 29),
            amount_cents=4000,
            direction="out",
            participant_role="payee",
            entity_kind="organization",
            participant_name="Civic Print Shop",
            city="Boston",
            state="MA",
            zip_code="02108",
        ),
    ]

    res3 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[committee],
            logical_reports=[lr_amd],
            versions=[rv_amd],
            lines=lines_amd,
        ),
        tier="verified",
        observed_at=t_day7,
    )
    assert res3.unresolved_count == 0
    db_conn.commit()

    audit_day7 = verify_reconciliation_invariants(db_conn, source_system="ma_ocpf")
    assert audit_day7.our_bug_count == 0

    with portal_conn.cursor() as pcur:
        # Current view shows F-9001-A1 ($185 raised, $145 COH) and NOT superseded F-9001
        pcur.execute(
            "SELECT version_id, version_status, raised_cents, cash_on_hand_cents FROM v_current_reports WHERE NOT is_fast_notice;"
        )
        curr_periodic = pcur.fetchall()
        assert len(curr_periodic) == 1
        assert curr_periodic[0]["version_id"] == rv_amd.version_id
        assert curr_periodic[0]["version_status"] == "full_replacement"
        assert curr_periodic[0]["raised_cents"] == 18500
        assert curr_periodic[0]["cash_on_hand_cents"] == 14500

        # History view has superseded_at updated on F-9001
        pcur.execute(
            "SELECT version_id, superseded_at, logical_report_id FROM v_report_versions_history WHERE version_id = %s;",
            (rv_periodic.version_id,),
        )
        orig_hist = pcur.fetchone()
        assert orig_hist["superseded_at"] == t_day7
        assert orig_hist["logical_report_id"] == lr_periodic.logical_report_id

        # Regenerated IDs preserve deterministic row_fingerprint for unchanged rows (Donor B + Print Shop)
        pcur.execute(
            "SELECT agency_item_id, row_fingerprint FROM v_allowlisted_lines_all WHERE version_id = %s;",
            (rv_periodic.version_id,),
        )
        orig_fps = {r["agency_item_id"]: r["row_fingerprint"] for r in pcur.fetchall()}
        pcur.execute(
            "SELECT agency_item_id, row_fingerprint FROM v_allowlisted_lines_all WHERE version_id = %s;",
            (rv_amd.version_id,),
        )
        amd_fps = {r["agency_item_id"]: r["row_fingerprint"] for r in pcur.fetchall()}
        assert orig_fps["ORIG-B"] == amd_fps["REGEN-902"]
        assert orig_fps["ORIG-E1"] == amd_fps["REGEN-903"]
        assert orig_fps["ORIG-A"] != amd_fps["REGEN-901"]

        # Historical as_of Day 4 reproduces Day 3 report & line totals ($210 raised, $100 Donor A)
        pcur.execute(
            "SELECT version_id, raised_cents, spent_cents, cash_on_hand_cents FROM v_reports_as_of(%s) WHERE NOT is_fast_notice;",
            (t_day4,),
        )
        as_of_reports = pcur.fetchall()
        assert len(as_of_reports) == 1
        assert as_of_reports[0]["version_id"] == rv_periodic.version_id
        assert as_of_reports[0]["raised_cents"] == 21000
        assert as_of_reports[0]["cash_on_hand_cents"] == 17000

        pcur.execute(
            "SELECT participant_name, amount_cents FROM v_lines_as_of(%s) WHERE version_id = %s ORDER BY participant_name;",
            (t_day4, rv_periodic.version_id),
        )
        as_of_lines = pcur.fetchall()
        assert [(r["participant_name"], r["amount_cents"]) for r in as_of_lines] == [
            ("Civic Print Shop", 4000),
            ("Donor A", 10000),
            ("Donor B", 5000),
        ]


def test_case_b_unresolved_lineage_withholding_and_per_file_quarantine(
    db_conn, portal_conn
) -> None:
    """
    Worked Example Case B:
      1. Two overlapping non-notice filings without supersession link withhold headline totals
         (totals_withheld = True, totals masked to NULL) and suppress reporter email alerts
         while keeping both official_url links visible.
      2. Per-file quarantine on 'expenditures' holds only 'expenditures' while 'receipts'
         and cover sheets publish under a new release_id and v_quarantine_status exposes the banner.
    """
    c_ambig = make_committee(filer_id="92001", name="Ambiguous Metro PAC", committee_type="pac")
    t1 = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 5, 2, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 5, 3, 10, 0, tzinfo=timezone.utc)

    # First overlapping Q1 filing (baseline verified release_1 at t1)
    lr_a = make_logical_report(
        logical_id="Y-Q1-A",
        filer_id="92001",
        report_family="pre_primary",
        period_start=date(2026, 1, 1),
        period_end=date(2026, 3, 31),
    )
    rv_a = make_report_version(
        filing_id="Y-101",
        logical_id="Y-Q1-A",
        raised_cents=50000,
        spent_cents=10000,
        cash_on_hand_cents=40000,
    )
    lines_a = [
        make_line(filing_id="Y-101", item_id="YA1", schedule="receipts", amount_cents=50000),
        make_line(
            filing_id="Y-101",
            item_id="YA2",
            schedule="expenditures",
            tx_code="301",
            amount_cents=10000,
            direction="out",
            participant_role="payee",
        ),
    ]
    res1 = ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c_ambig], logical_reports=[lr_a], versions=[rv_a], lines=lines_a),
        tier="verified",
        observed_at=t1,
    )

    # Second overlapping Q1 filing without previous_agency_filing_id -> marks both unresolved
    lr_b = make_logical_report(
        logical_id="Y-Q1-B",
        filer_id="92001",
        report_family="pre_primary",
        period_start=date(2026, 2, 1),
        period_end=date(2026, 3, 31),
    )
    rv_b = make_report_version(
        filing_id="Y-102",
        logical_id="Y-Q1-B",
        raised_cents=80000,
        spent_cents=15000,
        cash_on_hand_cents=65000,
    )
    lines_b = [
        make_line(filing_id="Y-102", item_id="YB1", schedule="receipts", amount_cents=80000),
        make_line(
            filing_id="Y-102",
            item_id="YB2",
            schedule="expenditures",
            tx_code="301",
            amount_cents=15000,
            direction="out",
            participant_role="payee",
        ),
    ]
    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c_ambig], logical_reports=[lr_b], versions=[rv_b], lines=lines_b),
        tier="verified",
        observed_at=t2,
    )
    assert res2.unresolved_count == 1
    db_conn.commit()

    with portal_conn.cursor() as pcur:
        pcur.execute(
            """
            SELECT version_id, version_status, totals_withheld, withheld_reason,
                   raised_cents, spent_cents, cash_on_hand_cents, loans_cents, debts_cents,
                   official_url
            FROM v_current_reports
            WHERE committee_ns_id = %s
            ORDER BY version_id;
            """,
            (c_ambig.committee_ns_id,),
        )
        unres_rows = pcur.fetchall()
        assert len(unres_rows) == 2
        for row in unres_rows:
            assert row["version_status"] == "unresolved"
            assert row["totals_withheld"] is True
            assert row["withheld_reason"] is not None
            assert row["raised_cents"] is None
            assert row["spent_cents"] is None
            assert row["cash_on_hand_cents"] is None
            assert row["loans_cents"] is None
            assert row["debts_cents"] is None
            assert row["official_url"].startswith("https://www.ocpf.us/Reports/DisplayReport")

        pcur.execute(
            """
            SELECT totals_withheld, raised_cents, spent_cents, cash_on_hand_cents
            FROM v_committee_profiles
            WHERE committee_ns_id = %s;
            """,
            (c_ambig.committee_ns_id,),
        )
        prof = pcur.fetchone()
        assert prof["totals_withheld"] is True
        assert prof["raised_cents"] is None
        assert prof["spent_cents"] is None
        assert prof["cash_on_hand_cents"] is None

        # Reporter email alerts suppressed for Y-102 while internal alert logged in alert_outbox
        pcur.execute("SELECT count(*)::int AS cnt FROM v_digests_preview WHERE version_id = %s;", (rv_b.version_id,))
        assert pcur.fetchone()["cnt"] == 0

    with db_conn.cursor() as cur:
        cur.execute("SELECT alert_kind FROM alert_outbox WHERE version_id = %s;", (rv_b.version_id,))
        assert cur.fetchone()["alert_kind"] == "unresolved_internal"

    # Part 2: Per-file quarantine on 'expenditures' in release_3
    c_clean = make_committee(filer_id="92002", name="Clean Harbor Committee")
    lr_clean = make_logical_report(
        logical_id="C-201",
        filer_id="92002",
        report_family="pre_election",
        period_start=date(2026, 8, 15),
        period_end=date(2026, 10, 16),
    )
    rv_clean = make_report_version(
        filing_id="C-201",
        logical_id="C-201",
        raised_cents=30000,
        spent_cents=12000,
        cash_on_hand_cents=18000,
    )
    clean_lines = [
        make_line(
            filing_id="C-201",
            item_id="CR1",
            schedule="receipts",
            amount_cents=30000,
            participant_name="Clean Receipt Donor",
        ),
        make_line(
            filing_id="C-201",
            item_id="CE1",
            schedule="expenditures",
            tx_code="301",
            amount_cents=12000,
            direction="out",
            participant_role="payee",
            participant_name="Quarantined Vendor",
        ),
    ]
    res3 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c_clean],
            logical_reports=[lr_clean],
            versions=[rv_clean],
            lines=clean_lines,
        ),
        tier="verified",
        observed_at=t3,
        quarantined_files=[("expenditures", "expenditures", "Header drift: missing Vendor_Code")],
        validated_files=[("reports", None), ("receipts", "receipts")],
    )
    assert res3.status == "partial_quarantine"
    assert res3.release_id > res2.release_id
    db_conn.commit()

    with portal_conn.cursor() as pcur:
        # New release_id published; verified_at preserved from last good release (t2); quarantine count == 1
        pcur.execute("SELECT release_id, verified_at, active_quarantine_count FROM v_portal_status WHERE source_system = 'ma_ocpf';")
        pstatus = pcur.fetchone()
        assert pstatus["release_id"] == res3.release_id
        assert pstatus["verified_at"] == t2
        assert pstatus["active_quarantine_count"] == 1

        # v_quarantine_status exposes the expenditures banner
        pcur.execute("SELECT scope, file_role, schedule, reason, last_good_verified_at FROM v_quarantine_status;")
        qrows = pcur.fetchall()
        assert len(qrows) == 1
        assert qrows[0]["scope"] == "file"
        assert qrows[0]["file_role"] == "expenditures"
        assert qrows[0]["schedule"] == "expenditures"
        assert "Vendor_Code" in qrows[0]["reason"]
        assert qrows[0]["last_good_verified_at"] == t2

        # Cover sheet for C-201 publishes cleanly (pending_verification, never our_bug)
        pcur.execute(
            "SELECT raised_cents, spent_cents, reconciliation_status, reconciliation_gap_class FROM v_current_reports WHERE version_id = %s;",
            (rv_clean.version_id,),
        )
        cov = pcur.fetchone()
        assert cov["raised_cents"] == 30000
        assert cov["spent_cents"] == 12000
        assert cov["reconciliation_status"] == "pending_verification"
        assert cov["reconciliation_gap_class"] is None

        # Receipts publish while ALL expenditures lines are withheld across views
        pcur.execute(
            "SELECT schedule, agency_item_id FROM v_allowlisted_lines WHERE version_id = %s;",
            (rv_clean.version_id,),
        )
        assert [(r["schedule"], r["agency_item_id"]) for r in pcur.fetchall()] == [("receipts", "CR1")]

        pcur.execute("SELECT count(*)::int AS cnt FROM v_allowlisted_lines WHERE schedule = 'expenditures';")
        assert pcur.fetchone()["cnt"] == 0


def test_case_c_privacy_allowlist_suppression_rollback_and_correction_alert(
    db_conn, portal_conn, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    Worked Example Case C:
      1. Sentinel street address "742 Evergreen Terrace Apt 4B" inserted into both
         committees.raw_street_address and reported_lines.raw_street_address NEVER appears
         in any v_* view, v_reports_as_of, v_lines_as_of, or preview-digest output.
      2. Statutory suppression hides records in BOTH current views and historical as_of queries
         AND survives rollback_release; tombstone_audit_log is immutable; correction workflow
         emits 'correction' alert surfaced in preview-digest and v_corrections_log.
      3. odp_portal_ro is denied direct SELECT on committees, reported_lines, and source_evidence.
    """
    sentinel = "742 Evergreen Terrace Apt 4B"
    t1 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 6, 5, 12, 0, tzinfo=timezone.utc)

    c_safe = make_committee(
        filer_id="93001",
        name="Springfield Civic Committee",
        city="Springfield",
        state="MA",
        zip_code="01103",
        raw_street_address=sentinel,
        organization_date=date(2026, 11, 20),
    )
    c_target = make_committee(
        filer_id="93002",
        name="Protected Witness Committee",
        city="Worcester",
        state="MA",
        zip_code="01608",
        raw_street_address=sentinel,
    )

    lr_safe = make_logical_report(logical_id="S-1", filer_id="93001")
    rv_safe = make_report_version(
        filing_id="S-101",
        logical_id="S-1",
        raised_cents=25000,
        spent_cents=10000,
        cash_on_hand_cents=15000,
    )
    lines_safe = [
        make_line(
            filing_id="S-101",
            item_id="SL1",
            amount_cents=25000,
            participant_name="Homer Donor",
            city="Springfield",
            state="MA",
            zip_code="01103",
            raw_street_address=sentinel,
        ),
        make_line(
            filing_id="S-101",
            item_id="SL2",
            schedule="ie_misc",
            tx_code="315",
            amount_cents=10000,
            direction="out",
            participant_role="payee",
            entity_kind="organization",
            participant_name="Media Vendor",
            city="Springfield",
            state="MA",
            zip_code="01103",
            raw_street_address=sentinel,
            targeted_candidate_ns_id="ma_ocpf:filer:99999",
            targeted_candidate_name="Pat Candidate",
            is_supported=True,
        ),
    ]

    lr_target = make_logical_report(logical_id="T-1", filer_id="93002")
    rv_target = make_report_version(
        filing_id="T-101",
        logical_id="T-1",
        raised_cents=10000,
        cash_on_hand_cents=10000,
    )
    line_target = make_line(
        filing_id="T-101",
        item_id="TL1",
        amount_cents=10000,
        participant_name="ACP Enrollee",
        city="Worcester",
        state="MA",
        zip_code="01608",
        raw_street_address=sentinel,
    )

    res1 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c_safe, c_target],
            logical_reports=[lr_safe, lr_target],
            versions=[rv_safe, rv_target],
            lines=[*lines_safe, line_target],
        ),
        tier="verified",
        observed_at=t1,
    )

    # Release 2: Erroneous amendment S-102 superseding S-101 (to be rolled back)
    lr_safe_amd = make_logical_report(logical_id="S-1", filer_id="93001")
    rv_safe_amd = make_report_version(
        filing_id="S-102",
        logical_id="S-1",
        previous_filing_id="S-101",
        version_status="full_replacement",
        raised_cents=999999,
        spent_cents=10000,
        cash_on_hand_cents=989999,
    )
    line_safe_amd = make_line(
        filing_id="S-102",
        item_id="SL-AMD1",
        amount_cents=999999,
        participant_name="Homer Donor",
        city="Springfield",
        state="MA",
        zip_code="01103",
        raw_street_address=sentinel,
    )
    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c_safe],
            logical_reports=[lr_safe_amd],
            versions=[rv_safe_amd],
            lines=[line_safe_amd],
        ),
        tier="verified",
        observed_at=t2,
    )

    # Run detectors so v_targeted_ies / v_new_committees / alert_outbox are populated too
    run_all_detectors(db_conn, source_system="ma_ocpf", as_of=t2)
    db_conn.commit()

    # 1. Verify odp_portal_ro is denied direct SELECT on base PII/evidence tables
    with portal_conn.cursor() as pcur:
        for restricted_table in ("committees", "reported_lines", "source_evidence"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                pcur.execute(f"SELECT * FROM {restricted_table} LIMIT 1;")

        # 2. Verify sentinel street address NEVER appears in ANY v_* view or as_of function
        for view_name in ALL_PORTAL_VIEWS:
            pcur.execute(f"SELECT * FROM {view_name};")
            cols = [d.name for d in pcur.description or []]
            assert "raw_street_address" not in cols, f"{view_name} exposed raw_street_address column!"
            rows = pcur.fetchall()
            assert sentinel not in repr(rows), f"Sentinel street address leaked in {view_name}!"

        pcur.execute("SELECT * FROM v_reports_as_of(%s);", (t2,))
        assert "raw_street_address" not in [d.name for d in pcur.description or []]
        assert sentinel not in repr(pcur.fetchall())

        pcur.execute("SELECT * FROM v_lines_as_of(%s);", (t2,))
        assert "raw_street_address" not in [d.name for d in pcur.description or []]
        line_rows = pcur.fetchall()
        assert sentinel not in repr(line_rows)
        assert any(r["city"] == "Springfield" and r["zip_code"] == "01103" for r in line_rows)

    # Also verify preview-digest CLI output contains zero sentinel street addresses
    monkeypatch.setenv("DATABASE_ADMIN_URL", TEST_ADMIN_URL)
    monkeypatch.setenv("DATABASE_PORTAL_URL", TEST_PORTAL_URL)
    assert cli_main(["preview-digest", "--format", "text", "--no-mark-previewed"]) == 0
    text_out = capsys.readouterr().out
    assert sentinel not in text_out

    assert cli_main(["preview-digest", "--format", "html", "--no-mark-previewed"]) == 0
    html_out = capsys.readouterr().out
    assert sentinel not in html_out

    # 3. Apply statutory suppressions on c_target (committee) and SL-AMD1/SL1 (participant_mention)
    sup_comm = suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="committee",
        target_id=c_target.committee_ns_id,
        reason_code="acp_address_confidentiality",
        statutory_basis="MGL c. 9A / statutory order",
        created_by="editorial-ops",
    )
    assert sup_comm.suppressed_alerts_count >= 1
    assert len(sup_comm.tombstone_ids) >= 1

    # Also test line suppression on SL2
    suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="line",
        target_id=line_suppression_target_id(rv_safe.version_id, "ie_misc", "SL2"),
        reason_code="statutory_redaction",
        statutory_basis="MGL c. 55",
        created_by="editorial-ops",
    )

    # Suppress participant_mention for ACP Enrollee
    suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="participant_mention",
        target_id=participant_mention_key("ACP Enrollee", "Worcester", "MA", "01608"),
        reason_code="acp_address_confidentiality",
        statutory_basis="MGL c. 9A",
        created_by="editorial-ops",
    )
    db_conn.commit()

    with portal_conn.cursor() as pcur:
        # Suppressed committee hidden in BOTH current views AND historical as_of(t1)
        pcur.execute("SELECT committee_ns_id FROM v_current_reports;")
        assert [r["committee_ns_id"] for r in pcur.fetchall()] == [c_safe.committee_ns_id]

        pcur.execute("SELECT committee_ns_id FROM v_reports_as_of(%s);", (t1,))
        assert [r["committee_ns_id"] for r in pcur.fetchall()] == [c_safe.committee_ns_id]

        # Suppressed line SL2 and suppressed committee's line TL1 hidden in v_lines_as_of(t1)
        pcur.execute("SELECT agency_item_id FROM v_lines_as_of(%s);", (t1,))
        assert [r["agency_item_id"] for r in pcur.fetchall()] == ["SL1"]

        # Suppressed committee hidden from digests preview
        pcur.execute(
            "SELECT count(*)::int AS cnt FROM v_digests_preview WHERE committee_ns_id = %s;",
            (c_target.committee_ns_id,),
        )
        assert pcur.fetchone()["cnt"] == 0

    # 4. Roll back erroneous Release 2 + log correction & emit 'correction' alert
    rb = rollback_release(
        db_conn,
        release_id=res2.release_id,
        reason="Mapping error inflated S-102 receipt to $9,999.99",
    )
    assert rb["watermarks_updated"] == 1
    assert rb["versions_rolled_back"] == 1
    assert rb["reverted_supersessions"] == 1

    with db_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO corrections_log (
              severity, affected_scope, summary, root_cause, resolution, status
            )
            VALUES (
              'material_retraction',
              'Release #2 / S-102',
              'Rolled back inflated receipt figure ($9,999.99 -> $250.00) for Springfield Civic Committee.',
              'Field-mapping error in staging batch',
              'Rolled back release watermark and reverted S-101 as active tip.',
              'corrected'
            )
            RETURNING correction_id;
            """
        )
        corr_id = int(cur.fetchone()["correction_id"])

    corr_alert_id = enqueue_alert(
        db_conn,
        source_system="ma_ocpf",
        agency_filing_id=f"correction:{corr_id}",
        agency_amendment_id="",
        content_hash=f"corr-{corr_id}-hash",
        alert_kind="correction",
        committee_ns_id=c_safe.committee_ns_id,
        version_id=rv_safe.version_id,
        subject=f"Correction Notice #{corr_id}: Springfield Civic Committee (S-102 rolled back)",
        body_text=(
            "Correction (as reported by the filer): Erroneous release #2 for S-102 was rolled back; "
            "S-101 ($250.00 raised) restored. See /corrections."
        ),
        body_html=(
            "<p><strong>Correction (as reported by the filer):</strong> Erroneous release #2 for "
            "S-102 was rolled back; S-101 ($250.00 raised) restored.</p>"
        ),
    )
    assert corr_alert_id is not None

    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE corrections_log SET related_alert_id = %s WHERE correction_id = %s;",
            (corr_alert_id, corr_id),
        )
    db_conn.commit()

    with portal_conn.cursor() as pcur:
        # After rollback: S-101 is active again, while c_target and SL2 suppressions SURVIVE!
        pcur.execute("SELECT version_id, raised_cents FROM v_current_reports;")
        curr_after_rb = pcur.fetchall()
        assert [(r["version_id"], r["raised_cents"]) for r in curr_after_rb] == [
            (rv_safe.version_id, 25000)
        ]

        pcur.execute("SELECT agency_item_id FROM v_allowlisted_lines;")
        assert [r["agency_item_id"] for r in pcur.fetchall()] == ["SL1"]

        pcur.execute("SELECT committee_ns_id FROM v_reports_as_of(%s);", (t1,))
        assert [r["committee_ns_id"] for r in pcur.fetchall()] == [c_safe.committee_ns_id]

        # Correction log and 'correction' alert are visible to portal / digests
        pcur.execute("SELECT correction_id, related_alert_id, status FROM v_corrections_log;")
        clogs = pcur.fetchall()
        assert len(clogs) == 1
        assert clogs[0]["correction_id"] == corr_id
        assert clogs[0]["related_alert_id"] == corr_alert_id
        assert clogs[0]["status"] == "corrected"

        pcur.execute(
            "SELECT alert_kind, subject FROM v_digests_preview WHERE alert_id = %s;",
            (corr_alert_id,),
        )
        calert = pcur.fetchone()
        assert calert["alert_kind"] == "correction"
        assert "Correction Notice" in calert["subject"]


def test_cli_blackbox_roundtrip(
    db_conn, portal_conn, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """
    CLI Black-Box Roundtrip against open_disclosure_portal_test (DATABASE_ADMIN_URL override):
      - verify-reconciliation
      - add-suppression
      - rollback-release
      - preview-digest --format json/html/text
    """
    monkeypatch.setenv("DATABASE_ADMIN_URL", TEST_ADMIN_URL)
    monkeypatch.setenv("DATABASE_PORTAL_URL", TEST_PORTAL_URL)

    c1 = make_committee(
        filer_id="94001",
        name="CLI Alpha Committee",
        city="Boston",
        state="MA",
        zip_code="02108",
        raw_street_address="742 Evergreen Terrace Apt 4B",
    )
    c2 = make_committee(
        filer_id="94002",
        name="CLI Beta Committee",
        city="Lowell",
        state="MA",
        zip_code="01852",
        raw_street_address="742 Evergreen Terrace Apt 4B",
    )

    t1 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 7, 2, 12, 0, tzinfo=timezone.utc)

    # Release 1: baseline filings for c1 and c2
    lr1 = make_logical_report(logical_id="CLI-L1", filer_id="94001")
    rv1 = make_report_version(
        filing_id="CLI-F1",
        logical_id="CLI-L1",
        raised_cents=20000,
        cash_on_hand_cents=20000,
    )
    ln1 = make_line(
        filing_id="CLI-F1",
        item_id="CI1",
        amount_cents=20000,
        participant_name="CLI Donor One",
        raw_street_address="742 Evergreen Terrace Apt 4B",
    )

    lr2 = make_logical_report(logical_id="CLI-L2", filer_id="94002")
    rv2 = make_report_version(
        filing_id="CLI-F2",
        logical_id="CLI-L2",
        raised_cents=15000,
        cash_on_hand_cents=15000,
    )
    ln2 = make_line(
        filing_id="CLI-F2",
        item_id="CI2",
        amount_cents=15000,
        participant_name="CLI Donor Two",
        raw_street_address="742 Evergreen Terrace Apt 4B",
    )

    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c1, c2],
            logical_reports=[lr1, lr2],
            versions=[rv1, rv2],
            lines=[ln1, ln2],
        ),
        tier="verified",
        observed_at=t1,
    )

    # Release 2: amendment for c1 (to be rolled back via CLI)
    lr1_amd = make_logical_report(logical_id="CLI-L1", filer_id="94001")
    rv1_amd = make_report_version(
        filing_id="CLI-F1-AMD",
        logical_id="CLI-L1",
        previous_filing_id="CLI-F1",
        version_status="full_replacement",
        raised_cents=35000,
        cash_on_hand_cents=35000,
    )
    ln1_amd = make_line(
        filing_id="CLI-F1-AMD",
        item_id="CI1-AMD",
        amount_cents=35000,
        participant_name="CLI Donor One",
        raw_street_address="742 Evergreen Terrace Apt 4B",
    )
    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c1],
            logical_reports=[lr1_amd],
            versions=[rv1_amd],
            lines=[ln1_amd],
        ),
        tier="verified",
        observed_at=t2,
    )
    db_conn.commit()

    # 1. verify-reconciliation
    rc_ver = cli_main(["verify-reconciliation", "--source", "ma_ocpf"])
    assert rc_ver == 0
    ver_payload = json.loads(capsys.readouterr().out)
    assert ver_payload["our_bug_count"] == 0
    assert ver_payload["total_active_versions"] == 2

    # 2. add-suppression (suppress c2 via CLI)
    rc_sup = cli_main(
        [
            "add-suppression",
            "--source",
            "ma_ocpf",
            "--target-type",
            "committee",
            "--target-id",
            c2.committee_ns_id,
            "--reason-code",
            "statutory_redaction",
            "--statutory-basis",
            "MGL c. 55",
            "--created-by",
            "cli-tester",
        ]
    )
    assert rc_sup == 0
    sup_payload = json.loads(capsys.readouterr().out)
    assert sup_payload["target_id"] == c2.committee_ns_id
    assert len(sup_payload["tombstone_ids"]) >= 1

    with portal_conn.cursor() as pcur:
        pcur.execute("SELECT committee_ns_id FROM v_current_reports;")
        assert [r["committee_ns_id"] for r in pcur.fetchall()] == [c1.committee_ns_id]

    # 3. rollback-release (roll back Release 2 via CLI; c2 suppression must survive)
    rc_rb = cli_main(
        [
            "rollback-release",
            "--release-id",
            str(res2.release_id),
            "--reason",
            "CLI rollback acceptance check",
        ]
    )
    assert rc_rb == 0
    rb_payload = json.loads(capsys.readouterr().out)
    assert rb_payload["release_id"] == res2.release_id
    assert rb_payload["watermarks_updated"] == 1
    assert rb_payload["versions_rolled_back"] == 1
    assert rb_payload["reverted_supersessions"] == 1

    with portal_conn.cursor() as pcur:
        pcur.execute("SELECT version_id, raised_cents FROM v_current_reports;")
        curr_rows = pcur.fetchall()
        assert [(r["version_id"], r["raised_cents"]) for r in curr_rows] == [
            (rv1.version_id, 20000)
        ]

    # 4. preview-digest --format json / html / text
    rc_json = cli_main(["preview-digest", "--source", "ma_ocpf", "--format", "json"])
    assert rc_json == 0
    json_out = capsys.readouterr().out
    digest_items = json.loads(json_out)
    assert isinstance(digest_items, list)
    assert len(digest_items) >= 1
    assert all(item["committee_ns_id"] != c2.committee_ns_id for item in digest_items)
    assert "742 Evergreen Terrace Apt 4B" not in json_out

    rc_html = cli_main(["preview-digest", "--source", "ma_ocpf", "--format", "html"])
    assert rc_html == 0
    html_out = capsys.readouterr().out
    assert "<html>" in html_out
    assert "as reported by the filer" in html_out.lower()
    assert "742 Evergreen Terrace Apt 4B" not in html_out

    rc_text = cli_main(["preview-digest", "--source", "ma_ocpf", "--format", "text"])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert "as reported by the filer" in text_out.lower()
    assert "CLI Alpha Committee" in text_out
    assert "742 Evergreen Terrace Apt 4B" not in text_out

"""Tests for per-file & per-filing quarantine, auto-resolution, and alert deduplication."""

from __future__ import annotations

from datetime import date, datetime, timezone

from odp.digests import enqueue_alert
from odp.ingestion import ingest_parsed_batch, quarantine_filing
from tests.conftest import (
    make_batch,
    make_committee,
    make_line,
    make_logical_report,
    make_report_version,
)


def test_per_file_quarantine_holds_broken_schedule_and_keeps_others_live(db_conn) -> None:
    """
    A schema failure on 'expenditures' quarantines only 'expenditures', sets cover sheets
    to pending_verification with gap_class=NULL, keeps receipts & cover sheets live,
    preserves last_good verified_at, and auto-resolves on the next clean validation.
    """
    c = make_committee(filer_id="55001", name="Beacon Hill Committee")
    t1 = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)

    # Release 1: clean initial baseline (sets last good verified_at = t1)
    lr0 = make_logical_report(
        logical_id="base-1",
        filer_id="55001",
        report_family="pre_primary",
        period_start=date(2026, 6, 1),
        period_end=date(2026, 8, 14),
    )
    rv0 = make_report_version(
        filing_id="100",
        logical_id="base-1",
        raised_cents=10000,
        spent_cents=0,
        cash_on_hand_cents=10000,
    )
    l0 = make_line(filing_id="100", item_id="B1", amount_cents=10000)
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c], logical_reports=[lr0], versions=[rv0], lines=[l0]),
        tier="verified",
        observed_at=t1,
    )

    # Release 2: expenditures file fails schema validation while cover sheet & receipts succeed
    lr1 = make_logical_report(logical_id="rep-200", filer_id="55001")
    rv1 = make_report_version(
        filing_id="200",
        logical_id="rep-200",
        raised_cents=25000,
        spent_cents=12000,
        cash_on_hand_cents=13000,
    )
    receipt_line = make_line(filing_id="200", item_id="R1", schedule="receipts", amount_cents=25000)
    # Even if an expenditures line were present in memory, quarantine blocks it
    exp_line = make_line(
        filing_id="200",
        item_id="E1",
        schedule="expenditures",
        tx_code="301",
        amount_cents=12000,
        direction="out",
        participant_role="payee",
    )

    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c],
            logical_reports=[lr1],
            versions=[rv1],
            lines=[receipt_line, exp_line],
        ),
        tier="verified",
        observed_at=t2,
        quarantined_files=[("expenditures", "expenditures", "Missing required column Check_Number")],
        validated_files=[("reports", None), ("receipts", "receipts")],
    )
    assert res2.status == "partial_quarantine"
    assert res2.quarantined_files == ["expenditures:expenditures"]

    with db_conn.cursor() as cur:
        cur.execute("SELECT * FROM v_portal_status WHERE source_system = 'ma_ocpf';")
        pstatus = cur.fetchone()
        assert pstatus["release_id"] == res2.release_id
        assert pstatus["verified_at"] == t1  # preserved last good verified timestamp!
        assert pstatus["active_quarantine_count"] == 1

        cur.execute("SELECT * FROM v_quarantine_status WHERE source_system = 'ma_ocpf';")
        qrows = cur.fetchall()
        assert len(qrows) == 1
        assert qrows[0]["schedule"] == "expenditures"
        assert qrows[0]["last_good_verified_at"] == t1

        # Cover sheet for 200 is live as pending_verification with gap_class IS NULL (never our_bug!)
        cur.execute(
            "SELECT reconciliation_status, reconciliation_gap_class FROM v_current_reports WHERE version_id = %s;",
            (rv1.version_id,),
        )
        rv_row = cur.fetchone()
        assert rv_row["reconciliation_status"] == "pending_verification"
        assert rv_row["reconciliation_gap_class"] is None

        # Receipts stay live in v_allowlisted_lines while expenditures are withheld
        cur.execute(
            "SELECT schedule, agency_item_id FROM v_allowlisted_lines WHERE version_id = %s;",
            (rv1.version_id,),
        )
        line_rows = cur.fetchall()
        assert [(r["schedule"], r["agency_item_id"]) for r in line_rows] == [("receipts", "R1")]

    # Release 3: expenditures schema is fixed and validates cleanly -> auto-resolves quarantine!
    res3 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c],
            logical_reports=[lr1],
            versions=[rv1],
            lines=[receipt_line, exp_line],
        ),
        tier="verified",
        observed_at=t3,
        validated_files=[("reports", None), ("receipts", "receipts"), ("expenditures", "expenditures")],
    )
    assert res3.status == "committed"
    assert res3.resolved_quarantines == 1

    with db_conn.cursor() as cur:
        cur.execute("SELECT active_quarantine_count, verified_at FROM v_portal_status WHERE source_system = 'ma_ocpf';")
        pstatus3 = cur.fetchone()
        assert pstatus3["active_quarantine_count"] == 0
        assert pstatus3["verified_at"] == t3

        cur.execute(
            "SELECT reconciliation_status, reconciliation_gap_class FROM v_current_reports WHERE version_id = %s;",
            (rv1.version_id,),
        )
        rv3 = cur.fetchone()
        assert rv3["reconciliation_status"] == "matched"
        assert rv3["reconciliation_gap_class"] == "none"

        cur.execute(
            "SELECT schedule FROM v_allowlisted_lines WHERE version_id = %s ORDER BY schedule;",
            (rv1.version_id,),
        )
        assert [r["schedule"] for r in cur.fetchall()] == ["expenditures", "receipts"]


def test_per_filing_quarantine_and_alert_deduplication(db_conn) -> None:
    """Per-filing quarantine isolates a single bad filing, and alert_outbox deduplicates cleanly."""
    c = make_committee(filer_id="55002", name="Metro PAC", committee_type="pac")
    lr_good = make_logical_report(logical_id="good-1", filer_id="55002")
    rv_good = make_report_version(filing_id="301", logical_id="good-1", raised_cents=10000, cash_on_hand_cents=10000)
    line_good = make_line(filing_id="301", item_id="G1", amount_cents=10000)

    lr_bad = make_logical_report(
        logical_id="bad-1",
        filer_id="55002",
        report_family="year_end",
        period_start=None,
        period_end=None,
    )
    rv_bad = make_report_version(filing_id="302", logical_id="bad-1", raised_cents=99999, cash_on_hand_cents=99999)
    line_bad = make_line(filing_id="302", item_id="B1", amount_cents=500)

    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c],
            logical_reports=[lr_good, lr_bad],
            versions=[rv_good, rv_bad],
            lines=[line_good, line_bad],
        ),
        tier="verified",
        quarantined_filings={"302": "Malformed XML payload on filing 302"},
    )

    with db_conn.cursor() as cur:
        cur.execute("SELECT version_id FROM v_current_reports;")
        assert [r["version_id"] for r in cur.fetchall()] == [rv_good.version_id]

        cur.execute("SELECT version_id FROM v_allowlisted_lines;")
        assert [r["version_id"] for r in cur.fetchall()] == [rv_good.version_id]

        cur.execute(
            "SELECT reconciliation_status, reconciliation_gap_class FROM report_versions WHERE version_id = %s;",
            (rv_bad.version_id,),
        )
        qrow = cur.fetchone()
        assert qrow["reconciliation_status"] == "quarantined"
        assert qrow["reconciliation_gap_class"] is None

    # Test manual quarantine_filing helper on previously live filing 301
    quarantine_filing(
        db_conn,
        source_system="ma_ocpf",
        batch_id=None,
        agency_filing_id="301",
        reason="Post-publish anomaly",
    )
    with db_conn.cursor() as cur:
        cur.execute("SELECT version_id FROM v_current_reports;")
        assert cur.fetchall() == []

    # Test alert deduplication on (agency_filing_id, agency_amendment_id, content_hash)
    first_id = enqueue_alert(
        db_conn,
        source_system="ma_ocpf",
        agency_filing_id="301",
        agency_amendment_id="",
        content_hash="abc123",
        alert_kind="verified_digest",
        committee_ns_id=c.committee_ns_id,
        version_id=rv_good.version_id,
        subject="Test Alert",
        body_text="As reported by the filer",
        body_html="<p>As reported by the filer</p>",
    )
    second_id = enqueue_alert(
        db_conn,
        source_system="ma_ocpf",
        agency_filing_id="301",
        agency_amendment_id="",
        content_hash="abc123",
        alert_kind="verified_digest",
        committee_ns_id=c.committee_ns_id,
        version_id=rv_good.version_id,
        subject="Test Alert",
        body_text="As reported by the filer",
        body_html="<p>As reported by the filer</p>",
    )
    assert first_id is not None
    assert second_id is None

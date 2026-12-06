"""Tests for missing/late filers, new committees, targeted IEs, and neutral zero-PII digests."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from adapters.base import ExpectedFilingRule
from odp.detectors import run_all_detectors, sync_expected_filings
from odp.digests import preview_digests, render_digest_bundle
from odp.ingestion import ingest_parsed_batch
from odp.lineage import upsert_committee
from tests.conftest import (
    make_batch,
    make_committee,
    make_line,
    make_logical_report,
    make_report_version,
)


def test_missing_late_filers_respects_24h_export_lag(db_conn) -> None:
    """Missing/late detector waits 24h after due_at before flagging missing_overdue."""
    c_missing = make_committee(
        filer_id="9001",
        name="Late Committee",
        raw_street_address="111 Private Home Rd",
    )
    c_ontime = make_committee(filer_id="9002", name="Timely Committee")
    upsert_committee(db_conn, c_missing)
    upsert_committee(db_conn, c_ontime)

    due_at = datetime(2026, 10, 26, 23, 59, tzinfo=timezone.utc)
    sync_expected_filings(
        db_conn,
        rules=[
            ExpectedFilingRule(
                source_system="ma_ocpf",
                committee_ns_id=c_missing.committee_ns_id,
                report_family="pre_election",
                filing_year=2026,
                period_start=date(2026, 8, 15),
                period_end=date(2026, 10, 16),
                due_at=due_at,
                export_lag_grace_hours=24,
            ),
            ExpectedFilingRule(
                source_system="ma_ocpf",
                committee_ns_id=c_ontime.committee_ns_id,
                report_family="pre_election",
                filing_year=2026,
                period_start=date(2026, 8, 15),
                period_end=date(2026, 10, 16),
                due_at=due_at,
                export_lag_grace_hours=24,
            ),
        ],
    )

    # Ingest timely report for c_ontime
    lr_on = make_logical_report(logical_id="on-1", filer_id="9002")
    rv_on = make_report_version(
        filing_id="9902",
        logical_id="on-1",
        agency_filed_at=due_at - timedelta(hours=2),
        raised_cents=10000,
        cash_on_hand_cents=10000,
    )
    l_on = make_line(filing_id="9902", item_id="1", amount_cents=10000)
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c_ontime], logical_reports=[lr_on], versions=[rv_on], lines=[l_on]),
        tier="verified",
    )

    # 1. At due_at + 12h (inside 24h export lag grace window): c_missing stays 'upcoming'!
    res_grace = run_all_detectors(
        db_conn,
        source_system="ma_ocpf",
        as_of=due_at + timedelta(hours=12),
    )
    assert res_grace.missing_overdue_count == 0
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT status FROM expected_filings WHERE committee_ns_id = %s;",
            (c_missing.committee_ns_id,),
        )
        assert cur.fetchone()["status"] == "upcoming"
        cur.execute(
            "SELECT status FROM expected_filings WHERE committee_ns_id = %s;",
            (c_ontime.committee_ns_id,),
        )
        assert cur.fetchone()["status"] == "filed_on_time"

    # 2. At due_at + 25h (past 24h export lag grace window): c_missing becomes 'missing_overdue'!
    res_overdue = run_all_detectors(
        db_conn,
        source_system="ma_ocpf",
        as_of=due_at + timedelta(hours=25),
    )
    assert res_overdue.missing_overdue_count == 1
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT expected_id, status FROM expected_filings WHERE committee_ns_id = %s;",
            (c_missing.committee_ns_id,),
        )
        ef_row = cur.fetchone()
        assert ef_row["status"] == "missing_overdue"

        cur.execute(
            "SELECT agency_filing_id, alert_kind FROM alert_outbox WHERE alert_kind = 'missing_late';"
        )
        alert = cur.fetchone()
        assert alert["agency_filing_id"] == f"expected:{ef_row['expected_id']}"


def test_new_committees_targeted_ies_and_neutral_zero_pii_digests(db_conn) -> None:
    """
    New committees, targeted IEs, and dry-run digests include 'as reported by the filer',
    agency URLs, /corrections link, and ZERO residential street addresses.
    """
    ref_day = date(2026, 12, 6)
    c_new = make_committee(
        filer_id="9101",
        name="Fresh Future IEPAC",
        committee_type="iepac",
        city="Worcester",
        state="MA",
        zip_code="01608",
        raw_street_address="777 DO NOT LEAK STREET APT 4B",
        organization_date=date(2026, 11, 25),
    )
    c_old = make_committee(
        filer_id="9102",
        name="Legacy Committee",
        organization_date=date(2024, 1, 1),
    )
    upsert_committee(db_conn, c_old)

    lr_ie = make_logical_report(
        logical_id="ie-1",
        filer_id="9101",
        report_family="ie_misc",
        agency_report_type_id="64",
        agency_report_type_desc="7 Day / 24 Hour IEPAC Report",
        is_fast_notice=True,
    )
    rv_ie = make_report_version(
        filing_id="91001",
        logical_id="ie-1",
        raised_cents=0,
        spent_cents=250000,
        cash_on_hand_cents=None,
    )
    ie_line = make_line(
        filing_id="91001",
        item_id="IE1",
        schedule="ie_misc",
        tx_code="315",
        tx_code_desc="Independent Expenditure",
        tx_date=date(2026, 12, 1),
        amount_cents=250000,
        direction="out",
        participant_role="payee",
        entity_kind="organization",
        participant_name="Bay State Media Group",
        city="Boston",
        state="MA",
        zip_code="02110",
        raw_street_address="888 PRIVATE RESIDENCE AVE",
        purpose_description="Digital outreach ad buy",
        targeted_candidate_ns_id="ma_ocpf:filer:12345",
        targeted_candidate_name="Pat Candidate",
        is_supported=True,
    )

    ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c_new],
            logical_reports=[lr_ie],
            versions=[rv_ie],
            lines=[ie_line],
        ),
        tier="verified",
        observed_at=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
    )

    det_res = run_all_detectors(
        db_conn,
        source_system="ma_ocpf",
        as_of=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
    )
    assert det_res.new_committees_count == 1
    assert det_res.targeted_ies_count == 1
    assert det_res.alerts_created >= 2

    items = preview_digests(db_conn, source_system="ma_ocpf", mark_previewed=True)
    assert any(it.alert_kind == "new_committee" for it in items)
    assert any(it.alert_kind == "targeted_ie" for it in items)
    assert all(it.status == "previewed" for it in items)

    text_digest, html_digest = render_digest_bundle(items)
    combined = f"{text_digest}\n{html_digest}"
    assert "as reported by the filer" in combined.lower()
    assert "https://www.ocpf.us/" in combined
    assert "/corrections" in combined
    assert "777 DO NOT LEAK STREET" not in combined
    assert "888 PRIVATE RESIDENCE AVE" not in combined

    # Check v_new_committees view excludes c_old
    with db_conn.cursor() as cur:
        cur.execute("SELECT committee_ns_id FROM v_new_committees;")
        assert [r["committee_ns_id"] for r in cur.fetchall()] == [c_new.committee_ns_id]

"""Tests for bitemporal as_of travel, backfill anchoring, unresolved withholding, statutory suppressions across all 5 target types, rollback safety, tombstone immutability, and odp_portal_ro isolation."""

from __future__ import annotations

from datetime import date, datetime, timezone

import psycopg
import pytest

from odp.ingestion import ingest_parsed_batch
from odp.lineage import ensure_stub_committee, rollback_release
from odp.models import line_suppression_target_id, participant_mention_key
from odp.suppression import suppress_record
from tests.conftest import (
    make_batch,
    make_committee,
    make_line,
    make_logical_report,
    make_report_version,
)


def test_bitemporal_as_of_and_historical_backfill_anchoring(db_conn) -> None:
    """
    Ingesting amendment 1056204 first, then backfilling prior 1048407 anchors
    1048407.first_seen_at <= 1056204.first_seen_at - 1s and reproduces historical as_of totals.
    """
    committee = make_committee(filer_id="76219", name="Hanover REPTC")
    t_tip = datetime(2026, 12, 5, 13, 0, tzinfo=timezone.utc)

    lr_tip = make_logical_report(logical_id="1056204", filer_id="76219")
    rv_tip = make_report_version(
        filing_id="1056204",
        logical_id="1056204",
        previous_filing_id="1048407",
        version_status="full_replacement",
        agency_filed_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        beginning_balance_cents=360711,
        raised_cents=15000,
        spent_cents=142143,
        cash_on_hand_cents=233568,
    )
    tip_lines = [
        make_line(filing_id="1056204", item_id="T1", amount_cents=15000, direction="in"),
        make_line(
            filing_id="1056204",
            item_id="T2",
            schedule="expenditures",
            tx_code="301",
            amount_cents=142143,
            direction="out",
            participant_role="payee",
        ),
    ]
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[committee], logical_reports=[lr_tip], versions=[rv_tip], lines=tip_lines),
        tier="verified",
        observed_at=t_tip,
    )

    # Backfill superseded original 1048407 AFTER tip was already ingested
    lr_orig = make_logical_report(logical_id="1048407", filer_id="76219")
    rv_orig = make_report_version(
        filing_id="1048407",
        logical_id="1048407",
        agency_filed_at=datetime(2026, 10, 22, 12, 0, tzinfo=timezone.utc),
        beginning_balance_cents=360711,
        raised_cents=15000,
        spent_cents=152143,
        cash_on_hand_cents=223568,
    )
    orig_lines = [
        make_line(filing_id="1048407", item_id="O1", amount_cents=15000, direction="in"),
        make_line(
            filing_id="1048407",
            item_id="O2",
            schedule="expenditures",
            tx_code="301",
            amount_cents=152143,
            direction="out",
            participant_role="payee",
        ),
    ]
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[committee], logical_reports=[lr_orig], versions=[rv_orig], lines=orig_lines),
        tier="verified",
        observed_at=datetime(2026, 12, 6, 1, 0, tzinfo=timezone.utc),
    )

    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT first_seen_at, superseded_at, logical_report_id FROM report_versions WHERE version_id = 'ma_ocpf:report:1048407';"
        )
        orig_row = cur.fetchone()
        assert orig_row["logical_report_id"] == "ma_ocpf:logical:1056204"
        assert orig_row["superseded_at"] == t_tip
        assert orig_row["first_seen_at"] <= datetime(2026, 12, 5, 12, 59, 59, tzinfo=timezone.utc)

        # Query as_of prior to tip: returns 1048407 ($1,521.43 spent)
        as_of_hist = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        cur.execute("SELECT version_id, spent_cents FROM v_reports_as_of(%s);", (as_of_hist,))
        hist_rows = cur.fetchall()
        assert len(hist_rows) == 1
        assert hist_rows[0]["version_id"] == "ma_ocpf:report:1048407"
        assert hist_rows[0]["spent_cents"] == 152143

        # Query current: returns 1056204 ($1,421.43 spent)
        cur.execute("SELECT version_id, spent_cents FROM v_current_reports;")
        curr_rows = cur.fetchall()
        assert len(curr_rows) == 1
        assert curr_rows[0]["version_id"] == "ma_ocpf:report:1056204"
        assert curr_rows[0]["spent_cents"] == 142143


def test_unresolved_lineage_withholds_totals_and_blocks_reporter_digest(db_conn) -> None:
    """Two unlinked reports for overlapping period mark both unresolved and mask totals to NULL."""
    committee = make_committee(filer_id="88001", name="Ambiguous PAC", committee_type="pac")
    t1 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)

    lr1 = make_logical_report(
        logical_id="88001-a",
        filer_id="88001",
        report_family="pre_election",
        period_start=date(2026, 8, 1),
        period_end=date(2026, 9, 30),
    )
    rv1 = make_report_version(
        filing_id="50001",
        logical_id="88001-a",
        raised_cents=50000,
        spent_cents=10000,
        cash_on_hand_cents=40000,
    )
    l1 = make_line(filing_id="50001", item_id="1", amount_cents=50000)

    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[committee], logical_reports=[lr1], versions=[rv1], lines=[l1]),
        tier="verified",
        observed_at=t1,
    )

    # Second unlinked report for the same period (no previous_filing_id)
    lr2 = make_logical_report(
        logical_id="88001-b",
        filer_id="88001",
        report_family="pre_election",
        period_start=date(2026, 8, 15),
        period_end=date(2026, 9, 30),
    )
    rv2 = make_report_version(
        filing_id="50002",
        logical_id="88001-b",
        raised_cents=65000,
        spent_cents=12000,
        cash_on_hand_cents=53000,
    )
    l2 = make_line(filing_id="50002", item_id="2", amount_cents=65000)

    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(committees=[committee], logical_reports=[lr2], versions=[rv2], lines=[l2]),
        tier="verified",
        observed_at=t2,
    )
    assert res2.unresolved_count == 1

    with db_conn.cursor() as cur:
        cur.execute(
            """
            SELECT version_id, version_status, totals_withheld, raised_cents, spent_cents, cash_on_hand_cents
            FROM v_current_reports
            ORDER BY version_id;
            """
        )
        rows = cur.fetchall()
        assert len(rows) == 2
        for r in rows:
            assert r["version_status"] == "unresolved"
            assert r["totals_withheld"] is True
            assert r["raised_cents"] is None
            assert r["spent_cents"] is None
            assert r["cash_on_hand_cents"] is None

        cur.execute(
            "SELECT totals_withheld, raised_cents, spent_cents FROM v_committee_profiles WHERE committee_ns_id = %s;",
            (committee.committee_ns_id,),
        )
        prof = cur.fetchone()
        assert prof["totals_withheld"] is True
        assert prof["raised_cents"] is None

        # Internal alert exists in alert_outbox, but is excluded from v_digests_preview
        cur.execute("SELECT alert_kind FROM alert_outbox WHERE version_id = 'ma_ocpf:report:50002';")
        assert cur.fetchone()["alert_kind"] == "unresolved_internal"
        cur.execute("SELECT count(*)::int AS cnt FROM v_digests_preview WHERE version_id = 'ma_ocpf:report:50002';")
        assert cur.fetchone()["cnt"] == 0


def test_all_five_suppressions_survive_as_of_and_rollback_and_tombstone_immutable(db_conn) -> None:
    """
    Verify all 5 suppression target_types hide records in current AND as_of views,
    survive release_watermarks rollback, and tombstone_audit_log rejects UPDATE/DELETE.
    """
    c1 = make_committee(filer_id="1001", name="Committee One")
    c2 = make_committee(filer_id="1002", name="Committee Two")

    t1 = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)

    # Release 1: c1 report + c2 report with 3 lines (one line target, one participant_mention target, one safe line)
    lr1 = make_logical_report(logical_id="L1", filer_id="1001")
    rv1 = make_report_version(filing_id="F1", logical_id="L1", raised_cents=10000, cash_on_hand_cents=10000)
    line1 = make_line(filing_id="F1", item_id="I1", amount_cents=10000, participant_name="Safe Person")

    lr2 = make_logical_report(logical_id="L2", filer_id="1002")
    rv2 = make_report_version(filing_id="F2", logical_id="L2", raised_cents=30000, cash_on_hand_cents=30000)
    line2a = make_line(filing_id="F2", item_id="I2A", amount_cents=10000, participant_name="Redacted Line Donor")
    line2b = make_line(
        filing_id="F2",
        item_id="I2B",
        amount_cents=10000,
        participant_name="ACP Protected Person",
        city="Cambridge",
        state="MA",
        zip_code="02139-1234",
    )
    line2c = make_line(filing_id="F2", item_id="I2C", amount_cents=10000, participant_name="Visible Donor")

    res1 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c1, c2],
            logical_reports=[lr1, lr2],
            versions=[rv1, rv2],
            lines=[line1, line2a, line2b, line2c],
        ),
        tier="verified",
        observed_at=t1,
    )

    # Release 2: amendment F2_AMD superseding F2
    lr2_amd = make_logical_report(logical_id="L2", filer_id="1002")
    rv2_amd = make_report_version(
        filing_id="F2_AMD",
        logical_id="L2",
        previous_filing_id="F2",
        version_status="full_replacement",
        raised_cents=35000,
        cash_on_hand_cents=35000,
    )
    line2_amd = make_line(
        filing_id="F2_AMD",
        item_id="I2D",
        amount_cents=35000,
        participant_name="ACP Protected Person",
        city="Cambridge",
        state="MA",
        zip_code="02139-9999",
    )
    res2 = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c2],
            logical_reports=[lr2_amd],
            versions=[rv2_amd],
            lines=[line2_amd],
        ),
        tier="verified",
        observed_at=t2,
    )

    # Apply suppressions across all 5 target_types:
    # 1. committee (c1)
    s_comm = suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="committee",
        target_id=c1.committee_ns_id,
        reason_code="statutory_redaction",
        statutory_basis="MGL c. 55 / court order",
        created_by="legal-ops",
    )
    assert s_comm.suppressed_alerts_count >= 1
    assert len(s_comm.tombstone_ids) >= 1

    # 2. line (F2:receipts:I2A)
    suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="line",
        target_id=line_suppression_target_id(rv2.version_id, "receipts", "I2A"),
        reason_code="statutory_redaction",
        statutory_basis="MGL c. 55",
        created_by="legal-ops",
    )

    # 3. participant_mention (ACP Protected Person across both F2 and F2_AMD!)
    mention_key = participant_mention_key("  acp protected person ", "cambridge", "ma", "02139-0001")
    suppress_record(
        db_conn,
        source_system="ma_ocpf",
        target_type="participant_mention",
        target_id=mention_key,
        reason_code="acp_address_confidentiality",
        statutory_basis="MGL c. 9A",
        created_by="legal-ops",
    )

    # Verify c1 hidden in both current & historical as_of, and participant_mention hidden in F2_AMD & historical F2
    with db_conn.cursor() as cur:
        cur.execute("SELECT committee_ns_id FROM v_current_reports;")
        assert [r["committee_ns_id"] for r in cur.fetchall()] == [c2.committee_ns_id]

        cur.execute("SELECT committee_ns_id FROM v_reports_as_of(%s);", (t1,))
        assert [r["committee_ns_id"] for r in cur.fetchall()] == [c2.committee_ns_id]

        cur.execute("SELECT agency_item_id FROM v_lines_as_of(%s);", (t1,))
        assert [r["agency_item_id"] for r in cur.fetchall()] == ["I2C"]

        cur.execute("SELECT agency_item_id FROM v_allowlisted_lines;")
        assert cur.fetchall() == []

    # Roll back Release 2! F2 must become active again, while ALL suppressions (c1, I2A, ACP mention) MUST survive!
    rb = rollback_release(db_conn, release_id=res2.release_id, reason="Schema error in batch 2")
    assert rb["watermarks_updated"] == 1
    assert rb["versions_rolled_back"] == 1
    assert rb["reverted_supersessions"] == 1

    with db_conn.cursor() as cur:
        cur.execute("SELECT version_id FROM v_current_reports;")
        assert [r["version_id"] for r in cur.fetchall()] == [rv2.version_id]

        # Suppressed line I2A and ACP Protected Person I2B remain hidden; only I2C visible!
        cur.execute("SELECT agency_item_id FROM v_allowlisted_lines;")
        assert [r["agency_item_id"] for r in cur.fetchall()] == ["I2C"]

        # Also test logical_report and version suppressions
        suppress_record(
            db_conn,
            source_system="ma_ocpf",
            target_type="version",
            target_id=rv2.version_id,
            reason_code="court_order",
            statutory_basis="Order #1",
            created_by="legal-ops",
        )
        cur.execute("SELECT version_id FROM v_current_reports;")
        assert cur.fetchall() == []

        suppress_record(
            db_conn,
            source_system="ma_ocpf",
            target_type="logical_report",
            target_id=lr2.logical_report_id,
            reason_code="court_order",
            statutory_basis="Order #2",
            created_by="legal-ops",
            record_tombstone=False,
        )
        cur.execute("SELECT version_id FROM v_reports_as_of(%s);", (t1,))
        assert cur.fetchall() == []

        # Verify tombstone_audit_log is strictly append-only (UPDATE & DELETE fail)
        cur.execute("SELECT tombstone_id FROM tombstone_audit_log LIMIT 1;")
        tomb_id = cur.fetchone()["tombstone_id"]

        cur.execute("SAVEPOINT sp_upd;")
        with pytest.raises(psycopg.errors.RaiseException):
            cur.execute("UPDATE tombstone_audit_log SET reason = 'tamper' WHERE tombstone_id = %s;", (tomb_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_upd;")

        cur.execute("SAVEPOINT sp_del;")
        with pytest.raises(psycopg.errors.RaiseException):
            cur.execute("DELETE FROM tombstone_audit_log WHERE tombstone_id = %s;", (tomb_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_del;")


def test_odp_portal_ro_role_isolation_and_zero_street_addresses(db_conn, portal_conn) -> None:
    """odp_portal_ro cannot SELECT base tables and serving views never expose raw_street_address."""
    c = make_committee(filer_id="77777", name="Privacy Check Committee", raw_street_address="42 Hidden Way")
    lr = make_logical_report(logical_id="P1", filer_id="77777")
    rv = make_report_version(filing_id="7001", logical_id="P1", raised_cents=5000, cash_on_hand_cents=5000)
    ln = make_line(
        filing_id="7001",
        item_id="1",
        amount_cents=5000,
        participant_name="John Public",
        city="Somerville",
        state="MA",
        zip_code="02144",
        raw_street_address="88 Secret Residential Blvd",
    )
    ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c], logical_reports=[lr], versions=[rv], lines=[ln]),
        tier="verified",
    )
    db_conn.commit()

    with portal_conn.cursor() as pcur:
        for forbidden_table in ("committees", "reported_lines", "report_versions", "logical_reports", "source_evidence"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                pcur.execute(f"SELECT * FROM {forbidden_table} LIMIT 1;")

        pcur.execute("SELECT * FROM v_committee_profiles;")
        prof_cols = [desc.name for desc in pcur.description or []]
        assert "raw_street_address" not in prof_cols
        profs = pcur.fetchall()
        assert len(profs) == 1
        assert "42 Hidden Way" not in str(profs[0])

        pcur.execute("SELECT * FROM v_allowlisted_lines;")
        line_cols = [desc.name for desc in pcur.description or []]
        assert "raw_street_address" not in line_cols
        lines = pcur.fetchall()
        assert len(lines) == 1
        assert lines[0]["city"] == "Somerville"
        assert "88 Secret Residential Blvd" not in str(lines[0])


def test_overlapping_credit_cards_and_multibank_reports_not_falsely_unresolved(db_conn) -> None:
    """
    Overlapping credit_card statements and multi-bank bank_reports (different filer_ns_id)
    remain valid, while two unlinked bank_reports from the SAME bank still trigger unresolved.
    """
    c = make_committee(filer_id="80220", name="Multi-Account Committee")
    bank_a = make_committee(filer_id="60003", name="Santander Bank", committee_type="other")
    bank_b = make_committee(filer_id="60125", name="Amalgamated Bank", committee_type="other")

    cc1 = make_logical_report(
        logical_id="cc-1",
        filer_id="80220",
        report_family="credit_card",
        agency_report_type_id="80",
        agency_report_type_desc="Credit Card Report",
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
    )
    cc2 = make_logical_report(
        logical_id="cc-2",
        filer_id="80220",
        report_family="credit_card",
        agency_report_type_id="80",
        agency_report_type_desc="Credit Card Report",
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
    )
    rv_cc1 = make_report_version(filing_id="1018034", logical_id="cc-1", spent_cents=0)
    rv_cc2 = make_report_version(filing_id="1030482", logical_id="cc-2", spent_cents=0)

    bk1 = make_logical_report(
        logical_id="bk-1",
        filer_id="80220",
        report_family="bank_report",
        agency_report_type_id="70",
        agency_report_type_desc="Depository Bank Report",
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
    ).model_copy(update={"filer_ns_id": bank_a.committee_ns_id})
    bk2 = make_logical_report(
        logical_id="bk-2",
        filer_id="80220",
        report_family="bank_report",
        agency_report_type_id="70",
        agency_report_type_desc="Depository Bank Report",
        period_start=date(2026, 9, 1),
        period_end=date(2026, 9, 30),
    ).model_copy(update={"filer_ns_id": bank_b.committee_ns_id})
    rv_bk1 = make_report_version(filing_id="1014531", logical_id="bk-1", raised_cents=0, spent_cents=0)
    rv_bk2 = make_report_version(filing_id="1015780", logical_id="bk-2", raised_cents=0, spent_cents=0)

    t1 = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)

    res = ingest_parsed_batch(
        db_conn,
        make_batch(
            committees=[c, bank_a, bank_b],
            logical_reports=[cc1, cc2, bk1, bk2],
            versions=[rv_cc1, rv_cc2, rv_bk1, rv_bk2],
        ),
        tier="verified",
        observed_at=t1,
    )
    assert res.unresolved_count == 0

    with db_conn.cursor() as cur:
        cur.execute("SELECT version_id, version_status, totals_withheld FROM v_current_reports ORDER BY version_id;")
        rows = cur.fetchall()
        assert len(rows) == 4
        assert all(r["version_status"] == "original" and not r["totals_withheld"] for r in rows)

    # Now ingest an unlinked duplicate bank_report from the SAME bank (60003) -> MUST trigger unresolved!
    bk1_dup = bk1.model_copy(update={"logical_report_id": "ma_ocpf:logical:bk-1-dup"})
    rv_bk1_dup = make_report_version(
        filing_id="1014999",
        logical_id="bk-1-dup",
        raised_cents=1000,
        spent_cents=0,
        cash_on_hand_cents=1000,
    )
    res_dup = ingest_parsed_batch(
        db_conn,
        make_batch(committees=[c, bank_a], logical_reports=[bk1_dup], versions=[rv_bk1_dup]),
        tier="verified",
        observed_at=t2,
    )
    assert res_dup.unresolved_count == 1
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT version_status, totals_withheld FROM v_current_reports WHERE version_id IN (%s, %s);",
            (rv_bk1.version_id, rv_bk1_dup.version_id),
        )
        dup_rows = cur.fetchall()
        assert len(dup_rows) == 2
        assert all(r["version_status"] == "unresolved" and r["totals_withheld"] for r in dup_rows)
        # Bank B itself remains 'original' (though v_reports_as_of withholds committee bank_report totals while Bank A is unresolved),
        # and credit_card reports remain unaffected.
        cur.execute(
            "SELECT version_status FROM v_current_reports WHERE version_id = %s;",
            (rv_bk2.version_id,),
        )
        b_row = cur.fetchone()
        assert b_row["version_status"] == "original"
        cur.execute(
            "SELECT version_status, totals_withheld FROM v_current_reports WHERE version_id IN (%s, %s);",
            (rv_cc1.version_id, rv_cc2.version_id),
        )
        cc_rows = cur.fetchall()
        assert len(cc_rows) == 2
        assert all(r["version_status"] == "original" and not r["totals_withheld"] for r in cc_rows)


def test_non_ma_stub_committee_never_leaks_ocpf_url(db_conn) -> None:
    """ensure_stub_committee for non-MA jurisdictions must never fabricate ocpf.us URLs."""
    ensure_stub_committee(
        db_conn,
        source_system="ny_nysboe",
        committee_ns_id="ny_nysboe:filer:A12345",
    )
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT official_url FROM committees WHERE committee_ns_id = %s;",
            ("ny_nysboe:filer:A12345",),
        )
        row = cur.fetchone()
        assert row is not None
        assert "ocpf.us" not in row["official_url"]

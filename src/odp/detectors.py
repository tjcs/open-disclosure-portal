"""Newsroom detectors: missing/late filers, new committee registrations, and targeted IEs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any

import psycopg

from adapters.base import ExpectedFilingRule, StateAdapter
from odp.digests import (
    build_missing_late_alert_copy,
    build_new_committee_alert_copy,
    build_targeted_ie_alert_copy,
    enqueue_alerts_batch,
)
from odp.lineage import ensure_stub_committee
from odp.models import DetectorResult


def sync_expected_filings(
    conn: psycopg.Connection[Any],
    *,
    rules: Sequence[ExpectedFilingRule],
    adapter: StateAdapter | None = None,
) -> int:
    """Upsert expected filing calendar rules into expected_filings using batched executemany."""
    if not rules:
        return 0
    seen_cids: set[str] = set()
    stub_rows: list[tuple[Any, ...]] = []
    for rule in rules:
        if rule.committee_ns_id in seen_cids:
            continue
        seen_cids.add(rule.committee_ns_id)
        filer_id = rule.committee_ns_id.split(":")[-1]
        stub_rows.append(
            (
                rule.committee_ns_id,
                rule.source_system,
                filer_id,
                f"Committee {filer_id}",
                "non_registered",
                adapter.official_committee_url(filer_id) if adapter else "",
            )
        )

    ef_rows = [
        (
            rule.source_system,
            rule.committee_ns_id,
            rule.report_family,
            rule.filing_year,
            rule.period_start,
            rule.period_end,
            rule.due_at,
            rule.export_lag_grace_hours,
            rule.status_hint or "upcoming",
            rule.source_note,
        )
        for rule in rules
    ]

    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO committees (
              committee_ns_id, source_system, agency_filer_id, name,
              committee_type, official_url
            )
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (committee_ns_id) DO NOTHING;
            """,
            stub_rows,
        )
        cur.executemany(
            """
            INSERT INTO expected_filings (
              source_system, committee_ns_id, report_family, filing_year,
              period_start, period_end, due_at, export_lag_grace_hours,
              status, source_note
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_system, committee_ns_id, report_family, filing_year, due_at)
            DO UPDATE SET
              period_start = COALESCE(EXCLUDED.period_start, expected_filings.period_start),
              period_end = COALESCE(EXCLUDED.period_end, expected_filings.period_end),
              export_lag_grace_hours = EXCLUDED.export_lag_grace_hours,
              source_note = COALESCE(EXCLUDED.source_note, expected_filings.source_note);
            """,
            ef_rows,
        )
    return len(ef_rows)


def detect_missing_late_filers(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    as_of: datetime | None = None,
    queue_alerts: bool = True,
) -> tuple[int, int, int]:
    """
    Evaluate expected_filings against observed reports, respecting export_lag_grace_hours (default 24h).
    Returns (updated_count, missing_overdue_count, alerts_created).
    """
    now_ts = as_of or datetime.now(timezone.utc)
    updated_count = 0
    missing_overdue_count = 0
    alerts_created = 0

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              ef.expected_id, ef.committee_ns_id, ef.report_family, ef.filing_year,
              ef.period_start, ef.period_end, ef.due_at, ef.export_lag_grace_hours,
              ef.observed_logical_report_id, ef.status,
              c.name AS committee_name, c.city, c.state, c.official_url,
              obs.logical_report_id AS matched_logical_report_id,
              obs.filed_at AS matched_filed_at
            FROM expected_filings ef
            INNER JOIN committees c ON c.committee_ns_id = ef.committee_ns_id
            LEFT JOIN LATERAL (
              SELECT
                lr.logical_report_id,
                COALESCE(rv.agency_filed_at, rv.first_seen_at) AS filed_at
              FROM logical_reports lr
              INNER JOIN report_versions rv ON rv.logical_report_id = lr.logical_report_id
              INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
              WHERE lr.source_system = ef.source_system
                AND lr.committee_ns_id = ef.committee_ns_id
                AND lr.report_family = ef.report_family
                AND (
                  CASE
                    WHEN ef.period_start IS NOT NULL AND ef.period_end IS NOT NULL
                     AND lr.period_start IS NOT NULL AND lr.period_end IS NOT NULL
                      THEN (lr.period_start <= ef.period_end AND ef.period_start <= lr.period_end)
                    ELSE lr.filing_year = ef.filing_year
                  END
                )
                AND rw.status = 'published'
                AND NOT rv.is_rolled_back
              ORDER BY COALESCE(rv.agency_filed_at, rv.first_seen_at) ASC
              LIMIT 1
            ) obs ON TRUE
            WHERE ef.source_system = %s
              AND NOT EXISTS (
                SELECT 1
                FROM suppressions s
                WHERE s.source_system = ef.source_system
                  AND s.lifted_at IS NULL
                  AND s.target_type = 'committee'
                  AND s.target_id = ef.committee_ns_id
              )
            ORDER BY ef.due_at ASC, ef.expected_id ASC;
            """,
            (source_system,),
        )
        expected_rows = cur.fetchall()

    pending_updates: list[tuple[str, str | None, int]] = []
    pending_alerts: list[dict[str, Any]] = []

    for row in expected_rows:
        expected_id = int(row["expected_id"])
        due_at: datetime = row["due_at"]
        grace_hours = int(row["export_lag_grace_hours"])
        grace_deadline = due_at + timedelta(hours=grace_hours)

        if row["matched_logical_report_id"] is not None:
            filed_at: datetime = row["matched_filed_at"]
            new_status = "filed_on_time" if filed_at <= due_at else "filed_late"
            obs_lr_id: str | None = row["matched_logical_report_id"]
        else:
            obs_lr_id = None
            if now_ts > grace_deadline:
                new_status = "missing_overdue"
            else:
                new_status = "upcoming"

        if new_status != row["status"] or obs_lr_id != row["observed_logical_report_id"]:
            pending_updates.append((new_status, obs_lr_id, expected_id))
            updated_count += 1

        if new_status == "missing_overdue":
            missing_overdue_count += 1

        if queue_alerts and new_status in ("missing_overdue", "filed_late"):
            subject, body_text, body_html, content_hash = build_missing_late_alert_copy(
                expected_id=expected_id,
                committee_name=row["committee_name"],
                report_family=row["report_family"],
                filing_year=int(row["filing_year"]),
                due_at=due_at,
                status=new_status,
                official_url=row["official_url"],
                city=row["city"],
                state=row["state"],
            )
            pending_alerts.append(
                {
                    "agency_filing_id": f"expected:{expected_id}",
                    "agency_amendment_id": "",
                    "content_hash": content_hash,
                    "alert_kind": "missing_late",
                    "committee_ns_id": row["committee_ns_id"],
                    "subject": subject,
                    "body_text": body_text,
                    "body_html": body_html,
                }
            )

    if pending_updates:
        with conn.cursor() as cur:
            cur.executemany(
                """
                UPDATE expected_filings
                SET status = %s,
                    observed_logical_report_id = %s
                WHERE expected_id = %s;
                """,
                pending_updates,
            )

    if pending_alerts:
        alerts_created = enqueue_alerts_batch(
            conn, source_system=source_system, alerts=pending_alerts
        )

    return updated_count, missing_overdue_count, alerts_created


def detect_new_committees(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    lookback_days: int = 30,
    as_of: date | None = None,
    queue_alerts: bool = True,
) -> tuple[int, int]:
    """
    Detect recently organized non-suppressed committees (organization_date within lookback_days).
    Returns (new_committees_count, alerts_created).
    """
    ref_date = as_of or datetime.now(timezone.utc).date()
    cutoff_date = ref_date - timedelta(days=lookback_days)
    alerts_created = 0

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
              c.committee_ns_id, c.name, c.committee_type, c.office_sought,
              c.city, c.state, c.organization_date, c.official_url
            FROM committees c
            WHERE c.source_system = %s
              AND c.organization_date IS NOT NULL
              AND c.organization_date >= %s
              AND c.organization_date <= %s
              AND NOT EXISTS (
                SELECT 1
                FROM suppressions s
                WHERE s.source_system = c.source_system
                  AND s.lifted_at IS NULL
                  AND s.target_type = 'committee'
                  AND s.target_id = c.committee_ns_id
              )
            ORDER BY c.organization_date DESC, c.committee_ns_id ASC;
            """,
            (source_system, cutoff_date, ref_date),
        )
        rows = cur.fetchall()

    if queue_alerts and rows:
        pending_nc: list[dict[str, Any]] = []
        for row in rows:
            subject, body_text, body_html, content_hash = build_new_committee_alert_copy(
                committee_ns_id=row["committee_ns_id"],
                committee_name=row["name"],
                committee_type=row["committee_type"],
                office_sought=row["office_sought"],
                organization_date=row["organization_date"],
                official_url=row["official_url"],
                city=row["city"],
                state=row["state"],
            )
            pending_nc.append(
                {
                    "agency_filing_id": f"new_committee:{row['committee_ns_id']}",
                    "agency_amendment_id": "",
                    "content_hash": content_hash,
                    "alert_kind": "new_committee",
                    "committee_ns_id": row["committee_ns_id"],
                    "subject": subject,
                    "body_text": body_text,
                    "body_html": body_html,
                }
            )
        alerts_created = enqueue_alerts_batch(
            conn, source_system=source_system, alerts=pending_nc
        )

    return len(rows), alerts_created


def detect_targeted_ies(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    queue_alerts: bool = True,
    alert_limit: int = 2000,
) -> tuple[int, int]:
    """
    Query allowlisted v_targeted_ies and queue deduplicated targeted_ie alerts
    (capped to the newest `alert_limit` rows so full-cycle 1M+ IE states stay fast).
    Returns (targeted_ies_count, alerts_created).
    """
    alerts_created = 0
    with conn.cursor() as cur:
        cur.execute(
            "SELECT count(*) AS cnt FROM v_targeted_ies WHERE source_system = %s;",
            (source_system,),
        )
        total_count = int(cur.fetchone()["cnt"])
        if total_count == 0 or not queue_alerts:
            return total_count, 0
        cur.execute(
            """
            SELECT
              line_id, version_id, committee_ns_id, committee_name,
              agency_filing_id, tx_date, amount_cents,
              city, state, targeted_candidate_name, is_supported,
              purpose_description, official_url
            FROM v_targeted_ies
            WHERE source_system = %s
            ORDER BY tx_date DESC NULLS LAST, line_id DESC
            LIMIT %s;
            """,
            (source_system, max(1, alert_limit)),
        )
        rows = cur.fetchall()

    if rows:
        pending_ie: list[dict[str, Any]] = []
        for row in rows:
            subject, body_text, body_html, content_hash = build_targeted_ie_alert_copy(
                committee_name=row["committee_name"],
                agency_filing_id=row["agency_filing_id"],
                amount_cents=int(row["amount_cents"]),
                targeted_candidate_name=row["targeted_candidate_name"],
                is_supported=row["is_supported"],
                tx_date=row["tx_date"],
                official_url=row["official_url"],
                city=row["city"],
                state=row["state"],
                purpose_description=row["purpose_description"],
            )
            pending_ie.append(
                {
                    "agency_filing_id": row["agency_filing_id"],
                    "agency_amendment_id": "",
                    "content_hash": content_hash,
                    "alert_kind": "targeted_ie",
                    "committee_ns_id": row["committee_ns_id"],
                    "version_id": row["version_id"],
                    "subject": subject,
                    "body_text": body_text,
                    "body_html": body_html,
                }
            )
        alerts_created = enqueue_alerts_batch(
            conn, source_system=source_system, alerts=pending_ie
        )

    return total_count, alerts_created


def run_all_detectors(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    adapter: StateAdapter | None = None,
    cycle_year: int | None = None,
    as_of: datetime | None = None,
    lookback_days: int = 30,
    queue_alerts: bool = True,
) -> DetectorResult:
    """Run all newsroom detectors for a jurisdiction."""
    now_ts = as_of or datetime.now(timezone.utc)
    if adapter is not None:
        if (
            hasattr(adapter, "_active_committee_ns_ids")
            and not getattr(adapter, "_active_committee_ns_ids")
        ):
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT c.committee_ns_id
                    FROM committees c
                    WHERE c.source_system = %s
                      AND c.is_active
                      AND c.closed_date IS NULL
                      AND COALESCE(c.account_type_code, '') NOT LIKE '%%:mini'
                      AND EXISTS (
                        SELECT 1 FROM logical_reports lr
                        WHERE lr.committee_ns_id = c.committee_ns_id
                      )
                    ORDER BY c.committee_ns_id;
                    """,
                    (source_system,),
                )
                setattr(
                    adapter,
                    "_active_committee_ns_ids",
                    [row["committee_ns_id"] for row in cur.fetchall()],
                )
        rules = adapter.expected_filing_calendar(cycle_year or now_ts.year)
        sync_expected_filings(conn, rules=rules, adapter=adapter)

    ef_updated, missing_overdue, ef_alerts = detect_missing_late_filers(
        conn,
        source_system=source_system,
        as_of=now_ts,
        queue_alerts=queue_alerts,
    )
    new_comms, nc_alerts = detect_new_committees(
        conn,
        source_system=source_system,
        lookback_days=lookback_days,
        as_of=now_ts.date(),
        queue_alerts=queue_alerts,
    )
    targeted_ies, ie_alerts = detect_targeted_ies(
        conn,
        source_system=source_system,
        queue_alerts=queue_alerts,
    )

    return DetectorResult(
        source_system=source_system,
        expected_filings_updated=ef_updated,
        missing_overdue_count=missing_overdue,
        new_committees_count=new_comms,
        targeted_ies_count=targeted_ies,
        alerts_created=ef_alerts + nc_alerts + ie_alerts,
    )

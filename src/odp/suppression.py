"""Statutory suppression enforcement and immutable tombstone audit logging."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Literal

import psycopg

from odp.models import (
    SuppressionResult,
    SuppressionTargetType,
    line_suppression_target_id,
    participant_mention_key,
)

VALID_TARGET_TYPES = frozenset(
    {"committee", "logical_report", "version", "line", "participant_mention"}
)


def _validate_target_id(target_type: SuppressionTargetType, target_id: str) -> str:
    cleaned = target_id.strip()
    if not cleaned:
        raise ValueError("target_id must not be empty.")
    if target_type == "line" and cleaned.count(":") < 2:
        raise ValueError(
            "For target_type='line', target_id must follow '<version_id>:<schedule>:<agency_item_id>'."
        )
    if target_type == "participant_mention" and cleaned.count("|") != 3:
        raise ValueError(
            "For target_type='participant_mention', target_id must follow "
            "'<name>|<city>|<STATE>|<zip5>' (use participant_mention_key)."
        )
    return cleaned


def _resolve_evidence_ids(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    target_type: SuppressionTargetType,
    target_id: str,
) -> list[str]:
    with conn.cursor() as cur:
        if target_type == "committee":
            cur.execute(
                """
                SELECT DISTINCT rv.source_evidence_id
                FROM report_versions rv
                INNER JOIN logical_reports lr ON lr.logical_report_id = rv.logical_report_id
                WHERE rv.source_system = %s AND lr.committee_ns_id = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "logical_report":
            cur.execute(
                """
                SELECT DISTINCT source_evidence_id
                FROM report_versions
                WHERE source_system = %s AND logical_report_id = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "version":
            cur.execute(
                """
                SELECT DISTINCT source_evidence_id
                FROM report_versions
                WHERE source_system = %s AND version_id = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "line":
            cur.execute(
                """
                SELECT DISTINCT source_evidence_id
                FROM reported_lines
                WHERE source_system = %s
                  AND (version_id || ':' || schedule || ':' || agency_item_id) = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "participant_mention":
            cur.execute(
                """
                SELECT DISTINCT source_evidence_id
                FROM reported_lines
                WHERE source_system = %s
                  AND odp_participant_mention_key(participant_name, city, state, zip_code) = %s;
                """,
                (source_system, target_id),
            )
        else:
            return []
        return [row["source_evidence_id"] for row in cur.fetchall()]


def _sync_suppressed_alerts(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    target_type: SuppressionTargetType,
    target_id: str,
) -> int:
    with conn.cursor() as cur:
        if target_type == "committee":
            cur.execute(
                """
                UPDATE alert_outbox
                SET status = 'suppressed'
                WHERE source_system = %s
                  AND status IN ('pending', 'previewed')
                  AND committee_ns_id = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "version":
            cur.execute(
                """
                UPDATE alert_outbox
                SET status = 'suppressed'
                WHERE source_system = %s
                  AND status IN ('pending', 'previewed')
                  AND version_id = %s;
                """,
                (source_system, target_id),
            )
        elif target_type == "logical_report":
            cur.execute(
                """
                UPDATE alert_outbox a
                SET status = 'suppressed'
                FROM report_versions rv
                WHERE rv.version_id = a.version_id
                  AND a.source_system = %s
                  AND a.status IN ('pending', 'previewed')
                  AND rv.logical_report_id = %s;
                """,
                (source_system, target_id),
            )
        else:
            return 0
        return cur.rowcount or 0


def suppress_record(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    target_type: SuppressionTargetType,
    target_id: str,
    reason_code: str,
    statutory_basis: str,
    created_by: str,
    notes: str | None = None,
    source_evidence_ids: Sequence[str] | None = None,
    tombstone_action: Literal["tombstone", "purge_raw_file"] = "tombstone",
    record_tombstone: bool = True,
) -> SuppressionResult:
    """
    Create an active statutory suppression, suppress pending/previewed alerts,
    and append immutable tombstone_audit_log entries.
    """
    if target_type not in VALID_TARGET_TYPES:
        raise ValueError(f"Unsupported suppression target_type: {target_type}")
    canonical_target_id = _validate_target_id(target_type, target_id)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO suppressions (
              source_system, target_type, target_id, reason_code,
              statutory_basis, notes, created_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING suppression_id;
            """,
            (
                source_system,
                target_type,
                canonical_target_id,
                reason_code,
                statutory_basis,
                notes,
                created_by,
            ),
        )
        suppression_id = int(cur.fetchone()["suppression_id"])

    suppressed_alerts = _sync_suppressed_alerts(
        conn,
        source_system=source_system,
        target_type=target_type,
        target_id=canonical_target_id,
    )

    tombstone_ids: list[int] = []
    if record_tombstone:
        evidence_ids = (
            list(dict.fromkeys(source_evidence_ids))
            if source_evidence_ids is not None
            else _resolve_evidence_ids(
                conn,
                source_system=source_system,
                target_type=target_type,
                target_id=canonical_target_id,
            )
        )
        with conn.cursor() as cur:
            for ev_id in evidence_ids:
                cur.execute(
                    """
                    INSERT INTO tombstone_audit_log (
                      source_evidence_id, suppression_id, action, reason,
                      statutory_basis, actor
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING tombstone_id;
                    """,
                    (
                        ev_id,
                        suppression_id,
                        tombstone_action,
                        f"{reason_code}: {notes}" if notes else reason_code,
                        statutory_basis,
                        created_by,
                    ),
                )
                tombstone_ids.append(int(cur.fetchone()["tombstone_id"]))

                if target_type in ("committee", "logical_report", "version") or source_evidence_ids:
                    cur.execute(
                        """
                        UPDATE source_evidence
                        SET tombstoned_at = COALESCE(tombstoned_at, now())
                        WHERE source_evidence_id = %s;
                        """,
                        (ev_id,),
                    )

    return SuppressionResult(
        suppression_id=suppression_id,
        source_system=source_system,
        target_type=target_type,
        target_id=canonical_target_id,
        suppressed_alerts_count=suppressed_alerts,
        tombstone_ids=tombstone_ids,
    )


def lift_suppression(
    conn: psycopg.Connection[Any],
    *,
    suppression_id: int,
) -> bool:
    """Lift an active suppression by setting lifted_at = now()."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE suppressions
            SET lifted_at = now()
            WHERE suppression_id = %s
              AND lifted_at IS NULL;
            """,
            (suppression_id,),
        )
        return (cur.rowcount or 0) > 0


__all__ = [
    "lift_suppression",
    "line_suppression_target_id",
    "participant_mention_key",
    "suppress_record",
]

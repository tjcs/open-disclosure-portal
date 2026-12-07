"""Two-tier ingestion pipeline, per-file/per-filing quarantine, and backfill orchestration."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import psycopg

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    ReportedLineDTO,
    ReportVersionDTO,
    StateAdapter,
)
from odp.digests import (
    build_filing_alert_copy,
    enqueue_alert,
    enqueue_unresolved_internal_alert,
)
from odp.lineage import (
    bulk_upsert_committees,
    create_staging_release,
    ensure_stub_committee,
    publish_release,
    resolve_lineage_for_version,
    upsert_committee,
    upsert_logical_report,
    utc_now,
)
from odp.models import (
    IngestionResult,
    compute_content_hash,
    ensure_line_fingerprint,
)
from odp.reconciliation import (
    apply_line_classification_rules,
    apply_notice_coverage,
    reconcile_report,
)


def _last_good_verified_at(conn: psycopg.Connection[Any], source_system: str) -> datetime | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT max(verified_at) AS ts
            FROM release_watermarks
            WHERE source_system = %s
              AND status = 'published'
              AND verified_at IS NOT NULL;
            """,
            (source_system,),
        )
        row = cur.fetchone()
        return row["ts"] if row else None


def record_file_quarantine(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    batch_id: str | None,
    file_role: str,
    schedule: str | None,
    reason: str,
    details: dict[str, Any] | None = None,
) -> int:
    """Create or update an active per-file quarantine record."""
    last_good = _last_good_verified_at(conn, source_system)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT quarantine_id
            FROM quarantined_items
            WHERE source_system = %s
              AND scope = 'file'
              AND status = 'active'
              AND file_role IS NOT DISTINCT FROM %s
              AND schedule IS NOT DISTINCT FROM %s
            ORDER BY quarantine_id DESC
            LIMIT 1;
            """,
            (source_system, file_role, schedule),
        )
        existing = cur.fetchone()
        if existing is not None:
            q_id = int(existing["quarantine_id"])
            cur.execute(
                """
                UPDATE quarantined_items
                SET batch_id = %s::uuid,
                    reason = %s,
                    details = %s::jsonb
                WHERE quarantine_id = %s;
                """,
                (batch_id, reason, json.dumps(details or {}), q_id),
            )
            return q_id

        cur.execute(
            """
            INSERT INTO quarantined_items (
              source_system, batch_id, scope, file_role, schedule,
              reason, details, status, last_good_verified_at
            )
            VALUES (%s, %s::uuid, 'file', %s, %s, %s, %s::jsonb, 'active', %s)
            RETURNING quarantine_id;
            """,
            (
                source_system,
                batch_id,
                file_role,
                schedule,
                reason,
                json.dumps(details or {}),
                last_good,
            ),
        )
        return int(cur.fetchone()["quarantine_id"])


def resolve_file_quarantines(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    file_role: str,
    schedule: str | None = None,
) -> int:
    """Auto-resolve active file quarantines once a subsequent validation passes cleanly."""
    with conn.cursor() as cur:
        if schedule is None:
            cur.execute(
                """
                UPDATE quarantined_items
                SET status = 'resolved', resolved_at = now()
                WHERE source_system = %s
                  AND scope = 'file'
                  AND status = 'active'
                  AND file_role = %s;
                """,
                (source_system, file_role),
            )
        else:
            cur.execute(
                """
                UPDATE quarantined_items
                SET status = 'resolved', resolved_at = now()
                WHERE source_system = %s
                  AND scope = 'file'
                  AND status = 'active'
                  AND file_role = %s
                  AND schedule IS NOT DISTINCT FROM %s;
                """,
                (source_system, file_role, schedule),
            )
        return cur.rowcount or 0


def quarantine_filing(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    batch_id: str | None,
    agency_filing_id: str,
    reason: str,
    details: dict[str, Any] | None = None,
) -> int:
    """Isolate a single broken filing while keeping all other filings in the batch live."""
    last_good = _last_good_verified_at(conn, source_system)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT quarantine_id
            FROM quarantined_items
            WHERE source_system = %s
              AND scope = 'filing'
              AND status = 'active'
              AND agency_filing_id = %s
            LIMIT 1;
            """,
            (source_system, agency_filing_id),
        )
        existing = cur.fetchone()
        if existing is not None:
            q_id = int(existing["quarantine_id"])
            cur.execute(
                """
                UPDATE quarantined_items
                SET batch_id = %s::uuid, reason = %s, details = %s::jsonb
                WHERE quarantine_id = %s;
                """,
                (batch_id, reason, json.dumps(details or {}), q_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO quarantined_items (
                  source_system, batch_id, scope, agency_filing_id,
                  reason, details, status, last_good_verified_at
                )
                VALUES (%s, %s::uuid, 'filing', %s, %s, %s::jsonb, 'active', %s)
                RETURNING quarantine_id;
                """,
                (
                    source_system,
                    batch_id,
                    agency_filing_id,
                    reason,
                    json.dumps(details or {}),
                    last_good,
                ),
            )
            q_id = int(cur.fetchone()["quarantine_id"])

        cur.execute(
            """
            UPDATE report_versions
            SET
              reconciliation_status = 'quarantined',
              reconciliation_gap_class = NULL,
              reconciliation_gap_cents = 0,
              reconciliation_notes = %s
            WHERE source_system = %s
              AND agency_filing_id = %s
              AND NOT is_rolled_back;
            """,
            (f"Quarantined: {reason}", source_system, agency_filing_id),
        )
        return q_id


def resolve_filing_quarantine(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    agency_filing_id: str,
) -> int:
    """Resolve an active per-filing quarantine once the filing validates cleanly."""
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE quarantined_items
            SET status = 'resolved', resolved_at = now()
            WHERE source_system = %s
              AND scope = 'filing'
              AND status = 'active'
              AND agency_filing_id = %s;
            """,
            (source_system, agency_filing_id),
        )
        return cur.rowcount or 0


def _active_quarantines_for_source(
    conn: psycopg.Connection[Any], source_system: str
) -> tuple[bool, set[str], set[str]]:
    """Return (is_whole_itemized_quarantined, quarantined_schedules, quarantined_filing_ids)."""
    whole_itemized = False
    schedules: set[str] = set()
    filings: set[str] = set()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT scope, file_role, schedule, agency_filing_id
            FROM quarantined_items
            WHERE source_system = %s
              AND status = 'active';
            """,
            (source_system,),
        )
        for row in cur.fetchall():
            if row["scope"] == "file":
                if row["schedule"]:
                    schedules.add(row["schedule"])
                elif row["file_role"] in ("report_items", "misc_items", "items"):
                    whole_itemized = True
            elif row["scope"] == "filing" and row["agency_filing_id"]:
                filings.add(row["agency_filing_id"])
    return whole_itemized, schedules, filings


def _insert_source_evidence(
    conn: psycopg.Connection[Any],
    *,
    source_evidence_id: str,
    source_system: str,
    dataset_name: str,
    batch_id: str,
    file_sha256: str,
    parser_version: str,
    mapping_version: str,
    row_locator: str,
    official_ns_id: str,
    raw_archive_uri: str | None,
    observed_at: datetime,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO source_evidence (
              source_evidence_id, source_system, dataset_name, batch_id,
              file_sha256, parser_version, mapping_version,
              row_locator, official_ns_id, raw_archive_uri, observed_at
            )
            VALUES (%s, %s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_evidence_id) DO NOTHING;
            """,
            (
                source_evidence_id,
                source_system,
                dataset_name,
                batch_id,
                file_sha256 or hashlib.sha256(source_evidence_id.encode("utf-8")).hexdigest(),
                parser_version,
                mapping_version,
                row_locator or official_ns_id,
                official_ns_id,
                raw_archive_uri,
                observed_at,
            ),
        )


def _insert_reported_lines(
    conn: psycopg.Connection[Any],
    *,
    version_id: str,
    source_evidence_id: str,
    lines: list[ReportedLineDTO],
    use_copy: bool = False,
) -> int:
    if not lines:
        return 0
    dedup_rows: list[tuple[Any, ...]] = []
    seen_keys: set[tuple[str, str]] = set()
    for line in lines:
        key = (line.agency_item_id, line.schedule)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        dedup_rows.append(
            (
                version_id,
                source_evidence_id,
                line.source_system,
                line.agency_item_id,
                line.schedule,
                line.tx_code,
                line.tx_code_desc,
                line.tx_date,
                line.amount_cents,
                line.direction,
                line.is_subitem,
                line.is_excluded_from_cover,
                line.participant_role,
                line.entity_kind,
                line.participant_name,
                line.participant_first_name,
                line.participant_last_name,
                line.participant_ns_committee_id,
                line.targeted_candidate_ns_id,
                line.targeted_candidate_name,
                line.is_supported,
                line.reported_employer,
                line.reported_occupation,
                line.city,
                line.state,
                line.zip_code,
                line.raw_street_address,
                line.purpose_description,
                line.tender_type,
                ensure_line_fingerprint(line),
            )
        )
    if use_copy and len(dedup_rows) >= 25:
        with conn.cursor() as cur:
            with cur.copy(
                """
                COPY reported_lines (
                  version_id, source_evidence_id, source_system, agency_item_id,
                  schedule, tx_code, tx_code_desc, tx_date, amount_cents, direction,
                  is_subitem, is_excluded_from_cover, participant_role, entity_kind,
                  participant_name, participant_first_name, participant_last_name,
                  participant_ns_committee_id, targeted_candidate_ns_id,
                  targeted_candidate_name, is_supported,
                  reported_employer, reported_occupation,
                  city, state, zip_code, raw_street_address,
                  purpose_description, tender_type, row_fingerprint
                ) FROM STDIN
                """
            ) as cp:
                for row in dedup_rows:
                    cp.write_row(row)
        return len(dedup_rows)

    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO reported_lines (
              version_id, source_evidence_id, source_system, agency_item_id,
              schedule, tx_code, tx_code_desc, tx_date, amount_cents, direction,
              is_subitem, is_excluded_from_cover, participant_role, entity_kind,
              participant_name, participant_first_name, participant_last_name,
              participant_ns_committee_id, targeted_candidate_ns_id,
              targeted_candidate_name, is_supported,
              reported_employer, reported_occupation,
              city, state, zip_code, raw_street_address,
              purpose_description, tender_type, row_fingerprint
            )
            VALUES (
              %s, %s, %s, %s,
              %s, %s, %s, %s, %s, %s,
              %s, %s, %s, %s,
              %s, %s, %s,
              %s, %s,
              %s, %s,
              %s, %s,
              %s, %s, %s, %s,
              %s, %s, %s
            )
            ON CONFLICT (version_id, agency_item_id, schedule) DO UPDATE SET
              source_evidence_id = EXCLUDED.source_evidence_id,
              tx_code = EXCLUDED.tx_code,
              tx_code_desc = EXCLUDED.tx_code_desc,
              tx_date = EXCLUDED.tx_date,
              amount_cents = EXCLUDED.amount_cents,
              direction = EXCLUDED.direction,
              is_subitem = EXCLUDED.is_subitem,
              is_excluded_from_cover = EXCLUDED.is_excluded_from_cover,
              participant_role = EXCLUDED.participant_role,
              entity_kind = EXCLUDED.entity_kind,
              participant_name = EXCLUDED.participant_name,
              participant_first_name = EXCLUDED.participant_first_name,
              participant_last_name = EXCLUDED.participant_last_name,
              participant_ns_committee_id = EXCLUDED.participant_ns_committee_id,
              targeted_candidate_ns_id = EXCLUDED.targeted_candidate_ns_id,
              targeted_candidate_name = EXCLUDED.targeted_candidate_name,
              is_supported = EXCLUDED.is_supported,
              reported_employer = EXCLUDED.reported_employer,
              reported_occupation = EXCLUDED.reported_occupation,
              city = EXCLUDED.city,
              state = EXCLUDED.state,
              zip_code = EXCLUDED.zip_code,
              raw_street_address = EXCLUDED.raw_street_address,
              purpose_description = EXCLUDED.purpose_description,
              tender_type = EXCLUDED.tender_type,
              row_fingerprint = EXCLUDED.row_fingerprint;
            """,
            dedup_rows,
        )
    return len(dedup_rows)


def _ingest_single_version(
    conn: psycopg.Connection[Any],
    *,
    batch_id: str,
    release_id: int,
    parser_version: str,
    mapping_version: str,
    committee: CommitteeDTO | None,
    logical_report: LogicalReportDTO,
    version: ReportVersionDTO,
    lines: list[ReportedLineDTO],
    file_hashes: dict[str, str],
    raw_archive_uris: dict[str, str],
    observed_at: datetime,
    whole_itemized_quarantined: bool,
    quarantined_schedules: set[str],
    quarantined_filings: dict[str, str],
    queue_alert: bool,
    known_committees: set[str] | None = None,
    adapter: StateAdapter | None = None,
) -> tuple[bool, bool, int]:
    """
    Ingest or upgrade one report version and its non-quarantined lines.
    Returns (ingested_or_updated, is_unresolved, alerts_queued).
    """
    if known_committees is None or logical_report.committee_ns_id not in known_committees:
        filer_id = logical_report.committee_ns_id.split(":")[-1]
        stub_url = (
            committee.official_url
            if committee
            else (adapter.official_committee_url(filer_id) if adapter else "")
        )
        ensure_stub_committee(
            conn,
            source_system=logical_report.source_system,
            committee_ns_id=logical_report.committee_ns_id,
            agency_filer_id=filer_id,
            name=committee.name if committee else None,
            official_url=stub_url,
        )
        if known_committees is not None:
            known_committees.add(logical_report.committee_ns_id)

    if logical_report.filer_ns_id and logical_report.filer_ns_id != logical_report.committee_ns_id:
        if known_committees is None or logical_report.filer_ns_id not in known_committees:
            dep_filer_id = logical_report.filer_ns_id.split(":")[-1]
            ensure_stub_committee(
                conn,
                source_system=logical_report.source_system,
                committee_ns_id=logical_report.filer_ns_id,
                agency_filer_id=dep_filer_id,
                official_url=(adapter.official_committee_url(dep_filer_id) if adapter else ""),
            )
            if known_committees is not None:
                known_committees.add(logical_report.filer_ns_id)

    evidence_id = f"{version.source_system}:ev:{batch_id}:{version.agency_filing_id}:{version.agency_amendment_id or '0'}"
    file_sha256 = (
        version.file_sha256
        or file_hashes.get(version.dataset_name)
        or file_hashes.get("reports")
        or ""
    )
    raw_uri = (
        version.raw_archive_uri
        or raw_archive_uris.get(version.dataset_name)
        or raw_archive_uris.get("reports")
    )
    _insert_source_evidence(
        conn,
        source_evidence_id=evidence_id,
        source_system=version.source_system,
        dataset_name=version.dataset_name,
        batch_id=batch_id,
        file_sha256=file_sha256,
        parser_version=parser_version,
        mapping_version=mapping_version,
        row_locator=version.row_locator or f"filing:{version.agency_filing_id}",
        official_ns_id=version.version_id,
        raw_archive_uri=raw_uri,
        observed_at=observed_at,
    )

    normalized_lines = apply_line_classification_rules(
        lines,
        source_system=logical_report.source_system,
        agency_report_type_id=logical_report.agency_report_type_id,
        report_family=logical_report.report_family,
    )
    allowed_lines = [
        line
        for line in normalized_lines
        if not whole_itemized_quarantined and line.schedule not in quarantined_schedules
    ]

    is_filing_q = version.agency_filing_id in quarantined_filings
    has_file_q = whole_itemized_quarantined or bool(quarantined_schedules)

    # Check if active version for (source_system, agency_filing_id, agency_amendment_id) already exists
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT rv.version_id, rv.logical_report_id, rv.tier, rv.is_verified,
                   rv.content_hash, rv.reconciliation_status, rv.version_status
            FROM report_versions rv
            WHERE rv.source_system = %s
              AND rv.agency_filing_id = %s
              AND rv.agency_amendment_id = %s
              AND NOT rv.is_rolled_back
            LIMIT 1;
            """,
            (version.source_system, version.agency_filing_id, version.agency_amendment_id),
        )
        existing = cur.fetchone()

    if existing is not None:
        existing_version_id = existing["version_id"]
        version_for_recon = version.model_copy(
            update={"version_status": existing["version_status"]}
        )
        recon = reconcile_report(
            version_for_recon,
            allowed_lines,
            logical_report=logical_report,
            quarantined_schedules=quarantined_schedules,
            is_itemized_quarantined=has_file_q and version.tier == "verified",
            is_filing_quarantined=is_filing_q,
        )
        new_hash = compute_content_hash(version_for_recon, allowed_lines)
        upgrading_fast_to_verified = (existing["tier"] == "fast") and (version.tier == "verified")
        resolving_quarantine = (
            existing["reconciliation_status"] in ("pending_verification", "quarantined")
            and recon.reconciliation_status in ("matched", "classified_gap")
        )
        content_changed = existing["content_hash"] != new_hash

        if upgrading_fast_to_verified or resolving_quarantine or content_changed:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE report_versions
                    SET
                      source_evidence_id = %s,
                      release_id = %s,
                      tier = %s,
                      is_verified = %s,
                      beginning_balance_cents = %s,
                      raised_cents = %s,
                      spent_cents = %s,
                      cash_on_hand_cents = %s,
                      loans_cents = %s,
                      debts_cents = %s,
                      inkind_cents = %s,
                      unitemized_raised_cents = %s,
                      unitemized_spent_cents = %s,
                      itemized_raised_sum_cents = %s,
                      itemized_spent_sum_cents = %s,
                      reconciliation_status = %s,
                      reconciliation_gap_cents = %s,
                      reconciliation_gap_class = %s,
                      reconciliation_notes = %s,
                      excluded_schedules = %s,
                      content_hash = %s
                    WHERE version_id = %s;
                    """,
                    (
                        evidence_id,
                        release_id,
                        version.tier,
                        version.is_verified,
                        version.beginning_balance_cents,
                        version.raised_cents,
                        version.spent_cents,
                        version.cash_on_hand_cents,
                        version.loans_cents,
                        version.debts_cents,
                        version.inkind_cents,
                        version.unitemized_raised_cents,
                        version.unitemized_spent_cents,
                        recon.itemized_raised_sum_cents,
                        recon.itemized_spent_sum_cents,
                        recon.reconciliation_status,
                        recon.reconciliation_gap_cents,
                        recon.reconciliation_gap_class,
                        recon.reconciliation_notes,
                        recon.excluded_schedules,
                        new_hash,
                        existing_version_id,
                    ),
                )
                if not whole_itemized_quarantined:
                    cur.execute(
                        "DELETE FROM reported_lines WHERE version_id = %s;",
                        (existing_version_id,),
                    )
            inserted_lines = _insert_reported_lines(
                conn,
                version_id=existing_version_id,
                source_evidence_id=evidence_id,
                lines=allowed_lines,
                use_copy=not whole_itemized_quarantined,
            )
            if is_filing_q:
                quarantine_filing(
                    conn,
                    source_system=version.source_system,
                    batch_id=batch_id,
                    agency_filing_id=version.agency_filing_id,
                    reason=quarantined_filings[version.agency_filing_id],
                )
            return True, existing["version_status"] == "unresolved", 0 if not upgrading_fast_to_verified else 0

        return False, existing["version_status"] == "unresolved", 0

    # New version path: resolve bitemporal lineage
    resolved_lr, first_seen_at, superseded_at, superseded_by_release_id, lineage_res = (
        resolve_lineage_for_version(
            conn,
            logical_report=logical_report,
            version=version,
            release_id=release_id,
            observed_at=observed_at,
        )
    )
    upsert_logical_report(conn, resolved_lr)

    version_resolved = version.model_copy(
        update={
            "logical_report_id": resolved_lr.logical_report_id,
            "version_status": lineage_res.version_status,
        }
    )

    recon = reconcile_report(
        version_resolved,
        allowed_lines,
        logical_report=resolved_lr,
        quarantined_schedules=quarantined_schedules,
        is_itemized_quarantined=has_file_q and version.tier == "verified",
        is_filing_quarantined=is_filing_q,
    )
    content_hash = compute_content_hash(version_resolved, allowed_lines)

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO report_versions (
              version_id, logical_report_id, source_evidence_id, source_system,
              agency_filing_id, agency_amendment_id, previous_agency_filing_id,
              version_status, amendment_reason, first_seen_at, superseded_at,
              superseded_by_release_id, release_id, is_rolled_back,
              agency_filed_at, tier, is_verified,
              beginning_balance_cents, raised_cents, spent_cents,
              cash_on_hand_cents, loans_cents, debts_cents, inkind_cents,
              unitemized_raised_cents, unitemized_spent_cents,
              itemized_raised_sum_cents, itemized_spent_sum_cents,
              reconciliation_status, reconciliation_gap_cents,
              reconciliation_gap_class, reconciliation_notes,
              excluded_schedules, content_hash, official_url
            )
            VALUES (
              %s, %s, %s, %s,
              %s, %s, %s,
              %s, %s, %s, %s,
              %s, %s, FALSE,
              %s, %s, %s,
              %s, %s, %s,
              %s, %s, %s, %s,
              %s, %s,
              %s, %s,
              %s, %s,
              %s, %s,
              %s, %s, %s
            );
            """,
            (
                version_resolved.version_id,
                resolved_lr.logical_report_id,
                evidence_id,
                version_resolved.source_system,
                version_resolved.agency_filing_id,
                version_resolved.agency_amendment_id,
                version_resolved.previous_agency_filing_id,
                lineage_res.version_status,
                version_resolved.amendment_reason,
                first_seen_at,
                superseded_at,
                superseded_by_release_id,
                release_id,
                version_resolved.agency_filed_at,
                version_resolved.tier,
                version_resolved.is_verified,
                version_resolved.beginning_balance_cents,
                version_resolved.raised_cents,
                version_resolved.spent_cents,
                version_resolved.cash_on_hand_cents,
                version_resolved.loans_cents,
                version_resolved.debts_cents,
                version_resolved.inkind_cents,
                version_resolved.unitemized_raised_cents,
                version_resolved.unitemized_spent_cents,
                recon.itemized_raised_sum_cents,
                recon.itemized_spent_sum_cents,
                recon.reconciliation_status,
                recon.reconciliation_gap_cents,
                recon.reconciliation_gap_class,
                recon.reconciliation_notes,
                recon.excluded_schedules,
                content_hash,
                version_resolved.official_url,
            ),
        )

    _insert_reported_lines(
        conn,
        version_id=version_resolved.version_id,
        source_evidence_id=evidence_id,
        lines=allowed_lines,
        use_copy=True,
    )

    if is_filing_q:
        quarantine_filing(
            conn,
            source_system=version_resolved.source_system,
            batch_id=batch_id,
            agency_filing_id=version_resolved.agency_filing_id,
            reason=quarantined_filings[version_resolved.agency_filing_id],
        )

    alerts_queued = 0
    committee_name = committee.name if committee else resolved_lr.committee_ns_id
    if lineage_res.version_status == "unresolved":
        alert_id = enqueue_unresolved_internal_alert(
            conn,
            source_system=version_resolved.source_system,
            agency_filing_id=version_resolved.agency_filing_id,
            agency_amendment_id=version_resolved.agency_amendment_id,
            committee_ns_id=resolved_lr.committee_ns_id,
            committee_name=committee_name,
            version_id=version_resolved.version_id,
            official_url=version_resolved.official_url,
            reason=lineage_res.notes or "Conflicting or unlinked overlapping period reports",
        )
        if alert_id is not None:
            alerts_queued += 1
    elif queue_alert and not is_filing_q and superseded_at is None:
        # Look up prior cover totals if this is an amendment for helpful delta wording
        prior_raised: int | None = None
        prior_spent: int | None = None
        if lineage_res.superseded_version_ids:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT raised_cents, spent_cents FROM report_versions WHERE version_id = %s;",
                    (lineage_res.superseded_version_ids[0],),
                )
                prior_row = cur.fetchone()
                if prior_row:
                    prior_raised = prior_row["raised_cents"]
                    prior_spent = prior_row["spent_cents"]

        subject, body_text, body_html = build_filing_alert_copy(
            committee_name=committee_name,
            agency_report_type_desc=resolved_lr.agency_report_type_desc,
            agency_filing_id=version_resolved.agency_filing_id,
            version_status=lineage_res.version_status,
            raised_cents=version_resolved.raised_cents,
            spent_cents=version_resolved.spent_cents,
            cash_on_hand_cents=version_resolved.cash_on_hand_cents,
            official_url=version_resolved.official_url,
            city=committee.city if committee else None,
            state=committee.state if committee else None,
            amendment_reason=version_resolved.amendment_reason,
            prior_raised_cents=prior_raised,
            prior_spent_cents=prior_spent,
        )
        alert_kind = (
            "amendment"
            if lineage_res.version_status in ("full_replacement", "delta_amendment")
            else ("fast_filing" if version_resolved.tier == "fast" else "verified_digest")
        )
        alert_id = enqueue_alert(
            conn,
            source_system=version_resolved.source_system,
            agency_filing_id=version_resolved.agency_filing_id,
            agency_amendment_id=version_resolved.agency_amendment_id,
            content_hash=content_hash,
            alert_kind=alert_kind,
            committee_ns_id=resolved_lr.committee_ns_id,
            version_id=version_resolved.version_id,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
        )
        if alert_id is not None:
            alerts_queued += 1

    return True, lineage_res.version_status == "unresolved", alerts_queued


def ingest_parsed_batch(
    conn: psycopg.Connection[Any],
    batch: ParsedBatch,
    *,
    tier: Literal["fast", "verified"],
    source_data_through_at: datetime | None = None,
    last_fetched_at: datetime | None = None,
    observed_at: datetime | None = None,
    quarantined_files: list[tuple[str, str | None, str]] | None = None,
    quarantined_filings: dict[str, str] | None = None,
    validated_files: list[tuple[str, str | None]] | None = None,
    adapter: StateAdapter | None = None,
    backfill_amendments: int = 0,
    queue_filing_alerts: bool | None = None,
) -> IngestionResult:
    """
    Persist a ParsedBatch atomically behind a staging -> published release_watermark,
    enforcing per-file/per-filing quarantine, reconciliation, lineage, backfill, and notice coverage.
    """
    now_ts = observed_at or utc_now()
    data_through = source_data_through_at or batch.source_data_through_at or now_ts
    fetched_at = last_fetched_at or now_ts
    batch_uuid = batch.batch_id or str(uuid.uuid4())

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingestion_batches (
              batch_id, source_system, tier, started_at, status,
              parser_version, mapping_version
            )
            VALUES (%s::uuid, %s, %s, %s, 'running', %s, %s)
            ON CONFLICT (batch_id) DO NOTHING;
            """,
            (
                batch_uuid,
                batch.source_system,
                tier,
                now_ts,
                batch.parser_version,
                batch.mapping_version,
            ),
        )

    release_id = create_staging_release(
        conn,
        source_system=batch.source_system,
        tier=tier,
        source_data_through_at=data_through,
        last_fetched_at=fetched_at,
        batch_id=batch_uuid,
    )

    resolved_quarantines = 0
    if validated_files:
        for file_role, sched in validated_files:
            resolved_quarantines += resolve_file_quarantines(
                conn,
                source_system=batch.source_system,
                file_role=file_role,
                schedule=sched,
            )

    quarantined_file_names: list[str] = []
    if quarantined_files:
        for file_role, sched, reason in quarantined_files:
            record_file_quarantine(
                conn,
                source_system=batch.source_system,
                batch_id=batch_uuid,
                file_role=file_role,
                schedule=sched,
                reason=reason,
            )
            quarantined_file_names.append(f"{file_role}:{sched}" if sched else file_role)

    whole_itemized_q, q_schedules, db_q_filings = _active_quarantines_for_source(
        conn, batch.source_system
    )
    all_q_filings = dict(batch.quarantined_filings)
    if quarantined_filings:
        all_q_filings.update(quarantined_filings)
    for f_id in db_q_filings:
        all_q_filings.setdefault(f_id, "Active filing quarantine")

    committees_by_id: dict[str, CommitteeDTO] = {
        c.committee_ns_id: c for c in batch.committees
    }
    bulk_upsert_committees(conn, list(committees_by_id.values()))
    known_committees: set[str] = set(committees_by_id.keys())
    if len(committees_by_id) >= 100:
        with conn.cursor() as cur:
            cur.execute("ANALYZE committees; ANALYZE release_watermarks;")

    # Prefetch existing active versions for this source_system so unchanged bulk reports
    # skip in O(1) without per-report WAN round-trips (huge speedup for nightly Neon syncs).
    existing_version_map: dict[tuple[str, str], dict[str, Any]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT rv.agency_filing_id, rv.agency_amendment_id,
                   rv.version_id, rv.logical_report_id, rv.tier, rv.is_verified,
                   rv.content_hash, rv.reconciliation_status, rv.version_status
            FROM report_versions rv
            WHERE rv.source_system = %s
              AND NOT rv.is_rolled_back;
            """,
            (batch.source_system,),
        )
        for row in cur.fetchall():
            existing_version_map[(row["agency_filing_id"], row["agency_amendment_id"])] = dict(row)

    lr_by_id: dict[str, LogicalReportDTO] = {
        lr.logical_report_id: lr for lr in batch.logical_reports
    }
    lines_by_version: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    for line in batch.lines:
        lines_by_version[line.version_id].append(line)

    if queue_filing_alerts is None:
        # Queue per-filing alerts automatically for fast tier & targeted batches;
        # for large bulk initial loads (>500), queue alerts on amendments while avoiding inbox flood.
        auto_queue_all = tier == "fast" or len(batch.versions) <= 500
    else:
        auto_queue_all = queue_filing_alerts

    reports_ingested = 0
    lines_ingested = 0
    unresolved_count = 0
    alerts_queued = 0

    for idx, version in enumerate(batch.versions):
        if idx in (100, 500, 2000) or (idx > 0 and idx % 5000 == 0):
            with conn.cursor() as cur:
                cur.execute(
                    "ANALYZE committees; ANALYZE logical_reports; ANALYZE report_versions; ANALYZE release_watermarks;"
                )
        lr = lr_by_id.get(version.logical_report_id)
        if lr is None:
            lr = LogicalReportDTO(
                logical_report_id=version.logical_report_id,
                source_system=version.source_system,
                committee_ns_id=f"{version.source_system}:filer:unknown",
                report_family="other",
                agency_report_type_id="0",
                agency_report_type_desc="Unknown",
                filing_year=version.agency_filed_at.year if version.agency_filed_at else now_ts.year,
            )
        v_lines = lines_by_version.get(version.version_id, [])

        # Fast-path skip when an identical, already-verified version exists in Postgres
        existing_row = existing_version_map.get(
            (version.agency_filing_id, version.agency_amendment_id)
        )
        if (
            existing_row is not None
            and not (existing_row["tier"] == "fast" and version.tier == "verified")
            and existing_row["reconciliation_status"] not in ("pending_verification", "quarantined")
            and version.agency_filing_id not in all_q_filings
            and not whole_itemized_q
            and not q_schedules
        ):
            norm_lines = apply_line_classification_rules(
                v_lines,
                source_system=lr.source_system,
                agency_report_type_id=lr.agency_report_type_id,
                report_family=lr.report_family,
            )
            v_check = version.model_copy(update={"version_status": existing_row["version_status"]})
            if compute_content_hash(v_check, norm_lines) == existing_row["content_hash"]:
                if existing_row["version_status"] == "unresolved":
                    unresolved_count += 1
                continue

        should_alert = auto_queue_all or bool(version.previous_agency_filing_id)
        ingested, is_unres, q_alerts = _ingest_single_version(
            conn,
            batch_id=batch_uuid,
            release_id=release_id,
            parser_version=batch.parser_version,
            mapping_version=batch.mapping_version,
            committee=committees_by_id.get(lr.committee_ns_id),
            logical_report=lr,
            version=version,
            lines=v_lines,
            file_hashes=batch.file_hashes,
            raw_archive_uris=batch.raw_archive_uris,
            observed_at=now_ts,
            whole_itemized_quarantined=whole_itemized_q,
            quarantined_schedules=q_schedules,
            quarantined_filings=all_q_filings,
            queue_alert=should_alert,
            known_committees=known_committees,
            adapter=adapter,
        )
        if ingested:
            reports_ingested += 1
            if not whole_itemized_q:
                lines_ingested += sum(1 for ln in v_lines if ln.schedule not in q_schedules)
        if is_unres:
            unresolved_count += 1
        alerts_queued += q_alerts

    # Optional historical amendment backfill via StateAdapter.fetch_filing_detail
    backfilled_versions = 0
    if adapter is not None and backfill_amendments > 0:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT rv.previous_agency_filing_id
                FROM report_versions rv
                WHERE rv.source_system = %s
                  AND NOT rv.is_rolled_back
                  AND rv.previous_agency_filing_id IS NOT NULL
                  AND rv.previous_agency_filing_id <> ''
                  AND rv.previous_agency_filing_id <> '0'
                  AND NOT EXISTS (
                    SELECT 1
                    FROM report_versions prior
                    WHERE prior.source_system = rv.source_system
                      AND prior.agency_filing_id = rv.previous_agency_filing_id
                      AND NOT prior.is_rolled_back
                  )
                LIMIT %s;
                """,
                (batch.source_system, backfill_amendments),
            )
            missing_prev_ids = [row["previous_agency_filing_id"] for row in cur.fetchall()]

        for prev_id in missing_prev_ids:
            bundle = adapter.fetch_filing_detail(prev_id)
            if bundle is None:
                continue
            upsert_committee(conn, bundle.committee, stub_only=True)
            for extra_c in bundle.extra_committees:
                upsert_committee(conn, extra_c, stub_only=True)
            ingested, is_unres, q_alerts = _ingest_single_version(
                conn,
                batch_id=batch_uuid,
                release_id=release_id,
                parser_version=batch.parser_version,
                mapping_version=batch.mapping_version,
                committee=bundle.committee,
                logical_report=bundle.logical_report,
                version=bundle.version,
                lines=bundle.lines,
                file_hashes=batch.file_hashes,
                raw_archive_uris=batch.raw_archive_uris,
                observed_at=now_ts,
                whole_itemized_quarantined=whole_itemized_q,
                quarantined_schedules=q_schedules,
                quarantined_filings=all_q_filings,
                queue_alert=False,
                known_committees=known_committees,
                adapter=adapter,
            )
            if ingested:
                backfilled_versions += 1
            if is_unres:
                unresolved_count += 1
            alerts_queued += q_alerts

    batch_status: Literal["committed", "partial_quarantine"] = (
        "partial_quarantine" if (quarantined_file_names or all_q_filings) else "committed"
    )

    publish_release(
        conn,
        release_id=release_id,
        verified_at=(now_ts if tier == "verified" and not quarantined_file_names else None),
    )

    covered_marked = apply_notice_coverage(conn, source_system=batch.source_system)

    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE ingestion_batches
            SET completed_at = now(),
                status = %s,
                notes = %s
            WHERE batch_id = %s::uuid;
            """,
            (
                batch_status,
                (
                    f"Quarantined: {', '.join(quarantined_file_names)}"
                    if quarantined_file_names
                    else None
                ),
                batch_uuid,
            ),
        )

    return IngestionResult(
        batch_id=batch_uuid,
        release_id=release_id,
        source_system=batch.source_system,
        tier=tier,
        status=batch_status,
        committees_upserted=len(committees_by_id),
        reports_ingested=reports_ingested,
        lines_ingested=lines_ingested,
        backfilled_versions=backfilled_versions,
        unresolved_count=unresolved_count,
        covered_notices_marked=covered_marked,
        quarantined_files=quarantined_file_names,
        resolved_quarantines=resolved_quarantines,
        alerts_queued=alerts_queued,
    )


def ingest_verified_from_adapter(
    conn: psycopg.Connection[Any],
    adapter: StateAdapter,
    *,
    cycle_year: int,
    data_dir: Path,
    backfill_amendments: int = 25,
    limit_reports: int | None = None,
) -> IngestionResult:
    """Download, validate fail-closed per file, parse, and publish Verified Tier bulk data."""
    manifest = adapter.fetch_bulk_manifest(cycle_year)
    batch_id = str(uuid.uuid4())
    extracted_paths: dict[str, Path] = {}
    file_hashes: dict[str, str] = {}
    raw_uris: dict[str, str] = {}

    dest_dir = data_dir / adapter.source_system / str(cycle_year)
    dest_dir.mkdir(parents=True, exist_ok=True)

    if (
        limit_reports is not None
        and limit_reports > 0
        and hasattr(adapter, "max_reports")
        and getattr(adapter, "max_reports") is None
    ):
        setattr(adapter, "max_reports", limit_reports)

    for archive in manifest.archives:
        dl = adapter.download_bulk_archive(archive, dest_dir)
        for role, fpath in dl.extracted_files.items():
            extracted_paths[role] = fpath
            file_hashes[role] = dl.file_sha256
            raw_uris[role] = str(dl.local_path)

    valid_paths: dict[str, Path] = {}
    validated_files: list[tuple[str, str | None]] = []
    quarantined_files: list[tuple[str, str | None, str]] = []

    for role, fpath in extracted_paths.items():
        validation = adapter.validate_file_schema(role, fpath)
        if validation.is_valid:
            valid_paths[role] = fpath
            validated_files.append((role, validation.schedule))
        else:
            reason = "; ".join(validation.errors) or f"Schema validation failed for {role}"
            quarantined_files.append((role, validation.schedule, reason))

    parsed_batch = adapter.parse_reports_and_lines(valid_paths, batch_id)
    parsed_batch.file_hashes.update(file_hashes)
    parsed_batch.raw_archive_uris.update(raw_uris)

    if limit_reports is not None and limit_reports > 0 and len(parsed_batch.versions) > limit_reports:
        kept_versions = parsed_batch.versions[:limit_reports]
        kept_vids = {v.version_id for v in kept_versions}
        kept_lr_ids = {v.logical_report_id for v in kept_versions}
        parsed_batch = parsed_batch.model_copy(
            update={
                "versions": kept_versions,
                "logical_reports": [
                    lr for lr in parsed_batch.logical_reports if lr.logical_report_id in kept_lr_ids
                ],
                "lines": [ln for ln in parsed_batch.lines if ln.version_id in kept_vids],
            }
        )

    return ingest_parsed_batch(
        conn,
        parsed_batch,
        tier="verified",
        source_data_through_at=manifest.source_data_through_at,
        last_fetched_at=manifest.fetched_at,
        quarantined_files=quarantined_files,
        quarantined_filings=parsed_batch.quarantined_filings,
        validated_files=validated_files,
        adapter=adapter,
        backfill_amendments=backfill_amendments,
    )


def ingest_fast_tier_from_adapter(
    conn: psycopg.Connection[Any],
    adapter: StateAdapter,
    *,
    limit: int = 200,
) -> IngestionResult:
    """Poll Fast Tier recent filings and publish cover-sheet stubs (verification pending)."""
    now_ts = utc_now()
    batch_id = str(uuid.uuid4())
    stubs = adapter.fetch_recent_index(limit=limit)

    committees: list[CommitteeDTO] = []
    logical_reports: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []

    latest_filed: datetime | None = None
    for stub in stubs:
        bundle: ParsedReportBundle | None = adapter.fetch_filing_detail(stub.agency_filing_id)
        if bundle is not None:
            committees.append(bundle.committee)
            committees.extend(bundle.extra_committees)
            logical_reports.append(bundle.logical_report)
            versions.append(
                bundle.version.model_copy(update={"tier": "fast", "is_verified": False})
            )
            lines.extend(bundle.lines)
            if bundle.version.agency_filed_at and (
                latest_filed is None or bundle.version.agency_filed_at > latest_filed
            ):
                latest_filed = bundle.version.agency_filed_at
        else:
            c = CommitteeDTO(
                committee_ns_id=stub.committee_ns_id,
                source_system=stub.source_system,
                agency_filer_id=stub.agency_filer_id,
                name=stub.committee_name,
                committee_type="candidate",
                official_url=adapter.official_committee_url(stub.agency_filer_id),
            )
            lr_id = f"{stub.source_system}:logical:{stub.agency_filing_id}"
            lr = LogicalReportDTO(
                logical_report_id=lr_id,
                source_system=stub.source_system,
                committee_ns_id=stub.committee_ns_id,
                report_family=stub.report_family,
                agency_report_type_id=stub.agency_report_type_id,
                agency_report_type_desc=stub.agency_report_type_desc,
                is_fast_notice=stub.is_fast_notice,
                filing_year=stub.filing_year,
                period_start=stub.period_start,
                period_end=stub.period_end,
            )
            rv = ReportVersionDTO(
                version_id=f"{stub.source_system}:report:{stub.agency_filing_id}",
                logical_report_id=lr_id,
                source_system=stub.source_system,
                agency_filing_id=stub.agency_filing_id,
                agency_amendment_id=stub.agency_amendment_id,
                previous_agency_filing_id=stub.previous_agency_filing_id,
                version_status="full_replacement" if stub.is_amendment else "original",
                agency_filed_at=stub.agency_filed_at,
                tier="fast",
                is_verified=False,
                raised_cents=stub.raised_cents,
                spent_cents=stub.spent_cents,
                official_url=stub.official_url,
                dataset_name="fast_index",
            )
            committees.append(c)
            logical_reports.append(lr)
            versions.append(rv)
            if stub.agency_filed_at and (latest_filed is None or stub.agency_filed_at > latest_filed):
                latest_filed = stub.agency_filed_at

    # Deduplicate committees by committee_ns_id
    dedup_committees = list({c.committee_ns_id: c for c in committees}.values())
    batch = ParsedBatch(
        source_system=adapter.source_system,
        batch_id=batch_id,
        parser_version=adapter.parser_version,
        mapping_version=adapter.mapping_version,
        source_data_through_at=latest_filed or now_ts,
        committees=dedup_committees,
        logical_reports=logical_reports,
        versions=versions,
        lines=lines,
    )
    return ingest_parsed_batch(
        conn,
        batch,
        tier="fast",
        source_data_through_at=latest_filed or now_ts,
        last_fetched_at=now_ts,
    )

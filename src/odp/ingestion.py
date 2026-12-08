"""Two-tier ingestion pipeline, per-file/per-filing quarantine, and backfill orchestration."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
import html as _html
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
    enqueue_alerts_batch,
    enqueue_unresolved_internal_alert,
)
from odp.lineage import (
    BulkLineageIndex,
    bulk_upsert_committees,
    bulk_upsert_logical_reports,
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
                   rv.content_hash, rv.reconciliation_status, rv.version_status,
                   rv.previous_agency_filing_id, rv.superseded_at, rv.first_seen_at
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
        # Never allow a Fast Tier (unverified) poll to downgrade or overwrite a Verified Tier record.
        if (existing["tier"] == "verified" or existing["is_verified"]) and (
            version.tier == "fast" or not version.is_verified
        ):
            return False, existing["version_status"] == "unresolved", 0

        existing_version_id = existing["version_id"]
        upgrading_fast_to_verified = (existing["tier"] == "fast") and (version.tier == "verified")
        eff_prev_id = version.previous_agency_filing_id or existing["previous_agency_filing_id"]
        eff_version_status = existing["version_status"]
        if upgrading_fast_to_verified and existing["version_status"] != "unresolved":
            if version.version_status != "original":
                eff_version_status = version.version_status
            elif eff_prev_id:
                eff_version_status = "full_replacement"

        version_for_recon = version.model_copy(
            update={
                "version_status": eff_version_status,
                "previous_agency_filing_id": eff_prev_id,
            }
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
                      previous_agency_filing_id = COALESCE(%s, previous_agency_filing_id),
                      version_status = %s,
                      amendment_reason = COALESCE(%s, amendment_reason),
                      agency_filed_at = COALESCE(%s, agency_filed_at),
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
                        eff_prev_id,
                        eff_version_status,
                        version.amendment_reason,
                        version.agency_filed_at,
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
                if (
                    upgrading_fast_to_verified
                    and eff_prev_id
                    and not existing["previous_agency_filing_id"]
                    and eff_version_status != "unresolved"
                ):
                    cur.execute(
                        """
                        UPDATE report_versions
                        SET
                          superseded_at = GREATEST(%s, first_seen_at),
                          superseded_by_release_id = %s
                        WHERE source_system = %s
                          AND agency_filing_id = %s
                          AND NOT is_rolled_back
                          AND superseded_at IS NULL
                          AND version_id <> %s;
                        """,
                        (
                            existing["first_seen_at"],
                            release_id,
                            version.source_system,
                            eff_prev_id,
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
            return True, eff_version_status == "unresolved", 0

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


def _bulk_insert_source_evidence(
    conn: psycopg.Connection[Any],
    rows: list[tuple[Any, ...]],
) -> None:
    if not rows:
        return
    dedup: dict[str, tuple[Any, ...]] = {}
    for row in rows:
        dedup.setdefault(row[0], row)
    vals = list(dedup.values())
    sql = """
        INSERT INTO source_evidence (
          source_evidence_id, source_system, dataset_name, batch_id,
          file_sha256, parser_version, mapping_version,
          row_locator, official_ns_id, raw_archive_uri, observed_at
        )
        VALUES (%s, %s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source_evidence_id) DO NOTHING;
    """
    with conn.cursor() as cur:
        for idx in range(0, len(vals), 1000):
            cur.executemany(sql, vals[idx : idx + 1000])


def _sanitize_copy_row(row: tuple[Any, ...]) -> tuple[Any, ...]:
    """Strip PostgreSQL-illegal NUL (0x00) bytes from any text column before COPY."""
    if not any(isinstance(v, str) and "\x00" in v for v in row):
        return row
    return tuple(v.replace("\x00", "") if isinstance(v, str) else v for v in row)


def _copy_report_versions(
    conn: psycopg.Connection[Any],
    rows: list[tuple[Any, ...]],
) -> None:
    if not rows:
        return
    with conn.cursor() as cur:
        with cur.copy(
            """
            COPY report_versions (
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
            ) FROM STDIN
            """
        ) as cp:
            for row in rows:
                cp.write_row(_sanitize_copy_row(row))


def _copy_reported_lines_raw(
    conn: psycopg.Connection[Any],
    rows: list[tuple[Any, ...]],
) -> None:
    if not rows:
        return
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
            for row in rows:
                cp.write_row(_sanitize_copy_row(row))


def ingest_parsed_batches_stream(
    conn: psycopg.Connection[Any],
    batches: Iterable[ParsedBatch],
    *,
    source_system: str,
    batch_id: str,
    parser_version: str,
    mapping_version: str,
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
    file_hashes: dict[str, str] | None = None,
    raw_archive_uris: dict[str, str] | None = None,
) -> IngestionResult:
    """
    Persist one or more ParsedBatch chunks atomically behind a SINGLE staging -> published
    release_watermark using BulkLineageIndex + PostgreSQL COPY streaming (100x faster over WAN
    and bounded peak RAM for multi-million-row full state cycles).
    """
    now_ts = observed_at or utc_now()
    data_through = source_data_through_at or now_ts
    fetched_at = last_fetched_at or now_ts
    batch_uuid = batch_id or str(uuid.uuid4())
    merged_file_hashes: dict[str, str] = dict(file_hashes or {})
    merged_raw_uris: dict[str, str] = dict(raw_archive_uris or {})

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
                source_system,
                tier,
                now_ts,
                parser_version,
                mapping_version,
            ),
        )

    release_id = create_staging_release(
        conn,
        source_system=source_system,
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
                source_system=source_system,
                file_role=file_role,
                schedule=sched,
            )

    quarantined_file_names: list[str] = []
    if quarantined_files:
        for file_role, sched, reason in quarantined_files:
            record_file_quarantine(
                conn,
                source_system=source_system,
                batch_id=batch_uuid,
                file_role=file_role,
                schedule=sched,
                reason=reason,
            )
            quarantined_file_names.append(f"{file_role}:{sched}" if sched else file_role)

    whole_itemized_q, q_schedules, db_q_filings = _active_quarantines_for_source(
        conn, source_system
    )
    all_q_filings: dict[str, str] = dict(quarantined_filings or {})
    for f_id in db_q_filings:
        all_q_filings.setdefault(f_id, "Active filing quarantine")

    # Load existing committees & bitemporal lineage ONCE for the entire state!
    known_committees: set[str] = set()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT committee_ns_id FROM committees WHERE source_system = %s;",
            (source_system,),
        )
        known_committees.update(row["committee_ns_id"] for row in cur.fetchall())

    lineage_idx = BulkLineageIndex.load(conn, source_system)
    committees_upserted_ids: set[str] = set()
    committees_cache: dict[str, CommitteeDTO] = {}

    reports_ingested = 0
    lines_ingested = 0
    unresolved_count = 0
    alerts_queued = 0

    # Staging buffers flushed cleanly via COPY + batched executemany
    buf_stub_comms: list[CommitteeDTO] = []
    buf_evidence: list[tuple[Any, ...]] = []
    buf_lrs: list[LogicalReportDTO] = []
    buf_versions: list[tuple[Any, ...]] = []
    buf_lines: list[tuple[Any, ...]] = []
    buf_quarantines: list[tuple[str, str]] = []
    buf_alerts: list[dict[str, Any]] = []

    def flush_buffers() -> None:
        nonlocal alerts_queued
        if buf_stub_comms:
            bulk_upsert_committees(conn, buf_stub_comms, stub_only=True)
            buf_stub_comms.clear()
        if buf_evidence:
            _bulk_insert_source_evidence(conn, buf_evidence)
            buf_evidence.clear()
        if buf_lrs:
            bulk_upsert_logical_reports(conn, buf_lrs)
            buf_lrs.clear()
        if buf_versions:
            _copy_report_versions(conn, buf_versions)
            buf_versions.clear()
        lineage_idx.flush_updates(conn)
        if buf_lines:
            _copy_reported_lines_raw(conn, buf_lines)
            buf_lines.clear()
        if buf_quarantines:
            for q_fid, q_reason in buf_quarantines:
                quarantine_filing(
                    conn,
                    source_system=source_system,
                    batch_id=batch_uuid,
                    agency_filing_id=q_fid,
                    reason=q_reason,
                )
            buf_quarantines.clear()
        if buf_alerts:
            alerts_queued += enqueue_alerts_batch(
                conn, source_system=source_system, alerts=buf_alerts
            )
            buf_alerts.clear()

    for chunk in batches:
        if chunk.file_hashes:
            merged_file_hashes.update(chunk.file_hashes)
        if chunk.raw_archive_uris:
            merged_raw_uris.update(chunk.raw_archive_uris)
        if chunk.quarantined_filings:
            all_q_filings.update(chunk.quarantined_filings)
        if chunk.source_data_through_at and chunk.source_data_through_at > data_through:
            data_through = chunk.source_data_through_at

        chunk_comms = {c.committee_ns_id: c for c in chunk.committees}
        if chunk_comms:
            bulk_upsert_committees(conn, list(chunk_comms.values()))
            known_committees.update(chunk_comms.keys())
            committees_upserted_ids.update(chunk_comms.keys())
            committees_cache.update(chunk_comms)

        lr_by_id: dict[str, LogicalReportDTO] = {
            lr.logical_report_id: lr for lr in chunk.logical_reports
        }
        lines_by_version: dict[str, list[ReportedLineDTO]] = defaultdict(list)
        for line in chunk.lines:
            lines_by_version[line.version_id].append(line)

        if queue_filing_alerts is None:
            auto_queue_all = tier == "fast" or len(chunk.versions) <= 500
        else:
            auto_queue_all = queue_filing_alerts

        for version in chunk.versions:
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

            # Check existing version in O(1) via BulkLineageIndex
            existing_row = lineage_idx.by_key.get(
                (version.agency_filing_id, version.agency_amendment_id)
            )
            if existing_row is not None:
                # Never allow a Fast Tier (unverified) poll to downgrade or overwrite a Verified Tier record.
                if (existing_row["tier"] == "verified" or existing_row["is_verified"]) and (
                    version.tier == "fast" or not version.is_verified
                ):
                    if existing_row["version_status"] == "unresolved":
                        unresolved_count += 1
                    continue

                if (
                    not (existing_row["tier"] == "fast" and version.tier == "verified")
                    and existing_row["reconciliation_status"]
                    not in ("pending_verification", "quarantined")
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
                    v_check = version.model_copy(
                        update={"version_status": existing_row["version_status"]}
                    )
                    if compute_content_hash(v_check, norm_lines) == existing_row["content_hash"]:
                        if existing_row["version_status"] == "unresolved":
                            unresolved_count += 1
                        continue

                # Existing row needs upgrade/update: flush pending COPY buffers first for strict consistency
                flush_buffers()
                should_alert = auto_queue_all or bool(version.previous_agency_filing_id)
                ingested, is_unres, q_alerts = _ingest_single_version(
                    conn,
                    batch_id=batch_uuid,
                    release_id=release_id,
                    parser_version=chunk.parser_version,
                    mapping_version=chunk.mapping_version,
                    committee=committees_cache.get(lr.committee_ns_id),
                    logical_report=lr,
                    version=version,
                    lines=v_lines,
                    file_hashes=merged_file_hashes,
                    raw_archive_uris=merged_raw_uris,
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
                    if existing_row["tier"] == "fast" and version.tier == "verified":
                        existing_row["tier"] = version.tier
                        existing_row["is_verified"] = version.is_verified
                        eff_prev = version.previous_agency_filing_id or existing_row.get(
                            "previous_agency_filing_id"
                        )
                        if eff_prev and not existing_row.get("previous_agency_filing_id"):
                            existing_row["previous_agency_filing_id"] = eff_prev
                            lineage_idx.by_prev_filing_id.setdefault(eff_prev, []).append(
                                existing_row
                            )
                        if existing_row["version_status"] != "unresolved":
                            if version.version_status != "original":
                                existing_row["version_status"] = version.version_status
                            elif eff_prev:
                                existing_row["version_status"] = "full_replacement"
                if is_unres:
                    unresolved_count += 1
                alerts_queued += q_alerts
                continue

            # New version fast bulk path (zero per-version SQL round-trips!)
            committee = committees_cache.get(lr.committee_ns_id)
            if lr.committee_ns_id not in known_committees:
                filer_id = lr.committee_ns_id.split(":")[-1]
                stub_url = (
                    committee.official_url
                    if committee
                    else (adapter.official_committee_url(filer_id) if adapter else "")
                )
                buf_stub_comms.append(
                    CommitteeDTO(
                        committee_ns_id=lr.committee_ns_id,
                        source_system=lr.source_system,
                        agency_filer_id=filer_id,
                        name=committee.name if committee else f"Committee {filer_id}",
                        committee_type="non_registered",
                        official_url=stub_url,
                    )
                )
                known_committees.add(lr.committee_ns_id)

            if lr.filer_ns_id and lr.filer_ns_id != lr.committee_ns_id and lr.filer_ns_id not in known_committees:
                dep_filer_id = lr.filer_ns_id.split(":")[-1]
                buf_stub_comms.append(
                    CommitteeDTO(
                        committee_ns_id=lr.filer_ns_id,
                        source_system=lr.source_system,
                        agency_filer_id=dep_filer_id,
                        name=f"Committee {dep_filer_id}",
                        committee_type="non_registered",
                        official_url=(adapter.official_committee_url(dep_filer_id) if adapter else ""),
                    )
                )
                known_committees.add(lr.filer_ns_id)

            evidence_id = f"{version.source_system}:ev:{batch_uuid}:{version.agency_filing_id}:{version.agency_amendment_id or '0'}"
            file_sha256 = (
                version.file_sha256
                or merged_file_hashes.get(version.dataset_name)
                or merged_file_hashes.get("reports")
                or hashlib.sha256(evidence_id.encode("utf-8")).hexdigest()
            )
            raw_uri = (
                version.raw_archive_uri
                or merged_raw_uris.get(version.dataset_name)
                or merged_raw_uris.get("reports")
            )
            buf_evidence.append(
                (
                    evidence_id,
                    version.source_system,
                    version.dataset_name,
                    batch_uuid,
                    file_sha256,
                    chunk.parser_version,
                    chunk.mapping_version,
                    version.row_locator or f"filing:{version.agency_filing_id}",
                    version.version_id,
                    raw_uri,
                    now_ts,
                )
            )

            normalized_lines = apply_line_classification_rules(
                v_lines,
                source_system=lr.source_system,
                agency_report_type_id=lr.agency_report_type_id,
                report_family=lr.report_family,
            )
            allowed_lines = [
                line
                for line in normalized_lines
                if not whole_itemized_q and line.schedule not in q_schedules
            ]
            is_filing_q = version.agency_filing_id in all_q_filings
            has_file_q = whole_itemized_q or bool(q_schedules)

            resolved_lr, first_seen_at, superseded_at, superseded_by_release_id, lineage_res = (
                lineage_idx.resolve_new_version(
                    logical_report=lr,
                    version=version,
                    release_id=release_id,
                    observed_at=now_ts,
                )
            )
            buf_lrs.append(resolved_lr)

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
                quarantined_schedules=q_schedules,
                is_itemized_quarantined=has_file_q and version.tier == "verified",
                is_filing_quarantined=is_filing_q,
            )
            content_hash = compute_content_hash(version_resolved, allowed_lines)
            if version_resolved.version_id in lineage_idx.by_version_id:
                lineage_idx.by_version_id[version_resolved.version_id]["content_hash"] = content_hash
                lineage_idx.by_version_id[version_resolved.version_id]["reconciliation_status"] = recon.reconciliation_status

            buf_versions.append(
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
                    False,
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
                )
            )

            seen_line_keys: set[tuple[str, str]] = set()
            for ln in allowed_lines:
                lkey = (ln.agency_item_id, ln.schedule)
                if lkey in seen_line_keys:
                    continue
                seen_line_keys.add(lkey)
                buf_lines.append(
                    (
                        version_resolved.version_id,
                        evidence_id,
                        ln.source_system,
                        ln.agency_item_id,
                        ln.schedule,
                        ln.tx_code,
                        ln.tx_code_desc,
                        ln.tx_date,
                        ln.amount_cents,
                        ln.direction,
                        ln.is_subitem,
                        ln.is_excluded_from_cover,
                        ln.participant_role,
                        ln.entity_kind,
                        ln.participant_name,
                        ln.participant_first_name,
                        ln.participant_last_name,
                        ln.participant_ns_committee_id,
                        ln.targeted_candidate_ns_id,
                        ln.targeted_candidate_name,
                        ln.is_supported,
                        ln.reported_employer,
                        ln.reported_occupation,
                        ln.city,
                        ln.state,
                        ln.zip_code,
                        ln.raw_street_address,
                        ln.purpose_description,
                        ln.tender_type,
                        ensure_line_fingerprint(ln),
                    )
                )

            if is_filing_q:
                buf_quarantines.append(
                    (version_resolved.agency_filing_id, all_q_filings[version_resolved.agency_filing_id])
                )

            reports_ingested += 1
            lines_ingested += len(seen_line_keys)
            if lineage_res.version_status == "unresolved":
                unresolved_count += 1
                comm_name = committee.name if committee else resolved_lr.committee_ns_id
                reason_str = lineage_res.notes or "Conflicting or unlinked overlapping period reports"
                buf_alerts.append(
                    {
                        "agency_filing_id": version_resolved.agency_filing_id,
                        "agency_amendment_id": version_resolved.agency_amendment_id,
                        "content_hash": hashlib.sha256(
                            f"unresolved_internal|{version_resolved.version_id}|{reason_str}".encode("utf-8")
                        ).hexdigest(),
                        "alert_kind": "unresolved_internal",
                        "committee_ns_id": resolved_lr.committee_ns_id,
                        "version_id": version_resolved.version_id,
                        "subject": f"[INTERNAL] Unresolved Lineage Withheld: {comm_name} (#{version_resolved.agency_filing_id})",
                        "body_text": (
                            f"Internal notice: unresolved lineage for {comm_name} ({resolved_lr.committee_ns_id}), "
                            f"filing #{version_resolved.agency_filing_id}. Reason: {reason_str}. "
                            f"Totals withheld pending resolution. Official URL: {version_resolved.official_url}"
                        ),
                        "body_html": (
                            f"<p><strong>Internal notice:</strong> unresolved lineage for "
                            f"{_html.escape(comm_name)} ({_html.escape(resolved_lr.committee_ns_id)}), "
                            f"filing #{_html.escape(version_resolved.agency_filing_id)}. {_html.escape(reason_str)}. "
                            f"<a href=\"{_html.escape(version_resolved.official_url)}\">Official agency record</a></p>"
                        ),
                        "status": "pending",
                    }
                )
            elif (auto_queue_all or bool(version.previous_agency_filing_id)) and not is_filing_q and superseded_at is None:
                comm_name = committee.name if committee else resolved_lr.committee_ns_id
                prior_raised: int | None = None
                prior_spent: int | None = None
                if lineage_res.superseded_version_ids:
                    prior_ent = lineage_idx.by_version_id.get(lineage_res.superseded_version_ids[0])
                    if prior_ent:
                        prior_raised = prior_ent.get("raised_cents")
                        prior_spent = prior_ent.get("spent_cents")
                subject, body_text, body_html = build_filing_alert_copy(
                    committee_name=comm_name,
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
                buf_alerts.append(
                    {
                        "agency_filing_id": version_resolved.agency_filing_id,
                        "agency_amendment_id": version_resolved.agency_amendment_id,
                        "content_hash": content_hash,
                        "alert_kind": alert_kind,
                        "committee_ns_id": resolved_lr.committee_ns_id,
                        "version_id": version_resolved.version_id,
                        "subject": subject,
                        "body_text": body_text,
                        "body_html": body_html,
                        "status": "pending",
                    }
                )

            if len(buf_versions) >= 2500 or len(buf_lines) >= 50000:
                flush_buffers()

        flush_buffers()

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
                (source_system, backfill_amendments),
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
                parser_version=parser_version,
                mapping_version=mapping_version,
                committee=bundle.committee,
                logical_report=bundle.logical_report,
                version=bundle.version,
                lines=bundle.lines,
                file_hashes=merged_file_hashes,
                raw_archive_uris=merged_raw_uris,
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

    covered_marked = apply_notice_coverage(conn, source_system=source_system)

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
        source_system=source_system,
        tier=tier,
        status=batch_status,
        committees_upserted=len(committees_upserted_ids),
        reports_ingested=reports_ingested,
        lines_ingested=lines_ingested,
        backfilled_versions=backfilled_versions,
        unresolved_count=unresolved_count,
        covered_notices_marked=covered_marked,
        quarantined_files=quarantined_file_names,
        resolved_quarantines=resolved_quarantines,
        alerts_queued=alerts_queued,
    )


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
    return ingest_parsed_batches_stream(
        conn,
        [batch],
        source_system=batch.source_system,
        batch_id=batch.batch_id or str(uuid.uuid4()),
        parser_version=batch.parser_version,
        mapping_version=batch.mapping_version,
        tier=tier,
        source_data_through_at=source_data_through_at or batch.source_data_through_at,
        last_fetched_at=last_fetched_at,
        observed_at=observed_at,
        quarantined_files=quarantined_files,
        quarantined_filings=quarantined_filings,
        validated_files=validated_files,
        adapter=adapter,
        backfill_amendments=backfill_amendments,
        queue_filing_alerts=queue_filing_alerts,
        file_hashes=batch.file_hashes,
        raw_archive_uris=batch.raw_archive_uris,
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

    if (
        (limit_reports is None or limit_reports <= 0)
        and hasattr(adapter, "iter_parsed_batches")
    ):
        return ingest_parsed_batches_stream(
            conn,
            adapter.iter_parsed_batches(valid_paths, batch_id),
            source_system=adapter.source_system,
            batch_id=batch_id,
            parser_version=adapter.parser_version,
            mapping_version=adapter.mapping_version,
            tier="verified",
            source_data_through_at=manifest.source_data_through_at,
            last_fetched_at=manifest.fetched_at,
            quarantined_files=quarantined_files,
            validated_files=validated_files,
            adapter=adapter,
            backfill_amendments=backfill_amendments,
            file_hashes=file_hashes,
            raw_archive_uris=raw_uris,
        )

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

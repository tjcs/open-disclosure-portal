"""Bitemporal lineage resolution, release watermarks, rollback, and backfill anchoring."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg

from adapters.base import CommitteeDTO, LogicalReportDTO, ReportVersionDTO
from odp.models import LineageResolution

# Itemization-only / multi-account families where overlapping statement dates are legitimate
NON_EXCLUSIVE_PERIOD_FAMILIES = frozenset(
    {"credit_card", "reimbursement", "subvendor", "ie_misc"}
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def create_staging_release(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    tier: str,
    source_data_through_at: datetime,
    last_fetched_at: datetime,
    batch_id: str | None = None,
) -> int:
    """Create a release_watermarks row in 'staging' status and return its release_id."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO release_watermarks (
              source_system, tier, status, source_data_through_at, last_fetched_at, batch_id
            )
            VALUES (%s, %s, 'staging', %s, %s, %s::uuid)
            RETURNING release_id;
            """,
            (source_system, tier, source_data_through_at, last_fetched_at, batch_id),
        )
        row = cur.fetchone()
        return int(row["release_id"])


def publish_release(
    conn: psycopg.Connection[Any],
    *,
    release_id: int,
    verified_at: datetime | None = None,
    set_verified_now: bool = False,
) -> None:
    """Atomically promote a staging release_watermark to 'published'."""
    with conn.cursor() as cur:
        if verified_at is not None:
            cur.execute(
                """
                UPDATE release_watermarks
                SET status = 'published',
                    verified_at = %s::timestamptz
                WHERE release_id = %s
                  AND status = 'staging';
                """,
                (verified_at, release_id),
            )
        elif set_verified_now:
            cur.execute(
                """
                UPDATE release_watermarks
                SET status = 'published',
                    verified_at = COALESCE(verified_at, now())
                WHERE release_id = %s
                  AND status = 'staging';
                """,
                (release_id,),
            )
        else:
            cur.execute(
                """
                UPDATE release_watermarks
                SET status = 'published'
                WHERE release_id = %s
                  AND status = 'staging';
                """,
                (release_id,),
            )


def rollback_release(
    conn: psycopg.Connection[Any],
    *,
    release_id: int,
    reason: str,
) -> dict[str, int]:
    """
    Atomically roll back a release watermark and revert supersession pointers.

    - Marks release_watermarks.status = 'rolled_back', rolled_back_at = now(), rollback_reason = reason.
    - Sets report_versions.is_rolled_back = TRUE WHERE release_id = release_id.
    - Reverts superseded_at = NULL, superseded_by_release_id = NULL WHERE superseded_by_release_id = release_id.
    - Leaves suppressions and tombstone_audit_log completely intact.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE release_watermarks
            SET
              status = 'rolled_back',
              rolled_back_at = now(),
              rollback_reason = %s
            WHERE release_id = %s
              AND status <> 'rolled_back';
            """,
            (reason, release_id),
        )
        watermarks_updated = cur.rowcount or 0

        cur.execute(
            """
            UPDATE report_versions
            SET is_rolled_back = TRUE
            WHERE release_id = %s
              AND NOT is_rolled_back;
            """,
            (release_id,),
        )
        versions_rolled_back = cur.rowcount or 0

        cur.execute(
            """
            UPDATE report_versions
            SET
              superseded_at = NULL,
              superseded_by_release_id = NULL
            WHERE superseded_by_release_id = %s;
            """,
            (release_id,),
        )
        reverted_supersessions = cur.rowcount or 0

    return {
        "watermarks_updated": watermarks_updated,
        "versions_rolled_back": versions_rolled_back,
        "reverted_supersessions": reverted_supersessions,
    }


def upsert_committee(
    conn: psycopg.Connection[Any],
    committee: CommitteeDTO,
    *,
    stub_only: bool = False,
) -> None:
    """Insert or update a committee row. With stub_only=True, never overwrites existing full metadata."""
    with conn.cursor() as cur:
        if stub_only:
            cur.execute(
                """
                INSERT INTO committees (
                  committee_ns_id, source_system, agency_filer_id, name,
                  candidate_first_name, candidate_last_name, account_type_code,
                  committee_type, office_sought, district_name, party,
                  city, state, zip_code, raw_street_address,
                  organization_date, closed_date, is_active, related_candidate_ns_id,
                  official_url
                )
                VALUES (
                  %s, %s, %s, %s,
                  %s, %s, %s,
                  %s, %s, %s, %s,
                  %s, %s, %s, %s,
                  %s, %s, %s, %s,
                  %s
                )
                ON CONFLICT (committee_ns_id) DO NOTHING;
                """,
                (
                    committee.committee_ns_id,
                    committee.source_system,
                    committee.agency_filer_id,
                    committee.name,
                    committee.candidate_first_name,
                    committee.candidate_last_name,
                    committee.account_type_code,
                    committee.committee_type,
                    committee.office_sought,
                    committee.district_name,
                    committee.party,
                    committee.city,
                    committee.state,
                    committee.zip_code,
                    committee.raw_street_address,
                    committee.organization_date,
                    committee.closed_date,
                    committee.is_active,
                    committee.related_candidate_ns_id,
                    committee.official_url,
                ),
            )
        else:
            cur.execute(
                """
                INSERT INTO committees (
                  committee_ns_id, source_system, agency_filer_id, name,
                  candidate_first_name, candidate_last_name, account_type_code,
                  committee_type, office_sought, district_name, party,
                  city, state, zip_code, raw_street_address,
                  organization_date, closed_date, is_active, related_candidate_ns_id,
                  official_url
                )
                VALUES (
                  %s, %s, %s, %s,
                  %s, %s, %s,
                  %s, %s, %s, %s,
                  %s, %s, %s, %s,
                  %s, %s, %s, %s,
                  %s
                )
                ON CONFLICT (committee_ns_id) DO UPDATE SET
                  name = EXCLUDED.name,
                  candidate_first_name = COALESCE(EXCLUDED.candidate_first_name, committees.candidate_first_name),
                  candidate_last_name = COALESCE(EXCLUDED.candidate_last_name, committees.candidate_last_name),
                  account_type_code = COALESCE(EXCLUDED.account_type_code, committees.account_type_code),
                  committee_type = EXCLUDED.committee_type,
                  office_sought = COALESCE(EXCLUDED.office_sought, committees.office_sought),
                  district_name = COALESCE(EXCLUDED.district_name, committees.district_name),
                  party = COALESCE(EXCLUDED.party, committees.party),
                  city = COALESCE(EXCLUDED.city, committees.city),
                  state = COALESCE(EXCLUDED.state, committees.state),
                  zip_code = COALESCE(EXCLUDED.zip_code, committees.zip_code),
                  raw_street_address = COALESCE(EXCLUDED.raw_street_address, committees.raw_street_address),
                  organization_date = COALESCE(EXCLUDED.organization_date, committees.organization_date),
                  closed_date = COALESCE(EXCLUDED.closed_date, committees.closed_date),
                  is_active = EXCLUDED.is_active,
                  related_candidate_ns_id = COALESCE(EXCLUDED.related_candidate_ns_id, committees.related_candidate_ns_id),
                  official_url = EXCLUDED.official_url,
                  updated_at = now();
                """,
                (
                    committee.committee_ns_id,
                    committee.source_system,
                    committee.agency_filer_id,
                    committee.name,
                    committee.candidate_first_name,
                    committee.candidate_last_name,
                    committee.account_type_code,
                    committee.committee_type,
                    committee.office_sought,
                    committee.district_name,
                    committee.party,
                    committee.city,
                    committee.state,
                    committee.zip_code,
                    committee.raw_street_address,
                    committee.organization_date,
                    committee.closed_date,
                    committee.is_active,
                    committee.related_candidate_ns_id,
                    committee.official_url,
                ),
            )


def bulk_upsert_committees(
    conn: psycopg.Connection[Any],
    committees: list[CommitteeDTO],
) -> None:
    """Batch upsert committees using psycopg3 pipelined executemany (fast over WAN/Neon)."""
    if not committees:
        return
    rows = [
        (
            c.committee_ns_id,
            c.source_system,
            c.agency_filer_id,
            c.name,
            c.candidate_first_name,
            c.candidate_last_name,
            c.account_type_code,
            c.committee_type,
            c.office_sought,
            c.district_name,
            c.party,
            c.city,
            c.state,
            c.zip_code,
            c.raw_street_address,
            c.organization_date,
            c.closed_date,
            c.is_active,
            c.related_candidate_ns_id,
            c.official_url,
        )
        for c in committees
    ]
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO committees (
              committee_ns_id, source_system, agency_filer_id, name,
              candidate_first_name, candidate_last_name, account_type_code,
              committee_type, office_sought, district_name, party,
              city, state, zip_code, raw_street_address,
              organization_date, closed_date, is_active, related_candidate_ns_id,
              official_url
            )
            VALUES (
              %s, %s, %s, %s,
              %s, %s, %s,
              %s, %s, %s, %s,
              %s, %s, %s, %s,
              %s, %s, %s, %s,
              %s
            )
            ON CONFLICT (committee_ns_id) DO UPDATE SET
              name = EXCLUDED.name,
              candidate_first_name = COALESCE(EXCLUDED.candidate_first_name, committees.candidate_first_name),
              candidate_last_name = COALESCE(EXCLUDED.candidate_last_name, committees.candidate_last_name),
              account_type_code = COALESCE(EXCLUDED.account_type_code, committees.account_type_code),
              committee_type = EXCLUDED.committee_type,
              office_sought = COALESCE(EXCLUDED.office_sought, committees.office_sought),
              district_name = COALESCE(EXCLUDED.district_name, committees.district_name),
              party = COALESCE(EXCLUDED.party, committees.party),
              city = COALESCE(EXCLUDED.city, committees.city),
              state = COALESCE(EXCLUDED.state, committees.state),
              zip_code = COALESCE(EXCLUDED.zip_code, committees.zip_code),
              raw_street_address = COALESCE(EXCLUDED.raw_street_address, committees.raw_street_address),
              organization_date = COALESCE(EXCLUDED.organization_date, committees.organization_date),
              closed_date = COALESCE(EXCLUDED.closed_date, committees.closed_date),
              is_active = EXCLUDED.is_active,
              related_candidate_ns_id = COALESCE(EXCLUDED.related_candidate_ns_id, committees.related_candidate_ns_id),
              official_url = EXCLUDED.official_url,
              updated_at = now();
            """,
            rows,
        )


def ensure_stub_committee(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
    committee_ns_id: str,
    agency_filer_id: str | None = None,
    name: str | None = None,
    official_url: str = "",
) -> None:
    """Upsert a minimal committee stub prior to logical_reports insert so FK checks never fail."""
    filer_id = agency_filer_id or committee_ns_id.split(":")[-1]
    stub = CommitteeDTO(
        committee_ns_id=committee_ns_id,
        source_system=source_system,
        agency_filer_id=filer_id,
        name=name or f"Committee {filer_id}",
        committee_type="non_registered",
        official_url=official_url,
    )
    upsert_committee(conn, stub, stub_only=True)


def upsert_logical_report(
    conn: psycopg.Connection[Any],
    logical_report: LogicalReportDTO,
) -> None:
    """Insert or enrich a logical_reports record."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO logical_reports (
              logical_report_id, source_system, committee_ns_id, filer_ns_id,
              report_family, agency_report_type_id, agency_report_type_desc,
              is_fast_notice, filing_year, period_start, period_end
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (logical_report_id) DO UPDATE SET
              filer_ns_id = COALESCE(EXCLUDED.filer_ns_id, logical_reports.filer_ns_id),
              period_start = COALESCE(EXCLUDED.period_start, logical_reports.period_start),
              period_end = COALESCE(EXCLUDED.period_end, logical_reports.period_end),
              agency_report_type_desc = EXCLUDED.agency_report_type_desc;
            """,
            (
                logical_report.logical_report_id,
                logical_report.source_system,
                logical_report.committee_ns_id,
                logical_report.filer_ns_id,
                logical_report.report_family,
                logical_report.agency_report_type_id,
                logical_report.agency_report_type_desc,
                logical_report.is_fast_notice,
                logical_report.filing_year,
                logical_report.period_start,
                logical_report.period_end,
            ),
        )


def resolve_lineage_for_version(
    conn: psycopg.Connection[Any],
    *,
    logical_report: LogicalReportDTO,
    version: ReportVersionDTO,
    release_id: int,
    observed_at: datetime,
) -> tuple[LogicalReportDTO, datetime, datetime | None, int | None, LineageResolution]:
    """
    Determine canonical logical_report_id, bitemporal timestamps, supersession targets,
    and conflict/unresolved status for an incoming report version.

    Returns:
      (resolved_logical_report, first_seen_at, superseded_at, superseded_by_release_id, resolution)
    """
    first_seen_at = observed_at
    superseded_at: datetime | None = None
    superseded_by_release_id: int | None = None
    superseded_ids: list[str] = []
    conflicting_ids: list[str] = []
    backfill_child_id: str | None = None
    resolved_status = version.version_status

    with conn.cursor() as cur:
        # 1. Check if a child report already exists pointing to this filing via previous_agency_filing_id
        #    (historical amendment backfill case, e.g. 1048407 backfilled after 1056204)
        cur.execute(
            """
            SELECT rv.version_id, rv.logical_report_id, rv.first_seen_at, rv.release_id, rv.agency_filing_id
            FROM report_versions rv
            INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
            WHERE rv.source_system = %s
              AND NOT rv.is_rolled_back
              AND rw.status <> 'rolled_back'
              AND rv.previous_agency_filing_id = %s
            ORDER BY rv.first_seen_at ASC
            LIMIT 1;
            """,
            (version.source_system, version.agency_filing_id),
        )
        child_tip = cur.fetchone()
        if child_tip is not None:
            tip_first_seen: datetime = child_tip["first_seen_at"]
            one_sec_before_tip = tip_first_seen - timedelta(seconds=1)
            if version.agency_filed_at is not None and version.agency_filed_at <= one_sec_before_tip:
                first_seen_at = version.agency_filed_at
            else:
                first_seen_at = one_sec_before_tip
            superseded_at = tip_first_seen
            superseded_by_release_id = int(child_tip["release_id"])
            backfill_child_id = child_tip["version_id"]
            if logical_report.logical_report_id != child_tip["logical_report_id"]:
                logical_report = logical_report.model_copy(
                    update={"logical_report_id": child_tip["logical_report_id"]}
                )
            if resolved_status == "unresolved":
                resolved_status = "original"
            return (
                logical_report,
                first_seen_at,
                superseded_at,
                superseded_by_release_id,
                LineageResolution(
                    version_id=version.version_id,
                    logical_report_id=logical_report.logical_report_id,
                    version_status=resolved_status,
                    backfill_linked_child_id=backfill_child_id,
                    notes=f"Backfilled historical prior version linked to child {backfill_child_id}.",
                ),
            )

        # 2. Check explicit previous_agency_filing_id chain
        if version.previous_agency_filing_id:
            if resolved_status == "original":
                resolved_status = "full_replacement"

            cur.execute(
                """
                SELECT rv.version_id, rv.logical_report_id, rv.first_seen_at, rv.superseded_at,
                       rv.superseded_by_release_id, rv.agency_filing_id
                FROM report_versions rv
                INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
                WHERE rv.source_system = %s
                  AND NOT rv.is_rolled_back
                  AND rw.status <> 'rolled_back'
                  AND rv.agency_filing_id = %s
                ORDER BY rv.first_seen_at DESC;
                """,
                (version.source_system, version.previous_agency_filing_id),
            )
            priors = cur.fetchall()
            if priors:
                prior = priors[0]
                # Check if prior was already superseded by a DIFFERENT active filing (forked pointer!)
                if prior["superseded_at"] is not None:
                    cur.execute(
                        """
                        SELECT rv.version_id, rv.agency_filing_id
                        FROM report_versions rv
                        INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
                        WHERE rv.logical_report_id = %s
                          AND NOT rv.is_rolled_back
                          AND rw.status <> 'rolled_back'
                          AND rv.superseded_at IS NULL
                          AND rv.agency_filing_id <> %s;
                        """,
                        (prior["logical_report_id"], version.agency_filing_id),
                    )
                    competing_tips = cur.fetchall()
                    if competing_tips:
                        resolved_status = "unresolved"
                        conflicting_ids.extend(row["version_id"] for row in competing_tips)
                        if logical_report.logical_report_id != prior["logical_report_id"]:
                            logical_report = logical_report.model_copy(
                                update={"logical_report_id": prior["logical_report_id"]}
                            )
                else:
                    # Clean linear amendment superseding prior tip
                    if logical_report.logical_report_id != prior["logical_report_id"]:
                        logical_report = logical_report.model_copy(
                            update={"logical_report_id": prior["logical_report_id"]}
                        )
                    supersede_ts = max(first_seen_at, prior["first_seen_at"])
                    first_seen_at = supersede_ts
                    cur.execute(
                        """
                        UPDATE report_versions
                        SET
                          superseded_at = %s,
                          superseded_by_release_id = %s
                        WHERE version_id = %s;
                        """,
                        (supersede_ts, release_id, prior["version_id"]),
                    )
                    superseded_ids.append(prior["version_id"])

        # 3. Check for unlinked overlapping non-notice reports in the same committee + report_family
        # Skip itemization-only families (multiple credit cards, reimbursements, subvendors, IEs);
        # for bank_report, scope exclusivity by depository bank (COALESCE(filer_ns_id, committee_ns_id)).
        if (
            not logical_report.is_fast_notice
            and logical_report.report_family not in NON_EXCLUSIVE_PERIOD_FAMILIES
            and logical_report.period_start is not None
            and logical_report.period_end is not None
        ):
            effective_filer_id = logical_report.filer_ns_id or logical_report.committee_ns_id
            cur.execute(
                """
                SELECT rv.version_id, rv.logical_report_id, rv.agency_filing_id,
                       rv.agency_amendment_id, rv.previous_agency_filing_id
                FROM report_versions rv
                INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
                INNER JOIN logical_reports lr ON lr.logical_report_id = rv.logical_report_id
                WHERE rv.source_system = %s
                  AND NOT rv.is_rolled_back
                  AND rw.status <> 'rolled_back'
                  AND rv.superseded_at IS NULL
                  AND NOT lr.is_fast_notice
                  AND lr.committee_ns_id = %s
                  AND lr.report_family = %s
                  AND (
                    lr.report_family <> 'bank_report'
                    OR COALESCE(lr.filer_ns_id, lr.committee_ns_id) IS NOT DISTINCT FROM %s
                  )
                  AND lr.period_start IS NOT NULL
                  AND lr.period_end IS NOT NULL
                  AND lr.period_start <= %s
                  AND %s <= lr.period_end
                  AND NOT (rv.agency_filing_id = %s AND rv.agency_amendment_id = %s);
                """,
                (
                    version.source_system,
                    logical_report.committee_ns_id,
                    logical_report.report_family,
                    effective_filer_id,
                    logical_report.period_end,
                    logical_report.period_start,
                    version.agency_filing_id,
                    version.agency_amendment_id,
                ),
            )
            overlaps = cur.fetchall()
            for row in overlaps:
                # Linked if version references row or row references version
                if (
                    version.previous_agency_filing_id == row["agency_filing_id"]
                    or row["previous_agency_filing_id"] == version.agency_filing_id
                ):
                    continue
                conflicting_ids.append(row["version_id"])

        if conflicting_ids:
            resolved_status = "unresolved"
            cur.execute(
                """
                UPDATE report_versions
                SET
                  version_status = 'unresolved',
                  reconciliation_status = 'unresolved_withheld'
                WHERE version_id = ANY(%s);
                """,
                (conflicting_ids,),
            )

    return (
        logical_report,
        first_seen_at,
        superseded_at,
        superseded_by_release_id,
        LineageResolution(
            version_id=version.version_id,
            logical_report_id=logical_report.logical_report_id,
            version_status=resolved_status,
            superseded_version_ids=superseded_ids,
            conflicting_version_ids=sorted(set(conflicting_ids)),
            backfill_linked_child_id=backfill_child_id,
            notes=(
                "Conflicting or unlinked overlapping period reports detected."
                if conflicting_ids
                else None
            ),
        ),
    )

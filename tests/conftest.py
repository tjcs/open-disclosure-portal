"""Pytest fixtures using an isolated dedicated test database (open_disclosure_portal_test)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date, datetime, timezone
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)
from db.migrate import run_migrations
from odp.models import compute_row_fingerprint

TEST_DB_NAME = "open_disclosure_portal_test"
TEST_POSTGRES_ROOT_URL = "postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/postgres"
TEST_ADMIN_URL = f"postgresql://odp_admin:odp_admin_dev@127.0.0.1:55432/{TEST_DB_NAME}"
TEST_PORTAL_URL = f"postgresql://odp_portal_ro:odp_portal_ro_dev@127.0.0.1:55432/{TEST_DB_NAME}"


@pytest.fixture(scope="session", autouse=True)
def setup_test_database() -> None:
    """Provision and migrate open_disclosure_portal_test once per test session."""
    with psycopg.connect(TEST_POSTGRES_ROOT_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (TEST_DB_NAME,))
            if cur.fetchone() is None:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} OWNER odp_admin;").format(
                        sql.Identifier(TEST_DB_NAME)
                    )
                )
    run_migrations(TEST_ADMIN_URL)


@pytest.fixture()
def db_conn() -> Iterator[psycopg.Connection[Any]]:
    """Provide a clean admin connection to open_disclosure_portal_test after truncating tables."""
    with psycopg.connect(TEST_ADMIN_URL, autocommit=False, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                TRUNCATE TABLE
                  corrections_log,
                  watchlist,
                  expected_filings,
                  alert_outbox,
                  suppressions,
                  quarantined_items,
                  reported_lines,
                  report_versions,
                  logical_reports,
                  committees,
                  tombstone_audit_log,
                  migration_crosswalks,
                  source_evidence,
                  release_watermarks,
                  ingestion_batches
                RESTART IDENTITY CASCADE;
                """
            )
        conn.commit()
        yield conn


@pytest.fixture()
def portal_conn(db_conn: psycopg.Connection[Any]) -> Iterator[psycopg.Connection[Any]]:
    """Provide a least-privilege odp_portal_ro connection to open_disclosure_portal_test."""
    with psycopg.connect(TEST_PORTAL_URL, autocommit=True, row_factory=dict_row) as conn:
        yield conn


def make_committee(
    *,
    source_system: str = "ma_ocpf",
    filer_id: str = "76219",
    name: str = "Hanover REPTC",
    committee_type: str = "lpc",
    city: str = "Hanover",
    state: str = "MA",
    zip_code: str = "02339",
    raw_street_address: str | None = "999 Secret Residential Lane",
    organization_date: date | None = None,
) -> CommitteeDTO:
    return CommitteeDTO(
        committee_ns_id=f"{source_system}:filer:{filer_id}",
        source_system=source_system,
        agency_filer_id=filer_id,
        name=name,
        committee_type=committee_type,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street_address,
        organization_date=organization_date,
        official_url=f"https://www.ocpf.us/Filers?q={filer_id}",
    )


def make_logical_report(
    *,
    logical_id: str,
    source_system: str = "ma_ocpf",
    filer_id: str = "76219",
    report_family: str = "pre_election",
    agency_report_type_id: str = "51",
    agency_report_type_desc: str = "Pre-election Report",
    is_fast_notice: bool = False,
    filing_year: int = 2026,
    period_start: date | None = date(2026, 8, 15),
    period_end: date | None = date(2026, 10, 16),
) -> LogicalReportDTO:
    return LogicalReportDTO(
        logical_report_id=f"{source_system}:logical:{logical_id}",
        source_system=source_system,
        committee_ns_id=f"{source_system}:filer:{filer_id}",
        report_family=report_family,
        agency_report_type_id=agency_report_type_id,
        agency_report_type_desc=agency_report_type_desc,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
    )


def make_report_version(
    *,
    filing_id: str,
    logical_id: str,
    source_system: str = "ma_ocpf",
    amendment_id: str = "",
    previous_filing_id: str | None = None,
    version_status: str = "original",
    amendment_reason: str | None = None,
    agency_filed_at: datetime | None = datetime(2026, 10, 22, 14, 0, tzinfo=timezone.utc),
    tier: str = "verified",
    is_verified: bool = True,
    beginning_balance_cents: int | None = 0,
    raised_cents: int = 0,
    spent_cents: int = 0,
    cash_on_hand_cents: int | None = 0,
    loans_cents: int = 0,
    debts_cents: int = 0,
    inkind_cents: int = 0,
    unitemized_raised_cents: int = 0,
    unitemized_spent_cents: int = 0,
    agency_itemized_raised_cents: int | None = None,
    agency_itemized_spent_cents: int | None = None,
) -> ReportVersionDTO:
    return ReportVersionDTO(
        version_id=f"{source_system}:report:{filing_id}",
        logical_report_id=f"{source_system}:logical:{logical_id}",
        source_system=source_system,
        agency_filing_id=filing_id,
        agency_amendment_id=amendment_id,
        previous_agency_filing_id=previous_filing_id,
        version_status=version_status,  # type: ignore[arg-type]
        amendment_reason=amendment_reason,
        agency_filed_at=agency_filed_at,
        tier=tier,  # type: ignore[arg-type]
        is_verified=is_verified,
        beginning_balance_cents=beginning_balance_cents,
        raised_cents=raised_cents,
        spent_cents=spent_cents,
        cash_on_hand_cents=cash_on_hand_cents,
        loans_cents=loans_cents,
        debts_cents=debts_cents,
        inkind_cents=inkind_cents,
        unitemized_raised_cents=unitemized_raised_cents,
        unitemized_spent_cents=unitemized_spent_cents,
        agency_itemized_raised_cents=agency_itemized_raised_cents,
        agency_itemized_spent_cents=agency_itemized_spent_cents,
        official_url=f"https://www.ocpf.us/Reports/DisplayReport?menuHidden=true&id={filing_id}",
    )


def make_line(
    *,
    filing_id: str,
    item_id: str,
    source_system: str = "ma_ocpf",
    schedule: str = "receipts",
    tx_code: str = "201",
    tx_code_desc: str = "Individual Contribution",
    tx_date: date | None = date(2026, 9, 1),
    amount_cents: int = 10000,
    direction: str = "in",
    is_subitem: bool = False,
    is_excluded_from_cover: bool = False,
    participant_role: str = "contributor",
    entity_kind: str = "individual",
    participant_name: str = "Jane Donor",
    city: str | None = "Boston",
    state: str | None = "MA",
    zip_code: str | None = "02108",
    raw_street_address: str | None = "123 Private Home St",
    purpose_description: str | None = None,
    tender_type: str | None = "Check",
    targeted_candidate_ns_id: str | None = None,
    targeted_candidate_name: str | None = None,
    is_supported: bool | None = None,
) -> ReportedLineDTO:
    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose_description,
        tender_type=tender_type,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded_from_cover,
    )
    return ReportedLineDTO(
        version_id=f"{source_system}:report:{filing_id}",
        source_system=source_system,
        agency_item_id=item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_code_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,  # type: ignore[arg-type]
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded_from_cover,
        participant_role=participant_role,  # type: ignore[arg-type]
        entity_kind=entity_kind,  # type: ignore[arg-type]
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street_address,
        purpose_description=purpose_description,
        tender_type=tender_type,
        targeted_candidate_ns_id=targeted_candidate_ns_id,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=is_supported,
        row_fingerprint=fp,
    )


def make_batch(
    *,
    source_system: str = "ma_ocpf",
    committees: list[CommitteeDTO] | None = None,
    logical_reports: list[LogicalReportDTO] | None = None,
    versions: list[ReportVersionDTO] | None = None,
    lines: list[ReportedLineDTO] | None = None,
) -> ParsedBatch:
    return ParsedBatch(
        source_system=source_system,
        batch_id=str(uuid.uuid4()),
        parser_version="1.0.0",
        mapping_version="1.0.0",
        committees=committees or [],
        logical_reports=logical_reports or [],
        versions=versions or [],
        lines=lines or [],
    )

"""Core engine domain models, deterministic hashes, and canonical key helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from adapters.base import ReportedLineDTO, ReportVersionDTO

GapClass = Literal["none", "unitemized", "filer_arithmetic", "out_of_scope_schedule", "our_bug"]
ReconciliationStatus = Literal[
    "matched", "classified_gap", "pending_verification", "unresolved_withheld", "quarantined"
]
SuppressionTargetType = Literal[
    "committee", "logical_report", "version", "line", "participant_mention"
]


def _norm(val: str | None) -> str:
    return " ".join((val or "").strip().split()).lower()


def compute_row_fingerprint(
    *,
    schedule: str,
    tx_code: str,
    tx_date: date | None,
    amount_cents: int,
    direction: str,
    participant_name: str,
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
    purpose_description: str | None = None,
    tender_type: str | None = None,
    is_subitem: bool = False,
    is_excluded_from_cover: bool = False,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for amendment set-diffing when Item_IDs regenerate."""
    payload = [
        _norm(schedule),
        (tx_code or "").strip(),
        tx_date.isoformat() if tx_date else "",
        str(int(amount_cents)),
        (direction or "").strip().lower(),
        _norm(participant_name),
        _norm(city),
        (state or "").strip().upper(),
        (zip_code or "").strip()[:5],
        _norm(purpose_description),
        _norm(tender_type),
        "1" if is_subitem else "0",
        "1" if is_excluded_from_cover else "0",
    ]
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def ensure_line_fingerprint(line: ReportedLineDTO) -> str:
    """Return existing row_fingerprint if present, else compute deterministic SHA-256."""
    if line.row_fingerprint:
        return line.row_fingerprint
    return compute_row_fingerprint(
        schedule=line.schedule,
        tx_code=line.tx_code,
        tx_date=line.tx_date,
        amount_cents=line.amount_cents,
        direction=line.direction,
        participant_name=line.participant_name,
        city=line.city,
        state=line.state,
        zip_code=line.zip_code,
        purpose_description=line.purpose_description,
        tender_type=line.tender_type,
        is_subitem=line.is_subitem,
        is_excluded_from_cover=line.is_excluded_from_cover,
    )


def compute_content_hash(
    version: ReportVersionDTO,
    lines: Sequence[ReportedLineDTO] = (),
) -> str:
    """Compute canonical SHA-256 over cover-sheet totals and sorted line fingerprints."""
    fingerprints = sorted(ensure_line_fingerprint(line) for line in lines)
    canonical = {
        "source_system": version.source_system,
        "agency_filing_id": version.agency_filing_id,
        "agency_amendment_id": version.agency_amendment_id,
        "logical_report_id": version.logical_report_id,
        "version_status": version.version_status,
        "beginning_balance_cents": version.beginning_balance_cents,
        "raised_cents": version.raised_cents,
        "spent_cents": version.spent_cents,
        "cash_on_hand_cents": version.cash_on_hand_cents,
        "loans_cents": version.loans_cents,
        "debts_cents": version.debts_cents,
        "inkind_cents": version.inkind_cents,
        "unitemized_raised_cents": version.unitemized_raised_cents,
        "unitemized_spent_cents": version.unitemized_spent_cents,
        "line_fingerprints": fingerprints,
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def participant_mention_key(
    participant_name: str | None,
    city: str | None,
    state: str | None,
    zip_code: str | None,
) -> str:
    """Canonical key matching SQL odp_participant_mention_key(p_name, p_city, p_state, p_zip)."""
    return (
        f"{(participant_name or '').strip().lower()}|"
        f"{(city or '').strip().lower()}|"
        f"{(state or '').strip().upper()}|"
        f"{(zip_code or '').strip()[:5]}"
    )


def line_suppression_target_id(version_id: str, schedule: str, agency_item_id: str) -> str:
    """Canonical target_id for target_type='line' matching SQL serving views."""
    return f"{version_id}:{schedule}:{agency_item_id}"


class SideReconciliation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    side: Literal["raised", "spent"]
    cover_total_cents: int
    itemized_sum_cents: int
    unitemized_total_cents: int
    excluded_sum_cents: int
    agency_itemized_total_cents: int | None = None
    gap_cents: int
    gap_class: GapClass
    reason: str


class ReconciliationResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    itemized_raised_sum_cents: int
    itemized_spent_sum_cents: int
    reconciliation_status: ReconciliationStatus
    reconciliation_gap_cents: int
    reconciliation_gap_class: GapClass | None
    reconciliation_notes: str
    excluded_schedules: list[str] = Field(default_factory=list)
    raised_detail: SideReconciliation | None = None
    spent_detail: SideReconciliation | None = None


class LineageResolution(BaseModel):
    model_config = ConfigDict(extra="ignore")

    version_id: str
    logical_report_id: str
    version_status: Literal[
        "original", "full_replacement", "delta_amendment", "withdrawal", "unresolved"
    ]
    superseded_version_ids: list[str] = Field(default_factory=list)
    conflicting_version_ids: list[str] = Field(default_factory=list)
    backfill_linked_child_id: str | None = None
    notes: str | None = None


class QuarantineRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    quarantine_id: int
    source_system: str
    scope: Literal["file", "filing"]
    file_role: str | None = None
    agency_filing_id: str | None = None
    schedule: str | None = None
    reason: str
    details: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "resolved"]
    last_good_verified_at: datetime | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class IngestionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    batch_id: str
    release_id: int
    source_system: str
    tier: Literal["fast", "verified"]
    status: Literal["running", "committed", "partial_quarantine", "failed"]
    committees_upserted: int = 0
    reports_ingested: int = 0
    lines_ingested: int = 0
    backfilled_versions: int = 0
    unresolved_count: int = 0
    covered_notices_marked: int = 0
    quarantined_files: list[str] = Field(default_factory=list)
    resolved_quarantines: int = 0
    alerts_queued: int = 0


class SuppressionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    suppression_id: int
    source_system: str
    target_type: SuppressionTargetType
    target_id: str
    suppressed_alerts_count: int = 0
    tombstone_ids: list[int] = Field(default_factory=list)


class DetectorResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_system: str
    expected_filings_updated: int = 0
    missing_overdue_count: int = 0
    new_committees_count: int = 0
    targeted_ies_count: int = 0
    alerts_created: int = 0


class DigestPreviewItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    alert_id: int
    source_system: str
    alert_kind: str
    committee_ns_id: str | None = None
    committee_name: str | None = None
    version_id: str | None = None
    subject: str
    body_text: str
    body_html: str
    status: str
    created_at: datetime


class ReconciliationAuditSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    source_system: str | None = None
    total_active_versions: int
    total_published_versions: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)
    by_gap_class: dict[str, int] = Field(default_factory=dict)
    our_bug_count: int
    our_bug_version_ids: list[str] = Field(default_factory=list)

"""Pluggable StateAdapter interface and canonical ingestion DTOs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class RecentFilingStub(BaseModel):
    """Lightweight fast-tier filing metadata from an agency's recent-filings index."""

    model_config = ConfigDict(extra="ignore")

    source_system: str
    agency_filing_id: str
    agency_amendment_id: str = ""
    agency_filer_id: str
    committee_ns_id: str
    committee_name: str
    agency_report_type_id: str
    agency_report_type_desc: str
    report_family: str
    is_fast_notice: bool = False
    filing_year: int
    period_start: date | None = None
    period_end: date | None = None
    agency_filed_at: datetime | None = None
    is_amendment: bool = False
    previous_agency_filing_id: str | None = None
    raised_cents: int = 0
    spent_cents: int = 0
    official_url: str
    raw_payload: dict[str, Any] = Field(default_factory=dict)


class BulkArchiveSpec(BaseModel):
    """Descriptor for a single remote bulk archive or dataset file."""

    model_config = ConfigDict(extra="ignore")

    archive_name: str
    url: str
    file_roles: list[str] = Field(default_factory=list)
    expected_format: str = "zip"
    cycle_year: int | None = None
    remote_last_modified: datetime | None = None
    remote_size_bytes: int | None = None


class BulkManifest(BaseModel):
    """Manifest of bulk archives for a jurisdiction and cycle year."""

    model_config = ConfigDict(extra="ignore")

    source_system: str
    cycle_year: int
    fetched_at: datetime
    source_data_through_at: datetime
    archives: list[BulkArchiveSpec] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class DownloadedArchive(BaseModel):
    """Result of downloading and hash-verifying a bulk archive."""

    model_config = ConfigDict(extra="ignore")

    archive_name: str
    source_system: str
    local_path: Path
    file_sha256: str
    size_bytes: int
    deduplicated: bool = False
    extracted_files: dict[str, Path] = Field(default_factory=dict)
    remote_last_modified: datetime | None = None


class SchemaValidationResult(BaseModel):
    """Fail-closed per-file schema validation outcome."""

    model_config = ConfigDict(extra="ignore")

    file_role: str
    file_path: Path
    is_valid: bool
    schedule: str | None = None
    expected_columns: list[str] = Field(default_factory=list)
    observed_columns: list[str] = Field(default_factory=list)
    row_count: int = 0
    errors: list[str] = Field(default_factory=list)


class CommitteeDTO(BaseModel):
    """Canonical committee / filer profile DTO."""

    model_config = ConfigDict(extra="ignore")

    committee_ns_id: str
    source_system: str
    agency_filer_id: str
    name: str
    candidate_first_name: str | None = None
    candidate_last_name: str | None = None
    account_type_code: str | None = None
    committee_type: str
    office_sought: str | None = None
    district_name: str | None = None
    party: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    raw_street_address: str | None = None
    organization_date: date | None = None
    closed_date: date | None = None
    is_active: bool = True
    related_candidate_ns_id: str | None = None
    official_url: str


class LogicalReportDTO(BaseModel):
    """Canonical logical filing identity grouping originals and amendments."""

    model_config = ConfigDict(extra="ignore")

    logical_report_id: str
    source_system: str
    committee_ns_id: str
    filer_ns_id: str | None = None
    report_family: str
    agency_report_type_id: str
    agency_report_type_desc: str
    is_fast_notice: bool = False
    filing_year: int
    period_start: date | None = None
    period_end: date | None = None


class ReportVersionDTO(BaseModel):
    """Canonical report version cover-sheet DTO with exact integer cents."""

    model_config = ConfigDict(extra="ignore")

    version_id: str
    logical_report_id: str
    source_system: str
    agency_filing_id: str
    agency_amendment_id: str = ""
    previous_agency_filing_id: str | None = None
    version_status: Literal[
        "original", "full_replacement", "delta_amendment", "withdrawal", "unresolved"
    ] = "original"
    amendment_reason: str | None = None
    agency_filed_at: datetime | None = None
    tier: Literal["fast", "verified"] = "verified"
    is_verified: bool = True
    beginning_balance_cents: int | None = None
    raised_cents: int = 0
    spent_cents: int = 0
    cash_on_hand_cents: int | None = None
    loans_cents: int = 0
    debts_cents: int = 0
    inkind_cents: int = 0
    unitemized_raised_cents: int = 0
    unitemized_spent_cents: int = 0
    # Optional agency-reported itemized subtotals for strict filer_arithmetic verification
    agency_itemized_raised_cents: int | None = None
    agency_itemized_spent_cents: int | None = None
    official_url: str
    dataset_name: str = "reports"
    row_locator: str = ""
    raw_archive_uri: str | None = None
    file_sha256: str = ""
    excluded_schedules: list[str] = Field(default_factory=list)


class ReportedLineDTO(BaseModel):
    """Canonical itemized transaction line DTO with integer cents and isolated raw street address."""

    model_config = ConfigDict(extra="ignore")

    version_id: str
    source_system: str
    agency_item_id: str
    schedule: str
    tx_code: str
    tx_code_desc: str
    tx_date: date | None = None
    amount_cents: int
    direction: Literal["in", "out", "info"]
    is_subitem: bool = False
    is_excluded_from_cover: bool = False
    participant_role: Literal[
        "contributor",
        "payee",
        "lender",
        "reimbursee",
        "intermediary",
        "targeted_candidate",
        "ballot_question",
        "filer_bank",
        "other",
    ] = "other"
    entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    participant_name: str
    participant_first_name: str | None = None
    participant_last_name: str | None = None
    participant_ns_committee_id: str | None = None
    targeted_candidate_ns_id: str | None = None
    targeted_candidate_name: str | None = None
    is_supported: bool | None = None
    reported_employer: str | None = None
    reported_occupation: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    raw_street_address: str | None = None
    purpose_description: str | None = None
    tender_type: str | None = None
    row_fingerprint: str = ""
    dataset_name: str = "report_items"
    row_locator: str = ""
    file_sha256: str = ""


class ParsedReportBundle(BaseModel):
    """Single parsed filing bundle returned by Fast Tier or prior-version backfill."""

    model_config = ConfigDict(extra="ignore")

    committee: CommitteeDTO
    logical_report: LogicalReportDTO
    version: ReportVersionDTO
    lines: list[ReportedLineDTO] = Field(default_factory=list)
    extra_committees: list[CommitteeDTO] = Field(default_factory=list)
    raw_archive_uri: str | None = None
    file_sha256: str = ""


class ParsedBatch(BaseModel):
    """Parsed multi-file batch returned by parse_reports_and_lines."""

    model_config = ConfigDict(extra="ignore")

    source_system: str
    batch_id: str
    parser_version: str
    mapping_version: str
    source_data_through_at: datetime | None = None
    committees: list[CommitteeDTO] = Field(default_factory=list)
    logical_reports: list[LogicalReportDTO] = Field(default_factory=list)
    versions: list[ReportVersionDTO] = Field(default_factory=list)
    lines: list[ReportedLineDTO] = Field(default_factory=list)
    file_hashes: dict[str, str] = Field(default_factory=dict)
    raw_archive_uris: dict[str, str] = Field(default_factory=dict)
    quarantined_filings: dict[str, str] = Field(default_factory=dict)


class ExpectedFilingRule(BaseModel):
    """Official deadline and expected-filing obligation for a committee/report family."""

    model_config = ConfigDict(extra="ignore")

    source_system: str
    committee_ns_id: str
    report_family: str
    filing_year: int
    period_start: date | None = None
    period_end: date | None = None
    due_at: datetime
    export_lag_grace_hours: int = 24
    source_note: str | None = None
    status_hint: Literal["upcoming", "filed_on_time", "filed_late", "missing_overdue"] | None = None


class CoverageExclusion(BaseModel):
    """Explicit statutory or dataset coverage exclusion displayed alongside portal metrics."""

    model_config = ConfigDict(extra="ignore")

    source_system: str
    code: str
    title: str
    description: str
    statutory_citation: str | None = None
    applies_to: str = "all"


class StateAdapter(ABC):
    """Swappable jurisdiction adapter boundary separating state data parsing from core ODP."""

    source_system: str
    parser_version: str = "1.0.0"
    mapping_version: str = "1.0.0"

    @abstractmethod
    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll recent-filings index with identifying User-Agent."""

    @abstractmethod
    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Fetch individual filing cover sheet (+ optional items) for Fast Tier or prior-version backfill."""

    @abstractmethod
    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        """Verified Tier: return bulk archive URLs, expected file roles, and remote metadata."""

    @abstractmethod
    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        """Download archive, compute SHA-256, and deduplicate against already-archived hashes."""

    @abstractmethod
    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        """Fail-closed per-file header & column validator."""

    @abstractmethod
    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        """Parse validated files into canonical Committee, LogicalReport, ReportVersion, ReportedLine DTOs."""

    @abstractmethod
    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        """Return official filing deadlines & applicable committee/report-family rules."""

    @abstractmethod
    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        """Return canonical official agency source URL for a filing."""

    @abstractmethod
    def official_committee_url(self, agency_filer_id: str) -> str:
        """Return canonical official agency committee profile URL."""

    @abstractmethod
    def coverage_exclusions(self) -> list[CoverageExclusion]:
        """Return explicit statutory/data exclusions displayed alongside portal metrics."""

"""Louisiana Board of Ethics (`la_ethics`) StateAdapter implementation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from adapters.base import (
    BulkArchiveSpec,
    BulkManifest,
    CoverageExclusion,
    DownloadedArchive,
    ExpectedFilingRule,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    SchemaValidationResult,
    StateAdapter,
)
from adapters.la_ethics.calendar import build_la_expected_filing_calendar
from adapters.la_ethics.client import LA_CSV_SPECS, LaEthicsHttpClient, la_cycle_window
from adapters.la_ethics.parser import (
    LA_SOURCE_SYSTEM,
    iter_la_ethics_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_la_ethics_bulk_files,
)
from adapters.la_ethics.schemas import validate_la_csv_schema
from odp.config import get_settings


class LaEthicsAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Louisiana Board of Ethics daily-updated 4-year bulk CSV
    exports (`Contributions_2024_to_2027.csv`, `Expenditures_2024_to_2027.csv`,
    `Loans_2024_to_2027.csv`), disk-bucketed and streamed for 100% full-cycle `cycle_year`
    ingestion in bounded memory.
    """

    source_system = LA_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: LaEthicsHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or LaEthicsHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Louisiana Ethics publishes daily-updated bulk CSV downloads without a JSON recent-filings API."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All verified Louisiana Ethics reports are ingested from the daily bulk CSV downloads."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        start_yr, end_yr = la_cycle_window(cycle_year)
        archives: list[BulkArchiveSpec] = []
        latest_mod: datetime | None = None

        for role, subdir, prefix in LA_CSV_SPECS:
            fname = self.client.csv_filename(prefix, cycle_year)
            url = self.client.csv_url(subdir, prefix, cycle_year)
            last_mod: datetime | None = None
            size_bytes: int | None = None
            if not self.local_dir_override:
                last_mod, size_bytes, _ = self.client.head_metadata(url)
                if last_mod and (latest_mod is None or last_mod > latest_mod):
                    latest_mod = last_mod
            archives.append(
                BulkArchiveSpec(
                    archive_name=fname,
                    url=url,
                    file_roles=[role],
                    expected_format="csv",
                    cycle_year=cycle_year,
                    remote_last_modified=last_mod,
                    remote_size_bytes=size_bytes,
                )
            )

        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_mod or fetched_at,
            archives=archives,
            metadata={
                "base_url": self.client.base_url,
                "cycle_year": cycle_year,
                "window": f"{start_yr}_to_{end_yr}",
            },
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_csv(
            archive,
            dest_dir,
            source_system=self.source_system,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_la_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_la_ethics_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
        )
        self._active_committee_ns_ids = [
            c.committee_ns_id for c in batch.committees if c.is_active
        ]
        return batch

    def iter_parsed_batches(
        self,
        file_paths: dict[str, Path],
        batch_id: str,
        *,
        chunk_size: int = 500,
    ) -> Iterator[ParsedBatch]:
        active_ids: list[str] = []
        seen: set[str] = set()
        for chunk in iter_la_ethics_parsed_batches(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
            chunk_size=chunk_size,
        ):
            for c in chunk.committees:
                if c.is_active and c.committee_ns_id not in seen:
                    seen.add(c.committee_ns_id)
                    active_ids.append(c.committee_ns_id)
            yield chunk
        self._active_committee_ns_ids = active_ids

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        return build_la_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id)

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="la_ethics_schedule_derived_report_totals",
                title="Schedule-Derived Report Totals & 4-Year Bulk Window Filtering",
                description=(
                    "Louisiana Board of Ethics daily bulk CSVs (Contributions_2024_to_2027.csv, "
                    "Expenditures_2024_to_2027.csv, Loans_2024_to_2027.csv) publish itemized "
                    "transactions grouped by official ReportNumber (LA-*) without a separate "
                    "cover-sheet summary file. All lines belonging to any ReportNumber with "
                    "cycle-year activity are retained cleanly; operating raised_cents and "
                    "spent_cents are schedule-derived with loans tracked in loans_cents, "
                    "in-kind contributions tracked in inkind_cents, and cash_on_hand omitted "
                    "rather than estimated. Special 48-hour notices (F103, F203, F301, F306, "
                    "F104) link to covering periodic reports via covered_by_report_id."
                ),
                statutory_citation="La. R.S. 18:1491.6; 18:1495.4; 18:1501.1",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="la_ethics_paper_and_federal_excluded",
                title="Scanned Paper-Only Filings & Federal Committees",
                description=(
                    "Covers electronic campaign finance filings published in the Louisiana Board "
                    "of Ethics E-File Data Download CSVs. Legacy paper-only scanned reports and "
                    "federal FEC committees are excluded."
                ),
                statutory_citation="La. R.S. 18:1485; 18:1495.4",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="la_ethics_address_privacy_isolation",
                title="Strict Residential Street Address Isolation",
                description=(
                    "ContributorAddr1/2, RecipientAddr1/2, LoanHolderAddr1/2, and any street/"
                    "Apt/Unit/PO Box tokens entered into City columns are isolated strictly in "
                    "raw_street_address and excluded from allowlisted views, search indexes, "
                    "and CSV exports."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

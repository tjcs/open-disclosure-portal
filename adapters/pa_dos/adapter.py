"""Pennsylvania Department of State (`pa_dos`) StateAdapter implementation."""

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
from adapters.pa_dos.calendar import build_pa_expected_filing_calendar
from adapters.pa_dos.client import PaDosHttpClient
from adapters.pa_dos.parser import (
    PA_SOURCE_SYSTEM,
    iter_pa_dos_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_pa_dos_bulk_files,
)
from adapters.pa_dos.schemas import validate_pa_csv_schema
from odp.config import get_settings


class PaDosAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Pennsylvania Department of State Campaign Finance bulk exports
    (`{year}.zip`: `filer`, `contrib`, `expense`, `debt`, `receipt`).
    """

    source_system = PA_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: PaDosHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or PaDosHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """PA DOS publishes periodic bulk ZIP exports without a recent-filings JSON index."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All verified PA DOS filings are ingested from the bulk ZIP archive."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        url = self.client.archive_url(cycle_year)
        last_mod: datetime | None = None
        size_bytes: int | None = None
        if not self.local_dir_override:
            last_mod, size_bytes, _ = self.client.head_metadata(url)

        spec = BulkArchiveSpec(
            archive_name=f"{cycle_year}.zip",
            url=url,
            file_roles=["filer", "contrib", "expense", "debt", "receipt"],
            expected_format="zip",
            cycle_year=cycle_year,
            remote_last_modified=last_mod,
            remote_size_bytes=size_bytes,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=last_mod or fetched_at,
            archives=[spec],
            metadata={"base_url": self.client.base_url, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_and_extract_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_pa_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_pa_dos_bulk_files(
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
        chunk_size: int = 400,
    ) -> Iterator[ParsedBatch]:
        active_ids: list[str] = []
        seen: set[str] = set()
        for chunk in iter_pa_dos_parsed_batches(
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
        return build_pa_expected_filing_calendar(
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
                code="pa_dos_cover_sheet_unitemized_and_schedule_expenses",
                title="PA DSEB-502 Cover-Sheet Unitemized ($50 or Less) & Schedule Expenses",
                description=(
                    "PA DOS filer_2026.txt publishes Beginning Cash Balance (BEGINNING) and "
                    "unitemized $50-or-less monetary/in-kind totals (MONETARY, INKIND) without "
                    "a cover-sheet Total Expenses or Ending Cash Balance column. Total raised "
                    "combines itemized monetary contributions + other receipts + official MONETARY "
                    "unitemized total; total spent is derived from expense_2026.txt; in-kind "
                    "(Schedule II Parts F/G + INKIND) and unpaid debts (debt_2026.txt) are tracked "
                    "separately; ending cash on hand is omitted."
                ),
                statutory_citation="25 P.S. § 3246",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="pa_dos_interactive_waf_bulk_only",
                title="Interactive Web Portal WAF vs. Official Open Bulk Data Export",
                description=(
                    "Pennsylvania's interactive campaignfinanceonline.pa.gov web viewer uses an "
                    "interactive WAF; Open Disclosure Portal ingests exclusively from the official "
                    "open pa.gov Campaign Finance bulk data ZIP archives."
                ),
                statutory_citation="25 P.S. § 3246",
                applies_to="all",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="pa_local_county_and_federal_separate",
                title="County Municipal Filers & Federal FEC Filers",
                description=(
                    "Statewide, legislative, and state-registered PACs file with PA DOS; county "
                    "and municipal candidates file with county boards of elections, and federal "
                    "candidates file with the FEC."
                ),
                statutory_citation="25 P.S. § 3246",
                applies_to="committees",
            ),
        ]

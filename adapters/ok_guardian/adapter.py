"""Oklahoma Ethics Commission The Guardian (`ok_guardian`) StateAdapter implementation."""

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
from adapters.ok_guardian.calendar import build_ok_expected_filing_calendar
from adapters.ok_guardian.client import OK_ARCHIVE_SPECS, OkGuardianHttpClient
from adapters.ok_guardian.parser import (
    OK_SOURCE_SYSTEM,
    iter_ok_guardian_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ok_guardian_bulk_files,
)
from adapters.ok_guardian.schemas import validate_ok_csv_schema
from odp.config import get_settings


class OkGuardianAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Oklahoma Ethics Commission (The Guardian) bulk CSV exports
    (`{year}_ContributionLoanExtract.csv.zip`, `{year}_ExpenditureExtract.csv.zip`).
    """

    source_system = OK_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: OkGuardianHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or OkGuardianHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """The Guardian publishes bulk CSV ZIP downloads without a JSON recent-filings feed."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All verified Oklahoma Guardian filings are ingested from the bulk CSV exports."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        archives: list[BulkArchiveSpec] = []
        latest_mod: datetime | None = None

        for role, suffix in OK_ARCHIVE_SPECS:
            url = self.client.archive_url(cycle_year, suffix)
            last_mod: datetime | None = None
            size_bytes: int | None = None
            if not self.local_dir_override:
                last_mod, size_bytes, _ = self.client.head_metadata(url)
                if last_mod and (latest_mod is None or last_mod > latest_mod):
                    latest_mod = last_mod
            archives.append(
                BulkArchiveSpec(
                    archive_name=f"{cycle_year}_{suffix}",
                    url=url,
                    file_roles=[role],
                    expected_format="zip",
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
            metadata={"base_url": self.client.base_url, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_and_extract_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ok_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ok_guardian_bulk_files(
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
        for chunk in iter_ok_guardian_parsed_batches(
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
        return build_ok_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id, is_misc=is_misc)

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="ok_guardian_schedule_derived_totals",
                title="Schedule-Derived Filing Batches & Ledger-Offset Amendments",
                description=(
                    "Oklahoma Ethics Commission (The Guardian) bulk CSV exports "
                    "(ContributionLoanExtract, ExpenditureExtract) publish transaction-level "
                    "ledgers grouped by (Org ID, Filed Date) without a separate cover-sheet "
                    "summary table. Operating raised_cents and spent_cents are deterministically "
                    "derived from cash operating transactions (with ledger-offset amendment rows "
                    "netting cleanly across filing dates; loans, loan forgiveness, loan payments, "
                    "in-kind transactions, and non-cash asset transfers tracked outside operating "
                    "cash totals). Ending cash on hand is omitted rather than estimated."
                ),
                statutory_citation="74 O.S. ch. 62, App. Rules 2.100–2.101",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ok_guardian_local_lobbyist_and_federal_separate",
                title="Local Municipal/County, Lobbyist & Federal Filers",
                description=(
                    "Statewide, legislative, judicial, political party, PAC, and outside "
                    "Independent Expenditure / Electioneering / State Question filers report in "
                    "The Guardian. County/municipal filers reporting to county election boards, "
                    "separate LobbyistExpenditures extracts, and federal FEC committees are excluded."
                ),
                statutory_citation="74 O.S. ch. 62, App. Rule 2.2",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ok_guardian_ie_and_outside_spenders",
                title="Independent Expenditures, Electioneering & State Question Communications",
                description=(
                    "Independent Expenditure, Electioneering Communication, and State Question "
                    "Communication rows (including unregistered outside spenders with blank Org ID, "
                    "assigned deterministic ext:<hash> filer IDs) are surfaced in Targeted "
                    "Independent Expenditures (schedule='ie_misc') while reconciling in committee "
                    "spending totals."
                ),
                statutory_citation="74 O.S. ch. 62, App. Rules 2.107–2.108",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ok_guardian_address_privacy_isolation",
                title="Strict Residential Street Address Isolation",
                description=(
                    "Address 1, Address 2, and any street/PO Box/Suite tokens inadvertently "
                    "entered in City fields are isolated strictly in raw_street_address and "
                    "excluded from allowlisted views, search indexes, and exports."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

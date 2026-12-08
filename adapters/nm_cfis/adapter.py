"""New Mexico SOS CFIS (`nm_cfis`) StateAdapter implementation."""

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
from adapters.nm_cfis.calendar import build_nm_expected_filing_calendar
from adapters.nm_cfis.client import (
    NM_CSV_DOWNLOAD_ENDPOINT,
    NM_DATASET_FILES,
    NmCfisHttpClient,
)
from adapters.nm_cfis.parser import (
    NM_SOURCE_SYSTEM,
    iter_nm_cfis_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_nm_cfis_bulk_files,
)
from adapters.nm_cfis.schemas import validate_nm_csv_schema
from odp.config import get_settings


class NmCfisAdapter(StateAdapter):
    """
    Pluggable StateAdapter for New Mexico Secretary of State CFIS
    (`https://login.cfis.sos.state.nm.us/api/DataDownload/...`).
    """

    source_system = NM_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: NmCfisHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or NmCfisHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Twice-daily bulk CSV export only; Fast Tier returns []."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Bulk CSV export only; individual filing API is not used."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        catalog_meta: list[dict[str, object]] = []
        if not self.local_dir_override:
            try:
                catalog_meta = self.client.fetch_download_catalog()
            except Exception:
                catalog_meta = []

        con_name = NM_DATASET_FILES["contributions"].format(year=cycle_year)
        spec = BulkArchiveSpec(
            archive_name=f"nm_cfis_{cycle_year}_bulk_csv",
            url=f"{NM_CSV_DOWNLOAD_ENDPOINT}?year={cycle_year}&transactionType=CON&reportFormat=csv&fileName={con_name}",
            file_roles=["contributions", "expenditures"],
            expected_format="csv",
            cycle_year=cycle_year,
            remote_last_modified=fetched_at,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=fetched_at,
            archives=[spec],
            metadata={"catalog_count": len(catalog_meta), "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_nm_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_nm_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_nm_cfis_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
        )
        self._active_committee_ns_ids = [c.committee_ns_id for c in batch.committees if c.is_active]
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
        for chunk in iter_nm_cfis_parsed_batches(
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
        return build_nm_expected_filing_calendar(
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
                code="nm_cfis_march_2027_ziafile_cutover",
                title="Scheduled March 2027 ZiaFile Platform Cutover",
                description=(
                    "New Mexico Secretary of State CFIS (login.cfis.sos.state.nm.us) is "
                    "scheduled to migrate to the ZiaFile platform in March 2027. Automated schema "
                    "validation runs fail-closed against CFIS CSV headers and will quarantine "
                    "cutover drift until ZiaFile mappings are verified."
                ),
                statutory_citation="NMSA 1978 § 1-19-25 et seq.",
                applies_to="all",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="nm_cfis_schedule_derived_totals",
                title="Schedule-Derived Period Totals & Transaction-Level Amendments",
                description=(
                    "NM CFIS bulk CSVs (CON_2026.csv and EXP_2026.csv) export itemized "
                    "contributions, loans, and expenditures without a separate cover-sheet "
                    "summary table. Operating raised and spent totals are derived from itemized "
                    "receipts (excluding Loans Received tracked separately in loans_cents) and "
                    "expenditures; cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="NMSA 1978 § 1-19-29, § 1-19-31",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="nm_cfis_federal_and_non_cfis_local",
                title="Federal FEC Candidates & Non-CFIS Local Filers Excluded",
                description=(
                    "Federal candidates in New Mexico file with the FEC. Certain local or "
                    "municipal filings not administered through NM SOS CFIS are outside this feed."
                ),
                applies_to="committees",
            ),
        ]

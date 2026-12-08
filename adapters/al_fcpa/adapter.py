"""Alabama Secretary of State Fair Campaign Practices Act (`al_fcpa`) StateAdapter implementation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from adapters.al_fcpa.calendar import build_al_expected_filing_calendar
from adapters.al_fcpa.client import (
    AL_DATATYPE_MAP,
    AL_ROLE_ORDER,
    AlFcpaHttpClient,
    parse_al_catalog_timestamp,
)
from adapters.al_fcpa.parser import (
    AL_SOURCE_SYSTEM,
    iter_al_fcpa_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_al_fcpa_bulk_files,
)
from adapters.al_fcpa.schemas import validate_al_csv_schema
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
from odp.config import get_settings


class AlFcpaAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Alabama Secretary of State FCPA daily-updated
    annual transaction ZIP exports (Cash Contributions, In-Kind Contributions,
    Other Receipts, and Expenditures), with dynamic `DOWNLOAD` ID resolution
    from the official FCPA JSON catalog.
    """

    source_system = AL_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: AlFcpaHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or AlFcpaHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Alabama FCPA publishes daily-updated bulk annual ZIP extracts without a fast-tier JSON filing feed."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All verified Alabama FCPA records are ingested from the daily bulk annual ZIP extracts."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        archives: list[BulkArchiveSpec] = []
        latest_mod: datetime | None = None
        catalog_ids: dict[str, int | str] = {}

        if self.local_dir_override:
            for role, _dtype, suffix in AL_ROLE_ORDER:
                archives.append(
                    BulkArchiveSpec(
                        archive_name=f"{cycle_year}_{suffix}",
                        url=self.client.download_url(0),
                        file_roles=[role],
                        expected_format="zip",
                        cycle_year=cycle_year,
                        remote_last_modified=None,
                        remote_size_bytes=None,
                    )
                )
        else:
            entries = self.client.fetch_catalog_entries(cycle_year)
            by_role: dict[str, dict[str, object]] = {}
            for item in entries:
                dtype = str(item.get("DATATYPE") or "").strip()
                mapped = AL_DATATYPE_MAP.get(dtype)
                if mapped is None:
                    continue
                role, suffix = mapped
                dl_id = item.get("DOWNLOAD")
                if dl_id is None or str(dl_id).strip() == "":
                    continue
                mod_ts = parse_al_catalog_timestamp(
                    str(item.get("LASTUPDATEDRAW") or item.get("LASTUPDATED") or "")
                )
                if mod_ts and (latest_mod is None or mod_ts > latest_mod):
                    latest_mod = mod_ts
                by_role[role] = {
                    "suffix": suffix,
                    "download_id": dl_id,
                    "last_modified": mod_ts,
                }
                catalog_ids[role] = dl_id

            for role, _dtype, default_suffix in AL_ROLE_ORDER:
                info = by_role.get(role)
                if info is None:
                    continue
                dl_id = info["download_id"]
                mod_ts = info["last_modified"]
                archives.append(
                    BulkArchiveSpec(
                        archive_name=f"{cycle_year}_{info['suffix']}",
                        url=self.client.download_url(dl_id),  # type: ignore[arg-type]
                        file_roles=[role],
                        expected_format="zip",
                        cycle_year=cycle_year,
                        remote_last_modified=mod_ts,  # type: ignore[arg-type]
                        remote_size_bytes=None,
                    )
                )

            if not archives:
                raise RuntimeError(
                    f"Alabama FCPA catalog returned no downloadable archives for cycle_year={cycle_year}"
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
                "catalog_download_ids": catalog_ids,
            },
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_and_extract_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_al_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_al_fcpa_bulk_files(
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
        for chunk in iter_al_fcpa_parsed_batches(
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
        return build_al_expected_filing_calendar(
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
                code="al_fcpa_schedule_derived_monthly_ledgers",
                title="Schedule-Derived Monthly Ledgers & Deduplicated In-Kind Extracts",
                description=(
                    "Alabama Secretary of State FCPA bulk annual ZIP exports (Cash Contributions, "
                    "In-Kind Contributions, Other Receipts, Expenditures) publish transaction-level "
                    "rows without a separate cover-sheet summary file or report ID column. Because "
                    "Alabama's Cash Contributions extract includes In-Kind rows duplicated in the "
                    "In-Kind Contributions extract, rows are deduplicated by ContributionID / "
                    "InKindContributionID while enriching in-kind records with "
                    "NatureOfInKindContribution. Transactions are grouped into disjoint monthly "
                    "ledgers (CommitteeId, YYYY-MM); in-kind contributions, loans, loan repayments, "
                    "returned contributions/receipts, and refunds are tracked separately outside "
                    "operating cash raised_cents and spent_cents, and cash_on_hand is omitted."
                ),
                statutory_citation="Ala. Code § 17-5-8",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="al_fcpa_federal_and_threshold_exempt",
                title="Federal Committees & Sub-$1,000 Threshold Filers",
                description=(
                    "Covers Principal Campaign Committees and Political Action Committees "
                    "reporting electronically under the Alabama Fair Campaign Practices Act. "
                    "Candidates and committees below the $1,000 FCPA registration/reporting "
                    "threshold (Ala. Code § 17-5-4; § 17-5-5) and federal FEC committees are "
                    "excluded."
                ),
                statutory_citation="Ala. Code § 17-5-4; § 17-5-5",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="al_fcpa_address_privacy_isolation",
                title="Strict Residential Street & Loan-Endorser Address Isolation",
                description=(
                    "Address1 columns, loan EndorserAddress1-3 fields, and any street/Suite/PO Box "
                    "tokens entered into City fields are isolated strictly in raw_street_address "
                    "and excluded from allowlisted views, search indexes, and CSV exports."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

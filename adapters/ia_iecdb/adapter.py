"""Iowa Ethics and Campaign Disclosure Board (`ia_iecdb`) StateAdapter implementation."""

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
from adapters.ia_iecdb.calendar import build_ia_expected_filing_calendar
from adapters.ia_iecdb.client import (
    IA_DATA_HUB_BASE,
    IA_DATASETS,
    IaIecdbHttpClient,
    ia_dataset_download_url,
)
from adapters.ia_iecdb.parser import (
    IA_SOURCE_SYSTEM,
    iter_ia_iecdb_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ia_iecdb_bulk_files,
)
from adapters.ia_iecdb.schemas import validate_ia_csv_schema
from odp.config import get_settings


class IaIecdbAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Iowa Ethics and Campaign Disclosure Board (IECDB)
    via official Iowa Data Hub (`data.iowa.gov`) bulk CSV ZIP exports:
      - Dataset 917: Campaign Contributions Received (`contributions`)
      - Dataset 918: Campaign Expenditures (`expenditures`)
      - Dataset 966: Independent Political Expenditures (`independent_expenditures`)
    """

    source_system = IA_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: IaIecdbHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or IaIecdbHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Iowa Data Hub publishes weekly bulk CSV archives without a 30-min recent-filings API."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All verified Iowa IECDB filings are ingested from official Iowa Data Hub bulk exports."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        archives: list[BulkArchiveSpec] = []
        latest_mod: datetime | None = None

        for role, (dataset_id, zip_name, _) in IA_DATASETS.items():
            last_mod: datetime | None = None
            if not self.local_dir_override:
                last_mod = self.client.fetch_dataset_last_updated(dataset_id)
                if last_mod and (latest_mod is None or last_mod > latest_mod):
                    latest_mod = last_mod
            archives.append(
                BulkArchiveSpec(
                    archive_name=zip_name,
                    url=ia_dataset_download_url(dataset_id),
                    file_roles=[role],
                    expected_format="zip",
                    cycle_year=cycle_year,
                    remote_last_modified=last_mod,
                )
            )

        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_mod or fetched_at,
            archives=archives,
            metadata={
                "data_hub_base": IA_DATA_HUB_BASE,
                "datasets": {role: ds_id for role, (ds_id, _, _) in IA_DATASETS.items()},
                "cycle_year": cycle_year,
            },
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
        return validate_ia_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ia_iecdb_bulk_files(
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
        chunk_size: int = 250,
    ) -> Iterator[ParsedBatch]:
        active_ids: list[str] = []
        seen: set[str] = set()
        for chunk in iter_ia_iecdb_parsed_batches(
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
        return build_ia_expected_filing_calendar(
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
                code="ia_iecdb_schedule_derived_quarterly_ledgers",
                title="Schedule-Derived Quarterly Ledgers & Separated Loans/In-Kind (data.iowa.gov)",
                description=(
                    "Iowa Data Hub datasets 917 (Contributions) and 918 (Expenditures) publish "
                    "transaction-level IECDB ledgers updated weekly without a separate cover-sheet "
                    "cash-balance file or report ID column. Operating raised and spent totals are "
                    "deterministically grouped by (committee_cd, year, quarter); Schedule F loans "
                    "(LOANREC/LOANREP) and Schedule E in-kind contributions (INK) are tracked "
                    "outside cash operating totals; ending cash on hand is omitted rather than estimated."
                ),
                statutory_citation="Iowa Code § 68A.402; § 68A.402A",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ia_iecdb_independent_expenditures_966",
                title="Independent Expenditures & Support/Oppose Attribution (Dataset 966)",
                description=(
                    "Iowa Code § 68A.404 Independent Expenditure statements (dataset 966, Form Ind-Exp) "
                    "filed by non-committee persons, corporations, and organizations are modeled as "
                    "standalone fast-notice IE filings (schedule='ie_direct') with explicit Support/Oppose "
                    "attribution for state/local candidates and ballot issues."
                ),
                statutory_citation="Iowa Code § 68A.404",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ia_iecdb_federal_and_threshold_exclusions",
                title="Federal FEC Committees & $1,000 Registration Threshold",
                description=(
                    "Iowa IECDB covers state, county, municipal, school-board, ballot-issue, party, "
                    "and Iowa PAC committees crossing the $1,000 registration threshold (Iowa Code "
                    "§ 68A.102). Small unitemized contributions ($25 or less) appear as aggregate "
                    "date-level rows; federal candidates file separately with the FEC."
                ),
                statutory_citation="Iowa Code § 68A.102; § 68A.402A(1)(b)",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ia_iecdb_privacy_allowlist",
                title="Strict Street Address & Contact Email Isolation",
                description=(
                    "Contributor and payee address_line_1/address_line_2 values (plus any street "
                    "tokens entered into city fields) are isolated strictly in raw_street_address; "
                    "organization_email and contact_email columns from dataset 966 and any email/phone "
                    "tokens entered into public columns are stripped completely before indexing or display."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

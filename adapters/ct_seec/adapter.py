"""Connecticut SEEC eCRIS (`ct_seec`) StateAdapter implementation."""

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
from adapters.ct_seec.calendar import build_ct_expected_filing_calendar
from adapters.ct_seec.client import (
    CT_DATASET_FILES,
    CT_SEEC_EXPORT_BASE,
    CtSeecHttpClient,
)
from adapters.ct_seec.parser import (
    CT_SOURCE_SYSTEM,
    iter_ct_seec_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ct_seec_bulk_files,
)
from adapters.ct_seec.schemas import validate_ct_csv_schema
from odp.config import get_settings


class CtSeecAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Connecticut State Elections Enforcement Commission (eCRIS)
    bulk 2026 CSV exports (`seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles/`).
    """

    source_system = CT_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: CtSeecHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or CtSeecHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Bulk eCRIS CSV export only; Fast Tier returns []."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Bulk eCRIS CSV export only; individual filing detail API is not used."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        last_mod: datetime | None = None
        if not self.local_dir_override:
            last_mod = self.client.probe_last_modified(cycle_year)

        rc_name = CT_DATASET_FILES["receipts_cand"].format(year=cycle_year)
        spec = BulkArchiveSpec(
            archive_name=f"ct_seec_{cycle_year}_ecris_csv",
            url=f"{CT_SEEC_EXPORT_BASE}/{rc_name}",
            file_roles=list(CT_DATASET_FILES.keys()),
            expected_format="csv",
            cycle_year=cycle_year,
            remote_last_modified=last_mod or fetched_at,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=last_mod or fetched_at,
            archives=[spec],
            metadata={"export_base": CT_SEEC_EXPORT_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_ct_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ct_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ct_seec_bulk_files(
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
        for chunk in iter_ct_seec_parsed_batches(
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
        return build_ct_expected_filing_calendar(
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
                code="ct_seec_schedule_derived_totals",
                title="Schedule-Derived Cash Totals & Non-Cash Exclusions (eCRIS)",
                description=(
                    "CT SEEC eCRIS bulk CSV exports (Receipts and Disbursements for Candidate/"
                    "Exploratory and Party/PAC committees) do not publish a separate cover-sheet "
                    "cash-on-hand file. Cash raised and spent totals are derived deterministically "
                    "by merging all 4 CSVs on (Committee ID, Report ID), excluding non-cash In-Kind "
                    "sections, Loans Received (tracked in loans_cents), and Expenses Paid by "
                    "Candidate memo rows; cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="Conn. Gen. Stat. § 9-608",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ct_seec_cep_grants_and_municipal",
                title="Citizens' Election Program Grants Included; Federal FEC Filers Excluded",
                description=(
                    "Public grants from Connecticut's Citizens' Election Fund (Section H) are "
                    "included in committee receipts. Federal candidates file with the FEC, and "
                    "paper-filed municipal/exempt filings not entered into eCRIS are excluded."
                ),
                statutory_citation="Conn. Gen. Stat. § 9-700 et seq.",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ct_seec_disbursements_no_zip",
                title="Payee ZIP Codes Omitted in eCRIS Disbursement Exports",
                description=(
                    "CT SEEC's official Disbursements CSV schema includes Street Address (isolated "
                    "internally in raw_street_address), City, and State, and omits payee ZIP code."
                ),
                applies_to="lines",
            ),
        ]

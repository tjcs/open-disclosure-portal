"""Illinois State Board of Elections (IL ISBE) StateAdapter implementation."""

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
from adapters.il_isbe.calendar import build_il_expected_filing_calendar
from adapters.il_isbe.client import (
    IL_DATASET_FILES,
    IL_DOWNLOADS_BASE,
    IlIsbeHttpClient,
)
from adapters.il_isbe.parser import (
    IL_SOURCE_SYSTEM,
    iter_il_isbe_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_il_isbe_bulk_files,
)
from adapters.il_isbe.schemas import validate_il_tsv_schema
from odp.config import get_settings


class IlIsbeAdapter(StateAdapter):
    """Pluggable StateAdapter for Illinois State Board of Elections (`downloads.elections.il.gov`)."""

    source_system = IL_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: IlIsbeHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or IlIsbeHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """IL ISBE publishes daily bulk TSV dumps without an unauthenticated JSON recent-filings API."""
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """All active and amended D-2/A-1/B-1 versions are preserved inline in the daily ISBE TSVs."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        latest_mod: datetime | None = None
        if not self.local_dir_override:
            latest_mod = self.client.latest_remote_timestamp()

        spec = BulkArchiveSpec(
            archive_name=f"il_isbe_{cycle_year}_tsv_bundle",
            url=f"{IL_DOWNLOADS_BASE}/FiledDocs.txt",
            file_roles=list(IL_DATASET_FILES.keys()),
            expected_format="tsv",
            cycle_year=cycle_year,
            remote_last_modified=latest_mod,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_mod or fetched_at,
            archives=[spec],
            metadata={"downloads_base": IL_DOWNLOADS_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_il_bulk_files(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_il_tsv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_il_isbe_bulk_files(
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
        for chunk in iter_il_isbe_parsed_batches(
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
        return build_il_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id, "B-1" if is_misc else "D-2")

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="il_isbe_inkind_investments_separate",
                title="In-Kind (Part 5A), Investments & Debts Excluded From Operating Cover Totals",
                description=(
                    "Illinois ISBE D-2 cover totals (D2Totals.txt) report TotalReceipts (Parts 1A–4A, "
                    "including loans received Part 3A) and TotalExpend (Parts 6A–9B) separately from "
                    "TotalInKind (Part 5A), TotalInvest (Investments.txt), and TotalDebts. Part 5A "
                    "in-kind contributions and Investments.txt rows are marked is_excluded_from_cover=True "
                    "so operating totals reconcile cleanly without double-counting."
                ),
                statutory_citation="10 ILCS 5/9-10; 10 ILCS 5/9-11",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="il_isbe_a1_b1_notice_coverage",
                title="Schedule A-1 & B-1 Rapid Notices Linked via Notice Coverage Rule",
                description=(
                    "Illinois Schedule A-1 ($1,000+ rapid contributions) and Schedule B-1 (independent "
                    "expenditure notices) are ingested as fast notices (is_fast_notice=True) and linked "
                    "to covering quarterly D-2 reports via covered_by_report_id without fuzzy line deduplication."
                ),
                statutory_citation="10 ILCS 5/9-10(b-5)",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="il_isbe_redaction_and_federal_exclusion",
                title="Judicial/Statutory Redaction Requests & Federal FEC Filers",
                description=(
                    "Rows flagged RedactionRequested=True (such as Illinois judicial privacy requests) "
                    "strip residential addresses, city/state/ZIP, employer/occupation, and individual names "
                    "while preserving report totals. Federal candidates file separately with the FEC."
                ),
                statutory_citation="10 ILCS 5/9-11; 5 ILCS 179/",
                applies_to="committees",
            ),
        ]

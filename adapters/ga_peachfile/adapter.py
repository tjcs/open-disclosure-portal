"""Georgia Ethics Commission (PeachFile) StateAdapter implementation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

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
from adapters.ga_peachfile.calendar import build_ga_expected_filing_calendar
from adapters.ga_peachfile.client import (
    GA_PEACHFILE_API_BASE,
    GaPeachfileHttpClient,
)
from adapters.ga_peachfile.parser import (
    GA_SOURCE_SYSTEM,
    build_ga_report_bundle_from_item,
    iter_ga_peachfile_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ga_peachfile_bulk_files,
    parse_ga_recent_stubs,
)
from adapters.ga_peachfile.schemas import validate_ga_file_schema
from odp.config import get_settings


class GaPeachfileAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Georgia Ethics Commission (PeachFile).

    Supports BOTH:
      - Fast Tier (`poll-fast`): polls newest `GetFilerReport` pages at <= 2 req/s
      - Verified Tier: full-cycle bulk CSVs (`TCON`, `TEXP`, `TINVT`) joined onto
        deterministic `GetFilerReport` / `childResults` amendment version trees
    """

    source_system = GA_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: GaPeachfileHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or GaPeachfileHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_row_cache: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll newest `GetFilerReport` pages (`<= 2 req/s`)."""
        items = self.client.fetch_recent_reports(limit=max(limit, 100))
        stubs = parse_ga_recent_stubs(items, cycle_year=self._last_cycle_year)[:limit]
        self._recent_row_cache.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_row_cache[stub.agency_filing_id] = stub.raw_payload
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """
        Return cover-level `ParsedReportBundle` for Fast Tier from cached `GetFilerReport` DTO.
        Note: Live probing confirmed GA `GetTransactionDetails` ignores `filerReportGuid`, so
        Verified Tier relies strictly on bulk CSV exports (`TCON`, `TEXP`, `TINVT`).
        """
        guid = agency_filing_id.strip()
        if not guid:
            return None
        cached = self._recent_row_cache.get(guid)
        if cached is None:
            return None
        return build_ga_report_bundle_from_item(cached, tier="fast")

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        latest_ts: datetime | None = None
        if not self.local_dir_override:
            try:
                latest_ts = self.client.fetch_latest_extracted_at()
            except Exception:
                latest_ts = None

        spec = BulkArchiveSpec(
            archive_name=f"ga_peachfile_{cycle_year}_bulk",
            url=f"{GA_PEACHFILE_API_BASE}/ExportPublicData/GetExportPublicDownloadData",
            file_roles=["catalog", "tcon", "texp", "tinvt"],
            expected_format="csv",
            cycle_year=cycle_year,
            remote_last_modified=latest_ts,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_ts or fetched_at,
            archives=[spec],
            metadata={"api_base": GA_PEACHFILE_API_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_ga_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ga_file_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ga_peachfile_bulk_files(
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
        for chunk in iter_ga_peachfile_parsed_batches(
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
        return build_ga_expected_filing_calendar(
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
                code="ga_peachfile_schedule_derived_totals",
                title="Schedule-Derived Period Totals & Bulk Export Scope",
                description=(
                    "Georgia PeachFile bulk CSV exports (TCON, TEXP, TINVT) publish itemized and "
                    "unitemized transactions without a separate cover-sheet summary CSV. Operating "
                    "raised and spent totals are deterministically derived from TCON/TEXP (excluding "
                    "loans, investments, in-kind offsets, returned contributions/expenditures, and "
                    "End Recipient / IE split subitems); cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="O.C.G.A. § 21-5-34",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ga_peachfile_paper_and_superseded_versions",
                title="Paper-Filed PDFs & Superseded Bulk Export Versions",
                description=(
                    "Paper-filed reports (isPaperFile=True) publish PDF images without electronic "
                    "line-item CSV rows. When a report is amended, PeachFile's bulk CSV export "
                    "retains only the latest version's transactions while GetFilerReport childResults "
                    "preserves historical superseded version metadata."
                ),
                statutory_citation="O.C.G.A. § 21-5-34.1",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ga_peachfile_two_business_day_notices",
                title="Two Business Day Reports & Independent Expenditure Target Splits",
                description=(
                    "Two Business Day Reports (CCDR/Independent Committee) are flagged as fast "
                    "notices and linked via covered_by_report_id to covering periodic CCDRs. "
                    "Multi-candidate IE target rows without separate dollar amounts are stored as "
                    "ie_direct subitems so expenditure totals are never double-counted."
                ),
                statutory_citation="O.C.G.A. § 21-5-34(c)(2)",
                applies_to="notices",
            ),
        ]

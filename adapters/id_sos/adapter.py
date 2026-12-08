"""Idaho Secretary of State Sunshine (`id_sos`) StateAdapter implementation."""

from __future__ import annotations

import json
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
from adapters.id_sos.calendar import build_id_expected_filing_calendar
from adapters.id_sos.client import ID_SOS_API_BASE, IdSosHttpClient
from adapters.id_sos.parser import (
    ID_SOURCE_SYSTEM,
    build_id_report_bundle_from_item,
    iter_id_sos_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_id_recent_stubs,
    parse_id_sos_bulk_files,
)
from adapters.id_sos.schemas import validate_id_file_schema
from odp.config import get_settings


class IdSosAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Idaho Secretary of State Sunshine Portal (`id_sos`).

    Supports BOTH:
      - Fast Tier (`poll-fast`): polls newest `GetPublicFilingReports` entries (`<= 2 req/s`)
      - Verified Tier: full-cycle bulk CSVs (`TCON`, `TEXP`) joined onto
        `GetPublicFilingReports` GUID version trees (`filerFilingCalendarGuid` + `filerReportGuid`)
    """

    source_system = ID_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: IdSosHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or IdSosHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_row_cache: dict[str, dict[str, Any]] = {}
        self._recent_prior_guids: dict[str, str] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _load_cached_calendar_prior_guids(self) -> dict[str, str]:
        cache_dir = self.data_dir / self.source_system / str(self._last_cycle_year) / "cache"
        candidates = [
            cache_dir / f"public_filing_reports_{self._last_cycle_year}.json",
            cache_dir / "public_filing_reports_all.json",
        ]
        raw: Any = None
        for cache_path in candidates:
            if cache_path.exists():
                try:
                    raw = json.loads(cache_path.read_text(encoding="utf-8"))
                    break
                except ValueError:
                    continue
        if not isinstance(raw, list):
            return {}
        by_cal: dict[str, str] = {}
        for row in raw:
            if not isinstance(row, dict):
                continue
            cal = str(row.get("filerFilingCalendarGuid") or "").strip()
            guid = str(row.get("filerReportGuid") or "").strip()
            if cal and guid and cal not in by_cal:
                by_cal[cal] = guid
        return by_cal

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll newest `GetPublicFilingReports` entries (`<= 2 req/s`)."""
        items = self.client.fetch_recent_reports(limit=max(limit, 100))
        prior_by_cal = self._load_cached_calendar_prior_guids()
        stubs = parse_id_recent_stubs(
            items,
            cycle_year=self._last_cycle_year,
            prior_guid_by_calendar=prior_by_cal,
        )[:limit]
        self._recent_row_cache.clear()
        self._recent_prior_guids.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_row_cache[stub.agency_filing_id] = stub.raw_payload
            if stub.previous_agency_filing_id:
                self._recent_prior_guids[stub.agency_filing_id] = stub.previous_agency_filing_id
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Return cover-level `ParsedReportBundle` for Fast Tier from cached `GetPublicFilingReports` DTO."""
        guid = agency_filing_id.strip()
        if not guid:
            return None
        cached = self._recent_row_cache.get(guid)
        if cached is None:
            return None
        return build_id_report_bundle_from_item(
            cached,
            tier="fast",
            prior_guid=self._recent_prior_guids.get(guid),
        )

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
            archive_name=f"id_sos_{cycle_year}_bulk",
            url=f"{ID_SOS_API_BASE}/ExportData/GetExportPublicDownloadData",
            file_roles=["catalog", "tcon", "texp"],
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
            metadata={"api_base": ID_SOS_API_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_id_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_id_file_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_id_sos_bulk_files(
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
        for chunk in iter_id_sos_parsed_batches(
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
        return build_id_expected_filing_calendar(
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
                code="id_sos_schedule_derived_totals",
                title="Schedule-Derived Monthly Totals & IE Target Subitem Isolation",
                description=(
                    "Idaho SOS Sunshine bulk CSV exports (TCON, TEXP) publish itemized and "
                    "unitemized transactions without a separate cover-sheet summary file. "
                    "Operating raised and spent totals are derived from TCON/TEXP (excluding "
                    "loans, forgiven loans, debts, debt/loan payments, returned transactions, "
                    "and in-kind offsets); cash_on_hand is omitted rather than estimated. "
                    "Multi-candidate Independent Expenditure target rows carrying Amount Applied "
                    "are recorded as ie_direct subitems (TIE_SPLIT) whenever a parent IE row "
                    "exists so expenditure totals are never double-counted."
                ),
                statutory_citation="Idaho Code § 67-6607; § 67-6611",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="id_sos_timed_notices_and_amendments",
                title="48-Hour Timed Notices & Superseded Amendment Versions",
                description=(
                    "48-hour Timed Contribution Reports (FPTCR), First $500 Reports (FPF500R), "
                    "and Independent Expenditure / Electioneering Communication Reports (FPIER, "
                    "FPECR) are flagged as fast notices linked to covering monthly filings via "
                    "the Notice Coverage Rule. Amended catalog filings with hasChild=True "
                    "preserve a prior version node marked superseded_lines_omitted_in_bulk_export "
                    "when bulk CSVs emit only active amended lines."
                ),
                statutory_citation="Idaho Code § 67-6607(c); § 67-6611",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="id_sos_address_privacy_isolation",
                title="Strict Residential Street Address Isolation",
                description=(
                    "Contributor and Payee Address Line 1/2 fields and any street tokens "
                    "inadvertently entered in City fields are isolated strictly in "
                    "raw_street_address and excluded from allowlisted views and search indexes."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

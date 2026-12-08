"""Arkansas Secretary of State (AR SOS) StateAdapter implementation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adapters.ar_sos.calendar import build_ar_expected_filing_calendar
from adapters.ar_sos.client import (
    AR_SOS_API_BASE,
    ArSosHttpClient,
)
from adapters.ar_sos.parser import (
    AR_SOURCE_SYSTEM,
    build_ar_report_bundle_from_item,
    iter_ar_sos_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ar_recent_stubs,
    parse_ar_sos_bulk_files,
)
from adapters.ar_sos.schemas import validate_ar_file_schema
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


class ArSosAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Arkansas Secretary of State (AR SOS).

    Supports BOTH:
      - Fast Tier (`poll-fast`): polls newest `GetPublicFilingReport` entries (`<= 2 req/s`)
      - Verified Tier: full-cycle bulk CSVs (`TCON`, `TEXP`) joined onto
        `GetPublicFilingReport` version trees across both state and county/local jurisdictions
    """

    source_system = AR_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: ArSosHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or ArSosHttpClient(user_agent=user_agent)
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
        cache_path = (
            self.data_dir
            / self.source_system
            / str(self._last_cycle_year)
            / "cache"
            / "public_filing_reports_all.json"
        )
        if not cache_path.exists():
            return {}
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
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
        """Fast Tier: poll newest `GetPublicFilingReport` entries (`<= 2 req/s`)."""
        items = self.client.fetch_recent_reports(limit=max(limit, 100))
        prior_by_cal = self._load_cached_calendar_prior_guids()
        stubs = parse_ar_recent_stubs(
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
        """
        Return cover-level `ParsedReportBundle` for Fast Tier from cached `GetPublicFilingReport` DTO.
        Note: Live probing confirmed AR `GetTransactionDetails` ignores `filerReportGuid`, so
        Verified Tier relies strictly on bulk CSV exports (`TCON`, `TEXP`).
        """
        guid = agency_filing_id.strip()
        if not guid:
            return None
        cached = self._recent_row_cache.get(guid)
        if cached is None:
            return None
        return build_ar_report_bundle_from_item(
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
            archive_name=f"ar_sos_{cycle_year}_bulk",
            url=f"{AR_SOS_API_BASE}/ExportData/GetExportPublicDownloadData",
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
            metadata={"api_base": AR_SOS_API_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_ar_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ar_file_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ar_sos_bulk_files(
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
        for chunk in iter_ar_sos_parsed_batches(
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
        return build_ar_expected_filing_calendar(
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
                code="ar_sos_schedule_derived_totals",
                title="Schedule-Derived Period Totals Across State & County/Local Filers",
                description=(
                    "Arkansas SOS Ethics Disclosures bulk exports (TCON, TEXP) publish itemized "
                    "and non-itemized transactions across state, county, municipal, and school "
                    "board filings without a separate cover-sheet summary file. Operating raised "
                    "and spent totals are derived from TCON/TEXP (excluding loans, debts, "
                    "nonmoney/in-kind offsets, and returned contributions/expenditures); "
                    "cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="Ark. Code Ann. § 7-6-207",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ar_sos_paper_and_superseded_versions",
                title="Paper-Filed PDFs & Superseded Amendment Versions",
                description=(
                    "Paper-filed reports (isPaperFile=True) publish PDF images without electronic "
                    "CSV line items. When an amended filing replaces an earlier version without "
                    "retained Amended='N' bulk CSV rows, the prior version is preserved with "
                    "superseded_lines_omitted_in_bulk_export so amendment chains remain auditable."
                ),
                statutory_citation="Ark. Code Ann. § 7-6-207(c)",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ar_sos_comma_address_privacy_isolation",
                title="Privacy-Isolated Comma-Delimited Contributor & Guarantor Addresses",
                description=(
                    "Comma-delimited Source Address, Payee Address, and Guarantor Address fields "
                    "are parsed strictly right-to-left to isolate street addresses in raw_street_address "
                    "while exposing only normalized city, state, and ZIP code."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

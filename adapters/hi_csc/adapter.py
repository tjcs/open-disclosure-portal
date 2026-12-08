"""Hawaii Campaign Spending Commission (`hi_csc`) StateAdapter implementation."""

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
from adapters.hi_csc.calendar import build_hi_expected_filing_calendar
from adapters.hi_csc.client import (
    HI_CAND_CONTRIB_DS,
    HI_DATASETS,
    HI_SOCRATA_BASE,
    HiCscHttpClient,
)
from adapters.hi_csc.parser import (
    HI_SOURCE_SYSTEM,
    build_hi_report_bundle,
    iter_hi_csc_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_hi_csc_bulk_files,
    parse_hi_recent_stubs,
)
from adapters.hi_csc.schemas import validate_hi_csv_schema
from odp.config import get_settings


class HiCscAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Hawaii Campaign Spending Commission (CSC) via official
    unauthenticated Socrata Open Data APIs (`https://hicscdata.hawaii.gov`:
    `jexd-xbcg`, `3maa-4fgr`, `rajm-32md`, `riiu-7d4b`, `yf4f-x3r4`, `ue3d-efjr`).
    """

    source_system = HI_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: HiCscHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or HiCscHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self.max_reports = max_reports
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_stub_meta: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll newest :updated_at rows across Hawaii CSC Socrata datasets."""
        rows_by_role = self.client.fetch_recent_transactions(
            limit_per_dataset=max(200, min(limit * 4, 1500)),
            cycle_year=self._last_cycle_year,
        )
        stubs = parse_hi_recent_stubs(rows_by_role, cycle_year=self._last_cycle_year)[:limit]
        self._recent_stub_meta.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_stub_meta[stub.agency_filing_id] = stub.raw_payload
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Fetch all cycle-year rows for one Hawaii (reg_no, election_period) key."""
        meta = self._recent_stub_meta.get(agency_filing_id)
        if meta:
            reg_no = str(meta["reg_no"])
            ep = str(meta["election_period"])
            cy = int(meta.get("cycle_year", self._last_cycle_year))
        else:
            parts = agency_filing_id.split(":")
            if len(parts) < 2:
                return None
            reg_no = parts[0]
            ep = parts[1]
            cy = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else self._last_cycle_year

        rows_by_role = self.client.fetch_committee_period_transactions(
            reg_no=reg_no,
            election_period=ep,
            cycle_year=cy,
        )
        if not rows_by_role:
            return None
        return build_hi_report_bundle(
            reg_no,
            ep,
            rows_by_role,
            cycle_year=cy,
            tier="fast",
        )

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        updated_at: datetime | None = None
        if not self.local_dir_override:
            updated_at = self.client.fetch_latest_updated_at()

        spec = BulkArchiveSpec(
            archive_name=f"hi_csc_{cycle_year}_socrata_snapshot",
            url=(
                f"{HI_SOCRATA_BASE}/{HI_CAND_CONTRIB_DS}.csv"
                f"?$where=date>='{cycle_year}-01-01T00:00:00'"
            ),
            file_roles=list(HI_DATASETS.keys()),
            expected_format="csv",
            cycle_year=cycle_year,
            remote_last_modified=updated_at,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=updated_at or fetched_at,
            archives=[spec],
            metadata={
                "socrata_base": HI_SOCRATA_BASE,
                "datasets": HI_DATASETS,
                "cycle_year": cycle_year,
            },
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_hi_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_hi_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_hi_csc_bulk_files(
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
        for chunk in iter_hi_csc_parsed_batches(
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
        return build_hi_expected_filing_calendar(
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
                code="hi_csc_schedule_derived_totals",
                title="Schedule-Derived Election-Period Totals & Separated Loans (hicscdata.hawaii.gov)",
                description=(
                    "Hawaii Campaign Spending Commission Socrata open datasets (jexd-xbcg, 3maa-4fgr, "
                    "rajm-32md, riiu-7d4b, yf4f-x3r4, ue3d-efjr) publish transaction-level tables "
                    "grouped by (reg_no, election_period) without a cover-sheet balance file. "
                    "Operating raised and spent totals are deterministically derived from contributions, "
                    "other receipts, and expenditures; candidate loans (yf4f-x3r4) are tracked in "
                    "loans_cents outside operating totals; ending cash on hand is omitted rather than estimated."
                ),
                statutory_citation="HRS § 11-334, § 11-336, § 11-339",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="hi_csc_federal_and_small_threshold_separate",
                title="Federal FEC Committees & $1,000 Affidavit-Exempt Candidates",
                description=(
                    "Hawaii CSC covers state and county (Honolulu, Maui, Hawaii, Kauai) candidate "
                    "and noncandidate committees. Candidates filing a $1,000-or-less aggregate "
                    "affidavit (HRS § 11-339) have reduced reporting obligations, and federal "
                    "candidates file separately with the FEC."
                ),
                statutory_citation="HRS § 11-302, § 11-339",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="hi_csc_noncandidate_independent_expenditures",
                title="Noncandidate Independent Expenditures & Support/Oppose Attribution",
                description=(
                    "Noncandidate committee expenditures flagged independent_expenditure='Y' in "
                    "riiu-7d4b are classified under schedule='ie_direct' with explicit Support/Oppose "
                    "attribution (candidate_name_s & support_oppose) so they populate Targeted "
                    "Independent Expenditures while reconciling directly to committee spent_cents."
                ),
                statutory_citation="HRS § 11-335, § 11-358",
                applies_to="notices",
            ),
        ]

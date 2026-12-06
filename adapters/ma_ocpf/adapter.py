"""Massachusetts OCPF StateAdapter implementation."""

from __future__ import annotations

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
from adapters.ma_ocpf.calendar import build_expected_filing_calendar
from adapters.ma_ocpf.client import (
    DEFAULT_MA_OCPF_API_BASE,
    DEFAULT_MA_OCPF_BLOB_BASE,
    MaOcpfHttpClient,
)
from adapters.ma_ocpf.parser import (
    MA_SOURCE_SYSTEM,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_all_filers_tsv,
    parse_api_report_detail,
    parse_ocpf_bulk_files,
    parse_recent_log_entry,
)
from adapters.ma_ocpf.schemas import validate_ocpf_tsv_schema
from odp.config import get_settings

ARCHIVE_MEMBER_ROLE_MAPS: dict[str, dict[str, str]] = {
    "ocpf-filers.zip": {"all_filers.txt": "all_filers"},
    "independent-spending-report-data.zip": {
        "misc-reports.txt": "misc_reports",
        "misc-report-items.txt": "misc_items",
    },
}


def _reports_archive_role_map(archive_name: str) -> dict[str, str]:
    if archive_name in ARCHIVE_MEMBER_ROLE_MAPS:
        return ARCHIVE_MEMBER_ROLE_MAPS[archive_name]
    if "reports" in archive_name:
        return {"reports.txt": "reports", "report-items.txt": "report_items"}
    return {}


class MaOcpfAdapter(StateAdapter):
    """Pluggable StateAdapter for Massachusetts Office of Campaign and Political Finance (OCPF)."""

    source_system = MA_SOURCE_SYSTEM
    parser_version = "3.0.0"
    mapping_version = "3.0.0"

    def __init__(
        self,
        *,
        client: MaOcpfHttpClient | None = None,
        api_base_url: str = DEFAULT_MA_OCPF_API_BASE,
        blob_base_url: str = DEFAULT_MA_OCPF_BLOB_BASE,
        user_agent: str | None = None,
        min_delay_seconds: float = 0.15,
        data_dir: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or MaOcpfHttpClient(
            api_base_url=api_base_url,
            blob_base_url=blob_base_url,
            user_agent=user_agent,
            min_delay_seconds=min_delay_seconds,
        )
        self.blob_base_url = blob_base_url.rstrip("/")
        self.data_dir = data_dir or get_settings().data_dir
        self._last_cycle_year: int | None = None
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll api.ocpf.us/reports/log with polite paging and identifying User-Agent."""
        page_size = min(max(1, int(limit)), 200)
        stubs: list[RecentFilingStub] = []
        start_index = 0

        while len(stubs) < limit:
            payload = self.client.get_json(
                "/reports/log",
                params={"PageSize": page_size, "StartIndex": start_index},
            )
            if not isinstance(payload, list) or not payload:
                break
            for item in payload:
                if not isinstance(item, dict):
                    continue
                stub = parse_recent_log_entry(item)
                if stub is not None:
                    stubs.append(stub)
                    if len(stubs) >= limit:
                        break
            if len(payload) < page_size:
                break
            start_index += len(payload)

        return stubs[:limit]

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Fetch individual filing cover sheet + itemized arrays via api.ocpf.us/report/{id}."""
        clean_id = agency_filing_id.strip()
        if not clean_id or clean_id.startswith("misc:"):
            return None
        payload = self.client.get_json(f"/report/{clean_id}", allow_404=True)
        if not isinstance(payload, dict):
            return None
        return parse_api_report_detail(payload)

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        """Verified Tier: return bulk archive URLs and remote Last-Modified / size metadata."""
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)

        specs = [
            BulkArchiveSpec(
                archive_name="ocpf-filers.zip",
                url=f"{self.blob_base_url}/data2/ocpf-filers.zip",
                file_roles=["all_filers"],
                expected_format="zip",
                cycle_year=None,
            ),
            BulkArchiveSpec(
                archive_name=f"ocpf-{cycle_year}-reports.zip",
                url=f"{self.blob_base_url}/data2/ocpf-{cycle_year}-reports.zip",
                file_roles=["reports", "report_items"],
                expected_format="zip",
                cycle_year=cycle_year,
            ),
            BulkArchiveSpec(
                archive_name="independent-spending-report-data.zip",
                url=f"{self.blob_base_url}/data2/independent-spending-report-data.zip",
                file_roles=["misc_reports", "misc_items"],
                expected_format="zip",
                cycle_year=cycle_year,
            ),
        ]

        enriched: list[BulkArchiveSpec] = []
        last_mod_candidates: list[datetime] = []
        for spec in specs:
            try:
                last_mod, size_bytes = self.client.head_metadata(spec.url)
            except Exception:
                last_mod, size_bytes = None, None
            if last_mod is not None:
                last_mod_candidates.append(last_mod)
            enriched.append(
                spec.model_copy(
                    update={
                        "remote_last_modified": last_mod,
                        "remote_size_bytes": size_bytes,
                    }
                )
            )

        data_through = max(last_mod_candidates) if last_mod_candidates else fetched_at
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=data_through,
            archives=enriched,
            metadata={"blob_base_url": self.blob_base_url},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        """Download ZIP archive, compute SHA-256, deduplicate on hash, and extract target TSVs."""
        role_map = _reports_archive_role_map(archive.archive_name)
        return self.client.download_bulk_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            member_role_map=role_map,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        """Fail-closed per-file TSV header & column validator."""
        return validate_ocpf_tsv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        """Parse validated OCPF TSVs into canonical DTOs."""
        batch = parse_ocpf_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
        )
        self._active_committee_ns_ids = [
            c.committee_ns_id
            for c in batch.committees
            if c.is_active and c.committee_type not in ("bank", "non_registered")
        ]
        return batch

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        """Return official filing deadlines & non-filer referral rules for MA OCPF."""
        cached_filers = (
            self.data_dir
            / self.source_system
            / str(cycle_year)
            / "ocpf-filers_extracted"
            / "all_filers.txt"
        )
        active_ids = list(self._active_committee_ns_ids)
        if not active_ids and cached_filers.exists():
            active_ids = [
                c.committee_ns_id
                for c in parse_all_filers_tsv(cached_filers)
                if c.is_active and c.committee_type != "bank"
            ]
        return build_expected_filing_calendar(
            self.client,
            cycle_year,
            active_committee_ns_ids=active_ids,
            cached_all_filers_path=cached_filers if cached_filers.exists() else None,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id, is_misc=is_misc)

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="ma_ocpf_superseded_originals_excluded_from_bulk",
                title="Superseded Originals Excluded from OCPF Bulk TSVs",
                description=(
                    "OCPF's nightly bulk reports.txt excludes original reports once an amendment "
                    "is filed. Historical originals are preserved only via bitemporal snapshot "
                    "capture and api.ocpf.us/report/{previousReportId} backfill."
                ),
                statutory_citation="OCPF Bulk Data Readme (ocpf-2026-reports.zip/readme.txt)",
                applies_to="amendments",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ma_ocpf_federal_and_municipal_non_depository",
                title="Federal Candidates & Unregistered Local Activity",
                description=(
                    "Federal candidates (U.S. House, U.S. Senate, President) file with the FEC, "
                    "not OCPF. Municipal candidates in smaller towns file locally with town clerks "
                    "rather than OCPF's electronic depository system."
                ),
                statutory_citation="M.G.L. c. 55 s. 18 & s. 19",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ma_ocpf_depository_vs_periodic_notices",
                title="Depository Bank/Deposit Notices vs. Year-End Reports",
                description=(
                    "Depository candidates file frequent Deposit Reports (60) and Bank Reports (70) "
                    "covering activity later summarized on Year-End Reports (11). Covered notices "
                    "are linked via covered_by_report_id without fuzzy row deduplication."
                ),
                statutory_citation="M.G.L. c. 55 s. 19",
                applies_to="depository",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ma_ocpf_subitems_and_carried_loans",
                title="Sub-Items, Deposit Refunds & Carried-Over Loans",
                description=(
                    "Subvendor/credit-card/reimbursement sub-items (351, 352, 354, 951-956), "
                    "deposit refund offsets (212, 305 on Type 60), and carried-over loans (517-520) "
                    "are tagged as excluded or sub-items so parent expenditure totals are not double-counted."
                ),
                statutory_citation="OCPF Record_Type_ID Accounting Rules",
                applies_to="reconciliation",
            ),
        ]

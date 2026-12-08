"""Wisconsin Ethics Commission (`wi_ethics`) StateAdapter implementation."""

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
from adapters.wi_ethics.calendar import build_wi_expected_filing_calendar
from adapters.wi_ethics.client import (
    WI_DOWNLOAD_COMMITTEES_URL,
    WI_DOWNLOAD_REPORTS_URL,
    WI_DOWNLOAD_TRANSACTIONS_URL,
    WI_PORTAL_BASE,
    WiEthicsHttpClient,
)
from adapters.wi_ethics.parser import (
    WI_SOURCE_SYSTEM,
    iter_wi_ethics_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_wi_ethics_bulk_files,
    parse_wi_recent_stubs,
)
from adapters.wi_ethics.schemas import validate_wi_csv_schema
from odp.config import get_settings


class WiEthicsAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Wisconsin Ethics Commission Campaign Finance Information
    System (`campaignfinance.wi.gov`), strictly honoring `robots.txt` (`Crawl-delay: 10`
    and `Disallow: /browse-data/report/`).

    - Verified Tier: bulk CSV exports (`committees`, `reports`, and adaptive <100k-row
      date-chunked `transactions`) with `>= 10.5s` request pacing and disk caching.
    - Fast Tier: single-request `publicFrontendApi.getReports` poll (1 HTTP request per
      30-min cadence; zero per-filing follow-up requests).
    """

    source_system = WI_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: WiEthicsHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or WiEthicsHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """
        Fast Tier: single-request poll of `publicFrontendApi.getReports` (strictly
        honoring robots.txt Crawl-delay: 10 — 1 HTTP request total per poll).
        """
        results = self.client.fetch_recent_reports_trpc(limit=limit)
        return parse_wi_recent_stubs(results, cycle_year=self._last_cycle_year)[:limit]

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """
        Return None during Fast Tier so `poll-fast` publishes lightweight cover-sheet stubs
        without making per-filing HTTP requests (strictly honoring `Crawl-delay: 10` and
        `Disallow: /browse-data/report/`). Full itemized lines arrive in Verified Tier.
        """
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        archives = [
            BulkArchiveSpec(
                archive_name="wi_ethics_committees.csv",
                url=WI_DOWNLOAD_COMMITTEES_URL,
                file_roles=["committees"],
                expected_format="csv",
                cycle_year=cycle_year,
            ),
            BulkArchiveSpec(
                archive_name="wi_ethics_reports.csv",
                url=WI_DOWNLOAD_REPORTS_URL,
                file_roles=["reports"],
                expected_format="csv",
                cycle_year=cycle_year,
            ),
            BulkArchiveSpec(
                archive_name=f"wi_ethics_{cycle_year}_transactions",
                url=WI_DOWNLOAD_TRANSACTIONS_URL,
                file_roles=["transactions"],
                expected_format="csv",
                cycle_year=cycle_year,
            ),
        ]
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=fetched_at,
            archives=archives,
            metadata={
                "portal_base": WI_PORTAL_BASE,
                "crawl_delay_seconds": self.client.min_interval,
                "cycle_year": cycle_year,
            },
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_wi_bulk_asset(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_wi_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_wi_ethics_bulk_files(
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
        for chunk in iter_wi_ethics_parsed_batches(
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
        return build_wi_expected_filing_calendar(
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
                code="wi_ethics_non_commercial_use_notice",
                title="Statutory Non-Commercial Use Prohibition (Wis. Stat. § 11.1304(12))",
                description=(
                    "Pursuant to Wis. Stat. § 11.1304(12), no information copied from Wisconsin "
                    "Ethics Commission campaign finance reports and statements may be sold or "
                    "utilized by any person for any commercial purpose or for the purpose of "
                    "soliciting contributions."
                ),
                statutory_citation="Wis. Stat. § 11.1304(12)",
                applies_to="all",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="wi_ethics_schedule_derived_totals_and_segregated_funds",
                title="Schedule-Derived Report Totals, Segregated Funds & 72-Hour Notices",
                description=(
                    "Wisconsin CFIS bulk CSV exports (committees, reports, transactions) do not "
                    "publish cover-sheet cash balances in reports.csv; operating raised and spent "
                    "totals are deterministically derived per official Report ID from non-excluded "
                    "itemized transactions, while loans, loan repayments, incurred obligations, "
                    "in-kind offsets, and returned contributions are tracked outside cash operating "
                    "totals and cash_on_hand is omitted. Political party and legislative campaign "
                    "committee segregated funds (Wis. Stat. § 11.1104(6)) are modeled under "
                    "report_family='segregated_fund', and 72-hour contribution and independent "
                    "expenditure notices link via covered_by_report_id."
                ),
                statutory_citation="Wis. Stat. § 11.0204; § 11.0505; § 11.1104(6)",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="wi_ethics_local_exempt_and_federal_separate",
                title="Local Clerks, Exempt Small Committees & Federal FEC Filers",
                description=(
                    "Wisconsin Ethics Commission CFIS covers statewide, legislative, circuit/appeals "
                    "judicial, district attorney, state/county party, PAC, conduit, referendum, and "
                    "independent expenditure / express advocacy filers. Municipal/county/school-board "
                    "candidates file with local filing officers, committees claiming exempt status "
                    "under Wis. Stat. § 11.0104 have suspended periodic reporting, and federal "
                    "candidates file separately with the FEC."
                ),
                statutory_citation="Wis. Stat. § 11.0102; § 11.0104",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="wi_ethics_privacy_isolation_and_polite_access",
                title="Strict Address/Email/Phone Isolation & robots.txt Crawl-Delay Compliance",
                description=(
                    "Multiline Registrant Address, Contributor/Payee Address 1-2, and any street "
                    "tokens entered into city fields are isolated strictly in raw_street_address; "
                    "Registrant Email, Registrant Phone, Related Entity Address 1-2, and Final "
                    "Recipient Address 1-2 are never exposed in allowlisted views, search indexes, "
                    "or exports. Ingestion strictly honors campaignfinance.wi.gov robots.txt "
                    "(Crawl-delay: 10s; Disallow: /browse-data/report/)."
                ),
                statutory_citation="ODP Privacy Allowlist Policy",
                applies_to="privacy",
            ),
        ]

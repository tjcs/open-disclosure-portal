"""New York State Board of Elections (NY NYSBOE / data.ny.gov) StateAdapter implementation."""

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
from adapters.ny_nysboe.calendar import build_ny_expected_filing_calendar
from adapters.ny_nysboe.client import (
    NY_DISCLOSURES_DS,
    NY_SOCRATA_BASE,
    NyNysboeHttpClient,
)
from adapters.ny_nysboe.parser import (
    NY_SOURCE_SYSTEM,
    build_ny_report_bundle,
    iter_ny_nysboe_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ny_nysboe_bulk_files,
    parse_ny_recent_stubs,
)
from adapters.ny_nysboe.schemas import validate_ny_csv_schema
from odp.config import get_settings


class NyNysboeAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the New York State Board of Elections (NYSBOE) via official
    unauthenticated NY State Open Data Socrata APIs (`data.ny.gov`: `7x2g-h32p` & `e9ss-239a`).
    """

    source_system = NY_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: NyNysboeHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or NyNysboeHttpClient(user_agent=user_agent)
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
        """Fast Tier: poll recently updated NY disclosure filings from data.ny.gov e9ss-239a."""
        rows = self.client.fetch_recent_disclosures(
            limit=max(500, min(limit * 8, 5000)),
            cycle_year=self._last_cycle_year,
        )
        stubs = parse_ny_recent_stubs(rows)[:limit]
        self._recent_stub_meta.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_stub_meta[stub.agency_filing_id] = stub.raw_payload
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Fetch all transaction rows for one NY filing key from data.ny.gov e9ss-239a."""
        meta = self._recent_stub_meta.get(agency_filing_id)
        if not meta:
            return None
        fid = str(meta["filer_id"])
        ey = int(meta["election_year"])
        etype = str(meta.get("election_type") or "State/Local")
        rtype = str(meta.get("report_type") or "Periodic")
        abbr = str(meta["filing_abbrev"])
        rows = self.client.fetch_report_transactions(
            filer_id=fid,
            election_year=ey,
            filing_abbrev=abbr,
            election_type=etype,
            report_type=rtype,
        )
        if not rows:
            return None
        return build_ny_report_bundle(
            (fid, ey, etype, rtype, abbr),
            rows,
            tier="fast",
        )

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        updated_at: datetime | None = None
        if not self.local_dir_override:
            updated_at = self.client.fetch_dataset_updated_at(NY_DISCLOSURES_DS)

        spec = BulkArchiveSpec(
            archive_name=f"ny_nysboe_{cycle_year}_socrata_snapshot",
            url=f"{NY_SOCRATA_BASE}/{NY_DISCLOSURES_DS}.csv?election_year={cycle_year}",
            file_roles=["filers", "disclosures"],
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
            metadata={"socrata_base": NY_SOCRATA_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_ny_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ny_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ny_nysboe_bulk_files(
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
        for chunk in iter_ny_nysboe_parsed_batches(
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
        return build_ny_expected_filing_calendar(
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
                code="ny_nysboe_schedule_derived_totals",
                title="Schedule-Derived Period Totals & Unitemized Summary Rows (data.ny.gov)",
                description=(
                    "Official NY State Open Data (data.ny.gov dataset e9ss-239a) publishes all "
                    "itemized and unitemized (r_itemized='N') NYSBOE Schedules A–U without a "
                    "separate cover-sheet totals file. Period raised and spent totals are "
                    "deterministically derived from Schedules A–U (excluding Schedule O LLC/"
                    "subcontractor attributions, Schedule R candidate allocations, and I/J/K/N "
                    "loan/liability balance schedules); cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="NY Elec. Law Art. 14 (§ 14-102, § 14-104, § 14-108)",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ny_nyc_cfb_and_federal_separate",
                title="NYC Campaign Finance Board & Federal FEC Filers Tracked Separately",
                description=(
                    "New York City municipal candidates participating in NYC's local matching-funds "
                    "program also file separate disclosures with the NYC Campaign Finance Board "
                    "(nyccfb.info). Federal candidates file with the FEC. State PCFB public matching "
                    "funds (Schedules S/T/U) filed with NYSBOE ARE included."
                ),
                statutory_citation="NY Elec. Law § 14-108; NYC Admin. Code § 3-703",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ny_schedule_r_targeted_allocations",
                title="Schedule R Candidate Allocations & Schedule F Independent Expenditures",
                description=(
                    "Schedule R rows (Expense Allocation Among Candidates, carrying r_support_oppose "
                    "S/O) are stored as targeted IE subitems (is_subitem=True) so they power "
                    "Support/Oppose tracking without double-counting parent Schedule F expenditures."
                ),
                statutory_citation="NY Elec. Law § 14-107",
                applies_to="notices",
            ),
        ]

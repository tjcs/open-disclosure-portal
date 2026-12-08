"""Kentucky Registry of Election Finance (`ky_kref`) StateAdapter implementation."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timezone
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
from adapters.ky_kref.calendar import (
    build_ky_expected_filing_calendar,
    ky_general_election_date,
    ky_primary_election_date,
)
from adapters.ky_kref.client import (
    KY_EXPORT_CONTRIBS_PATH,
    KY_KREF_BASE,
    KyKrefHttpClient,
)
from adapters.ky_kref.parser import (
    KY_SOURCE_SYSTEM,
    iter_ky_kref_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ky_kref_bulk_files,
    parse_ky_recent_stubs_and_bundles,
)
from adapters.ky_kref.schemas import validate_ky_csv_schema
from odp.config import get_settings


class KyKrefAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Kentucky Registry of Election Finance (KREF)
    via official direct CSV export endpoints (`https://secure.kentucky.gov/kref/publicsearch/`):
    - `ExportContributors` (34 columns — candidates, campaign committees, and standing PACs/organizations)
    - `Export` (16 columns — operating disbursements & transfers)
    - `IndependentExpenditureSearch/ExportIndependentExpenditures` (8 columns — first-class `v_targeted_ies`)
    - `Home/ExportOrganizationSearch` & `ExportSearch` (organization & candidate directories)
    """

    source_system = KY_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: KyKrefHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        max_reports: int | None = None,
        fast_lookback_days: int = 14,
    ) -> None:
        self._owns_client = client is None
        self.client = client or KyKrefHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self.max_reports = max_reports
        self.fast_lookback_days = fast_lookback_days
        self._last_cycle_year: int = 2026
        self._discovered_election_dates: list[date] = []
        self._discovered_ie_election_dates: list[date] = []
        self._active_committee_ns_ids: list[str] = []
        self._committee_types_by_ns_id: dict[str, str] = {}
        self._recent_bundles: dict[str, ParsedReportBundle] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll recent KREF contributions, expenditures, and IEs over a short date window."""
        rows_by_role = self.client.fetch_recent_csv_rows(lookback_days=self.fast_lookback_days)
        stubs, bundles = parse_ky_recent_stubs_and_bundles(
            rows_by_role, cycle_year=self._last_cycle_year
        )
        self._recent_bundles = bundles
        return stubs[:limit]

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Return cached Fast Tier report bundle for a recently polled filing ID."""
        return self._recent_bundles.get(agency_filing_id)

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)

        if self.local_dir_override is not None:
            all_dates = [
                ky_primary_election_date(cycle_year),
                ky_general_election_date(cycle_year),
            ]
            ie_dates = list(all_dates)
        else:
            all_dates, ie_dates = self.client.discover_cycle_election_dates(cycle_year)
            if not all_dates:
                all_dates = [
                    ky_primary_election_date(cycle_year),
                    ky_general_election_date(cycle_year),
                ]
            if not ie_dates:
                ie_dates = list(all_dates)

        self._discovered_election_dates = list(all_dates)
        self._discovered_ie_election_dates = list(ie_dates)

        file_roles: list[str] = ["organizations"]
        for ed in all_dates:
            tag = f"{ed.year:04d}_{ed.month:02d}_{ed.day:02d}"
            file_roles.extend(
                [
                    f"candidates_{tag}",
                    f"contributors_{tag}",
                    f"expenditures_{tag}",
                ]
            )
        file_roles.extend(["contributors_org", "expenditures_cal"])
        for ed in ie_dates:
            tag = f"{ed.year:04d}_{ed.month:02d}_{ed.day:02d}"
            file_roles.append(f"independent_expenditures_{tag}")

        spec = BulkArchiveSpec(
            archive_name=f"ky_kref_{cycle_year}_csv_snapshot",
            url=f"{KY_KREF_BASE}{KY_EXPORT_CONTRIBS_PATH}?ContributionSearchType=All",
            file_roles=file_roles,
            expected_format="csv",
            cycle_year=cycle_year,
            remote_last_modified=fetched_at,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=fetched_at,
            archives=[spec],
            metadata={
                "portal_base": KY_KREF_BASE,
                "cycle_year": cycle_year,
                "election_dates": [d.isoformat() for d in all_dates],
                "ie_election_dates": [d.isoformat() for d in ie_dates],
            },
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        all_dates = self._discovered_election_dates or [
            ky_primary_election_date(self._last_cycle_year),
            ky_general_election_date(self._last_cycle_year),
        ]
        ie_dates = self._discovered_ie_election_dates or list(all_dates)
        return self.client.download_ky_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            election_dates=all_dates,
            ie_election_dates=ie_dates,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ky_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ky_kref_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
        )
        self._active_committee_ns_ids = [c.committee_ns_id for c in batch.committees if c.is_active]
        self._committee_types_by_ns_id = {c.committee_ns_id: c.committee_type for c in batch.committees}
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
        type_map: dict[str, str] = {}
        for chunk in iter_ky_kref_parsed_batches(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
            chunk_size=chunk_size,
        ):
            for c in chunk.committees:
                type_map[c.committee_ns_id] = c.committee_type
                if c.is_active and c.committee_ns_id not in seen:
                    seen.add(c.committee_ns_id)
                    active_ids.append(c.committee_ns_id)
            yield chunk
        self._active_committee_ns_ids = active_ids
        self._committee_types_by_ns_id = type_map

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        return build_ky_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
            committee_types_by_ns_id=self._committee_types_by_ns_id,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id, is_misc=is_misc)

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="ky_kref_schedule_derived_totals",
                title="Schedule-Derived Statement Totals & Separated Loans/Debts/In-Kind (KREF)",
                description=(
                    "Kentucky KREF publicsearch CSV exports (ExportContributors, Export, and "
                    "ExportIndependentExpenditures) publish transaction-level rows grouped by "
                    "(committee, Election Date, Statement Type) without a cover-sheet cash-balance file. "
                    "Cash operating raised and spent totals are deterministically derived per statement; "
                    "loans/loan repayments (Contribution Mode=LOAN/LOAN_REPAYMENT), candidate debt "
                    "assumptions, and in-kind receipts/disbursements are tracked separately in "
                    "loans_cents, debts_cents, and inkind_cents outside cash operating totals, and "
                    "ending cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="KRS 121.180",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ky_kref_ie_deduplication",
                title="Independent Expenditure Support/Oppose Attribution & Non-Double-Counting",
                description=(
                    "Kentucky KREF publishes per-candidate Support/Oppose independent expenditure "
                    "disclosures via ExportIndependentExpenditures (schedule='ie_direct', populating "
                    "Targeted Independent Expenditures). For committees that also file periodic "
                    "disbursement statements containing rows flagged Is Independent Expenditure=True, "
                    "those periodic IE rows are preserved as EXPEND_IE_DUP (excluded from periodic "
                    "spent_cents) so independent expenditure spending is never double-counted."
                ),
                statutory_citation="KRS 121.150, KRS 121.180(12)",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ky_kref_privacy_and_jurisdiction",
                title="Street/Spouse Privacy Isolation, Exempt Candidates & Federal Exclusion",
                description=(
                    "Contributor street addresses (Address 1, Address 2) and officer street addresses "
                    "are isolated strictly in raw_street_address; KREF contributor spouse personal "
                    "fields (Spouse Name, Occupation, Employer) and officer phone numbers are discarded "
                    "and never indexed or displayed. Federal candidates file with the FEC, and "
                    "candidates filing KRS 121.180(1) $3,000 spending-exemption affidavits have "
                    "reduced periodic reporting requirements."
                ),
                statutory_citation="KRS 121.180(1)",
                applies_to="committees",
            ),
        ]

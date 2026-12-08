"""Oregon Secretary of State ORESTAR (`or_orestar`) StateAdapter implementation."""

from __future__ import annotations

import tempfile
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
from adapters.or_orestar.calendar import build_or_expected_filing_calendar
from adapters.or_orestar.client import OR_SEARCH_RESULTS_URL, OrOrestarHttpClient
from adapters.or_orestar.parser import (
    OR_SOURCE_SYSTEM,
    build_or_report_bundle,
    iter_or_orestar_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_or_date,
    parse_or_orestar_bulk_files,
    parse_or_recent_stubs,
)
from adapters.or_orestar.schemas import iter_xlsx_dicts, validate_or_xlsx_schema
from odp.config import get_settings


class OrOrestarAdapter(StateAdapter):
    """
    Pluggable StateAdapter for Oregon Secretary of State ORESTAR campaign finance exports
    (`gotoPublicTransactionSearchResults.do` + `XcelCNESearch` OOXML `.xlsx` parsed with
    pure stdlib `zipfile` + `xml.etree.ElementTree`, adaptive binary date-range splitting,
    and disk-cached completed chunks).
    """

    source_system = OR_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: OrOrestarHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        fast_lookback_days: int = 7,
    ) -> None:
        self._owns_client = client is None
        self.client = client or OrOrestarHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self.fast_lookback_days = fast_lookback_days
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_rows_by_fid: dict[str, list[dict[str, str]]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll Oregon ORESTAR transactions filed in the last 7 days."""
        dest = self.data_dir / self.source_system / str(self._last_cycle_year)
        chunk_paths = self.client.fetch_recent_filed_chunks(
            dest,
            days=self.fast_lookback_days,
        )
        rows: list[dict[str, str]] = []
        for xf in chunk_paths:
            rows.extend(iter_xlsx_dicts(xf))
        stubs, rows_by_fid = parse_or_recent_stubs(rows, cycle_year=self._last_cycle_year)
        self._recent_rows_by_fid = rows_by_fid
        return stubs[:limit]

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """Fetch transactions for one Oregon (Filer Id, Filed Date) batch."""
        cached_rows = self._recent_rows_by_fid.get(agency_filing_id)
        if cached_rows is not None:
            filer_id, filed_day = agency_filing_id.split(":", 1)
            return build_or_report_bundle(
                filer_id,
                filed_day,
                cached_rows,
                cycle_year=self._last_cycle_year,
                tier="fast",
            )

        if ":" not in agency_filing_id:
            return None
        filer_id, filed_day_str = agency_filing_id.split(":", 1)
        filed_d = parse_or_date(filed_day_str)
        if not filer_id.strip() or filed_d is None:
            return None

        with tempfile.TemporaryDirectory() as tmpdir:
            out_xlsx = Path(tmpdir) / f"{filer_id}_{filed_d.isoformat()}.xlsx"
            fetched = self.client.fetch_committee_day_xlsx(filer_id, filed_d, out_xlsx)
            if fetched is None or not fetched.exists():
                return None
            rows = list(iter_xlsx_dicts(fetched))
        if not rows:
            return None
        return build_or_report_bundle(
            filer_id.strip(),
            filed_d.isoformat(),
            rows,
            cycle_year=filed_d.year,
            tier="fast",
        )

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        spec = BulkArchiveSpec(
            archive_name=f"or_orestar_{cycle_year}_xlsx_chunks",
            url=(
                f"{OR_SEARCH_RESULTS_URL}?cneSearchButtonName=search"
                f"&cneSearchTranStartDate=01/01/{cycle_year}"
                f"&cneSearchTranEndDate=12/31/{cycle_year}"
            ),
            file_roles=["transactions", "ie_transactions"],
            expected_format="xlsx",
            cycle_year=cycle_year,
            remote_last_modified=fetched_at,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=fetched_at,
            archives=[spec],
            metadata={"base_url": self.client.base_url, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_or_cycle_chunks(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_or_xlsx_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_or_orestar_bulk_files(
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
        for chunk in iter_or_orestar_parsed_batches(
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
        return build_or_expected_filing_calendar(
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
                code="or_orestar_continuous_transaction_batches",
                title="Continuous Transaction Reporting & Transaction-Level Amendments (ORS 260.057)",
                description=(
                    "Oregon ORESTAR uses continuous electronic transaction reporting (7-day pre-election "
                    "and 30-day off-cycle deadlines) without periodic cover-sheet balance tables. "
                    "Transactions are grouped by (Filer Id, Filed Date) with global Tran Id deduplication "
                    "across adaptive date-range chunks; superseded Original/Deleted/Expired revisions "
                    "sharing an Original Id are neutralized as AMENDED_SUPERSEDED; loans, accounts "
                    "payable, agent subvendor expenditures, and balance adjustments are tracked outside "
                    "operating raised/spent totals; cash_on_hand is omitted rather than estimated."
                ),
                statutory_citation="ORS 260.057; ORS 260.083",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="or_orestar_federal_and_small_exemption",
                title="Federal FEC Committees & $3,500 Certificate-of-Limited-Activity Exemptions",
                description=(
                    "Oregon ORESTAR covers state, county, and municipal candidates, PACs, and petition "
                    "committees. Candidates and committees filing a Certificate of Limited Contributions "
                    "and Expenditures ($3,500 threshold, ORS 260.112) are exempt from itemized ORESTAR "
                    "reporting unless they cross the threshold. Federal candidates file with the FEC."
                ),
                statutory_citation="ORS 260.112",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="or_orestar_independent_expenditures",
                title="Independent Expenditures Attributed via ORESTAR Independent Flag",
                description=(
                    "Independent expenditures (ORS 260.044) are identified directly from ORESTAR's "
                    "official cneSearchIndependentInd=I index and classified under schedule='ie_misc' "
                    "so they populate Targeted Independent Expenditures while reconciling directly "
                    "to committee spending (or debts_cents for unpaid Accounts Payable)."
                ),
                statutory_citation="ORS 260.044",
                applies_to="notices",
            ),
        ]

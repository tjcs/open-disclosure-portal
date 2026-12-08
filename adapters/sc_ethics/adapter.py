"""South Carolina State Ethics Commission (`sc_ethics`) StateAdapter implementation."""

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
from adapters.sc_ethics.calendar import build_sc_expected_filing_calendar
from adapters.sc_ethics.client import (
    SC_ETHICS_API_BASE,
    ScEthicsHttpClient,
    is_submitted_detail,
)
from adapters.sc_ethics.parser import (
    SC_SOURCE_SYSTEM,
    build_sc_report_bundle_from_detail,
    iter_sc_ethics_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_sc_ethics_bulk_files,
    parse_sc_recent_stubs,
)
from adapters.sc_ethics.schemas import validate_sc_file_schema
from odp.config import get_settings


class ScEthicsAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the South Carolina State Ethics Commission (`sc_ethics`).

    Supports BOTH:
      - Fast Tier (`poll-fast`): polls newest `POST /Candidate/Report/Public/Campaign/Get/Reports`
        filings and hydrates full cover + itemized JSON via `GET /Ethics/Get/Public/Candidate/Report/Details/{id}`
      - Verified Tier: 100% full-cycle 2026 ingestion with persistent disk cache keyed by
        `(reportId, lastUpdated)` under `data/sc_ethics/{cycle_year}/cache/details/`, full
        chronological amendment chain recovery from `versions[]`, streaming `iter_parsed_batches()`,
        and exact cover-sheet reconciliation (`our_bug = 0`).
    """

    source_system = SC_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: ScEthicsHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or ScEthicsHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self.max_reports = max_reports
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_row_cache: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _cache_dir(self) -> Path:
        return self.data_dir / self.source_system / str(self._last_cycle_year) / "cache"

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll newest SC Ethics campaign filings sorted by `(lastUpdated, reportId)` DESC."""
        rows = self.client.fetch_recent_reports(
            cycle_year=self._last_cycle_year,
            limit=limit,
        )
        stubs = parse_sc_recent_stubs(rows, cycle_year=self._last_cycle_year)[:limit]
        self._recent_row_cache.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_row_cache[stub.agency_filing_id] = stub.raw_payload
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """
        Fetch full cover-sheet + itemized `ParsedReportBundle` for Fast Tier or prior-version backfill
        via `GET /Ethics/Get/Public/Candidate/Report/Details/{reportId}` (with persistent disk cache).
        """
        rid_str = agency_filing_id.strip()
        if not rid_str or not rid_str.isdigit():
            return None
        rid = int(rid_str)

        cached_row = self._recent_row_cache.get(rid_str)
        expected_last_updated = (
            str(cached_row.get("lastUpdated") or "") if cached_row is not None else None
        )
        detail = self.client.fetch_report_detail(
            rid,
            expected_last_updated=expected_last_updated,
            cache_dir=self._cache_dir(),
        )
        if detail is None or not is_submitted_detail(detail):
            return None

        index_row = cached_row or {
            "reportId": rid,
            "candidateName": detail.get("filerName") or "",
            "reportName": detail.get("reportType") or "",
            "electionType": detail.get("electionType") or "",
            "electionyear": str(self._last_cycle_year),
        }
        return build_sc_report_bundle_from_detail(
            report_id=rid,
            index_row=index_row,
            detail=detail,
            tier="fast" if cached_row is not None else "verified",
            is_tip_version=(cached_row is not None),
        )

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        latest_ts: datetime | None = None
        if not self.local_dir_override:
            try:
                latest_ts = self.client.fetch_latest_updated_timestamp(cycle_year)
            except Exception:
                latest_ts = None

        spec = BulkArchiveSpec(
            archive_name=f"sc_ethics_{cycle_year}_snapshot",
            url=f"{SC_ETHICS_API_BASE}/Candidate/Report/Public/Campaign/Get/Reports",
            file_roles=["reports_index", "report_details"],
            expected_format="jsonl",
            cycle_year=cycle_year,
            remote_last_modified=latest_ts,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_ts or fetched_at,
            archives=[spec],
            metadata={"api_base": SC_ETHICS_API_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_sc_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_sc_file_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_sc_ethics_bulk_files(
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
        for chunk in iter_sc_ethics_parsed_batches(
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
        return build_sc_expected_filing_calendar(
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
                code="sc_ethics_non_candidate_committees_legacy_portal",
                title="Non-Candidate Committees, PACs & Ballot Measure Committees Hosted on Separate Legacy Portal",
                description=(
                    "South Carolina's modern public filing API (ethicsfiling.sc.gov) publishes "
                    "state and local Candidate Campaign Disclosure Reports only. Non-candidate "
                    "committees (PACs, political parties, ballot measure committees, and "
                    "independent expenditure committees) file on the separate legacy WebForms "
                    "portal (apps.sc.gov/PublicReporting/IndividualCommittee/Committee.aspx) and "
                    "federal FEC committees are excluded."
                ),
                statutory_citation="S.C. Code Ann. § 8-13-1308; § 8-13-1340",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="sc_ethics_loans_separated_from_operating_totals",
                title="Loans & Loan Repayments Tracked Separately from Operating Totals",
                description=(
                    "Authoritative South Carolina overview totals include Cash Contributions, "
                    "In-Kind Contributions, Personal Contributions, Debt Setoff Funds, and "
                    "Account Credits in operating raised totals, and Expenditures, Returned "
                    "Contributions, and In-Kind Expenditures in operating spent totals. Commercial "
                    "and personal loans (and loan repayments/forgiveness) are preserved as "
                    "excluded schedule='loans' lines and reflected in loans_cents, debts_cents, "
                    "and Campaign Funds ending cash_on_hand_cents."
                ),
                statutory_citation="S.C. Code Ann. § 8-13-1308(F); § 8-13-1328",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="sc_ethics_unsubmitted_draft_amendments_excluded",
                title="Unsubmitted In-Progress Draft Amendments Excluded",
                description=(
                    "The SC Ethics versions[] array occasionally lists in-progress draft amendments "
                    "with blank submittedDate alongside submitted reports. Only submitted public "
                    "versions (non-empty overview.submittedDate) are ingested and linked into "
                    "chronological amendment chains."
                ),
                statutory_citation="S.C. Code Ann. § 8-13-1308",
                applies_to="amendments",
            ),
        ]

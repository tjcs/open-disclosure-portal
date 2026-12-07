"""Washington Public Disclosure Commission (WA PDC) StateAdapter implementation."""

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
from adapters.wa_pdc.calendar import build_wa_expected_filing_calendar
from adapters.wa_pdc.client import (
    WA_REPORTS_DS,
    WA_SOCRATA_BASE,
    WaPdcHttpClient,
)
from adapters.wa_pdc.parser import (
    WA_SOURCE_SYSTEM,
    build_wa_report_bundle_from_row,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_wa_pdc_bulk_files,
    parse_wa_recent_stub,
)
from adapters.wa_pdc.schemas import validate_wa_json_schema
from odp.config import get_settings


class WaPdcAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the Washington Public Disclosure Commission (WA PDC).

    Supports BOTH:
      - Fast Tier: polite Socrata SODA polling of 7qr9-q2c9 (updates within minutes of filing)
      - Verified Tier: full/sampled Socrata snapshot across 3h9x-7bvm, 7qr9-q2c9, kv7h-kjye,
        tijg-9zyp, and 67cp-h962 with fail-closed per-file JSON schema validation and exact
        cover-sheet reconciliation.
    """

    source_system = WA_SOURCE_SYSTEM
    parser_version = "3.0.0"
    mapping_version = "3.0.0"

    def __init__(
        self,
        *,
        client: WaPdcHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or WaPdcHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self.max_reports = max_reports
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_row_cache: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll recent C3/C4/C6 filings from data.wa.gov/resource/7qr9-q2c9.json."""
        rows = self.client.fetch_recent_reports(limit=limit)
        stubs: list[RecentFilingStub] = []
        self._recent_row_cache.clear()
        for row in rows:
            stub = parse_wa_recent_stub(row)
            if stub is not None:
                self._recent_row_cache[stub.agency_filing_id] = row
                stubs.append(stub)
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """
        Return rich cover-sheet bundle for Fast Tier (from O(1) cache populated by
        fetch_recent_index) or Verified Tier prior-version backfill via Socrata 7qr9-q2c9.
        """
        rno = agency_filing_id.strip()
        if not rno:
            return None

        cached = self._recent_row_cache.get(rno)
        if cached is not None:
            bundle, _ = build_wa_report_bundle_from_row(cached, tier="fast")
            return bundle

        rows = self.client.fetch_reports_by_numbers([rno])
        if not rows:
            return None
        bundle, q_reason = build_wa_report_bundle_from_row(rows[0], tier="verified")
        if q_reason:
            return None
        return bundle

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        latest_ts: datetime | None = None
        if not self.local_dir_override:
            try:
                latest_ts = self.client.fetch_latest_receipt_timestamp(cycle_year)
            except Exception:
                latest_ts = None

        spec = BulkArchiveSpec(
            archive_name=f"wa_pdc_{cycle_year}_socrata_snapshot",
            url=f"{WA_SOCRATA_BASE}/{WA_REPORTS_DS}.json?election_year={cycle_year}",
            file_roles=["committees", "reports", "contribs", "expend", "ies"],
            expected_format="json",
            cycle_year=cycle_year,
            remote_last_modified=latest_ts,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=latest_ts or fetched_at,
            archives=[spec],
            metadata={"socrata_base": WA_SOCRATA_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_wa_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_wa_json_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_wa_pdc_bulk_files(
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

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        return build_wa_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
        )

    def official_filing_url(self, agency_filing_id: str, is_misc: bool = False) -> str:
        return _official_filing_url(agency_filing_id, origin="C6" if is_misc else "C4")

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="wa_pdc_mini_reporting_and_out_of_state",
                title="Mini-Reporting Committees & Out-of-State C-5 Filers Excluded",
                description=(
                    "Washington candidates and committees choosing the Mini Reporting option "
                    "(raising/spending <= $7,000) are statutorily exempt from filing C-3 and C-4 "
                    "reports. Out-of-state committees filing C-5 reports and federal FEC committees "
                    "are tracked separately outside C-3/C-4/C-6 datasets."
                ),
                statutory_citation="RCW 42.17A.205; WAC 390-16-105",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="wa_pdc_c3_cash_receipts_and_debt_payments",
                title="C-4 Cash Receipts Itemized on C-3; Debt Payments & Superseded Lines Omitted in Socrata",
                description=(
                    "Washington PDC itemizes cash contributions on Form C-3 deposit notices (linked "
                    "to covering C-4 periodic reports via covered_by_report_id) while C-4 reports "
                    "itemize in-kind receipts (Schedule B.1) and expenditures. Socrata omits Schedule B "
                    "debt payment rows (D-PYMT) from tijg-9zyp to avoid double-counting debt, and omits "
                    "line items for superseded reports while preserving exact original cover totals."
                ),
                statutory_citation="RCW 42.17A.235-.240; data.wa.gov datasets 7qr9-q2c9, kv7h-kjye, tijg-9zyp",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="wa_pdc_c6_independent_expenditures",
                title="Form C-6 Independent Expenditures & Electioneering Communications",
                description=(
                    "Form C-6 reports (dataset 67cp-h962) disclose independent expenditures and "
                    "electioneering communications supporting or opposing identified candidates "
                    "and ballot measures. Identified-entity splits (C6.3) are stored as subitems "
                    "so expenditure totals are never double-counted."
                ),
                statutory_citation="RCW 42.17A.255-.305",
                applies_to="notices",
            ),
        ]

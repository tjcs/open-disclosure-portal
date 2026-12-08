"""North Dakota Secretary of State CFRS (`nd_sos`) StateAdapter implementation."""

from __future__ import annotations

import json
import re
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
from adapters.nd_sos.calendar import build_nd_expected_filing_calendar
from adapters.nd_sos.client import ND_PUBLIC_API_BASE, NdSosHttpClient
from adapters.nd_sos.parser import (
    ND_SOURCE_SYSTEM,
    _build_candidate_lookup,
    _committee_from_public_row,
    build_nd_report_bundle_from_item,
    iter_nd_sos_parsed_batches,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_nd_recent_stubs,
    parse_nd_sos_bulk_files,
)
from adapters.nd_sos.schemas import validate_nd_file_schema
from odp.config import get_settings

_FILING_VER_RE = re.compile(r"^(\d+)-v(\d+)$")


class NdSosAdapter(StateAdapter):
    """
    Pluggable StateAdapter for the North Dakota Secretary of State Campaign Finance
    Reporting System (`https://cfrs.sos.nd.gov`).

    Supports BOTH:
      - Fast Tier (`poll-fast`, every 30 min): 2-request poll of newest filed reports
        (`getAllFiledReportDataListForPublic`) + newest public transactions
        (`getAllPublicTransactionDataList`), surfacing new 48-hour notices, IE reports,
        and periodic filings immediately.
      - Verified Tier: full-cycle ingestion of all filed reports, multi-version amendment
        history chains (`getOrgFiledReportAmendHistory`), registered committees, all public
        Contributions / Expenditures / Independent Expenditures, and official bulk S3 CSVs
        for fail-closed schema validation and name enrichment.
    """

    source_system = ND_SOURCE_SYSTEM
    parser_version = "1.0.0"
    mapping_version = "1.0.0"

    def __init__(
        self,
        *,
        client: NdSosHttpClient | None = None,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_dir_override: Path | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or NdSosHttpClient(user_agent=user_agent)
        self.data_dir = data_dir or get_settings().data_dir
        self.local_dir_override = local_dir_override
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []
        self._recent_row_cache: dict[str, dict[str, Any]] = {}
        self._recent_tx_by_barcode: dict[str, list[dict[str, Any]]] = {}
        self._candidate_lookup_cache: dict[str, str] | None = None

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _load_cached_candidate_lookup(self) -> dict[str, str]:
        if self._candidate_lookup_cache is not None:
            return self._candidate_lookup_cache
        comm_path = self.data_dir / self.source_system / str(self._last_cycle_year) / "committees.json"
        if not comm_path.exists():
            return {}
        try:
            raw = json.loads(comm_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, list):
            return {}
        dtos = [d for row in raw if isinstance(row, dict) and (d := _committee_from_public_row(row))]
        self._candidate_lookup_cache = _build_candidate_lookup(dtos, raw)
        return self._candidate_lookup_cache

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """Fast Tier: poll newest ND CFRS filed reports + newest transactions in 2 polite calls."""
        page_size = max(50, min(500, limit))
        reports = self.client.fetch_filed_reports(
            page_size=page_size,
            max_pages=1,
            sort_column="filedDate",
            sort_direction="DESC",
        )[:limit]

        recent_txs: list[dict[str, Any]] = []
        try:
            recent_txs = self.client.fetch_recent_transactions(
                limit=2000,
                cycle_year=self._last_cycle_year,
            )
        except Exception:
            recent_txs = []

        stubs = parse_nd_recent_stubs(
            reports,
            recent_txs=recent_txs,
            cycle_year=self._last_cycle_year,
        )[:limit]

        self._recent_row_cache.clear()
        self._recent_tx_by_barcode.clear()
        for stub in stubs:
            if stub.raw_payload:
                self._recent_row_cache[stub.agency_filing_id] = stub.raw_payload
        for tx in recent_txs:
            bc = str(tx.get("documentBarCode") or "").strip()
            if bc:
                self._recent_tx_by_barcode.setdefault(bc, []).append(tx)
        return stubs

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """
        Return `ParsedReportBundle` for Fast Tier (zero extra network calls when warmed by
        `fetch_recent_index`) or cold historical version backfill via `getOrgFiledReportAmendHistory`.
        """
        clean_id = agency_filing_id.strip()
        if not clean_id:
            return None

        cand_lookup = self._load_cached_candidate_lookup()
        cached = self._recent_row_cache.get(clean_id)
        if cached is not None:
            bc = str(cached.get("documentBarCode") or "").strip()
            tx_rows = self._recent_tx_by_barcode.get(bc, []) if bc else []
            return build_nd_report_bundle_from_item(
                cached,
                tx_rows=tx_rows,
                candidate_lookup=cand_lookup,
                cycle_year=self._last_cycle_year,
                tier="fast",
            )

        # Cold backfill path (e.g. `1654-v1` requested by backfill_amendments)
        m = _FILING_VER_RE.match(clean_id)
        if not m:
            return None
        rid, target_ver = int(m.group(1)), int(m.group(2))
        try:
            history = self.client.fetch_amend_history(rid)
        except Exception:
            return None
        for item in history:
            if int(item.get("reportVersionID") or 0) == target_ver:
                return build_nd_report_bundle_from_item(
                    item,
                    tx_rows=[],
                    candidate_lookup=cand_lookup,
                    cycle_year=self._last_cycle_year,
                    tier="verified",
                )
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        latest_ts: datetime | None = None
        if not self.local_dir_override:
            try:
                latest_ts = self.client.fetch_latest_catalog_timestamp(cycle_year)
            except Exception:
                latest_ts = None

        spec = BulkArchiveSpec(
            archive_name=f"nd_sos_{cycle_year}_full_cycle",
            url=f"{ND_PUBLIC_API_BASE}/AccessReport/getAllFiledReportDataListForPublic",
            file_roles=[
                "filed_reports",
                "amend_history",
                "committees",
                "transactions",
                "contributions_csv",
                "expenditures_csv",
                "reporting_schedule_csv",
            ],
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
            metadata={"api_base": ND_PUBLIC_API_BASE, "cycle_year": cycle_year},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_nd_cycle_snapshot(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_dir_override=self.local_dir_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_nd_file_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_nd_sos_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
        )
        self._active_committee_ns_ids = [c.committee_ns_id for c in batch.committees if c.is_active]
        return batch

    def iter_parsed_batches(
        self,
        file_paths: dict[str, Path],
        batch_id: str,
        *,
        chunk_size: int = 300,
    ) -> Iterator[ParsedBatch]:
        active_ids: list[str] = []
        seen: set[str] = set()
        for chunk in iter_nd_sos_parsed_batches(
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
        return build_nd_expected_filing_calendar(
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
                code="nd_sos_schedule_derived_totals_and_balance_exemption",
                title="Schedule-Derived Period Totals & Statutory Balance Exemptions",
                description=(
                    "North Dakota SOS CFRS structured public APIs and S3 bulk CSV exports "
                    "publish itemized, lump-sum ($200 or less / $100 or less), in-kind, "
                    "reimbursement, and year-end categorical transactions without a structured "
                    "cash-balance table; legislative, judicial, multi-candidate, and district "
                    "committees are also exempt from reporting cash balances under North Dakota "
                    "law. Period raised_cents and spent_cents are derived from active transactions "
                    "(excluding transactionStatus='D' deleted amendment rows); beginning_balance "
                    "and cash_on_hand are omitted rather than estimated."
                ),
                statutory_citation="N.D.C.C. ch. 16.1-08.1",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="nd_sos_cumulative_ytd_and_superseded_versions",
                title="Cumulative YTD Reporting & Multi-Version Amendment History",
                description=(
                    "North Dakota Campaign Financial Statements cover cumulative year-to-date "
                    "periods (Pre-Primary Jan 1-Apr 30; Pre-General Jan 1-Sep 24). When a later "
                    "cumulative statement is filed, ND CFRS re-attaches YTD transactions to the "
                    "newer statement's documentBarCode so each transaction is counted once. "
                    "Historical superseded versions recovered via getOrgFiledReportAmendHistory "
                    "preserve full amendment lineage chains with superseded_lines_omitted_in_bulk_export."
                ),
                statutory_citation="N.D.C.C. §§ 16.1-08.1-02.1, 16.1-08.1-02.3",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="nd_sos_48hr_notices_ies_and_jurisdiction_scope",
                title="48-Hour Contribution Notices, Independent Expenditures & Federal/Local Scope",
                description=(
                    "48-hour Reports of Contributions (Form 204) are flagged as fast notices "
                    "(is_fast_notice=True) and linked via covered_by_report_id to covering "
                    "periodic statements. Independent Expenditure Reports (Form 202) populate "
                    "v_targeted_ies for both candidate-targeted and ballot-measure IEs. Federal "
                    "FEC committees and local jurisdictions filing outside ND SOS CFRS are excluded."
                ),
                statutory_citation="N.D.C.C. §§ 16.1-08.1-02.1, 16.1-08.1-03.7",
                applies_to="committees",
            ),
        ]

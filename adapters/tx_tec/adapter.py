"""Texas Ethics Commission (TEC) StateAdapter implementation."""

from __future__ import annotations

import csv
from collections import defaultdict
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
from adapters.tx_tec.calendar import build_tx_expected_filing_calendar
from adapters.tx_tec.client import DEFAULT_TX_TEC_ZIP_URL, TxTecHttpClient
from adapters.tx_tec.parser import (
    TX_SOURCE_SYSTEM,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_tx_tec_bulk_files,
)
from adapters.tx_tec.schemas import validate_tx_csv_schema
from odp.config import get_settings


class TxTecAdapter(StateAdapter):
    """Pluggable StateAdapter for the Texas Ethics Commission (TEC) campaign finance database."""

    source_system = TX_SOURCE_SYSTEM
    parser_version = "3.0.0"
    mapping_version = "3.0.0"

    def __init__(
        self,
        *,
        client: TxTecHttpClient | None = None,
        zip_url: str = DEFAULT_TX_TEC_ZIP_URL,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_zip_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or TxTecHttpClient(zip_url=zip_url, user_agent=user_agent)
        self.zip_url = zip_url
        self.data_dir = data_dir or get_settings().data_dir
        self.local_zip_override = local_zip_override
        self.max_reports = max_reports
        self._last_cycle_year: int = 2026
        self._active_committee_ns_ids: list[str] = []

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def fetch_recent_index(self, limit: int = 200) -> list[RecentFilingStub]:
        """
        TEC does not expose an unauthenticated public REST log API; all filings enter via
        the official nightly TEC_CF_CSV.zip Verified Tier export.
        """
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """TEC preserves superseded originals inline via infoOnlyFlag='Y' in cover.csv."""
        return None

    def fetch_bulk_manifest(self, cycle_year: int) -> BulkManifest:
        self._last_cycle_year = cycle_year
        fetched_at = datetime.now(timezone.utc)
        last_mod: datetime | None = None
        size_bytes: int | None = None
        if not self.local_zip_override:
            try:
                last_mod, size_bytes, _ = self.client.head_metadata(self.zip_url)
            except Exception:
                last_mod, size_bytes = None, None
        spec = BulkArchiveSpec(
            archive_name="TEC_CF_CSV.zip",
            url=self.zip_url,
            file_roles=[
                "filers",
                "cover",
                "cover_ss",
                "cover_t",
                "contribs",
                "expend",
                "cand",
                "loans",
                "debts",
            ],
            expected_format="zip",
            cycle_year=cycle_year,
            remote_last_modified=last_mod,
            remote_size_bytes=size_bytes,
        )
        return BulkManifest(
            source_system=self.source_system,
            cycle_year=cycle_year,
            fetched_at=fetched_at,
            source_data_through_at=last_mod or fetched_at,
            archives=[spec],
            metadata={"zip_url": self.zip_url},
        )

    def download_bulk_archive(self, archive: BulkArchiveSpec, dest_dir: Path) -> DownloadedArchive:
        return self.client.download_and_extract_tec_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            local_zip_override=self.local_zip_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_tx_csv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_tx_tec_bulk_files(
            file_paths,
            batch_id,
            parser_version=self.parser_version,
            mapping_version=self.mapping_version,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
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
        max_reports_per_chunk: int = 4000,
    ) -> Iterator[ParsedBatch]:
        """
        Stream full-cycle TX TEC filings in memory-bounded chunks while keeping every
        committee's amendment chain intact inside the same chunk.
        """
        cover_path = file_paths.get("cover")
        if cover_path is None or not cover_path.exists():
            yield self.parse_reports_and_lines(file_paths, batch_id)
            return

        target_year = str(self._last_cycle_year)
        groups_by_filer: dict[str, list[str]] = defaultdict(list)
        for role in ("cover", "cover_ss", "cover_t"):
            p = file_paths.get(role)
            if p is None or not p.exists():
                continue
            with p.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                for row in csv.DictReader(fh):
                    rd = (row.get("receivedDt") or row.get("filedDt") or "").strip()
                    if not rd.startswith(target_year):
                        continue
                    rid = (row.get("reportInfoIdent") or "").strip()
                    fid = (row.get("filerIdent") or "").strip()
                    if rid and fid:
                        groups_by_filer[fid].append(rid)

        chunks: list[set[str]] = []
        cur: set[str] = set()
        for fid in sorted(groups_by_filer.keys()):
            rids = groups_by_filer[fid]
            if cur and len(cur) + len(rids) > max_reports_per_chunk:
                chunks.append(cur)
                cur = set()
            cur.update(rids)
        if cur:
            chunks.append(cur)

        if not chunks:
            yield self.parse_reports_and_lines(file_paths, batch_id)
            return

        active_ids: set[str] = set()
        for idx, rids in enumerate(chunks):
            batch = parse_tx_tec_bulk_files(
                file_paths,
                batch_id,
                parser_version=self.parser_version,
                mapping_version=self.mapping_version,
                cycle_year=self._last_cycle_year,
                report_id_filter=rids,
                include_cycle_filers=(idx == 0),
            )
            for c in batch.committees:
                if c.is_active:
                    active_ids.add(c.committee_ns_id)
            yield batch

        self._active_committee_ns_ids = sorted(active_ids)

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        return build_tx_expected_filing_calendar(
            cycle_year,
            active_committee_ns_ids=self._active_committee_ns_ids,
        )

    def official_filing_url(self, agency_filing_id: str) -> str:
        return _official_filing_url(agency_filing_id)

    def official_committee_url(self, agency_filer_id: str) -> str:
        return _official_committee_url(agency_filer_id)

    def coverage_exclusions(self) -> list[CoverageExclusion]:
        return [
            CoverageExclusion(
                source_system=self.source_system,
                code="tx_tec_state_electronic_only",
                title="TEC Electronic Filers Only (Local & Paper Filings Excluded)",
                description=(
                    "TEC_CF_CSV.zip includes campaign finance reports filed electronically with "
                    "the Texas Ethics Commission. Municipal, county, and school-board candidates "
                    "filing locally, federal FEC committees, and exempt paper-only filers are "
                    "outside this bulk export."
                ),
                statutory_citation="Tex. Elec. Code Ch. 254",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="tx_tec_special_session_and_telegram_notices",
                title="Special Session & Daily Pre-Election Notices Without Cover Totals",
                description=(
                    "Special session (cover_ss/cont_ss) and daily pre-election telegram reports "
                    "(cover_t/cont_t/expn_t) do not carry cover-sheet totals in TEC exports and "
                    "are re-reported on the next periodic report. They are tagged as fast notices "
                    "and linked via covered_by_report_id without fuzzy row deduplication."
                ),
                statutory_citation="TEC CFS-ReadMe.txt (CoverSheet1Data / ContributionData)",
                applies_to="notices",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="tx_tec_legislative_moratorium_and_nonpolitical_schedules",
                title="Legislative Session Moratorium & Non-Political Schedules",
                description=(
                    "Texas law prohibits statewide officeholders and legislators from accepting "
                    "political contributions during the regular legislative session moratorium. "
                    "Non-political expenditures (Schedule I), investments (F3), loans (E/L), "
                    "and DCE beneficiary rows (cand.csv) are tagged excluded/subitems so "
                    "political expenditure totals are never double-counted."
                ),
                statutory_citation="Tex. Elec. Code s. 253.034; TEC CFS-Codes.txt",
                applies_to="reconciliation",
            ),
        ]

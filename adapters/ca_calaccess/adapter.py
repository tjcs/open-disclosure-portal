"""California Secretary of State CAL-ACCESS StateAdapter implementation."""

from __future__ import annotations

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
from adapters.ca_calaccess.calendar import build_ca_expected_filing_calendar
from adapters.ca_calaccess.client import DEFAULT_CA_CALACCESS_ZIP_URL, CaCalAccessHttpClient
from adapters.ca_calaccess.parser import (
    CA_SOURCE_SYSTEM,
    official_committee_url as _official_committee_url,
    official_filing_url as _official_filing_url,
    parse_ca_calaccess_bulk_files,
)
from adapters.ca_calaccess.schemas import validate_ca_tsv_schema
from odp.config import get_settings


class CaCalAccessAdapter(StateAdapter):
    """Pluggable StateAdapter for the California Secretary of State CAL-ACCESS database."""

    source_system = CA_SOURCE_SYSTEM
    parser_version = "3.0.0"
    mapping_version = "3.0.0"

    def __init__(
        self,
        *,
        client: CaCalAccessHttpClient | None = None,
        zip_url: str = DEFAULT_CA_CALACCESS_ZIP_URL,
        user_agent: str | None = None,
        data_dir: Path | None = None,
        local_zip_override: Path | None = None,
        max_reports: int | None = None,
    ) -> None:
        self._owns_client = client is None
        self.client = client or CaCalAccessHttpClient(zip_url=zip_url, user_agent=user_agent)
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
        California SOS does not expose an unauthenticated JSON recent-filings API; all filings
        enter via the official daily CAL-ACCESS `dbwebexport.zip` Verified Tier export.
        """
        return []

    def fetch_filing_detail(self, agency_filing_id: str) -> ParsedReportBundle | None:
        """CAL-ACCESS preserves every AMEND_ID (0, 1, 2...) inline inside the daily bulk export."""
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
            archive_name="dbwebexport.zip",
            url=self.zip_url,
            file_roles=["cvr", "smry", "rcpt", "expn", "s496", "s497", "loan", "debt", "cvr_so"],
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
        return self.client.download_and_extract_ca_archive(
            archive,
            dest_dir,
            source_system=self.source_system,
            cycle_year=self._last_cycle_year,
            max_reports=self.max_reports,
            local_zip_override=self.local_zip_override,
        )

    def validate_file_schema(self, file_role: str, file_path: Path) -> SchemaValidationResult:
        return validate_ca_tsv_schema(file_role, file_path)

    def parse_reports_and_lines(
        self, file_paths: dict[str, Path], batch_id: str
    ) -> ParsedBatch:
        batch = parse_ca_calaccess_bulk_files(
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
        max_filings_per_chunk: int = 3500,
        max_lines_per_chunk: int = 350000,
    ) -> Iterator[ParsedBatch]:
        """
        Stream full-cycle California CAL-ACCESS TSVs in memory-bounded chunks (keeping all
        AMEND_ID versions of each FILING_ID together) so multi-million-row cycles stay <600 MB RAM.
        """
        cvr_path = file_paths.get("cvr")
        if cvr_path is None or not cvr_path.exists():
            yield self.parse_reports_and_lines(file_paths, batch_id)
            return

        all_fids: list[str] = []
        seen_fids: set[str] = set()
        with cvr_path.open("rb") as fh:
            hdr = fh.readline().decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
            idx_fid = hdr.index("FILING_ID") if "FILING_ID" in hdr else 0
            idx_ft = hdr.index("FORM_TYPE") if "FORM_TYPE" in hdr else 3
            for raw in fh:
                parts = raw.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                if len(parts) <= max(idx_fid, idx_ft):
                    continue
                if parts[idx_ft].strip().upper() not in ("F460", "F496", "F497"):
                    continue
                fid = parts[idx_fid].strip()
                if fid and fid not in seen_fids:
                    seen_fids.add(fid)
                    all_fids.append(fid)
        all_fids.sort()

        # Fast 1-pass byte-prefix line count per FILING_ID across rcpt + expn
        line_counts: dict[str, int] = defaultdict(int)
        for role in ("rcpt", "expn", "s497"):
            p = file_paths.get(role)
            if p is None or not p.exists():
                continue
            with p.open("rb") as fh:
                fh.readline()
                for raw in fh:
                    tab = raw.find(b"\t")
                    if tab > 0:
                        fid = raw[:tab].decode("ascii", errors="ignore")
                        if fid in seen_fids:
                            line_counts[fid] += 1

        chunks: list[set[str]] = []
        cur_chunk: set[str] = set()
        cur_lines = 0
        for fid in all_fids:
            fcnt = line_counts.get(fid, 0)
            if cur_chunk and (
                len(cur_chunk) >= max_filings_per_chunk
                or cur_lines + fcnt > max_lines_per_chunk
            ):
                chunks.append(cur_chunk)
                cur_chunk = set()
                cur_lines = 0
            cur_chunk.add(fid)
            cur_lines += fcnt
        if cur_chunk:
            chunks.append(cur_chunk)

        active_ids: set[str] = set()
        for idx, chunk_fids in enumerate(chunks):
            batch = parse_ca_calaccess_bulk_files(
                file_paths,
                batch_id,
                parser_version=self.parser_version,
                mapping_version=self.mapping_version,
                cycle_year=self._last_cycle_year,
                filing_id_filter=chunk_fids,
                include_committees_so=(idx == 0),
            )
            for c in batch.committees:
                if c.is_active:
                    active_ids.add(c.committee_ns_id)
            yield batch

        self._active_committee_ns_ids = sorted(active_ids)

    def expected_filing_calendar(self, cycle_year: int) -> list[ExpectedFilingRule]:
        return build_ca_expected_filing_calendar(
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
                code="ca_calaccess_state_electronic_threshold",
                title="Statewide & Legislative Electronic Filers Only (Local Jurisdictions & Paper Filers Excluded)",
                description=(
                    "California SOS CAL-ACCESS covers state candidates, statewide ballot measure "
                    "committees, and state general-purpose PACs crossing the $25,000 electronic "
                    "filing threshold. Municipal/county candidates filing with local ethics agencies "
                    "(e.g., SF Ethics, LA Ethics, NetFile) and federal FEC committees are outside CAL-ACCESS."
                ),
                statutory_citation="Cal. Gov. Code s. 84605",
                applies_to="committees",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ca_calaccess_subitems_and_memo_entries",
                title="Schedule D/G Subitems & Memo Entries Excluded From Cover Totals",
                description=(
                    "Form 460 Schedule D (candidate/ballot support & opposition detail), Schedule G "
                    "(agent/subvendor payments), and MEMO_CODE='X' rows are subitems of Schedule E/A/C "
                    "and are excluded from cover sums to prevent double counting while preserving "
                    "Schedule D and Form 496 targeted independent expenditures."
                ),
                statutory_citation="FPPC Form 460 Instructions; CAL-ACCESS Data Dictionary",
                applies_to="reconciliation",
            ),
            CoverageExclusion(
                source_system=self.source_system,
                code="ca_calaccess_24hr_notices_coverage",
                title="Form 497 24-Hour Contribution Notices Linked via Notice Coverage Rule",
                description=(
                    "Form 497 late-contribution notices are re-reported on subsequent Form 460 periodic "
                    "statements. They are marked as fast notices and linked to covering Form 460 reports "
                    "via covered_by_report_id without fuzzy row deduplication."
                ),
                statutory_citation="Cal. Gov. Code s. 84203",
                applies_to="notices",
            ),
        ]

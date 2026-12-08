"""Polite Georgia PeachFile HTTP client with disk caching and bulk CSV streaming."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from adapters._ethics_portal.client import EthicsPortalHttpClient
from adapters._ethics_portal.version_tree import parse_ethics_datetime
from adapters.base import BulkArchiveSpec, DownloadedArchive

GA_PEACHFILE_API_BASE = "https://api-peachfile.ethics.ga.gov/api"
GA_PEACHFILE_PORTAL_URL = "https://peachfile.ethics.ga.gov/"

GA_DATASET_FILES: dict[str, str] = {
    "catalog": "filer_reports.json",
    "tcon": "GA_TCON.csv",
    "texp": "GA_TEXP.csv",
    "tinvt": "GA_TINVT.csv",
}


class GaPeachfileHttpClient(EthicsPortalHttpClient):
    """HTTP client for Georgia Ethics Commission PeachFile (`api-peachfile.ethics.ga.gov/api`)."""

    def __init__(
        self,
        *,
        base_url: str = GA_PEACHFILE_API_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 120.0,
        min_request_interval_seconds: float = 0.52,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            user_agent=user_agent,
            timeout_seconds=timeout_seconds,
            min_request_interval_seconds=min_request_interval_seconds,
            max_retries=max_retries,
            transport=transport,
        )

    def fetch_latest_extracted_at(self) -> datetime | None:
        """Query `GetDataDownloadDetails` for the newest `dataExtractedDate`."""
        items = self.fetch_data_download_details()
        latest: datetime | None = None
        for item in items:
            dt = parse_ethics_datetime(item.get("dataExtractedDate"))
            if dt and (latest is None or dt > latest):
                latest = dt
        return latest

    def fetch_recent_reports(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Fast Tier: poll newest `GetFilerReport` pages (100 items/page)."""
        max_pages = max(1, min(10, (limit + 99) // 100))
        items = self.paginate_catalog(
            "/PublicFiledReportAndDownload/GetFilerReport",
            page_size=100,
            max_pages=max_pages,
        )
        return items[:limit]

    def fetch_or_refresh_catalog(
        self,
        *,
        cache_path: Path,
        refresh_head_pages: int = 3,
    ) -> list[dict[str, Any]]:
        """
        Load full `GetFilerReport` catalog from disk cache and refresh the newest pages
        incrementally so cached Verified Tier runs stay under a few seconds.
        """
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    head = self.paginate_catalog(
                        "/PublicFiledReportAndDownload/GetFilerReport",
                        page_size=100,
                        max_pages=refresh_head_pages,
                    )
                    by_guid: dict[str, dict[str, Any]] = {}
                    for item in head + cached:
                        if isinstance(item, dict) and item.get("filerReportGuid"):
                            g = str(item["filerReportGuid"])
                            if g not in by_guid:
                                by_guid[g] = item
                    merged = list(by_guid.values())
                    if len(merged) != len(cached):
                        tmp = cache_path.with_suffix(".tmp")
                        tmp.write_text(json.dumps(merged, separators=(",", ":")), encoding="utf-8")
                        tmp.replace(cache_path)
                    return merged
            except ValueError:
                pass

        return self.paginate_catalog(
            "/PublicFiledReportAndDownload/GetFilerReport",
            page_size=100,
            cache_path=cache_path,
        )

    def download_ga_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download GA PeachFile `TCON`, `TEXP`, `TINVT` CSVs and cached `GetFilerReport` catalog.
        Supports `local_dir_override` / `GA_PEACHFILE_LOCAL_DIR` for deterministic offline tests.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("GA_PEACHFILE_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, default_fname in GA_DATASET_FILES.items():
                candidates = [
                    override_dir / default_fname,
                    override_dir / f"GA_{role.upper()}_{cycle_year}.csv",
                    override_dir / f"{role}.csv",
                    override_dir / f"{role}.json",
                    override_dir / "raw" / f"GA_{role.upper()}_{cycle_year}.csv",
                    override_dir / "cache" / "filer_reports_all.json",
                    override_dir / "cache" / default_fname,
                ]
                for p in candidates:
                    if p.exists():
                        extracted[role] = p
                        hasher.update(role.encode("utf-8"))
                        with p.open("rb") as fh:
                            while True:
                                chunk = fh.read(1048576)
                                if not chunk:
                                    break
                                hasher.update(chunk)
                                total_size += len(chunk)
                        break
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=override_dir,
                file_sha256=hasher.hexdigest(),
                size_bytes=total_size,
                deduplicated=True,
                extracted_files=extracted,
                remote_last_modified=archive.remote_last_modified,
            )

        raw_dir = dest_dir / "raw"
        cache_dir = dest_dir / "cache"
        raw_dir.mkdir(parents=True, exist_ok=True)
        cache_dir.mkdir(parents=True, exist_ok=True)

        extracted = {}
        hasher = hashlib.sha256()
        total_size = 0

        for code in ("TCON", "TEXP", "TINVT"):
            role = code.lower()
            csv_path = raw_dir / f"GA_{code}_{cycle_year}.csv"
            self.stream_bulk_csv(
                "/ExportPublicData/GetExportPublicDownloadData",
                payload={
                    "type": "CSV",
                    "transactionTypeCode": code,
                    "year": str(cycle_year),
                    "filingYear": str(cycle_year),
                },
                dest_path=csv_path,
            )
            extracted[role] = csv_path
            with csv_path.open("rb") as fh:
                while True:
                    chunk = fh.read(1048576)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    total_size += len(chunk)

        catalog_cache = cache_dir / "filer_reports_all.json"
        catalog_items = self.fetch_or_refresh_catalog(cache_path=catalog_cache)
        catalog_bytes = json.dumps(catalog_items, separators=(",", ":")).encode("utf-8")
        if not catalog_cache.exists():
            catalog_cache.write_bytes(catalog_bytes)
        extracted["catalog"] = catalog_cache
        hasher.update(catalog_bytes)
        total_size += len(catalog_bytes)

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=raw_dir,
            file_sha256=hasher.hexdigest(),
            size_bytes=total_size,
            deduplicated=False,
            extracted_files=extracted,
            remote_last_modified=archive.remote_last_modified,
        )

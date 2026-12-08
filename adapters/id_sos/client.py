"""Polite Idaho Secretary of State Sunshine HTTP client with disk caching and bulk CSV streaming."""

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

ID_SOS_API_BASE = "https://api-sunshine.voteidaho.gov/api"
ID_SOS_PORTAL_URL = "https://sunshine.voteidaho.gov/"

ID_DATASET_FILES: dict[str, str] = {
    "catalog": "public_filing_reports.json",
    "tcon": "ID_TCON.csv",
    "texp": "ID_TEXP.csv",
}


class IdSosHttpClient(EthicsPortalHttpClient):
    """HTTP client for Idaho Secretary of State Sunshine (`api-sunshine.voteidaho.gov/api`)."""

    def __init__(
        self,
        *,
        base_url: str = ID_SOS_API_BASE,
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
        """Fast Tier: poll newest `GetPublicFilingReports` page(s) sorted newest-first."""
        page_size = max(50, min(500, limit))
        max_pages = max(1, min(5, (limit + page_size - 1) // page_size))
        items = self.paginate_catalog(
            "/PublicFiledReportAndDownload/GetPublicFilingReports",
            page_size=page_size,
            max_pages=max_pages,
        )
        return items[:limit]

    def fetch_child_versions(
        self,
        *,
        filer_filing_calendar_guid: str,
        filer_registration_guid: str = "",
        filer_report_guid: str = "",
    ) -> list[dict[str, Any]]:
        """Query `GetPublicFilerProfileChildFilingDetails` for prior versions in an amendment chain."""
        body = self.post_json(
            "/PublicFilerDetails/GetPublicFilerProfileChildFilingDetails",
            {
                "filerFilingCalendarGuid": filer_filing_calendar_guid,
                "filerRegistrationGuid": filer_registration_guid,
                "filerReportGuid": filer_report_guid,
                "pageNumber": 1,
                "pageSize": 50,
            },
        )
        data = body.get("data")
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return [item for item in data["items"] if isinstance(item, dict)]
        return []

    def fetch_or_refresh_catalog(
        self,
        *,
        cache_path: Path,
        cycle_year: int = 2026,
        refresh_head_pages: int = 3,
    ) -> list[dict[str, Any]]:
        """
        Load `GetPublicFilingReports` catalog from disk cache and refresh newest pages
        incrementally, or paginate newest-first until crossing before `cycle_year-01-01`.
        """
        if cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, list) and cached:
                    head = self.paginate_catalog(
                        "/PublicFiledReportAndDownload/GetPublicFilingReports",
                        page_size=500,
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

        cutoff_ymd = f"{cycle_year}-01-01"
        items: list[dict[str, Any]] = []
        page = 1
        page_size = 500
        while True:
            body = self.post_json(
                "/PublicFiledReportAndDownload/GetPublicFilingReports",
                {"pageNumber": page, "pageSize": page_size},
            )
            data = body.get("data") if isinstance(body, dict) else None
            batch = data.get("items") if isinstance(data, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            dict_batch = [row for row in batch if isinstance(row, dict)]
            items.extend(dict_batch)

            first_sort = str(dict_batch[0].get("sortFiledDate") or "")[:10]
            total_items = data.get("totalItems") if isinstance(data, dict) else None
            if first_sort and len(first_sort) == 10 and first_sort < cutoff_ymd:
                # Entire page was filed strictly before cycle_year-01-01
                break
            if len(dict_batch) < page_size:
                break
            if isinstance(total_items, int) and total_items > 0 and len(items) >= total_items:
                break
            page += 1

        if items:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(items, separators=(",", ":")), encoding="utf-8")
            tmp.replace(cache_path)
        return items

    def download_id_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download Idaho SOS `TCON`, `TEXP` CSVs and cached `GetPublicFilingReports` catalog.
        Supports `local_dir_override` / `ID_SOS_LOCAL_DIR` for deterministic offline tests.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("ID_SOS_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, default_fname in ID_DATASET_FILES.items():
                candidates = [
                    override_dir / default_fname,
                    override_dir / f"ID_{role.upper()}_{cycle_year}.csv",
                    override_dir / f"{role}.csv",
                    override_dir / f"{role}.json",
                    override_dir / "raw" / f"ID_{role.upper()}_{cycle_year}.csv",
                    override_dir / "cache" / f"public_filing_reports_{cycle_year}.json",
                    override_dir / "cache" / "public_filing_reports_all.json",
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

        for code in ("TCON", "TEXP"):
            role = code.lower()
            csv_path = raw_dir / f"ID_{code}_{cycle_year}.csv"
            self.stream_bulk_csv(
                "/ExportData/GetExportPublicDownloadData",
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

        catalog_cache = cache_dir / f"public_filing_reports_{cycle_year}.json"
        catalog_items = self.fetch_or_refresh_catalog(
            cache_path=catalog_cache,
            cycle_year=cycle_year,
        )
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

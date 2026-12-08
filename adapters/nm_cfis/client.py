"""Polite streaming HTTP client for New Mexico SOS CFIS (`login.cfis.sos.state.nm.us`)."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

# Exclusively use login.cfis.sos.state.nm.us (legacy cfis.state.nm.us has an expired TLS cert)
NM_CFIS_BASE = "https://login.cfis.sos.state.nm.us"
NM_DATA_DOWNLOAD_BASE = f"{NM_CFIS_BASE}/api/DataDownload"
NM_CHECK_ENDPOINT = f"{NM_DATA_DOWNLOAD_BASE}/GetCheckDatadownload"
NM_CSV_DOWNLOAD_ENDPOINT = f"{NM_DATA_DOWNLOAD_BASE}/GetCSVDownloadReport"

NM_DATASET_FILES: dict[str, str] = {
    "contributions": "CON_{year}.csv",
    "expenditures": "EXP_{year}.csv",
}


class NmCfisHttpClient:
    """Polite, streaming HTTP client for NM SOS CFIS bulk CSV exports."""

    def __init__(
        self,
        *,
        base_url: str = NM_DATA_DOWNLOAD_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
        min_request_interval_seconds: float = 0.25,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=30.0),
            follow_redirects=True,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/csv, */*",
            },
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def fetch_download_catalog(self) -> list[dict[str, Any]]:
        """Query GetCheckDatadownload to verify available NM CFIS bulk CSV files."""
        url = f"{self.base_url}/GetCheckDatadownload"
        params = {
            "pageNumber": 1,
            "pageSize": 25,
            "sortDir": "desc",
            "sortedBy": "ElectionYear",
        }
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url, params=params, timeout=30.0)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (2**attempt))
                    continue
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, list) else []
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise RuntimeError(
                    "Failed to query NM CFIS GetCheckDatadownload endpoint "
                    "(verify whether NM's scheduled March 2027 ZiaFile migration altered endpoints): "
                    f"{exc}"
                ) from exc
        if last_exc:
            raise last_exc
        return []

    def stream_csv_to_file(
        self,
        *,
        cycle_year: int,
        transaction_type: str,
        file_name: str,
        dest_path: Path,
    ) -> tuple[str, int]:
        """Stream a NM CFIS CSV directly to disk in 64KB chunks; return (sha256, size_bytes)."""
        url = f"{self.base_url}/GetCSVDownloadReport"
        params = {
            "year": cycle_year,
            "transactionType": transaction_type,
            "reportFormat": "csv",
            "fileName": file_name,
        }
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            tmp_path = dest_path.with_suffix(".csv.part")
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream(
                    "GET",
                    url,
                    params=params,
                    headers={"Accept": "text/csv"},
                    timeout=httpx.Timeout(600.0, connect=30.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                tmp_path.replace(dest_path)
                return hasher.hexdigest(), size_bytes
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise RuntimeError(
                    f"Failed to download NM CFIS {file_name} from {url} "
                    "(verify whether NM's scheduled March 2027 ZiaFile migration altered endpoints): "
                    f"{exc}"
                ) from exc
        if last_exc:
            raise last_exc
        return "", 0

    def download_nm_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download CON_{year}.csv and EXP_{year}.csv (or load from local override directory)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("NM_CFIS_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, template in NM_DATASET_FILES.items():
                fname = template.format(year=cycle_year)
                p = override_dir / fname
                if p.exists():
                    extracted[role] = p
                    h = hashlib.sha256()
                    with p.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(65536), b""):
                            h.update(chunk)
                            total_size += len(chunk)
                    hasher.update(f"{role}:{h.hexdigest()}".encode("utf-8"))
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=override_dir,
                file_sha256=hasher.hexdigest(),
                size_bytes=total_size,
                deduplicated=True,
                extracted_files=extracted,
                remote_last_modified=archive.remote_last_modified or datetime.now(timezone.utc),
            )

        con_name = NM_DATASET_FILES["contributions"].format(year=cycle_year)
        exp_name = NM_DATASET_FILES["expenditures"].format(year=cycle_year)
        con_path = dest_dir / con_name
        exp_path = dest_dir / exp_name

        con_sha, con_size = self.stream_csv_to_file(
            cycle_year=cycle_year,
            transaction_type="CON",
            file_name=con_name,
            dest_path=con_path,
        )
        exp_sha, exp_size = self.stream_csv_to_file(
            cycle_year=cycle_year,
            transaction_type="EXP",
            file_name=exp_name,
            dest_path=exp_path,
        )

        combined_sha = hashlib.sha256(f"{con_sha}:{exp_sha}".encode("utf-8")).hexdigest()
        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=dest_dir,
            file_sha256=combined_sha,
            size_bytes=con_size + exp_size,
            deduplicated=False,
            extracted_files={"contributions": con_path, "expenditures": exp_path},
            remote_last_modified=archive.remote_last_modified or datetime.now(timezone.utc),
        )

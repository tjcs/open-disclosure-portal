"""Polite Socrata SODA streaming HTTP client for NY State Open Data (NYSBOE datasets)."""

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

NY_SOCRATA_BASE = "https://data.ny.gov/resource"
NY_FILERS_DS = "7x2g-h32p"       # NYSBOE Campaign Finance Filers
NY_DISCLOSURES_DS = "e9ss-239a"  # NYSBOE Campaign Finance Disclosure Reports

NY_DATASET_FILES: dict[str, str] = {
    "filers": "filers.csv",
    "disclosures": "disclosures.csv",
}


class NyNysboeHttpClient:
    """Polite, streaming Socrata SODA client for official NY State Open Data NYSBOE exports."""

    def __init__(
        self,
        *,
        base_url: str = NY_SOCRATA_BASE,
        user_agent: str | None = None,
        app_token: str | None = None,
        timeout_seconds: float = 120.0,
        min_request_interval_seconds: float = 0.1,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.app_token = app_token or os.environ.get("NY_OPEN_DATA_APP_TOKEN")
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if self.app_token:
            headers["X-App-Token"] = self.app_token

        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=True,
            headers=headers,
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def query_soda(self, dataset_id: str, params: dict[str, str | int]) -> list[dict[str, Any]]:
        url = f"{self.base_url}/{dataset_id}.json"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url, params=params)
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
                raise
        if last_exc:
            raise last_exc
        return []

    def stream_csv_to_file(
        self,
        dataset_id: str,
        dest_path: Path,
        *,
        params: dict[str, str | int],
    ) -> tuple[str, int]:
        """Stream a Socrata CSV endpoint directly to disk in 64KB chunks; return (sha256, size_bytes)."""
        url = f"{self.base_url}/{dataset_id}.csv"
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
                    timeout=httpx.Timeout(600.0, connect=20.0),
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
                raise
        if last_exc:
            raise last_exc
        return "", 0

    def fetch_dataset_updated_at(self, dataset_id: str = NY_DISCLOSURES_DS) -> datetime | None:
        """Read official Socrata rowsUpdatedAt metadata timestamp for source_data_through_at."""
        url = f"https://data.ny.gov/api/views/{dataset_id}.json"
        try:
            self._pace()
            resp = self._client.get(url, timeout=20.0)
            resp.raise_for_status()
            meta = resp.json()
            ts = meta.get("rowsUpdatedAt")
            if isinstance(ts, (int, float)) and ts > 0:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None
        return None

    def fetch_recent_disclosures(
        self,
        *,
        limit: int = 1000,
        cycle_year: int | None = 2026,
    ) -> list[dict[str, Any]]:
        """Fast Tier: fetch most recently updated NY disclosure transactions via :updated_at DESC."""
        params: dict[str, str | int] = {
            "$order": ":updated_at DESC, filing_trans_id DESC",
            "$limit": max(1, min(limit, 5000)),
        }
        if cycle_year is not None:
            params["$where"] = f"election_year='{cycle_year}'"
        return self.query_soda(NY_DISCLOSURES_DS, params)

    def fetch_report_transactions(
        self,
        *,
        filer_id: str,
        election_year: int,
        filing_abbrev: str,
        election_type: str | None = None,
        report_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch all e9ss-239a transaction rows belonging to one specific NY report."""
        clauses = [
            f"filer_id='{filer_id}'",
            f"election_year='{election_year}'",
            f"filing_abbrev='{filing_abbrev}'",
        ]
        if election_type:
            clauses.append(f"election_type='{election_type}'")
        if report_type:
            clauses.append(f"report_type='{report_type}'")
        return self.query_soda(
            NY_DISCLOSURES_DS,
            {
                "$where": " AND ".join(clauses),
                "$limit": 50000,
            },
        )

    def download_ny_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        max_reports: int | None = None,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Stream full-cycle (or optionally bounded) NY NYSBOE CSV snapshots directly to disk.

        Unordered Socrata CSV streams 1.32M+ 2026 rows in ~2.5 minutes at constant low RAM.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("NY_NYSBOE_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, fname in NY_DATASET_FILES.items():
                p = override_dir / fname
                if p.exists():
                    extracted[role] = p
                    raw = p.read_bytes()
                    hasher.update(role.encode("utf-8"))
                    hasher.update(raw)
                    total_size += len(raw)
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

        snapshot_dir = dest_dir / f"ny_nysboe_{cycle_year}_snapshot"
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        filers_path = snapshot_dir / NY_DATASET_FILES["filers"]
        disc_path = snapshot_dir / NY_DATASET_FILES["disclosures"]

        # 1. Stream active NY filers (7x2g-h32p; ~11.8k active + historical filers)
        f_sha, f_size = self.stream_csv_to_file(
            NY_FILERS_DS,
            filers_path,
            params={"$limit": 500000},
        )

        # 2. Stream full-cycle (default) or bounded disclosures (e9ss-239a)
        disc_params: dict[str, str | int] = {
            "$where": f"election_year='{cycle_year}'",
            "$limit": max(5000, max_reports * 40) if (max_reports and max_reports > 0) else 5000000,
        }
        d_sha, d_size = self.stream_csv_to_file(
            NY_DISCLOSURES_DS,
            disc_path,
            params=disc_params,
        )

        combined_sha = hashlib.sha256(f"{f_sha}:{d_sha}".encode("utf-8")).hexdigest()
        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=snapshot_dir,
            file_sha256=combined_sha,
            size_bytes=f_size + d_size,
            deduplicated=False,
            extracted_files={"filers": filers_path, "disclosures": disc_path},
            remote_last_modified=archive.remote_last_modified,
        )

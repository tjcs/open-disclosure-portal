"""Polite streaming HTTP client for Connecticut SEEC eCRIS bulk CSV exports."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

CT_SEEC_PORTAL_BASE = "https://seec.ct.gov/Portal/eCRIS"
CT_SEEC_EXPORT_BASE = "https://seec.ct.gov/ecrisreporting/Data/eCrisDownloads/exportdatafiles"

CT_DATASET_FILES: dict[str, str] = {
    "receipts_cand": "Receipts{year}ElectionYearCandidateExploratoryCommittees.csv",
    "disbursements_cand": "Disbursements{year}ElectionYearCandidateExploratoryCommittees.csv",
    "receipts_pac": "Receipts{year}CalendarYearPartyPACCommittees.csv",
    "disbursements_pac": "Disbursements{year}CalendarYearPartyPACCommittees.csv",
}


class CtSeecHttpClient:
    """Polite, streaming HTTP client for CT SEEC eCRIS bulk CSV files."""

    def __init__(
        self,
        *,
        base_url: str = CT_SEEC_EXPORT_BASE,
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
                "Accept": "text/csv, text/plain, */*",
            },
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    @staticmethod
    def _parse_http_dt(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            dt = parsedate_to_datetime(raw)
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    def probe_last_modified(self, cycle_year: int) -> datetime | None:
        """Issue a lightweight HEAD request on receipts_cand to read remote Last-Modified."""
        fname = CT_DATASET_FILES["receipts_cand"].format(year=cycle_year)
        url = f"{self.base_url}/{fname}"
        try:
            self._pace()
            resp = self._client.head(url, timeout=20.0)
            if resp.status_code < 400:
                return self._parse_http_dt(resp.headers.get("last-modified"))
        except Exception:
            return None
        return None

    def stream_csv_to_file(
        self,
        file_name: str,
        dest_path: Path,
    ) -> tuple[str, int, datetime | None]:
        """Stream one CT eCRIS CSV directly to disk in 64KB chunks; return (sha256, size_bytes, last_modified)."""
        url = f"{self.base_url}/{file_name}"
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
                    timeout=httpx.Timeout(600.0, connect=30.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    last_mod = self._parse_http_dt(resp.headers.get("last-modified"))
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                tmp_path.replace(dest_path)
                return hasher.hexdigest(), size_bytes, last_mod
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return "", 0, None

    def download_ct_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download all 4 CT eCRIS CSVs (or load from local override directory)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("CT_SEEC_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, template in CT_DATASET_FILES.items():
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

        extracted_paths: dict[str, Path] = {}
        sha_parts: list[str] = []
        total_size = 0
        latest_mod: datetime | None = archive.remote_last_modified

        for role, template in CT_DATASET_FILES.items():
            fname = template.format(year=cycle_year)
            fpath = dest_dir / fname
            sha, sz, last_mod = self.stream_csv_to_file(fname, fpath)
            extracted_paths[role] = fpath
            sha_parts.append(f"{role}:{sha}")
            total_size += sz
            if last_mod and (latest_mod is None or last_mod > latest_mod):
                latest_mod = last_mod

        combined_sha = hashlib.sha256("|".join(sha_parts).encode("utf-8")).hexdigest()
        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=dest_dir,
            file_sha256=combined_sha,
            size_bytes=total_size,
            deduplicated=False,
            extracted_files=extracted_paths,
            remote_last_modified=latest_mod or datetime.now(timezone.utc),
        )

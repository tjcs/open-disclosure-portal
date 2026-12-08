"""Polite HTTP client and Last-Modified/SHA-256 caching downloader for Louisiana Ethics CSVs."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

LA_ETHICS_BASE_URL = "https://www.ethics.la.gov/Pub/CampFinan/DataDownload"

# (file_role, subdir, filename_prefix)
LA_CSV_SPECS: tuple[tuple[str, str, str], ...] = (
    ("contributions", "ContributionReports", "Contributions"),
    ("expenditures", "ExpenditureReports", "Expenditures"),
    ("loans", "LoanReports", "Loans"),
)


def la_cycle_window(cycle_year: int) -> tuple[int, int]:
    """
    Map a target calendar year onto Louisiana's 4-year bulk download window.

    Louisiana Board of Ethics publishes 4-year CSV windows anchored on gubernatorial/presidential
    4-year blocks (e.g., 2020_to_2023, 2024_to_2027, 2028_to_2031).
    """
    start_year = 2024 + 4 * ((cycle_year - 2024) // 4)
    return start_year, start_year + 3


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_http_datetime(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


class LaEthicsHttpClient:
    """Polite downloader for Louisiana Board of Ethics static 4-year bulk CSVs with caching."""

    def __init__(
        self,
        *,
        base_url: str = LA_ETHICS_BASE_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or get_settings().user_agent
        client_kwargs: dict[str, object] = {
            "timeout": httpx.Timeout(timeout_seconds, connect=20.0),
            "follow_redirects": True,
            "verify": True,
            "headers": {"User-Agent": self.user_agent},
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)  # type: ignore[arg-type]

    def close(self) -> None:
        self._client.close()

    def csv_filename(self, prefix: str, cycle_year: int) -> str:
        start_yr, end_yr = la_cycle_window(cycle_year)
        return f"{prefix}_{start_yr}_to_{end_yr}.csv"

    def csv_url(self, subdir: str, prefix: str, cycle_year: int) -> str:
        fname = self.csv_filename(prefix, cycle_year)
        return f"{self.base_url}/{subdir}/{fname}"

    def head_metadata(self, url: str) -> tuple[datetime | None, int | None, str | None]:
        """Single polite HEAD request returning `(last_modified, content_length, etag)`."""
        try:
            resp = self._client.head(url)
            resp.raise_for_status()
        except httpx.HTTPError:
            return None, None, None
        last_mod = _parse_http_datetime(resp.headers.get("Last-Modified"))
        size_raw = resp.headers.get("Content-Length")
        size_bytes = int(size_raw) if size_raw and size_raw.isdigit() else None
        etag = resp.headers.get("ETag")
        return last_mod, size_bytes, etag

    def download_csv(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download (or reuse cached/local) Louisiana Ethics CSV with Last-Modified/ETag/SHA-256 verification."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        role = archive.file_roles[0] if archive.file_roles else "contributions"

        env_override = os.environ.get("LA_ETHICS_LOCAL_DIR", "").strip()
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        deduplicated = False
        remote_last_mod = archive.remote_last_modified
        local_csv = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"

        if override_dir is not None and override_dir.exists():
            override_csv = override_dir / archive.archive_name
            if override_csv.exists():
                return DownloadedArchive(
                    archive_name=archive.archive_name,
                    source_system=source_system,
                    local_path=override_csv,
                    file_sha256=_sha256_file(override_csv),
                    size_bytes=override_csv.stat().st_size,
                    deduplicated=True,
                    extracted_files={role: override_csv},
                    remote_last_modified=remote_last_mod,
                )

        cached_meta: dict[str, object] = {}
        if meta_path.exists():
            try:
                cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                cached_meta = {}

        need_download = not local_csv.exists() or local_csv.stat().st_size == 0
        if not need_download and remote_last_mod is not None:
            cached_lm_raw = str(cached_meta.get("last_modified") or "")
            cached_lm_iso = str(cached_meta.get("last_modified_utc") or "")
            parsed_cached_lm = _parse_http_datetime(cached_lm_raw) if cached_lm_raw else None
            if cached_lm_iso:
                if cached_lm_iso != remote_last_mod.isoformat():
                    need_download = True
            elif parsed_cached_lm is not None:
                if parsed_cached_lm != remote_last_mod:
                    need_download = True
            else:
                need_download = True

        if need_download:
            tmp_path = dest_dir / f".{archive.archive_name}.part"
            with self._client.stream("GET", archive.url) as resp:
                resp.raise_for_status()
                raw_lm = resp.headers.get("Last-Modified", "")
                remote_last_mod = _parse_http_datetime(raw_lm) or remote_last_mod
                etag = resp.headers.get("ETag", "")
                with tmp_path.open("wb") as out:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        if chunk:
                            out.write(chunk)
            tmp_path.replace(local_csv)
            file_sha = _sha256_file(local_csv)
            meta_path.write_text(
                json.dumps(
                    {
                        "last_modified": raw_lm,
                        "last_modified_utc": (
                            remote_last_mod.isoformat() if remote_last_mod else ""
                        ),
                        "etag": etag,
                        "size_bytes": local_csv.stat().st_size,
                        "sha256": file_sha,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        else:
            deduplicated = True
            file_sha = _sha256_file(local_csv)

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=local_csv,
            file_sha256=file_sha,
            size_bytes=local_csv.stat().st_size,
            deduplicated=deduplicated,
            extracted_files={role: local_csv},
            remote_last_modified=remote_last_mod,
        )

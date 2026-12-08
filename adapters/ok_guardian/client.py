"""Polite HTTP client and selective ZIP extractor for Oklahoma Ethics Commission (The Guardian) bulk downloads."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

OK_GUARDIAN_BASE_URL = "https://guardian.ok.gov/PublicSite/Docs/BulkDataDownloads"

OK_ARCHIVE_SPECS: tuple[tuple[str, str], ...] = (
    ("contributions", "ContributionLoanExtract.csv.zip"),
    ("expenditures", "ExpenditureExtract.csv.zip"),
)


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


class OkGuardianHttpClient:
    """Polite downloader for Oklahoma The Guardian zipped bulk CSVs with Last-Modified/SHA-256 caching."""

    def __init__(
        self,
        *,
        base_url: str = OK_GUARDIAN_BASE_URL,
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

    def archive_url(self, cycle_year: int, suffix: str) -> str:
        return f"{self.base_url}/{cycle_year}_{suffix}"

    def head_metadata(self, url: str) -> tuple[datetime | None, int | None, str | None]:
        """Single polite HEAD request returning (last_modified, content_length, etag)."""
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

    def download_and_extract_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download (or reuse cached/local) Oklahoma Guardian ZIP and extract its single CSV member."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        role = archive.file_roles[0] if archive.file_roles else "contributions"

        env_override = os.environ.get("OK_GUARDIAN_LOCAL_DIR", "").strip()
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        deduplicated = False
        remote_last_mod = archive.remote_last_modified
        local_zip = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"

        # Support local directory override containing either raw CSV (or extracted/) or .csv.zip
        if override_dir is not None and override_dir.exists():
            csv_name = archive.archive_name.removesuffix(".zip")
            for direct_csv in (
                override_dir / csv_name,
                override_dir / "extracted" / csv_name,
            ):
                if direct_csv.exists():
                    return DownloadedArchive(
                        archive_name=archive.archive_name,
                        source_system=source_system,
                        local_path=direct_csv,
                        file_sha256=_sha256_file(direct_csv),
                        size_bytes=direct_csv.stat().st_size,
                        deduplicated=True,
                        extracted_files={role: direct_csv},
                        remote_last_modified=remote_last_mod,
                    )
            override_zip = override_dir / archive.archive_name
            if override_zip.exists():
                local_zip = override_zip
                deduplicated = True

        if not deduplicated:
            cached_meta: dict[str, object] = {}
            if meta_path.exists():
                try:
                    cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    cached_meta = {}

            need_download = not local_zip.exists() or local_zip.stat().st_size == 0
            if not need_download and remote_last_mod is not None:
                if cached_meta.get("last_modified") != remote_last_mod.isoformat():
                    need_download = True

            if need_download:
                tmp_path = dest_dir / f".{archive.archive_name}.part"
                with self._client.stream("GET", archive.url) as resp:
                    resp.raise_for_status()
                    remote_last_mod = (
                        _parse_http_datetime(resp.headers.get("Last-Modified"))
                        or remote_last_mod
                    )
                    etag = resp.headers.get("ETag", "")
                    with tmp_path.open("wb") as out:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            if chunk:
                                out.write(chunk)
                tmp_path.replace(local_zip)
                meta_path.write_text(
                    json.dumps(
                        {
                            "last_modified": remote_last_mod.isoformat() if remote_last_mod else "",
                            "etag": etag,
                            "size_bytes": local_zip.stat().st_size,
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            else:
                deduplicated = True

        file_sha = _sha256_file(local_zip)
        size_bytes = local_zip.stat().st_size
        extract_dir = dest_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        extracted_files: dict[str, Path] = {}
        with zipfile.ZipFile(local_zip, "r") as zf:
            csv_members = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_members:
                raise ValueError(f"OK Guardian ZIP '{local_zip}' contains no .csv member")
            member_name = csv_members[0]
            target_path = extract_dir / Path(member_name).name
            if not target_path.exists() or not deduplicated:
                with zf.open(member_name, "r") as src, target_path.open("wb") as dst:
                    while True:
                        buf = src.read(1024 * 1024)
                        if not buf:
                            break
                        dst.write(buf)
            extracted_files[role] = target_path

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=local_zip,
            file_sha256=file_sha,
            size_bytes=size_bytes,
            deduplicated=deduplicated,
            extracted_files=extracted_files,
            remote_last_modified=remote_last_mod,
        )

"""Polite HTTP client and selective ZIP extractor for Pennsylvania DOS bulk archives."""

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

PA_DOS_BULK_BASE_URL = (
    "https://www.pa.gov/content/dam/copapwp-pagov/en/dos/resources/"
    "voting-and-elections/campaign-finance/campaign-finance-data"
)

PA_FILE_PREFIX_TO_ROLE: tuple[tuple[str, str], ...] = (
    ("filer_", "filer"),
    ("contrib_", "contrib"),
    ("expense_", "expense"),
    ("debt_", "debt"),
    ("receipt_", "receipt"),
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


class PaDosHttpClient:
    """Polite downloader for PA DOS `{cycle_year}.zip` bulk archives with SHA-256 caching."""

    def __init__(
        self,
        *,
        base_url: str = PA_DOS_BULK_BASE_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or get_settings().user_agent
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def archive_url(self, cycle_year: int) -> str:
        return f"{self.base_url}/{cycle_year}.zip"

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
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download (or reuse cached/local) PA DOS `{year}.zip` and extract its 5 .txt tables."""
        dest_dir.mkdir(parents=True, exist_ok=True)

        env_dir = os.environ.get("PA_DOS_LOCAL_DIR", "").strip()
        env_zip = os.environ.get("PA_DOS_LOCAL_ZIP", "").strip()
        override_dir = local_dir_override or (Path(env_dir) if env_dir else None)

        deduplicated = False
        remote_last_mod = archive.remote_last_modified
        local_zip = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"

        # Support local directory containing extracted .txt files or {year}.zip
        if override_dir is not None and override_dir.exists():
            direct_extracted: dict[str, Path] = {}
            for p in override_dir.iterdir():
                if not p.is_file():
                    continue
                lname = p.name.lower()
                for prefix, role in PA_FILE_PREFIX_TO_ROLE:
                    if lname.startswith(prefix) and lname.endswith(".txt"):
                        direct_extracted[role] = p
                        break
            if direct_extracted:
                hasher = hashlib.sha256()
                total_size = 0
                for role in sorted(direct_extracted):
                    fpath = direct_extracted[role]
                    hasher.update(role.encode("utf-8"))
                    hasher.update(_sha256_file(fpath).encode("utf-8"))
                    total_size += fpath.stat().st_size
                return DownloadedArchive(
                    archive_name=archive.archive_name,
                    source_system=source_system,
                    local_path=override_dir,
                    file_sha256=hasher.hexdigest(),
                    size_bytes=total_size,
                    deduplicated=True,
                    extracted_files=direct_extracted,
                    remote_last_modified=remote_last_mod,
                )
            override_zip = override_dir / archive.archive_name
            if override_zip.exists():
                local_zip = override_zip
                deduplicated = True
        elif env_zip and Path(env_zip).exists():
            local_zip = Path(env_zip)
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
        extract_dir = dest_dir / f"{local_zip.stem}_extracted_{cycle_year}"
        extract_dir.mkdir(parents=True, exist_ok=True)

        extracted_files: dict[str, Path] = {}
        with zipfile.ZipFile(local_zip, "r") as zf:
            for member_name in zf.namelist():
                base = Path(member_name).name
                lbase = base.lower()
                matched_role: str | None = None
                for prefix, role in PA_FILE_PREFIX_TO_ROLE:
                    if lbase.startswith(prefix) and lbase.endswith(".txt"):
                        matched_role = role
                        break
                if matched_role is None:
                    continue
                target_path = extract_dir / base
                if not target_path.exists() or not deduplicated:
                    with zf.open(member_name, "r") as src, target_path.open("wb") as dst:
                        while True:
                            buf = src.read(1024 * 1024)
                            if not buf:
                                break
                            dst.write(buf)
                extracted_files[matched_role] = target_path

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

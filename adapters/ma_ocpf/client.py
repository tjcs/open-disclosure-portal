"""Polite HTTP client for Massachusetts OCPF API and Azure Blob bulk downloads."""

from __future__ import annotations

import hashlib
import json
import os
import time
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

DEFAULT_MA_OCPF_API_BASE = "https://api.ocpf.us"
DEFAULT_MA_OCPF_BLOB_BASE = "https://ocpf2.blob.core.windows.net/downloads"
DEFAULT_MA_OCPF_USER_AGENT = (
    "OpenDisclosurePortal/3.0 (civic-disclosure-research; contact=disclosure@example.org)"
)


def resolve_user_agent(explicit_ua: str | None = None) -> str:
    """Resolve identifying User-Agent from explicit override, ODP_USER_AGENT, or default."""
    if explicit_ua and explicit_ua.strip():
        return explicit_ua.strip()
    env_ua = os.environ.get("ODP_USER_AGENT")
    if env_ua and env_ua.strip():
        return env_ua.strip()
    try:
        cfg_ua = get_settings().user_agent
        if cfg_ua and cfg_ua.strip():
            return cfg_ua.strip()
    except Exception:
        pass
    return DEFAULT_MA_OCPF_USER_AGENT


def parse_http_datetime(value: str | None) -> datetime | None:
    """Parse RFC 7231 HTTP-date (e.g., Last-Modified) into timezone-aware UTC datetime."""
    if not value or not value.strip():
        return None
    try:
        dt = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class MaOcpfHttpClient:
    """Rate-limited, retrying HTTP client with streaming ZIP download + SHA-256 verification."""

    RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

    def __init__(
        self,
        *,
        api_base_url: str = DEFAULT_MA_OCPF_API_BASE,
        blob_base_url: str = DEFAULT_MA_OCPF_BLOB_BASE,
        user_agent: str | None = None,
        min_delay_seconds: float = 0.15,
        timeout_seconds: float = 60.0,
        max_retries: int = 3,
        backoff_base_seconds: float = 0.5,
        client: httpx.Client | None = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.blob_base_url = blob_base_url.rstrip("/")
        self.user_agent = resolve_user_agent(user_agent)
        self.min_delay_seconds = max(0.0, float(min_delay_seconds))
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds))
        self._last_request_monotonic: float | None = None
        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=self.timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/plain, application/zip, */*",
            },
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "MaOcpfHttpClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _polite_wait(self) -> None:
        if self.min_delay_seconds <= 0.0:
            self._last_request_monotonic = time.monotonic()
            return
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            elapsed = now - self._last_request_monotonic
            if elapsed < self.min_delay_seconds:
                time.sleep(self.min_delay_seconds - elapsed)
        self._last_request_monotonic = time.monotonic()

    def _resolve_url(self, url_or_path: str) -> str:
        if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
            return url_or_path
        path = url_or_path if url_or_path.startswith("/") else f"/{url_or_path}"
        return f"{self.api_base_url}{path}"

    def _retry_sleep(self, attempt: int, response: httpx.Response | None = None) -> None:
        delay = self.backoff_base_seconds * (2**attempt)
        if response is not None:
            retry_after = response.headers.get("Retry-After")
            if retry_after and retry_after.strip().isdigit():
                delay = max(delay, float(retry_after.strip()))
        if delay > 0.0:
            time.sleep(delay)

    def request(
        self,
        method: str,
        url_or_path: str,
        *,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        url = self._resolve_url(url_or_path)
        headers = {"User-Agent": self.user_agent}
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self._polite_wait()
            try:
                resp = self._client.request(method, url, params=params, headers=headers)
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                self._retry_sleep(attempt)
                continue

            if allow_404 and resp.status_code == 404:
                return None

            if resp.status_code in self.RETRYABLE_STATUS_CODES:
                if attempt >= self.max_retries:
                    resp.raise_for_status()
                self._retry_sleep(attempt, resp)
                continue

            resp.raise_for_status()
            return resp

        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"Unexpected retry termination for {method} {url}")

    def get_json(
        self,
        url_or_path: str,
        *,
        params: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        resp = self.request("GET", url_or_path, params=params, allow_404=allow_404)
        if resp is None:
            return None
        return resp.json()

    def head_metadata(self, url: str) -> tuple[datetime | None, int | None]:
        """Fetch Last-Modified and Content-Length via HEAD without downloading payload."""
        resp = self.request("HEAD", url)
        assert resp is not None
        last_mod = parse_http_datetime(resp.headers.get("Last-Modified"))
        raw_len = resp.headers.get("Content-Length")
        size_bytes = int(raw_len) if raw_len and raw_len.strip().isdigit() else None
        return last_mod, size_bytes

    def download_bulk_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str = "ma_ocpf",
        member_role_map: dict[str, str] | None = None,
    ) -> DownloadedArchive:
        """Stream-download ZIP archive, compute SHA-256, deduplicate on hash, and extract files."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        local_path = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"
        part_path = dest_dir / f"{archive.archive_name}.part"
        extract_dir = dest_dir / f"{Path(archive.archive_name).stem}_extracted"

        role_map = {k.lower(): v for k, v in (member_role_map or {}).items()}

        cached_meta: dict[str, Any] | None = None
        if meta_path.exists():
            try:
                cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                cached_meta = None

        sha256_hex: str = ""
        size_bytes = 0
        remote_last_mod: datetime | None = archive.remote_last_modified

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._polite_wait()
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream(
                    "GET", archive.url, headers={"User-Agent": self.user_agent}
                ) as resp:
                    if resp.status_code in self.RETRYABLE_STATUS_CODES:
                        if attempt >= self.max_retries:
                            resp.raise_for_status()
                        self._retry_sleep(attempt, resp)
                        continue
                    resp.raise_for_status()
                    hdr_last_mod = parse_http_datetime(resp.headers.get("Last-Modified"))
                    if hdr_last_mod is not None:
                        remote_last_mod = hdr_last_mod
                    with part_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                sha256_hex = hasher.hexdigest()
                break
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if part_path.exists():
                    part_path.unlink(missing_ok=True)
                if attempt >= self.max_retries:
                    raise
                self._retry_sleep(attempt)
        else:
            if last_exc is not None:
                raise last_exc

        # Deduplicate if identical SHA-256 already cached and extracted files exist on disk
        if (
            cached_meta
            and cached_meta.get("file_sha256") == sha256_hex
            and local_path.exists()
            and isinstance(cached_meta.get("extracted_files"), dict)
        ):
            existing_extracted = {
                role: Path(p_str) for role, p_str in cached_meta["extracted_files"].items()
            }
            if existing_extracted and all(p.exists() for p in existing_extracted.values()):
                part_path.unlink(missing_ok=True)
                return DownloadedArchive(
                    archive_name=archive.archive_name,
                    source_system=source_system,
                    local_path=local_path,
                    file_sha256=sha256_hex,
                    size_bytes=size_bytes,
                    deduplicated=True,
                    extracted_files=existing_extracted,
                    remote_last_modified=remote_last_mod,
                )

        part_path.replace(local_path)
        extract_dir.mkdir(parents=True, exist_ok=True)

        extracted_files: dict[str, Path] = {}
        with zipfile.ZipFile(local_path, "r") as zf:
            for member in zf.namelist():
                base_name = Path(member).name
                if not base_name or member.endswith("/"):
                    continue
                role = role_map.get(base_name.lower())
                if role is None:
                    continue
                target_path = extract_dir / base_name
                with zf.open(member, "r") as src, target_path.open("wb") as dst:
                    while True:
                        buf = src.read(1024 * 256)
                        if not buf:
                            break
                        dst.write(buf)
                extracted_files[role] = target_path

        meta_payload = {
            "archive_name": archive.archive_name,
            "file_sha256": sha256_hex,
            "size_bytes": size_bytes,
            "remote_last_modified": remote_last_mod.isoformat() if remote_last_mod else None,
            "extracted_files": {role: str(p) for role, p in extracted_files.items()},
        }
        meta_path.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=local_path,
            file_sha256=sha256_hex,
            size_bytes=size_bytes,
            deduplicated=False,
            extracted_files=extracted_files,
            remote_last_modified=remote_last_mod,
        )

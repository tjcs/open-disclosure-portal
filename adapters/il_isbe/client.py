"""Polite streaming HTTP client for Illinois State Board of Elections (IL ISBE) bulk TSVs."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

IL_DOWNLOADS_BASE = "https://downloads.elections.il.gov"

IL_DATASET_FILES: dict[str, str] = {
    "committees": "Committees.txt",
    "candidates": "Candidates.txt",
    "cmte_cand_links": "CmteCandidateLinks.txt",
    "filed_docs": "FiledDocs.txt",
    "d2_totals": "D2Totals.txt",
    "investments": "Investments.txt",
    "receipts": "Receipts.txt",
    "expenditures": "Expenditures.txt",
}

_RANGE_THRESHOLD_BYTES = 5 * 1024 * 1024
_RANGE_CHUNK_BYTES = 2 * 1024 * 1024
_RANGE_WORKERS = 10


class IlIsbeHttpClient:
    """
    Polite streaming HTTP client for `https://downloads.elections.il.gov/<File>.txt`.

    Uses `Accept-Ranges: bytes` chunked range downloads for multi-hundred-MB files so
    transient Cloudflare/IIS stalls never lose progress, with SHA-256 verification and
    `ETag`/`Last-Modified` local deduplication.
    """

    def __init__(
        self,
        *,
        base_url: str = IL_DOWNLOADS_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 120.0,
        min_request_interval_seconds: float = 0.05,
        max_retries: int = 6,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0
        self._pace_lock = threading.Lock()
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=30.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=16, max_keepalive_connections=16),
            headers={
                "User-Agent": self.user_agent,
                "Accept-Encoding": "identity",
            },
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        with self._pace_lock:
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
            self._last_req_ts = time.monotonic()

    def head_metadata(
        self, filename: str
    ) -> tuple[datetime | None, int | None, str | None, bool]:
        """Return (last_modified, content_length, etag, accepts_ranges)."""
        url = f"{self.base_url}/{filename}"
        self._pace()
        resp = self._client.head(
            url,
            headers={"Accept-Encoding": "identity"},
            timeout=30.0,
        )
        resp.raise_for_status()
        last_mod: datetime | None = None
        if resp.headers.get("Last-Modified"):
            try:
                last_mod = parsedate_to_datetime(resp.headers["Last-Modified"])
                if last_mod.tzinfo is None:
                    last_mod = last_mod.replace(tzinfo=timezone.utc)
            except Exception:
                last_mod = None
        size_bytes: int | None = None
        if resp.headers.get("Content-Length"):
            try:
                size_bytes = int(resp.headers["Content-Length"])
            except ValueError:
                size_bytes = None
        etag = resp.headers.get("ETag")
        accepts_ranges = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
        return last_mod, size_bytes, etag, accepts_ranges

    def latest_remote_timestamp(self) -> datetime | None:
        latest: datetime | None = None
        for fname in ("FiledDocs.txt", "D2Totals.txt", "Receipts.txt"):
            try:
                lm, _, _, _ = self.head_metadata(fname)
                if lm and (latest is None or lm > latest):
                    latest = lm
            except Exception:
                continue
        return latest

    def _download_range_chunk(
        self,
        url: str,
        start: int,
        end: int,
    ) -> bytes:
        expected_len = end - start + 1
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(
                    url,
                    headers={
                        "Accept-Encoding": "identity",
                        "Range": f"bytes={start}-{end}",
                    },
                    timeout=httpx.Timeout(120.0, read=60.0, connect=20.0),
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(min(30.0, 2.0 * (2**attempt)))
                    continue
                resp.raise_for_status()
                data = resp.content
                if len(data) != expected_len:
                    raise httpx.TransportError(
                        f"Incomplete byte range {start}-{end}: got {len(data)} != {expected_len}"
                    )
                return data
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(min(30.0, 2.0 * (2**attempt)))
                    continue
                raise
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Failed range {start}-{end} for {url}")

    def _download_ranged_file(
        self,
        url: str,
        tmp_path: Path,
        total_size: int,
        *,
        cache_tag: str = "",
    ) -> str:
        state_path = tmp_path.with_name(f"{tmp_path.name}.state.json")
        ranges: list[tuple[int, int]] = []
        offset = 0
        while offset < total_size:
            end = min(offset + _RANGE_CHUNK_BYTES - 1, total_size - 1)
            ranges.append((offset, end))
            offset = end + 1

        done_indices: set[int] = set()
        if tmp_path.exists() and tmp_path.stat().st_size == total_size and state_path.exists():
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
                if st.get("tag") == cache_tag and st.get("total_size") == total_size:
                    done_indices = set(int(i) for i in st.get("done", []))
            except (ValueError, TypeError):
                done_indices = set()

        pending = [(idx, span) for idx, span in enumerate(ranges) if idx not in done_indices]
        write_lock = threading.Lock()
        mode = "r+b" if (done_indices and tmp_path.exists() and tmp_path.stat().st_size == total_size) else "wb"
        with tmp_path.open(mode) as fh:
            if mode == "wb":
                fh.truncate(total_size)
                done_indices.clear()

            completed_since_flush = 0

            def _fetch_and_write(item: tuple[int, tuple[int, int]]) -> None:
                nonlocal completed_since_flush
                idx, (s, e) = item
                chunk_bytes = self._download_range_chunk(url, s, e)
                with write_lock:
                    fh.seek(s)
                    fh.write(chunk_bytes)
                    done_indices.add(idx)
                    completed_since_flush += 1
                    if completed_since_flush >= 10:
                        state_path.write_text(
                            json.dumps(
                                {
                                    "tag": cache_tag,
                                    "total_size": total_size,
                                    "done": sorted(done_indices),
                                }
                            ),
                            encoding="utf-8",
                        )
                        completed_since_flush = 0

            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=_RANGE_WORKERS) as pool:
                    futures = [pool.submit(_fetch_and_write, item) for item in pending]
                    for fut in concurrent.futures.as_completed(futures):
                        fut.result()
            except Exception:
                state_path.write_text(
                    json.dumps(
                        {
                            "tag": cache_tag,
                            "total_size": total_size,
                            "done": sorted(done_indices),
                        }
                    ),
                    encoding="utf-8",
                )
                raise

        state_path.unlink(missing_ok=True)
        hasher = hashlib.sha256()
        with tmp_path.open("rb") as fh:
            while True:
                buf = fh.read(1024 * 1024)
                if not buf:
                    break
                hasher.update(buf)
        return hasher.hexdigest()

    def _stream_file(
        self,
        filename: str,
        dest_path: Path,
    ) -> tuple[str, int, bool]:
        """Download a single ISBE TSV if remote ETag/Last-Modified changed; return (sha256, size_bytes, deduplicated)."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path = dest_path.with_name(f"{dest_path.name}.meta.json")
        cached_meta: dict[str, Any] = {}
        if meta_path.exists():
            try:
                cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except ValueError:
                cached_meta = {}

        remote_mod: datetime | None = None
        remote_size: int | None = None
        remote_etag: str | None = None
        accepts_ranges = False
        try:
            remote_mod, remote_size, remote_etag, accepts_ranges = self.head_metadata(filename)
        except Exception:
            pass

        remote_mod_iso = remote_mod.isoformat() if remote_mod else None
        if dest_path.exists() and dest_path.stat().st_size > 0:
            etag_match = bool(remote_etag and cached_meta.get("etag") == remote_etag)
            mod_match = bool(remote_mod_iso and cached_meta.get("last_modified") == remote_mod_iso)
            size_match = remote_size is None or dest_path.stat().st_size == remote_size
            if (etag_match or mod_match) and size_match:
                return (
                    str(cached_meta.get("sha256") or ""),
                    dest_path.stat().st_size,
                    True,
                )

        url = f"{self.base_url}/{filename}"
        tmp_path = dest_path.with_name(f"{dest_path.name}.part")

        if accepts_ranges and remote_size is not None and remote_size > _RANGE_THRESHOLD_BYTES:
            tag = remote_etag or remote_mod_iso or str(remote_size)
            sha = self._download_ranged_file(url, tmp_path, remote_size, cache_tag=tag)
            tmp_path.replace(dest_path)
            meta_path.write_text(
                json.dumps(
                    {
                        "etag": remote_etag,
                        "last_modified": remote_mod_iso,
                        "size_bytes": remote_size,
                        "sha256": sha,
                    }
                ),
                encoding="utf-8",
            )
            return sha, remote_size, False

        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream(
                    "GET",
                    url,
                    headers={"Accept-Encoding": "gzip, deflate"},
                    timeout=httpx.Timeout(1800.0, read=300.0, connect=30.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                tmp_path.replace(dest_path)
                sha = hasher.hexdigest()
                meta_path.write_text(
                    json.dumps(
                        {
                            "etag": remote_etag,
                            "last_modified": remote_mod_iso,
                            "size_bytes": size_bytes,
                            "sha256": sha,
                        }
                    ),
                    encoding="utf-8",
                )
                return sha, size_bytes, False
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return "", 0, False

    def download_il_bulk_files(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download (or reuse local override) all 8 Illinois ISBE TSV files.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("IL_ISBE_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, fname in IL_DATASET_FILES.items():
                p = override_dir / fname
                if p.exists():
                    extracted[role] = p
                    st = p.stat()
                    total_size += st.st_size
                    hasher.update(f"{role}:{fname}:{st.st_size}:{int(st.st_mtime)}".encode("utf-8"))
                    with p.open("rb") as fh:
                        hasher.update(fh.read(65536))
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

        extracted_paths: dict[str, Path] = {}
        combined_hasher = hashlib.sha256()
        total_size = 0
        all_dedup = True

        for role, fname in IL_DATASET_FILES.items():
            fpath = dest_dir / fname
            sha, sz, dedup = self._stream_file(fname, fpath)
            extracted_paths[role] = fpath
            total_size += sz
            all_dedup = all_dedup and dedup
            combined_hasher.update(f"{role}:{sha}:{sz}".encode("utf-8"))

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=dest_dir,
            file_sha256=combined_hasher.hexdigest(),
            size_bytes=total_size,
            deduplicated=all_dedup,
            extracted_files=extracted_paths,
            remote_last_modified=archive.remote_last_modified,
        )

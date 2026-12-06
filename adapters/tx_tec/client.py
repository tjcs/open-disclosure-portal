"""Polite single-streaming HTTP client and selective ZIP extractor for Texas TEC."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

DEFAULT_TX_TEC_ZIP_URL = "https://prd.tecprd.ethicsefile.com/public/cf/public/TEC_CF_CSV.zip"

CORE_TEC_MEMBERS: dict[str, str] = {
    "filers.csv": "filers",
    "cover.csv": "cover",
    "cover_ss.csv": "cover_ss",
    "cover_t.csv": "cover_t",
    "cont_ss.csv": "cont_ss",
    "cont_t.csv": "cont_t",
    "expn_t.csv": "expn_t",
    "cand.csv": "cand",
    "loans.csv": "loans",
    "debts.csv": "debts",
}

_CONTRIB_SHARD_RE = re.compile(r"^contribs_(\d+)\.csv$", re.IGNORECASE)
_EXPEND_SHARD_RE = re.compile(r"^expend_(\d+)\.csv$", re.IGNORECASE)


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


def _shard_sample_years(zf: zipfile.ZipFile, member_name: str) -> set[int]:
    """Inspect initial receivedDt years in a TEC shard CSV."""
    try:
        with zf.open(member_name, "r") as raw:
            head_bytes = raw.read(65536)
            text = head_bytes.decode("utf-8", errors="replace")
            rows = list(csv.reader(io.StringIO(text)))
            if len(rows) < 2:
                return set()
            header = [c.strip() for c in rows[0]]
            if "receivedDt" not in header:
                return set()
            dt_idx = header.index("receivedDt")
            years: set[int] = set()
            for row in rows[1:50]:
                if len(row) > dt_idx:
                    yr = row[dt_idx].strip()[:4]
                    if yr.isdigit():
                        years.add(int(yr))
            return years
    except Exception:
        return set()


def _select_shards_for_cycle(
    zf: zipfile.ZipFile,
    sorted_shards: list[tuple[int, str]],
    cycle_year: int,
) -> list[str]:
    """
    Select all shards whose initial rows touch >= cycle_year - 1 PLUS the 1 immediately
    preceding boundary shard. TEC shards contribs/expend monotonically by item ID, so a shard
    starting in cycle_year - 2 (e.g. expend_12.csv starting in 2024) can span all the way into
    January of cycle_year.
    """
    if not sorted_shards:
        return []
    matched_indices: list[int] = []
    for idx, (_, member_name) in enumerate(sorted_shards):
        years = _shard_sample_years(zf, member_name)
        if any(y >= cycle_year - 1 for y in years):
            matched_indices.append(idx)
    if not matched_indices:
        return [n for _, n in sorted_shards[-2:]]
    start_idx = max(0, matched_indices[0] - 1)
    return [n for _, n in sorted_shards[start_idx:]]


class TxTecHttpClient:
    """Polite single-request downloader for TEC_CF_CSV.zip with ETag/SHA-256 disk caching."""

    def __init__(
        self,
        *,
        zip_url: str = DEFAULT_TX_TEC_ZIP_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
    ) -> None:
        self.zip_url = zip_url
        self.user_agent = user_agent or get_settings().user_agent
        self._client = httpx.Client(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def head_metadata(self, url: str) -> tuple[datetime | None, int | None, str | None]:
        """Single polite HEAD request returning (last_modified, content_length, etag)."""
        resp = self._client.head(url)
        resp.raise_for_status()
        last_mod = _parse_http_datetime(resp.headers.get("Last-Modified"))
        size_raw = resp.headers.get("Content-Length")
        size_bytes = int(size_raw) if size_raw and size_raw.isdigit() else None
        etag = resp.headers.get("ETag")
        return last_mod, size_bytes, etag

    def download_and_extract_tec_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_zip_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download TEC_CF_CSV.zip in ONE single streaming HTTP GET (or reuse cached/local ZIP)
        and extract core CSVs + only the contribs_## / expend_## shards relevant to cycle_year.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        local_zip = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"
        deduplicated = False
        remote_last_mod = archive.remote_last_modified

        env_override = os.environ.get("TX_TEC_LOCAL_ZIP", "").strip()
        override_path = local_zip_override or (Path(env_override) if env_override else None)

        if override_path and override_path.exists():
            local_zip = override_path
            deduplicated = True
        else:
            cached_meta: dict[str, str] = {}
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
            names = zf.namelist()
            name_lookup = {Path(n).name.lower(): n for n in names}

            # 1. Always extract core tables if present
            for member_lc, role in CORE_TEC_MEMBERS.items():
                actual_name = name_lookup.get(member_lc)
                if not actual_name:
                    continue
                target_path = extract_dir / Path(actual_name).name
                if not target_path.exists() or not deduplicated:
                    with zf.open(actual_name, "r") as src, target_path.open("wb") as dst:
                        while True:
                            buf = src.read(1024 * 1024)
                            if not buf:
                                break
                            dst.write(buf)
                extracted_files[role] = target_path

            # 2. Discover contribs_##.csv and expend_##.csv shards touching cycle_year
            contrib_shards: list[tuple[int, str]] = []
            expend_shards: list[tuple[int, str]] = []
            for n in names:
                base = Path(n).name
                m_c = _CONTRIB_SHARD_RE.match(base)
                if m_c:
                    contrib_shards.append((int(m_c.group(1)), n))
                    continue
                m_e = _EXPEND_SHARD_RE.match(base)
                if m_e:
                    expend_shards.append((int(m_e.group(1)), n))

            contrib_shards.sort(key=lambda item: item[0])
            expend_shards.sort(key=lambda item: item[0])

            selected_contribs = _select_shards_for_cycle(zf, contrib_shards, cycle_year)
            selected_expends = _select_shards_for_cycle(zf, expend_shards, cycle_year)

            for prefix, shard_list in (("contribs", selected_contribs), ("expend", selected_expends)):
                for actual_name in shard_list:
                    base = Path(actual_name).name
                    target_path = extract_dir / base
                    if not target_path.exists() or not deduplicated:
                        with zf.open(actual_name, "r") as src, target_path.open("wb") as dst:
                            while True:
                                buf = src.read(1024 * 1024)
                                if not buf:
                                    break
                                dst.write(buf)
                    extracted_files[f"{prefix}:{base}"] = target_path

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

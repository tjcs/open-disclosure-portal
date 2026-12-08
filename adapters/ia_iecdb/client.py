"""Polite streaming HTTP client for Iowa Data Hub (`data.iowa.gov`) IECDB datasets."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

IA_DATA_HUB_BASE = "https://data.iowa.gov"
IA_IECDB_PORTAL_URL = "https://webapp.iecdb.iowa.gov/PublicView/"

# role -> (data.iowa.gov dataset ID, local zip filename, date column for cycle filtering)
IA_DATASETS: dict[str, tuple[str, str, str]] = {
    "contributions": ("917", "contributions_917.zip", "contribution_received_date"),
    "expenditures": ("918", "expenditures_918.zip", "calendar_date"),
    "independent_expenditures": ("966", "ies_966.zip", "expenditure_date"),
}

_LAST_UPDATED_RE = re.compile(r'lastUpdated\\?":\\?"([^\\"]+)')


def ia_dataset_download_url(dataset_id: str) -> str:
    return f"{IA_DATA_HUB_BASE}/api/dataset-download?path=datasets%2F{dataset_id}%2Frows.csv"


def ia_dataset_catalog_url(dataset_id: str) -> str:
    return f"{IA_DATA_HUB_BASE}/catalog/dataset/{dataset_id}"


def _matches_cycle_year(raw_date: str, cycle_year: int) -> bool:
    s = raw_date.strip()
    if not s:
        return False
    yr_str = str(cycle_year)
    if s.startswith(yr_str) and (len(s) == 4 or s[4] in ("-", "/", "T", " ")):
        return True
    if "/" in s:
        parts = s.split("/")
        if len(parts) == 3 and parts[2][:4] == yr_str:
            return True
    return False


def _sha256_file(path: Path) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _extract_cycle_csv_from_zip(
    zip_path: Path,
    out_csv: Path,
    *,
    date_col: str,
    cycle_year: int,
) -> Path:
    """
    Stream all CSV parts inside a multi-part Iowa Data Hub ZIP and write a single merged CSV
    containing only rows matching `cycle_year` (bounded O(1) memory).
    """
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_csv.with_suffix(".csv.part")
    header_written = False
    date_idx = -1

    with zipfile.ZipFile(zip_path) as zf, tmp_path.open(
        "w", encoding="utf-8", newline=""
    ) as out_fh:
        writer = csv.writer(out_fh)
        csv_members = sorted(m for m in zf.namelist() if m.lower().endswith(".csv"))
        for member in csv_members:
            with zf.open(member) as raw_fh:
                text_fh = io.TextIOWrapper(
                    raw_fh, encoding="utf-8-sig", errors="replace", newline=""
                )
                reader = csv.reader(text_fh)
                try:
                    header = [c.strip() for c in next(reader)]
                except StopIteration:
                    continue
                if not header_written:
                    writer.writerow(header)
                    header_written = True
                    try:
                        date_idx = header.index(date_col)
                    except ValueError:
                        date_idx = -1
                for row in reader:
                    if date_idx >= 0 and date_idx < len(row):
                        if _matches_cycle_year(row[date_idx], cycle_year):
                            writer.writerow(row)
                    elif date_idx < 0:
                        writer.writerow(row)

    tmp_path.replace(out_csv)
    return out_csv


def _filter_plain_csv_for_cycle(
    src_csv: Path,
    out_csv: Path,
    *,
    date_col: str,
    cycle_year: int,
) -> Path:
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_csv.with_suffix(".csv.part")
    with src_csv.open("r", encoding="utf-8-sig", errors="replace", newline="") as in_fh, tmp_path.open(
        "w", encoding="utf-8", newline=""
    ) as out_fh:
        reader = csv.reader(in_fh)
        writer = csv.writer(out_fh)
        try:
            header = [c.strip() for c in next(reader)]
        except StopIteration:
            tmp_path.replace(out_csv)
            return out_csv
        writer.writerow(header)
        try:
            date_idx = header.index(date_col)
        except ValueError:
            date_idx = -1
        for row in reader:
            if date_idx >= 0 and date_idx < len(row):
                if _matches_cycle_year(row[date_idx], cycle_year):
                    writer.writerow(row)
            elif date_idx < 0:
                writer.writerow(row)
    tmp_path.replace(out_csv)
    return out_csv


class IaIecdbHttpClient:
    """Polite, TLS-verified streaming HTTP client for official Iowa Data Hub IECDB datasets."""

    def __init__(
        self,
        *,
        base_url: str = IA_DATA_HUB_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
        min_request_interval_seconds: float = 0.5,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        if self._last_req_ts > 0:
            elapsed = time.monotonic() - self._last_req_ts
            if elapsed < self.min_interval:
                time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def fetch_dataset_last_updated(self, dataset_id: str) -> datetime | None:
        """Read `lastUpdated` timestamp from the public Iowa Data Hub dataset catalog page."""
        url = f"{self.base_url}/catalog/dataset/{dataset_id}"
        try:
            self._pace()
            resp = self._client.get(url, timeout=30.0)
            if resp.status_code != 200:
                return None
            match = _LAST_UPDATED_RE.search(resp.text)
            if not match:
                return None
            raw_ts = match.group(1)
            dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (httpx.HTTPError, ValueError):
            return None

    def _stream_download(self, url: str, dest_path: Path) -> tuple[str, int]:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream("GET", url) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(65536):
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                tmp_path.replace(dest_path)
                return hasher.hexdigest(), size_bytes
            except httpx.HTTPError as exc:
                last_exc = exc
                if tmp_path.exists():
                    tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Failed to download Iowa dataset from {url}")

    def download_and_extract_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download (or reuse local override) an Iowa Data Hub dataset ZIP/CSV, compute SHA-256,
        and extract a cycle-filtered CSV under `dest_dir`.
        """
        role = archive.file_roles[0] if archive.file_roles else "contributions"
        _, zip_name, date_col = IA_DATASETS[role]
        dest_dir.mkdir(parents=True, exist_ok=True)
        out_csv = dest_dir / f"{role}_{cycle_year}.csv"

        if local_dir_override is not None:
            # 1. Direct pre-filtered or fixture CSV in local_dir_override
            for candidate in (
                local_dir_override / f"{role}_{cycle_year}.csv",
                local_dir_override / f"{role}.csv",
            ):
                if candidate.exists():
                    sha, sz = _sha256_file(candidate)
                    return DownloadedArchive(
                        archive_name=archive.archive_name,
                        source_system=source_system,
                        local_path=candidate,
                        file_sha256=sha,
                        size_bytes=sz,
                        deduplicated=True,
                        extracted_files={role: candidate},
                        remote_last_modified=archive.remote_last_modified,
                    )
            # 2. Local raw ZIP in local_dir_override or local_dir_override / "raw"
            for candidate_zip in (
                local_dir_override / zip_name,
                local_dir_override / "raw" / zip_name,
            ):
                if candidate_zip.exists():
                    sha, sz = _sha256_file(candidate_zip)
                    _extract_cycle_csv_from_zip(
                        candidate_zip, out_csv, date_col=date_col, cycle_year=cycle_year
                    )
                    return DownloadedArchive(
                        archive_name=archive.archive_name,
                        source_system=source_system,
                        local_path=candidate_zip,
                        file_sha256=sha,
                        size_bytes=sz,
                        deduplicated=True,
                        extracted_files={role: out_csv},
                        remote_last_modified=archive.remote_last_modified,
                    )
            raise FileNotFoundError(
                f"Local override {local_dir_override} missing {role}.csv or {zip_name}"
            )

        raw_path = dest_dir / "raw" / zip_name
        sha_path = dest_dir / "raw" / f"{zip_name}.sha256"
        prior_sha = sha_path.read_text(encoding="utf-8").strip() if sha_path.exists() else ""

        sha, sz = self._stream_download(archive.url, raw_path)
        deduplicated = bool(prior_sha and prior_sha == sha and out_csv.exists())
        sha_path.write_text(sha, encoding="utf-8")

        if not deduplicated:
            if zipfile.is_zipfile(raw_path):
                _extract_cycle_csv_from_zip(
                    raw_path, out_csv, date_col=date_col, cycle_year=cycle_year
                )
            else:
                _filter_plain_csv_for_cycle(
                    raw_path, out_csv, date_col=date_col, cycle_year=cycle_year
                )

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=raw_path,
            file_sha256=sha,
            size_bytes=sz,
            deduplicated=deduplicated,
            extracted_files={role: out_csv},
            remote_last_modified=archive.remote_last_modified,
        )

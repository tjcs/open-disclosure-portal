"""Polite, robots.txt-compliant HTTP client for Wisconsin CFIS (`campaignfinance.wi.gov`).

Strictly obeys `robots.txt`:
  - Enforces >= 10.5s Crawl-delay between ALL live HTTP requests to `campaignfinance.wi.gov`
  - NEVER requests disallowed paths (`/browse-data/report/`, `/registrant-dashboard`, `/admin`, `/staff-admin`)
  - Sends an honest identifying `User-Agent` from `get_settings().user_agent`
"""

from __future__ import annotations

import calendar as py_calendar
import csv
import hashlib
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

WI_PORTAL_BASE = "https://campaignfinance.wi.gov"
WI_DOWNLOAD_COMMITTEES_URL = f"{WI_PORTAL_BASE}/api/data-download/committees"
WI_DOWNLOAD_REPORTS_URL = f"{WI_PORTAL_BASE}/api/data-download/reports"
WI_DOWNLOAD_TRANSACTIONS_URL = f"{WI_PORTAL_BASE}/api/data-download/transactions"
WI_TRPC_GET_REPORTS_URL = f"{WI_PORTAL_BASE}/api/trpc/publicFrontendApi.getReports"

# robots.txt sets `Crawl-delay: 10`; enforce >= 10.5s strictly!
WI_MIN_CRAWL_DELAY_SECONDS = 10.5
# `/api/data-download/transactions` caps single responses at 100,000 rows; adaptively split at 99,990!
WI_TX_CAP_THRESHOLD = 99_990
# Re-fetch cached date chunks ending within the last 21 days to capture newly filed amendments
WI_RECENT_WINDOW_DAYS = 21

_DISALLOWED_PREFIXES = (
    "/browse-data/report/",
    "/registrant-dashboard",
    "/admin",
    "/staff-admin",
)


def _assert_robots_allowed(url: str) -> None:
    """Fail-closed guard ensuring no disallowed robots.txt path is ever requested."""
    low = url.lower()
    for prefix in _DISALLOWED_PREFIXES:
        if prefix in low:
            raise ValueError(f"Refusing robots.txt disallowed path '{prefix}' in URL: {url}")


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


def _count_csv_rows(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        try:
            next(reader)
        except StopIteration:
            return 0
        return sum(1 for _ in reader)


def _initial_cycle_windows(cycle_year: int) -> list[tuple[date, date]]:
    """
    Build calendar-year windows tuned for Wisconsin CFIS's 100k-row export cap:
    full months for low-volume months and half-months for June/Sept/Oct/Nov election peaks.
    """
    windows: list[tuple[date, date]] = []
    peak_months = {6, 8, 9, 10, 11}
    for month in range(1, 13):
        last_day = py_calendar.monthrange(cycle_year, month)[1]
        if month in peak_months:
            windows.append((date(cycle_year, month, 1), date(cycle_year, month, 15)))
            windows.append((date(cycle_year, month, 16), date(cycle_year, month, last_day)))
        else:
            windows.append((date(cycle_year, month, 1), date(cycle_year, month, last_day)))
    return windows


class WiEthicsHttpClient:
    """
    Polite, robots.txt-compliant HTTP client for `campaignfinance.wi.gov`.
    Enforces `>= 10.5s` Crawl-delay pacing between live HTTP requests.
    """

    def __init__(
        self,
        *,
        base_url: str = WI_PORTAL_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 240.0,
        min_request_interval_seconds: float = WI_MIN_CRAWL_DELAY_SECONDS,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        # Never allow live Crawl-delay below 10.5s on campaignfinance.wi.gov
        if "campaignfinance.wi.gov" in self.base_url.lower():
            self.min_interval = max(min_request_interval_seconds, WI_MIN_CRAWL_DELAY_SECONDS)
        else:
            self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=30.0),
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

    def fetch_recent_reports_trpc(self, limit: int = 100) -> list[dict[str, Any]]:
        """
        Single-request Fast Tier poll via `publicFrontendApi.getReports` (1 HTTP request total,
        strictly honoring robots.txt Crawl-delay: 10).
        """
        url = f"{self.base_url}/api/trpc/publicFrontendApi.getReports"
        _assert_robots_allowed(url)
        take = max(1, min(int(limit), 200))
        payload = json.dumps({"json": {"take": take}})
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url, params={"input": payload}, timeout=60.0)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(max(self.min_interval, 12.0) * (attempt + 1))
                    continue
                resp.raise_for_status()
                body = resp.json()
                results = body.get("result", {}).get("data", {}).get("json", {}).get("results", [])
                return results if isinstance(results, list) else []
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(max(self.min_interval, 12.0))
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

    def _stream_csv_to_file(self, url: str, dest_path: Path) -> tuple[str, int]:
        _assert_robots_allowed(url)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            tmp_path = dest_path.with_suffix(".csv.part")
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream("GET", url) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(max(self.min_interval, 12.0) * (attempt + 1))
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
                    time.sleep(max(self.min_interval, 12.0))
                    continue
                raise
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Failed to download Wisconsin CSV from {url}")

    def _fetch_tx_window(
        self,
        d_start: date,
        d_end: date,
        chunks_dir: Path,
        *,
        today: date,
    ) -> list[Path]:
        """Download one `[d_start, d_end]` transaction chunk, splitting recursively if >= 99,990 rows."""
        fname = f"tx_{d_start.isoformat()}_{d_end.isoformat()}.csv"
        dest = chunks_dir / fname
        done_marker = chunks_dir / f"{fname}.done"

        # Historical completed chunks (> 21 days old) can be safely reused from disk cache
        is_historical = (today - d_end).days > WI_RECENT_WINDOW_DAYS
        if is_historical and done_marker.exists() and dest.exists():
            rc = _count_csv_rows(dest)
            if rc < WI_TX_CAP_THRESHOLD or d_start >= d_end:
                return [dest]

        qp = json.dumps({"dateFrom": d_start.isoformat(), "dateTo": d_end.isoformat()})
        url = f"{self.base_url}/api/data-download/transactions?queryParams={quote(qp)}"
        self._stream_csv_to_file(url, dest)
        rc = _count_csv_rows(dest)

        if rc >= WI_TX_CAP_THRESHOLD and d_start < d_end:
            dest.unlink(missing_ok=True)
            mid = d_start + timedelta(days=(d_end - d_start).days // 2)
            left = self._fetch_tx_window(d_start, mid, chunks_dir, today=today)
            right = self._fetch_tx_window(mid + timedelta(days=1), d_end, chunks_dir, today=today)
            return left + right

        done_marker.write_text(f"{rc}\n", encoding="utf-8")
        return [dest]

    def download_wi_bulk_asset(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download (or reuse `local_dir_override`) a Wisconsin Ethics bulk CSV asset:
          - `committees`: `/api/data-download/committees`
          - `reports`: `/api/data-download/reports`
          - `transactions`: adaptive <100k-row date-chunked `/api/data-download/transactions`
        """
        role = archive.file_roles[0] if archive.file_roles else "committees"
        dest_dir.mkdir(parents=True, exist_ok=True)

        if local_dir_override is not None:
            if role == "transactions":
                # Accept either a chunks/ directory OR a single transactions.csv file
                for cand_dir in (
                    local_dir_override / "chunks",
                    local_dir_override / "transactions",
                ):
                    if cand_dir.is_dir() and any(cand_dir.glob("*.csv")):
                        hasher = hashlib.sha256()
                        total_sz = 0
                        for p in sorted(cand_dir.glob("*.csv")):
                            sha_p, sz_p = _sha256_file(p)
                            hasher.update(sha_p.encode("utf-8"))
                            total_sz += sz_p
                        return DownloadedArchive(
                            archive_name=archive.archive_name,
                            source_system=source_system,
                            local_path=cand_dir,
                            file_sha256=hasher.hexdigest(),
                            size_bytes=total_sz,
                            deduplicated=True,
                            extracted_files={role: cand_dir},
                            remote_last_modified=archive.remote_last_modified,
                        )
                for cand_file in (
                    local_dir_override / "transactions.csv",
                    local_dir_override / f"transactions_{cycle_year}.csv",
                    local_dir_override / "raw" / f"transactions_{cycle_year}.csv",
                    local_dir_override / "raw" / "transactions.csv",
                ):
                    if cand_file.is_file():
                        sha, sz = _sha256_file(cand_file)
                        return DownloadedArchive(
                            archive_name=archive.archive_name,
                            source_system=source_system,
                            local_path=cand_file,
                            file_sha256=sha,
                            size_bytes=sz,
                            deduplicated=True,
                            extracted_files={role: cand_file},
                            remote_last_modified=archive.remote_last_modified,
                        )
                raise FileNotFoundError(
                    f"Local override {local_dir_override} missing transactions chunks/ or CSV"
                )

            for cand in (
                local_dir_override / f"{role}.csv",
                local_dir_override / "raw" / f"{role}.csv",
            ):
                if cand.is_file():
                    sha, sz = _sha256_file(cand)
                    return DownloadedArchive(
                        archive_name=archive.archive_name,
                        source_system=source_system,
                        local_path=cand,
                        file_sha256=sha,
                        size_bytes=sz,
                        deduplicated=True,
                        extracted_files={role: cand},
                        remote_last_modified=archive.remote_last_modified,
                    )
            raise FileNotFoundError(f"Local override {local_dir_override} missing {role}.csv")

        if role in ("committees", "reports"):
            raw_path = dest_dir / "raw" / f"{role}.csv"
            sha_path = dest_dir / "raw" / f"{role}.csv.sha256"
            prior_sha = sha_path.read_text(encoding="utf-8").strip() if sha_path.exists() else ""
            sha, sz = self._stream_csv_to_file(archive.url, raw_path)
            dedup = bool(prior_sha and prior_sha == sha)
            sha_path.write_text(sha, encoding="utf-8")
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=raw_path,
                file_sha256=sha,
                size_bytes=sz,
                deduplicated=dedup,
                extracted_files={role: raw_path},
                remote_last_modified=archive.remote_last_modified,
            )

        # Transactions: adaptive date-chunked download strictly honoring Crawl-delay: 10
        chunks_dir = dest_dir / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now(timezone.utc).date()
        active_files: list[Path] = []
        for ds, de in _initial_cycle_windows(cycle_year):
            if ds > today + timedelta(days=2):
                continue
            eff_end = min(de, today + timedelta(days=1))
            active_files.extend(self._fetch_tx_window(ds, eff_end, chunks_dir, today=today))

        # Remove any stale chunk CSVs no longer in active_files (e.g., superseded unsplit window)
        active_set = {p.resolve() for p in active_files}
        for stale in chunks_dir.glob("tx_*.csv"):
            if stale.resolve() not in active_set:
                stale.unlink(missing_ok=True)
                chunks_dir.joinpath(f"{stale.name}.done").unlink(missing_ok=True)

        hasher = hashlib.sha256()
        total_sz = 0
        for p in sorted(active_files):
            sha_p, sz_p = _sha256_file(p)
            hasher.update(sha_p.encode("utf-8"))
            total_sz += sz_p

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=chunks_dir,
            file_sha256=hasher.hexdigest(),
            size_bytes=total_sz,
            deduplicated=False,
            extracted_files={"transactions": chunks_dir},
            remote_last_modified=archive.remote_last_modified,
        )

"""Polite, adaptive binary date-splitting HTTP client for Oregon SOS ORESTAR."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from adapters.or_orestar.schemas import count_xlsx_data_rows
from odp.config import get_settings

OR_BASE_URL = "https://secure.sos.state.or.us/orestar"
OR_SEARCH_INIT_URL = f"{OR_BASE_URL}/gotoPublicTransactionSearch.do"
OR_SEARCH_RESULTS_URL = f"{OR_BASE_URL}/gotoPublicTransactionSearchResults.do"
OR_EXCEL_EXPORT_URL = f"{OR_BASE_URL}/XcelCNESearch"

OR_TZ = ZoneInfo("America/Los_Angeles")

# Live-verified ORESTAR export truncation cap: HTML displays "A maximum 5000 records are displayed"
# and XcelCNESearch truncates at 4,999 data rows (+ 1 header row = 5,000 Excel rows).
OR_ROW_CAP = 4999

# Fallback split dimension if a single calendar day ever hits >= OR_ROW_CAP rows
OR_TRAN_TYPE_CODES: tuple[str, ...] = ("C", "E", "O", "OA", "OD", "OR")

_RECORDS_FOUND_RE = re.compile(r"(\d[\d,]*)\s+records\s+found", re.IGNORECASE)
_NO_RECORDS_RE = re.compile(
    r"(no\s+records\s+found|0\s+records\s+found|no\s+transactions\s+found)", re.IGNORECASE
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _fmt_or_date(d: date) -> str:
    return d.strftime("%m/%d/%Y")


def parse_orestar_record_count(html_text: str) -> int | None:
    """Extract exact total matching record count from ORESTAR search results HTML."""
    plain = " ".join(_TAG_STRIP_RE.sub(" ", html_text).split())
    m = _RECORDS_FOUND_RE.search(plain)
    if m:
        return int(m.group(1).replace(",", ""))
    if _NO_RECORDS_RE.search(plain):
        return 0
    return None


def _is_valid_cached_xlsx(path: Path, *, max_rows: int = OR_ROW_CAP) -> bool:
    if not path.exists() or path.stat().st_size == 0:
        return False
    if not zipfile.is_zipfile(path):
        return False
    try:
        rows = count_xlsx_data_rows(path)
        return rows < max_rows
    except Exception:
        return False


class OrOrestarHttpClient:
    """
    Polite (<= 1 req/s), strictly TLS-verified HTTP client for Oregon SOS ORESTAR
    with adaptive binary date-range splitting and persistent on-disk chunk caching.
    """

    def __init__(
        self,
        *,
        base_url: str = OR_BASE_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 90.0,
        min_request_interval_seconds: float = 1.1,
        max_retries: int = 3,
        row_cap: int = OR_ROW_CAP,
        refresh_tail_days: int = 7,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = max(1.0, min_request_interval_seconds)
        self.max_retries = max_retries
        self.row_cap = row_cap
        self.refresh_tail_days = refresh_tail_days
        self._last_req_ts = 0.0
        self._session_ready = False

        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=True,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def _ensure_session(self, *, force: bool = False) -> None:
        if self._session_ready and not force:
            return
        url = f"{self.base_url}/gotoPublicTransactionSearch.do"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(2.0 * (2**attempt))
                    continue
                resp.raise_for_status()
                self._session_ready = True
                return
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc

    def execute_search(self, params: dict[str, str]) -> int | None:
        """Execute an ORESTAR transaction search query and return HTML reported record count."""
        self._ensure_session()
        url = f"{self.base_url}/gotoPublicTransactionSearchResults.do"
        full_params = {"cneSearchButtonName": "search", **params}
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url, params=full_params)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(2.0 * (2**attempt))
                    continue
                resp.raise_for_status()
                count = parse_orestar_record_count(resp.text)
                if count is None and "Session" in resp.text and attempt + 1 < self.max_retries:
                    self._ensure_session(force=True)
                    continue
                return count
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    self._ensure_session(force=True)
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return None

    def download_current_xlsx(self, dest_path: Path, search_params: dict[str, str]) -> int:
        """Download XcelCNESearch for the active session search and return data row count."""
        url = f"{self.base_url}/XcelCNESearch"
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dest_path.with_suffix(".xlsx.part")
        last_exc: Exception | None = None

        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(2.0 * (2**attempt))
                    self.execute_search(search_params)
                    continue
                resp.raise_for_status()
                content = resp.content
                if len(content) < 4 or content[:2] != b"PK":
                    # Session timed out or ORESTAR returned HTML; refresh session + re-run search
                    self._ensure_session(force=True)
                    self.execute_search(search_params)
                    if attempt + 1 < self.max_retries:
                        continue
                    raise ValueError(
                        f"ORESTAR XcelCNESearch returned non-XLSX payload ({len(content)} bytes)"
                    )
                tmp_path.write_bytes(content)
                row_count = count_xlsx_data_rows(tmp_path)
                tmp_path.replace(dest_path)
                return row_count
            except (httpx.HTTPError, zipfile.BadZipFile, OSError, ValueError) as exc:
                last_exc = exc
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    self._ensure_session(force=True)
                    self.execute_search(search_params)
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return 0

    def _chunk_filename(
        self,
        start_d: date,
        end_d: date,
        *,
        prefix: str = "or",
        tran_type: str | None = None,
        amount_tag: str | None = None,
    ) -> str:
        parts = [prefix, start_d.isoformat(), end_d.isoformat()]
        if tran_type:
            parts.append(f"type-{tran_type}")
        if amount_tag:
            parts.append(amount_tag)
        return "_".join(parts) + ".xlsx"

    def _fetch_adaptive_window(
        self,
        start_d: date,
        end_d: date,
        chunks_dir: Path,
        *,
        date_mode: str = "tran",
        extra_params: dict[str, str] | None = None,
        prefix: str = "or",
        tran_type: str | None = None,
        amount_range: tuple[str | None, str | None, str] | None = None,
        cache_cutoff: date | None = None,
        index_windows: dict[str, list[str]] | None = None,
    ) -> list[Path]:
        """
        Recursively download an ORESTAR date window, binary-splitting whenever record_count
        hits >= self.row_cap (4,999). Reuses completed cached past chunks strictly below cap.
        """
        window_key = f"{prefix}:{start_d.isoformat()}:{end_d.isoformat()}:{tran_type or ''}"
        is_cacheable = cache_cutoff is not None and end_d < cache_cutoff

        # 1. Check index_windows for previously split sub-chunks covering this exact window
        if is_cacheable and index_windows and window_key in index_windows:
            cached_names = index_windows[window_key]
            cached_paths = [chunks_dir / fn for fn in cached_names]
            if cached_paths and all(_is_valid_cached_xlsx(p, max_rows=self.row_cap) for p in cached_paths):
                return cached_paths

        # 2. Check direct cached single chunk file
        amount_tag = amount_range[2] if amount_range else None
        fname = self._chunk_filename(
            start_d, end_d, prefix=prefix, tran_type=tran_type, amount_tag=amount_tag
        )
        chunk_path = chunks_dir / fname
        if is_cacheable and _is_valid_cached_xlsx(chunk_path, max_rows=self.row_cap):
            if index_windows is not None:
                index_windows[window_key] = [chunk_path.name]
            return [chunk_path]

        # 3. Build ORESTAR search query parameters
        params: dict[str, str] = dict(extra_params or {})
        if date_mode == "filed":
            params["cneSearchTranFiledStartDate"] = _fmt_or_date(start_d)
            params["cneSearchTranFiledEndDate"] = _fmt_or_date(end_d)
        else:
            params["cneSearchTranStartDate"] = _fmt_or_date(start_d)
            params["cneSearchTranEndDate"] = _fmt_or_date(end_d)
        if tran_type:
            params["cneSearchTranType"] = tran_type
        if amount_range:
            amt_from, amt_to, _ = amount_range
            if amt_from is not None:
                params["cneSearchTranAmountFrom"] = amt_from
            if amt_to is not None:
                params["cneSearchTranAmountTo"] = amt_to

        # 4. Run HTML search to check exact record count BEFORE downloading XLSX
        rec_count = self.execute_search(params)
        if rec_count == 0:
            if index_windows is not None and is_cacheable:
                index_windows[window_key] = []
            return []

        must_split = rec_count is not None and rec_count >= self.row_cap
        if not must_split:
            # Download XLSX and defense-in-depth verify actual row_count < row_cap
            actual_rows = self.download_current_xlsx(chunk_path, params)
            if actual_rows == 0:
                chunk_path.unlink(missing_ok=True)
                return []
            if actual_rows < self.row_cap:
                if index_windows is not None and is_cacheable:
                    index_windows[window_key] = [chunk_path.name]
                return [chunk_path]
            # Hit cap despite HTML count; discard truncated file and split!
            chunk_path.unlink(missing_ok=True)

        # 5. Binary split date window into two halves
        span_days = (end_d - start_d).days
        if span_days > 0:
            mid = start_d + timedelta(days=span_days // 2)
            left = self._fetch_adaptive_window(
                start_d,
                mid,
                chunks_dir,
                date_mode=date_mode,
                extra_params=extra_params,
                prefix=prefix,
                tran_type=tran_type,
                amount_range=amount_range,
                cache_cutoff=cache_cutoff,
                index_windows=index_windows,
            )
            right = self._fetch_adaptive_window(
                mid + timedelta(days=1),
                end_d,
                chunks_dir,
                date_mode=date_mode,
                extra_params=extra_params,
                prefix=prefix,
                tran_type=tran_type,
                amount_range=amount_range,
                cache_cutoff=cache_cutoff,
                index_windows=index_windows,
            )
            combined = left + right
            if index_windows is not None and is_cacheable:
                index_windows[window_key] = [p.name for p in combined]
            return combined

        # 6. Single-day overflow fallback: split by ORESTAR Transaction Type (C/E/O/OA/OD/OR)
        if tran_type is None:
            combined_tt: list[Path] = []
            for tt in OR_TRAN_TYPE_CODES:
                combined_tt.extend(
                    self._fetch_adaptive_window(
                        start_d,
                        end_d,
                        chunks_dir,
                        date_mode=date_mode,
                        extra_params=extra_params,
                        prefix=prefix,
                        tran_type=tt,
                        amount_range=amount_range,
                        cache_cutoff=cache_cutoff,
                        index_windows=index_windows,
                    )
                )
            if index_windows is not None and is_cacheable:
                index_windows[window_key] = [p.name for p in combined_tt]
            return combined_tt

        # 7. Extreme single-day + single-type overflow fallback: split by amount buckets
        if amount_range is None:
            combined_amt: list[Path] = []
            for bucket in (
                ("0", "50.00", "amt-0-50"),
                ("50.01", "250.00", "amt-50-250"),
                ("250.01", None, "amt-250plus"),
            ):
                combined_amt.extend(
                    self._fetch_adaptive_window(
                        start_d,
                        end_d,
                        chunks_dir,
                        date_mode=date_mode,
                        extra_params=extra_params,
                        prefix=prefix,
                        tran_type=tran_type,
                        amount_range=bucket,
                        cache_cutoff=cache_cutoff,
                        index_windows=index_windows,
                    )
                )
            if index_windows is not None and is_cacheable:
                index_windows[window_key] = [p.name for p in combined_amt]
            return combined_amt

        # Cannot split further; download best-effort chunk
        self.download_current_xlsx(chunk_path, params)
        return [chunk_path]

    def fetch_recent_filed_chunks(
        self,
        dest_dir: Path,
        *,
        days: int = 7,
        as_of: date | None = None,
    ) -> list[Path]:
        """Fast Tier: fetch ORESTAR transactions filed in the last `days` calendar days (PT)."""
        end_d = as_of or datetime.now(OR_TZ).date()
        start_d = end_d - timedelta(days=max(0, days))
        fast_dir = dest_dir / "fast_recent"
        fast_dir.mkdir(parents=True, exist_ok=True)
        for old in fast_dir.glob("*.xlsx"):
            old.unlink(missing_ok=True)
        return self._fetch_adaptive_window(
            start_d,
            end_d,
            fast_dir,
            date_mode="filed",
            prefix="or_fast",
            cache_cutoff=None,
        )

    def fetch_committee_day_xlsx(
        self,
        filer_id: str,
        filed_day: date,
        dest_path: Path,
    ) -> Path | None:
        """Fetch all ORESTAR transactions for one (filer_id, filed_day) pair."""
        params = {
            "cneSearchFilerCommitteeId": filer_id.strip(),
            "cneSearchTranFiledStartDate": _fmt_or_date(filed_day),
            "cneSearchTranFiledEndDate": _fmt_or_date(filed_day),
        }
        rec_count = self.execute_search(params)
        if rec_count == 0:
            return None
        rows = self.download_current_xlsx(dest_path, params)
        return dest_path if rows > 0 else None

    def download_or_cycle_chunks(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
        seed_window_days: int = 7,
        as_of: date | None = None,
    ) -> DownloadedArchive:
        """
        Download 100% of Oregon ORESTAR transactions for `cycle_year` via adaptive binary
        date-range splitting, caching completed past chunks in `<dest_dir>/chunks/`.

        Also fetches the authoritative Independent Expenditures export (`cneSearchIndependentInd=I`)
        so all ORESTAR IEs are cleanly flagged for `v_targeted_ies`.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("OR_ORESTAR_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            chunks_dir = (
                override_dir / "chunks"
                if (override_dir / "chunks").is_dir()
                else override_dir
            )
            extracted: dict[str, Path] = {"transactions": chunks_dir}
            ie_candidate = override_dir / f"ie_{cycle_year}.xlsx"
            if not ie_candidate.exists():
                ie_candidate = override_dir / "ie_transactions.xlsx"
            if ie_candidate.exists():
                extracted["ie_transactions"] = ie_candidate

            hasher = hashlib.sha256()
            total_size = 0
            for xf in sorted(chunks_dir.glob("*.xlsx")):
                raw = xf.read_bytes()
                hasher.update(xf.name.encode("utf-8"))
                hasher.update(raw)
                total_size += len(raw)
            if "ie_transactions" in extracted:
                ie_raw = extracted["ie_transactions"].read_bytes()
                hasher.update(ie_raw)
                total_size += len(ie_raw)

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

        chunks_dir = dest_dir / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        index_path = chunks_dir / "chunk_index.json"

        index_data: dict[str, Any] = {"windows": {}, "last_sync_date": None}
        if index_path.exists():
            try:
                loaded = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    index_data.update(loaded)
            except Exception:
                pass
        index_windows: dict[str, list[str]] = dict(index_data.get("windows") or {})

        today_pt = as_of or datetime.now(OR_TZ).date()
        cycle_start = date(cycle_year, 1, 1)
        cycle_end = min(date(cycle_year, 12, 31), today_pt)
        cache_cutoff = today_pt - timedelta(days=self.refresh_tail_days)

        had_cached_chunks = any(chunks_dir.glob("or_*.xlsx"))
        active_chunk_files: list[Path] = []

        # Walk cycle in seed_window_days slices; binary-split any slice >= OR_ROW_CAP
        cur = cycle_start
        while cur <= cycle_end:
            win_end = min(cur + timedelta(days=seed_window_days - 1), cycle_end)
            # If window overlaps the rolling refresh tail, remove stale tail files before refetch
            if win_end >= cache_cutoff:
                stale_prefix = f"or_{cur.isoformat()}_"
                for old in chunks_dir.glob(f"{stale_prefix}*.xlsx"):
                    old.unlink(missing_ok=True)
            fetched = self._fetch_adaptive_window(
                cur,
                win_end,
                chunks_dir,
                date_mode="tran",
                prefix="or",
                cache_cutoff=cache_cutoff,
                index_windows=index_windows,
            )
            active_chunk_files.extend(fetched)
            # Persist index incrementally so interrupted runs resume cleanly without re-fetching!
            index_path.write_text(
                json.dumps(
                    {
                        "cycle_year": cycle_year,
                        "last_sync_date": today_pt.isoformat(),
                        "windows": index_windows,
                    },
                    indent=2,
                    sort_keys=True,
                ),
                encoding="utf-8",
            )
            cur = win_end + timedelta(days=1)

        # On incremental runs where older chunks came from disk cache, fetch recently filed/amended
        # transactions so late amendments to earlier months are always captured & deduplicated!
        if had_cached_chunks and cycle_year == today_pt.year:
            for old in chunks_dir.glob("or_filed_*.xlsx"):
                old.unlink(missing_ok=True)
            last_sync_raw = index_data.get("last_sync_date")
            filed_start = cache_cutoff
            if isinstance(last_sync_raw, str):
                try:
                    prev_sync = date.fromisoformat(last_sync_raw)
                    filed_start = min(filed_start, prev_sync - timedelta(days=2))
                except ValueError:
                    pass
            filed_chunks = self._fetch_adaptive_window(
                max(cycle_start, filed_start),
                cycle_end,
                chunks_dir,
                date_mode="filed",
                prefix="or_filed",
                cache_cutoff=None,
            )
            active_chunk_files.extend(filed_chunks)

        # Fetch authoritative Independent Expenditure export (cneSearchIndependentInd=I)
        ie_dir = dest_dir / "ie_chunks"
        ie_dir.mkdir(parents=True, exist_ok=True)
        for old in ie_dir.glob("*.xlsx"):
            old.unlink(missing_ok=True)
        ie_files = self._fetch_adaptive_window(
            cycle_start,
            cycle_end,
            ie_dir,
            date_mode="tran",
            extra_params={"cneSearchIndependentInd": "I"},
            prefix="or_ie",
            cache_cutoff=None,
        )

        # Hash all chunk files deterministically
        hasher = hashlib.sha256()
        total_size = 0
        dedup_files = sorted({p.resolve(): p for p in active_chunk_files if p.exists()}.values())
        for xf in dedup_files:
            raw = xf.read_bytes()
            hasher.update(xf.name.encode("utf-8"))
            hasher.update(raw)
            total_size += len(raw)

        extracted_paths: dict[str, Path] = {"transactions": chunks_dir}
        if ie_files:
            if len(ie_files) == 1:
                ie_target = dest_dir / f"ie_{cycle_year}.xlsx"
                ie_target.write_bytes(ie_files[0].read_bytes())
                extracted_paths["ie_transactions"] = ie_target
                hasher.update(ie_target.read_bytes())
                total_size += ie_target.stat().st_size
            else:
                extracted_paths["ie_transactions"] = ie_dir
                for ixf in sorted(ie_files):
                    raw = ixf.read_bytes()
                    hasher.update(ixf.name.encode("utf-8"))
                    hasher.update(raw)
                    total_size += len(raw)

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=dest_dir,
            file_sha256=hasher.hexdigest(),
            size_bytes=total_size,
            deduplicated=False,
            extracted_files=extracted_paths,
            remote_last_modified=archive.remote_last_modified,
        )

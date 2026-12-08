"""Polite rate-limited HTTP client with persistent disk caching for South Carolina Ethics (`sc_ethics`)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

SC_ETHICS_API_BASE = "https://EthicsFiling.sc.gov/api"
SC_ETHICS_PORTAL_BASE = "https://ethicsfiling.sc.gov"
SC_TZ = ZoneInfo("America/New_York")

# Strictly <= 4 req/s (0.26s global minimum interval => <= 3.85 req/s aggregate across all workers)
SC_MIN_REQUEST_INTERVAL_SECONDS = 0.26
SC_MAX_CONCURRENCY = 4

SC_DATASET_FILES: dict[str, str] = {
    "reports_index": "sc_reports_index.json",
    "report_details": "sc_report_details.jsonl",
}

_AMENDMENT_NUM_RE = re.compile(r"amendment\s+(\d+)", re.IGNORECASE)


def version_sort_rank(version_entry: dict[str, Any]) -> tuple[int, int]:
    """Return deterministic `(amendment_rank, report_id)` where Original Report = 0, Amendment N = N."""
    name = str(version_entry.get("name") or "").strip().lower()
    raw_id = version_entry.get("id")
    try:
        vid = int(raw_id)
    except (TypeError, ValueError):
        vid = 0
    if "original" in name:
        return (0, vid)
    m = _AMENDMENT_NUM_RE.search(name)
    if m:
        return (int(m.group(1)), vid)
    return (10**6, vid)


def is_submitted_detail(detail: dict[str, Any] | None) -> bool:
    """Return True if a Report Details payload represents a submitted (non-draft) public filing."""
    if not isinstance(detail, dict):
        return False
    ov = detail.get("overview")
    if not isinstance(ov, dict):
        return False
    submitted = str(ov.get("submittedDate") or "").strip()
    return bool(submitted)


def parse_sc_datetime(raw: Any) -> datetime | None:
    """Parse an ISO timestamp from SC Ethics (`America/New_York` local when naive) into UTC."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s.startswith("0001-01-01") or s.startswith("1900-01-01"):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SC_TZ)
    return dt.astimezone(ZoneInfo("UTC"))


def filter_sc_cycle_index(
    rows: list[dict[str, Any]],
    cycle_year: int,
) -> list[dict[str, Any]]:
    """
    Scope `POST /Candidate/Report/Public/Campaign/Get/Reports` rows to `cycle_year`:
      - Include every row whose `lastUpdated` falls in `cycle_year` OR whose `reportName`
        references `cycle_year` (deduplicated by `reportId`, preserving the newest `lastUpdated`).
    """
    yr_str = str(cycle_year)
    yr_prefix = f"{yr_str}-"
    by_rid: dict[int, dict[str, Any]] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_rid = row.get("reportId")
        try:
            rid = int(raw_rid)
        except (TypeError, ValueError):
            continue
        if rid <= 0:
            continue

        last_upd = str(row.get("lastUpdated") or "").strip()
        report_name = str(row.get("reportName") or "").strip()
        if not (last_upd.startswith(yr_prefix) or yr_str in report_name):
            continue

        prev = by_rid.get(rid)
        if prev is None or last_upd > str(prev.get("lastUpdated") or ""):
            by_rid[rid] = row

    # Deterministic newest-first ordering by (lastUpdated, reportId)
    ordered = sorted(
        by_rid.values(),
        key=lambda r: (str(r.get("lastUpdated") or ""), int(r["reportId"])),
        reverse=True,
    )
    return ordered


def _extract_prior_version_ids(
    report_id: int,
    detail: dict[str, Any],
) -> list[int]:
    """
    Identify prior version report IDs from `detail["versions"]` strictly older than `report_id`.

    SC's `versions` array can include unsubmitted in-progress draft amendments with IDs/ranks
    ABOVE the published index `report_id`. We strictly select entries with a lower amendment rank
    (Original=0 < Amendment 1 < Amendment 2 ...) so unsubmitted future drafts are never fetched.
    """
    versions = detail.get("versions")
    if not isinstance(versions, list) or len(versions) <= 1:
        return []

    current_rank: tuple[int, int] | None = None
    parsed_entries: list[tuple[tuple[int, int], int]] = []
    for entry in versions:
        if not isinstance(entry, dict):
            continue
        try:
            vid = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        if vid <= 0:
            continue
        rank = version_sort_rank(entry)
        parsed_entries.append((rank, vid))
        if vid == report_id:
            current_rank = rank

    if current_rank is None:
        return sorted({vid for _, vid in parsed_entries if vid < report_id})

    priors = [vid for rank, vid in parsed_entries if vid != report_id and rank < current_rank]
    # Preserve chronological order (Original -> Amendment 1 -> ...)
    priors_sorted = [
        vid
        for _, vid in sorted(
            [(rank, vid) for rank, vid in parsed_entries if vid in set(priors)],
            key=lambda x: x[0],
        )
    ]
    return priors_sorted


class ScEthicsHttpClient:
    """
    Polite, retry-capable HTTP client for the South Carolina State Ethics Commission
    public filing API (`https://EthicsFiling.sc.gov/api`).

    Enforces:
      - Honest identifying `User-Agent` (`get_settings().user_agent`)
      - Strict aggregate pacing `<= 4 req/s` (`min_interval >= 0.26s` on live connections)
        even with bounded concurrency (`max_workers <= 4`)
      - Standard TLS verification (never disabled)
      - Exponential backoff retries on HTTP 429 and 5xx responses
      - Persistent disk cache keyed by `(reportId, lastUpdated)` under `{dest_dir}/cache/details/`
    """

    def __init__(
        self,
        *,
        base_url: str = SC_ETHICS_API_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 60.0,
        min_request_interval_seconds: float = SC_MIN_REQUEST_INTERVAL_SECONDS,
        max_workers: int = SC_MAX_CONCURRENCY,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = (
            float(min_request_interval_seconds)
            if transport is not None
            else max(float(min_request_interval_seconds), SC_MIN_REQUEST_INTERVAL_SECONDS)
        )
        self.max_workers = max(1, min(int(max_workers), SC_MAX_CONCURRENCY))
        self.max_retries = max_retries
        self._pace_lock = threading.Lock()
        self._next_allowed_ts = 0.0

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds, connect=20.0),
            "follow_redirects": True,
            "limits": httpx.Limits(
                max_connections=max(4, self.max_workers + 2),
                max_keepalive_connections=max(4, self.max_workers + 2),
            ),
            "headers": {
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        """Reserve the next polite request slot across all threads (aggregate <= 3.85 req/s)."""
        if self.min_interval <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            wait_until = max(now, self._next_allowed_ts)
            self._next_allowed_ts = wait_until + self.min_interval
        delay = wait_until - now
        if delay > 0:
            time.sleep(delay)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_404: bool = False,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                if method == "POST":
                    resp = self._client.post(url, json=json_body or {})
                else:
                    resp = self._client.get(url)
                if allow_404 and resp.status_code == 404:
                    return None
                if resp.status_code in (429, 500, 502, 503, 504):
                    retry_after = resp.headers.get("Retry-After")
                    delay = (
                        float(retry_after)
                        if retry_after and retry_after.replace(".", "", 1).isdigit()
                        else 1.5 * (2**attempt)
                    )
                    if attempt + 1 < self.max_retries:
                        time.sleep(min(delay, 30.0))
                        continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return None

    def fetch_statistics(self) -> dict[str, Any]:
        """Query `GET /Ethics/Get/Public/General/Statistics` for live filing activity."""
        data = self._request_json("GET", "/Ethics/Get/Public/General/Statistics")
        return data if isinstance(data, dict) else {}

    def fetch_reports_index(self, election_year: int) -> list[dict[str, Any]]:
        """Query `POST /Candidate/Report/Public/Campaign/Get/Reports` for an election year."""
        data = self._request_json(
            "POST",
            "/Candidate/Report/Public/Campaign/Get/Reports",
            json_body={"electionYear": str(election_year)},
        )
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        return []

    def fetch_recent_reports(
        self,
        *,
        cycle_year: int = 2026,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Fast Tier: fetch newest `cycle_year` reports ordered by `(lastUpdated, reportId)` DESC."""
        rows = self.fetch_reports_index(cycle_year)
        filtered = filter_sc_cycle_index(rows, cycle_year)
        return filtered[: max(1, limit)]

    def fetch_latest_updated_timestamp(self, cycle_year: int) -> datetime | None:
        """Return newest `lastUpdated` UTC timestamp from the `cycle_year` index."""
        rows = self.fetch_reports_index(cycle_year)
        filtered = filter_sc_cycle_index(rows, cycle_year)
        if not filtered:
            return None
        return parse_sc_datetime(filtered[0].get("lastUpdated"))

    def fetch_report_detail(
        self,
        report_id: int | str,
        *,
        expected_last_updated: str | None = None,
        cache_dir: Path | None = None,
    ) -> dict[str, Any] | None:
        """
        Fetch full JSON for `GET /Ethics/Get/Public/Candidate/Report/Details/{reportId}`,
        reading/writing persistent cache keyed by `(reportId, lastUpdated)` when `cache_dir` is set.
        """
        rid_str = str(report_id).strip()
        if not rid_str or not rid_str.isdigit():
            return None
        rid = int(rid_str)

        cache_path: Path | None = None
        if cache_dir is not None:
            details_dir = cache_dir / "details"
            details_dir.mkdir(parents=True, exist_ok=True)
            cache_path = details_dir / f"{rid}.json"
            if cache_path.exists():
                try:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and isinstance(cached.get("detail"), dict):
                        cached_upd = str(cached.get("lastUpdated") or "")
                        if expected_last_updated is None or cached_upd == expected_last_updated:
                            return cached["detail"]
                except (OSError, ValueError):
                    pass

        detail = self._request_json(
            "GET",
            f"/Ethics/Get/Public/Candidate/Report/Details/{rid}",
            allow_404=True,
        )
        if not isinstance(detail, dict):
            return None

        if cache_path is not None:
            wrapper = {
                "reportId": rid,
                "lastUpdated": expected_last_updated or "",
                "detail": detail,
            }
            tmp_path = cache_path.with_name(f"{rid}.{threading.get_ident()}.tmp")
            tmp_path.write_text(json.dumps(wrapper, separators=(",", ":")), encoding="utf-8")
            tmp_path.replace(cache_path)

        return detail

    def download_sc_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        max_reports: int | None = None,
        local_dir_override: Path | None = None,
        progress_callback: Callable[[str, int, int], None] | None = None,
    ) -> DownloadedArchive:
        """
        Download & disk-cache 100% of `cycle_year` South Carolina Ethics reports + linked
        submitted prior amendment versions, materializing:
          - `reports_index`: `{dest_dir}/raw/sc_reports_index.json`
          - `report_details`: `{dest_dir}/raw/sc_report_details.jsonl`

        Persistent per-report detail cache lives under `{dest_dir}/cache/details/{reportId}.json`
        so incremental runs (and CI with `actions/cache@v4`) only fetch new or changed reports.
        Supports `local_dir_override` / `SC_ETHICS_LOCAL_DIR` for deterministic offline tests.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("SC_ETHICS_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, default_fname in SC_DATASET_FILES.items():
                candidates = [
                    override_dir / default_fname,
                    override_dir / "raw" / default_fname,
                    override_dir / "cache" / default_fname,
                    override_dir / f"{role}.json",
                    override_dir / f"{role}.jsonl",
                ]
                for p in candidates:
                    if p.exists():
                        extracted[role] = p
                        hasher.update(role.encode("utf-8"))
                        with p.open("rb") as fh:
                            while True:
                                chunk = fh.read(1048576)
                                if not chunk:
                                    break
                                hasher.update(chunk)
                                total_size += len(chunk)
                        break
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

        raw_dir = dest_dir / "raw"
        cache_dir = dest_dir / "cache"
        raw_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / "details").mkdir(parents=True, exist_ok=True)

        # 1. Fetch full election-year index and scope to cycle_year
        raw_index = self.fetch_reports_index(cycle_year)
        scoped_index = filter_sc_cycle_index(raw_index, cycle_year)
        if max_reports is not None and max_reports > 0:
            scoped_index = scoped_index[:max_reports]

        # Save cached & raw index snapshots
        index_json_bytes = json.dumps(scoped_index, separators=(",", ":")).encode("utf-8")
        cache_index_path = cache_dir / "reports_index.json"
        tmp_cache_idx = cache_index_path.with_suffix(".tmp")
        tmp_cache_idx.write_bytes(index_json_bytes)
        tmp_cache_idx.replace(cache_index_path)

        raw_index_path = raw_dir / SC_DATASET_FILES["reports_index"]
        tmp_raw_idx = raw_index_path.with_suffix(".tmp")
        tmp_raw_idx.write_bytes(index_json_bytes)
        tmp_raw_idx.replace(raw_index_path)

        # 2. Fetch / load detail JSON for every scoped index report (bounded concurrency <= 4 req/s)
        details_by_rid: dict[int, dict[str, Any]] = {}
        total_index = len(scoped_index)

        def _fetch_one(row: dict[str, Any]) -> tuple[int, dict[str, Any] | None]:
            rid = int(row["reportId"])
            last_upd = str(row.get("lastUpdated") or "")
            det = self.fetch_report_detail(
                rid,
                expected_last_updated=last_upd,
                cache_dir=cache_dir,
            )
            return rid, det

        if self.max_workers <= 1 or total_index <= 1:
            for idx, row in enumerate(scoped_index, 1):
                rid, det = _fetch_one(row)
                if det is not None:
                    details_by_rid[rid] = det
                if progress_callback and (idx % 200 == 0 or idx == total_index):
                    progress_callback("index_details", idx, total_index)
        else:
            done_cnt = 0
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futures = [pool.submit(_fetch_one, row) for row in scoped_index]
                for fut in as_completed(futures):
                    rid, det = fut.result()
                    if det is not None:
                        details_by_rid[rid] = det
                    done_cnt += 1
                    if progress_callback and (done_cnt % 200 == 0 or done_cnt == total_index):
                        progress_callback("index_details", done_cnt, total_index)

        # 3. Collect all linked prior versions listed in `versions[]` not already fetched
        prior_ids_needed: list[int] = []
        seen_prior: set[int] = set(details_by_rid.keys())
        for row in scoped_index:
            rid = int(row["reportId"])
            det = details_by_rid.get(rid)
            if det is None:
                continue
            for pvid in _extract_prior_version_ids(rid, det):
                if pvid not in seen_prior:
                    seen_prior.add(pvid)
                    prior_ids_needed.append(pvid)

        total_priors = len(prior_ids_needed)

        def _fetch_prior(vid: int) -> tuple[int, dict[str, Any] | None]:
            det = self.fetch_report_detail(
                vid,
                expected_last_updated=None,
                cache_dir=cache_dir,
            )
            return vid, det

        if prior_ids_needed:
            if self.max_workers <= 1 or total_priors <= 1:
                for idx, vid in enumerate(prior_ids_needed, 1):
                    v_id, det = _fetch_prior(vid)
                    if det is not None:
                        details_by_rid[v_id] = det
                    if progress_callback and (idx % 100 == 0 or idx == total_priors):
                        progress_callback("prior_versions", idx, total_priors)
            else:
                done_p = 0
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    futures = [pool.submit(_fetch_prior, vid) for vid in prior_ids_needed]
                    for fut in as_completed(futures):
                        v_id, det = fut.result()
                        if det is not None:
                            details_by_rid[v_id] = det
                        done_p += 1
                        if progress_callback and (done_p % 100 == 0 or done_p == total_priors):
                            progress_callback("prior_versions", done_p, total_priors)

        # 4. Materialize deterministic JSONL bundle (one line per chain tip + its submitted prior versions)
        # Skip any index row that is strictly superseded by a newer submitted version also in scoped_index.
        superseded_in_index: set[int] = set()
        for row in scoped_index:
            rid = int(row["reportId"])
            det = details_by_rid.get(rid)
            if det is None:
                continue
            for pvid in _extract_prior_version_ids(rid, det):
                superseded_in_index.add(pvid)

        # Sort by (campaignId, reportId) ascending for deterministic hashing & chronological ingestion
        raw_details_path = raw_dir / SC_DATASET_FILES["report_details"]
        tmp_details_path = raw_details_path.with_suffix(".jsonl.tmp")
        ordered_rows = sorted(
            scoped_index,
            key=lambda r: (int(r.get("campaignId") or 0), int(r["reportId"])),
        )
        emitted_chain_ids: set[int] = set()
        with tmp_details_path.open("w", encoding="utf-8") as out_fh:
            for row in ordered_rows:
                rid = int(row["reportId"])
                if rid in superseded_in_index or rid in emitted_chain_ids:
                    continue
                det = details_by_rid.get(rid)
                if det is None:
                    continue
                prior_list: list[dict[str, Any]] = []
                for pvid in _extract_prior_version_ids(rid, det):
                    if pvid in emitted_chain_ids:
                        continue
                    pdet = details_by_rid.get(pvid)
                    if pdet is not None and is_submitted_detail(pdet):
                        prior_list.append({"reportId": pvid, "detail": pdet})
                        emitted_chain_ids.add(pvid)
                emitted_chain_ids.add(rid)
                record = {
                    "reportId": rid,
                    "index": row,
                    "detail": det,
                    "prior_versions": prior_list,
                }
                out_fh.write(json.dumps(record, separators=(",", ":")) + "\n")
        tmp_details_path.replace(raw_details_path)

        # 5. Compute composite SHA-256 across materialized snapshot files
        extracted = {
            "reports_index": raw_index_path,
            "report_details": raw_details_path,
        }
        hasher = hashlib.sha256()
        total_size = 0
        for role in ("reports_index", "report_details"):
            fpath = extracted[role]
            hasher.update(role.encode("utf-8"))
            with fpath.open("rb") as fh:
                while True:
                    chunk = fh.read(1048576)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    total_size += len(chunk)

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=raw_dir,
            file_sha256=hasher.hexdigest(),
            size_bytes=total_size,
            deduplicated=False,
            extracted_files=extracted,
            remote_last_modified=archive.remote_last_modified,
        )

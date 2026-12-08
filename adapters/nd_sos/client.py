"""Polite North Dakota SOS CFRS HTTP client with disk caching and bulk snapshot support."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

ND_PORTAL_BASE = "https://cfrs.sos.nd.gov"
ND_PUBLIC_API_BASE = f"{ND_PORTAL_BASE}/api/Public-Service"
ND_COMMON_API_BASE = f"{ND_PORTAL_BASE}/api/Common-Service"

ND_DATASET_FILES: dict[str, str] = {
    "filed_reports": "filed_reports.json",
    "amend_history": "amend_history.json",
    "committees": "committees.json",
    "transactions": "transactions.json",
    "contributions_csv": "contributions_bulk.csv",
    "expenditures_csv": "expenditures_bulk.csv",
    "reporting_schedule_csv": "reporting_schedule.csv",
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


class NdSosHttpClient:
    """
    Sanctioned, polite HTTP client for North Dakota Secretary of State CFRS
    (`https://cfrs.sos.nd.gov/api/Public-Service` and `/api/Common-Service`).

    - Sends honest identifying `User-Agent` from `get_settings().user_agent`
    - Enforces `<= 2 req/s` (`min_request_interval_seconds >= 0.52`)
    - Always verifies TLS certificates (`verify=True`)
    - Incrementally caches immutable per-report amendment histories on disk
    """

    def __init__(
        self,
        *,
        public_base_url: str = ND_PUBLIC_API_BASE,
        common_base_url: str = ND_COMMON_API_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 90.0,
        min_request_interval_seconds: float = 0.52,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.public_base_url = public_base_url.rstrip("/")
        self.common_base_url = common_base_url.rstrip("/")
        self.user_agent = user_agent or get_settings().user_agent
        self.min_request_interval_seconds = max(0.0, min_request_interval_seconds)
        self.max_retries = max(1, max_retries)
        self._last_request_ts: float = 0.0
        self._client = httpx.Client(
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/csv, */*",
            },
            timeout=timeout_seconds,
            follow_redirects=True,
            verify=True,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        if self.min_request_interval_seconds <= 0:
            return
        now = time.monotonic()
        elapsed = now - self._last_request_ts
        if self._last_request_ts > 0 and elapsed < self.min_request_interval_seconds:
            time.sleep(self.min_request_interval_seconds - elapsed)
        self._last_request_ts = time.monotonic()

    def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.request(method, url, json=json_body)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                    backoff = min(15.0, (2**attempt) * 1.0)
                    time.sleep(backoff)
                    continue
                resp.raise_for_status()
                return resp
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
                last_exc = exc
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500 and exc.response.status_code != 429:
                    raise
                if attempt + 1 < self.max_retries:
                    time.sleep(min(15.0, (2**attempt) * 1.0))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _post_public_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._request("POST", f"{self.public_base_url}{path}", json_body=payload)
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def _get_public_json(self, path: str) -> dict[str, Any]:
        resp = self._request("GET", f"{self.public_base_url}{path}")
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def fetch_data_download_catalog(self) -> list[dict[str, Any]]:
        """Query `AccessReport/getDataDownloadDataList` for official bulk CSV file entries."""
        body = self._post_public_json(
            "/AccessReport/getDataDownloadDataList",
            {"pageNumber": 1, "pageSize": 200},
        )
        rd = body.get("responseData") or {}
        rows = rd.get("data") if isinstance(rd, dict) else []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def fetch_s3_download_url(self, s3_file_path: str) -> str | None:
        """Request a signed S3/CloudFront URL via Common-Service without cookies."""
        resp = self._request(
            "POST",
            f"{self.common_base_url}/AmazonCloudFront/getDownloadLinkWithoutCookies",
            json_body={"s3FilePath": s3_file_path},
        )
        body = resp.json()
        if isinstance(body, dict) and body.get("isSuccess") and isinstance(body.get("responseData"), str):
            return str(body["responseData"])
        return None

    def download_s3_file_bytes(self, s3_file_path: str) -> bytes:
        url = self.fetch_s3_download_url(s3_file_path)
        if not url:
            raise RuntimeError(f"ND CFRS did not return a download URL for {s3_file_path!r}")
        resp = self._request("GET", url)
        return resp.content

    def fetch_filed_reports(
        self,
        *,
        page_size: int = 2000,
        max_pages: int | None = None,
        sort_column: str = "filedDate",
        sort_direction: str = "DESC",
    ) -> list[dict[str, Any]]:
        """Paginate `AccessReport/getAllFiledReportDataListForPublic`."""
        all_rows: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._post_public_json(
                "/AccessReport/getAllFiledReportDataListForPublic",
                {
                    "pageNumber": page,
                    "pageSize": page_size,
                    "sortColumn": sort_column,
                    "sortDirection": sort_direction,
                },
            )
            rd = body.get("responseData") or {}
            rows = rd.get("data") if isinstance(rd, dict) else []
            total = int(rd.get("totalRecords") or 0) if isinstance(rd, dict) else 0
            if not isinstance(rows, list) or not rows:
                break
            all_rows.extend(r for r in rows if isinstance(r, dict))
            if (max_pages is not None and page >= max_pages) or (total > 0 and len(all_rows) >= total):
                break
            if len(rows) < page_size:
                break
            page += 1
        return all_rows

    def fetch_committees(self, *, page_size: int = 1000) -> list[dict[str, Any]]:
        """Paginate `Committee/getPublicCandidatesCommitteeDataList`."""
        all_rows: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._post_public_json(
                "/Committee/getPublicCandidatesCommitteeDataList",
                {"pageNumber": page, "pageSize": page_size},
            )
            rd = body.get("responseData") or {}
            rows = rd.get("data") if isinstance(rd, dict) else []
            total = int(rd.get("totalRecords") or 0) if isinstance(rd, dict) else 0
            if not isinstance(rows, list) or not rows:
                break
            all_rows.extend(r for r in rows if isinstance(r, dict))
            if (total > 0 and len(all_rows) >= total) or len(rows) < page_size:
                break
            page += 1
        return all_rows

    def fetch_amend_history(self, report_id: int | str) -> list[dict[str, Any]]:
        """Fetch historical prior versions for an amended ND report via `getOrgFiledReportAmendHistory`."""
        body = self._get_public_json(f"/AccessReport/getOrgFiledReportAmendHistory/{report_id}")
        rd = body.get("responseData")
        if isinstance(rd, list):
            return [r for r in rd if isinstance(r, dict)]
        return []

    def fetch_transactions_for_year(
        self,
        year: int,
        *,
        page_size: int = 2000,
        max_pages: int | None = None,
        sort_column: str = "transactionDate",
        sort_direction: str = "DESC",
    ) -> list[dict[str, Any]]:
        """
        Paginate `CommitteeTransactions/getAllPublicTransactionDataList` using
        `transactionCategory="IE"` which returns all public Contributions, Expenditures,
        and Independent Expenditures for `transactionYear` with separated address columns
        and exact `documentBarCode` + `reportVersionID` linkage.
        """
        all_rows: list[dict[str, Any]] = []
        page = 1
        while True:
            body = self._post_public_json(
                "/CommitteeTransactions/getAllPublicTransactionDataList",
                {
                    "pageNumber": page,
                    "pageSize": page_size,
                    "transactionCategory": "IE",
                    "transactionYear": str(year),
                    "sortColumn": sort_column,
                    "sortDirection": sort_direction,
                },
            )
            rd = body.get("responseData") or {}
            rows = rd.get("data") if isinstance(rd, dict) else []
            total = int(rd.get("totalRecords") or 0) if isinstance(rd, dict) else 0
            if not isinstance(rows, list) or not rows:
                break
            all_rows.extend(r for r in rows if isinstance(r, dict))
            if (max_pages is not None and page >= max_pages) or (total > 0 and len(all_rows) >= total):
                break
            if len(rows) < page_size:
                break
            page += 1
        return all_rows

    def fetch_recent_transactions(self, *, limit: int = 2000, cycle_year: int = 2026) -> list[dict[str, Any]]:
        """Fast Tier helper: fetch newest page of transactions in 1 polite POST request."""
        return self.fetch_transactions_for_year(
            cycle_year,
            page_size=min(2000, max(200, limit)),
            max_pages=1,
            sort_column="filedDate",
            sort_direction="DESC",
        )

    def fetch_org_transactions(
        self,
        *,
        org_id: int,
        year: int | None = None,
        page_size: int = 500,
    ) -> list[dict[str, Any]]:
        """Fetch public transactions for a single organization (for cold Fast Tier / backfill lookups)."""
        payload: dict[str, Any] = {
            "pageNumber": 1,
            "pageSize": page_size,
            "transactionCategory": "IE",
            "orgID": org_id,
            "sortColumn": "transactionDate",
            "sortDirection": "DESC",
        }
        if year is not None:
            payload["transactionYear"] = str(year)
        body = self._post_public_json("/CommitteeTransactions/getAllPublicTransactionDataList", payload)
        rd = body.get("responseData") or {}
        rows = rd.get("data") if isinstance(rd, dict) else []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def fetch_or_refresh_amend_histories(
        self,
        reports: list[dict[str, Any]],
        *,
        cache_path: Path,
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Incrementally fetch `getOrgFiledReportAmendHistory/{reportID}` for every amended report
        (`isAmendHistory=True` or `reportVersionID > 1`). Already-cached entries whose
        `latest_version_id` matches the current tip are reused from disk without re-querying.
        """
        cached_raw: dict[str, Any] = {}
        if cache_path.exists():
            try:
                loaded = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cached_raw = loaded
            except (OSError, ValueError):
                cached_raw = {}

        updated = False
        result: dict[str, list[dict[str, Any]]] = {}

        for rep in reports:
            rid = rep.get("reportID")
            if rid is None:
                continue
            ver = int(rep.get("reportVersionID") or 1)
            is_amended = bool(rep.get("isAmendHistory")) or ver > 1
            if not is_amended:
                continue

            rid_key = str(rid)
            existing = cached_raw.get(rid_key)
            if (
                isinstance(existing, dict)
                and int(existing.get("latest_version_id") or 0) == ver
                and isinstance(existing.get("history"), list)
            ):
                result[rid_key] = existing["history"]
                continue

            history = self.fetch_amend_history(rid)
            cached_raw[rid_key] = {
                "latest_version_id": ver,
                "history": history,
            }
            result[rid_key] = history
            updated = True

            # Checkpoint cache periodically so interrupted runs resume cleanly
            if len(result) % 25 == 0:
                _atomic_write_text(cache_path, json.dumps(cached_raw, separators=(",", ":")))

        if updated or not cache_path.exists():
            _atomic_write_text(cache_path, json.dumps(cached_raw, separators=(",", ":")))

        return result

    @staticmethod
    def _parse_catalog_timestamp(s3_path: str) -> datetime | None:
        """Extract `YYYYMMDDHHMMSS` timestamp suffix from ND S3 export filenames when present."""
        stem = Path(s3_path).stem
        parts = stem.split("_")
        if parts and len(parts[-1]) == 14 and parts[-1].isdigit():
            try:
                return datetime.strptime(parts[-1], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        return None

    def fetch_latest_catalog_timestamp(self, cycle_year: int) -> datetime | None:
        latest: datetime | None = None
        for item in self.fetch_data_download_catalog():
            if str(item.get("year") or "") != str(cycle_year):
                continue
            ts = self._parse_catalog_timestamp(str(item.get("s3ReportFilePath") or ""))
            if ts and (latest is None or ts > latest):
                latest = ts
        return latest

    def _combine_csv_bytes(self, payloads: list[bytes]) -> bytes:
        """Combine multiple ND CSV downloads with identical headers into a single UTF-8 CSV."""
        non_empty = [p for p in payloads if p and p.strip()]
        if not non_empty:
            return b""
        if len(non_empty) == 1:
            return non_empty[0]

        out_lines: list[str] = []
        header_written = False
        for blob in non_empty:
            text = blob.decode("utf-8-sig", errors="replace")
            lines = text.splitlines()
            if not lines:
                continue
            if not header_written:
                out_lines.extend(lines)
                header_written = True
            else:
                out_lines.extend(lines[1:])
        return ("\r\n".join(out_lines) + "\r\n").encode("utf-8")

    def download_nd_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download and cache a full North Dakota SOS CFRS cycle snapshot into `dest_dir`:
          - `filed_reports.json`: all filed reports from `getAllFiledReportDataListForPublic`
          - `amend_history.json`: full multi-version history for every amended report
          - `committees.json`: all registered committees/candidates
          - `transactions.json`: all public Contributions, Expenditures, and Independent Expenditures
            (for `cycle_year` plus `cycle_year - 1` on even election years to cover Year-End reports
            filed in January of `cycle_year`)
          - `contributions_bulk.csv`, `expenditures_bulk.csv`, `reporting_schedule.csv`:
            official ND S3 bulk CSVs (used for fail-closed schema validation & CSV name enrichment)

        Supports `local_dir_override` or `ND_SOS_LOCAL_DIR` for deterministic offline tests.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("ND_SOS_LOCAL_DIR", "").strip()
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        extracted: dict[str, Path] = {}
        if override_dir is not None and override_dir.exists():
            for role, fname in ND_DATASET_FILES.items():
                src = override_dir / fname
                if src.exists():
                    extracted[role] = src
            if not extracted:
                raise FileNotFoundError(
                    f"No ND SOS snapshot files found in override directory: {override_dir}"
                )
            primary = extracted.get("filed_reports") or next(iter(extracted.values()))
            digest = hashlib.sha256()
            total_bytes = 0
            for role in sorted(extracted.keys()):
                p = extracted[role]
                digest.update(role.encode("utf-8"))
                digest.update(_sha256_file(p).encode("utf-8"))
                total_bytes += p.stat().st_size
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=primary,
                file_sha256=digest.hexdigest(),
                size_bytes=total_bytes,
                deduplicated=True,
                extracted_files=extracted,
                remote_last_modified=archive.remote_last_modified,
            )

        # Live sanctioned fetch into dest_dir with incremental amend_history disk cache
        cache_dir = dest_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        reports = self.fetch_filed_reports()
        committees = self.fetch_committees()
        amend_history = self.fetch_or_refresh_amend_histories(
            reports,
            cache_path=cache_dir / "amend_history_cache.json",
        )

        # ND even-year election cycles (e.g. 2026 Statewide) include prior-year Year-End reports filed in Jan!
        tx_years = [cycle_year, cycle_year - 1] if cycle_year % 2 == 0 else [cycle_year]
        tx_by_id: dict[Any, dict[str, Any]] = {}
        tx_list: list[dict[str, Any]] = []
        for yr in tx_years:
            rows = self.fetch_transactions_for_year(yr)
            for row in rows:
                tid = row.get("transactionID")
                if tid is not None:
                    if tid in tx_by_id:
                        continue
                    tx_by_id[tid] = row
                tx_list.append(row)

        reports_path = dest_dir / ND_DATASET_FILES["filed_reports"]
        amend_path = dest_dir / ND_DATASET_FILES["amend_history"]
        committees_path = dest_dir / ND_DATASET_FILES["committees"]
        tx_path = dest_dir / ND_DATASET_FILES["transactions"]

        _atomic_write_text(reports_path, json.dumps(reports, separators=(",", ":")))
        _atomic_write_text(amend_path, json.dumps(amend_history, separators=(",", ":")))
        _atomic_write_text(committees_path, json.dumps(committees, separators=(",", ":")))
        _atomic_write_text(tx_path, json.dumps(tx_list, separators=(",", ":")))

        extracted["filed_reports"] = reports_path
        extracted["amend_history"] = amend_path
        extracted["committees"] = committees_path
        extracted["transactions"] = tx_path

        # Download official ND S3 bulk CSV exports for fail-closed schema validation & name enrichment
        catalog = self.fetch_data_download_catalog()
        year_strs = {str(y) for y in tx_years}
        con_blobs: list[bytes] = []
        exp_blobs: list[bytes] = []
        sched_blob: bytes | None = None
        remote_ts: datetime | None = archive.remote_last_modified

        for item in catalog:
            dtype = str(item.get("dataType") or "").strip().lower()
            yr_str = str(item.get("year") or "").strip()
            s3_path = str(item.get("s3ReportFilePath") or "").strip()
            if not s3_path:
                continue
            ts = self._parse_catalog_timestamp(s3_path)
            if yr_str == str(cycle_year) and ts and (remote_ts is None or ts > remote_ts):
                remote_ts = ts

            if dtype == "contributions" and yr_str in year_strs:
                con_blobs.append(self.download_s3_file_bytes(s3_path))
            elif dtype == "expenditures" and yr_str in year_strs:
                exp_blobs.append(self.download_s3_file_bytes(s3_path))
            elif dtype == "reporting schedules" and yr_str == str(cycle_year) and sched_blob is None:
                sched_blob = self.download_s3_file_bytes(s3_path)

        if con_blobs:
            con_path = dest_dir / ND_DATASET_FILES["contributions_csv"]
            _atomic_write_bytes(con_path, self._combine_csv_bytes(con_blobs))
            extracted["contributions_csv"] = con_path

        if exp_blobs:
            exp_path = dest_dir / ND_DATASET_FILES["expenditures_csv"]
            _atomic_write_bytes(exp_path, self._combine_csv_bytes(exp_blobs))
            extracted["expenditures_csv"] = exp_path

        if sched_blob:
            sched_path = dest_dir / ND_DATASET_FILES["reporting_schedule_csv"]
            _atomic_write_bytes(sched_path, sched_blob)
            extracted["reporting_schedule_csv"] = sched_path

        digest = hashlib.sha256()
        total_bytes = 0
        for role in sorted(extracted.keys()):
            p = extracted[role]
            digest.update(role.encode("utf-8"))
            digest.update(_sha256_file(p).encode("utf-8"))
            total_bytes += p.stat().st_size

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=reports_path,
            file_sha256=digest.hexdigest(),
            size_bytes=total_bytes,
            deduplicated=False,
            extracted_files=extracted,
            remote_last_modified=remote_ts,
        )

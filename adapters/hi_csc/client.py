"""Polite Socrata SODA streaming HTTP client for Hawaii CSC Open Data (`hicscdata.hawaii.gov`)."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

HI_PORTAL_BASE = "https://hicscdata.hawaii.gov"
HI_SOCRATA_BASE = f"{HI_PORTAL_BASE}/resource"

HI_CAND_CONTRIB_DS = "jexd-xbcg"       # Candidate Contributions
HI_CAND_EXPEND_DS = "3maa-4fgr"        # Candidate Expenditures
HI_NC_CONTRIB_DS = "rajm-32md"         # Noncandidate Committee Contributions
HI_NC_EXPEND_DS = "riiu-7d4b"          # Noncandidate Committee Expenditures (incl. IEs)
HI_CAND_LOANS_DS = "yf4f-x3r4"         # Candidate Loans
HI_CAND_OTHER_DS = "ue3d-efjr"         # Candidate Other Receipts

HI_DATASETS: dict[str, str] = {
    "cand_contributions": HI_CAND_CONTRIB_DS,
    "cand_expenditures": HI_CAND_EXPEND_DS,
    "nc_contributions": HI_NC_CONTRIB_DS,
    "nc_expenditures": HI_NC_EXPEND_DS,
    "cand_loans": HI_CAND_LOANS_DS,
    "cand_other_receipts": HI_CAND_OTHER_DS,
}

HI_DATASET_FILES: dict[str, str] = {
    "cand_contributions": "cand_contributions.csv",
    "cand_expenditures": "cand_expenditures.csv",
    "nc_contributions": "nc_contributions.csv",
    "nc_expenditures": "nc_expenditures.csv",
    "cand_loans": "cand_loans.csv",
    "cand_other_receipts": "cand_other_receipts.csv",
}

# Explicit Fast Tier $select projections including Socrata :id & :updated_at system fields
_FAST_SELECT_BY_ROLE: dict[str, str] = {
    "cand_contributions": (
        ":id,:updated_at,reg_no,candidate_name,election_period,date,amount,"
        "non_monetary_yes_or_no,office,district,county,party"
    ),
    "cand_expenditures": (
        ":id,:updated_at,reg_no,candidate_name,election_period,date,amount,"
        "office,district,county,party"
    ),
    "nc_contributions": (
        ":id,:updated_at,reg_no,noncandidate_committee_name,election_period,date,amount,"
        "non_monetary_yes_or_no"
    ),
    "nc_expenditures": (
        ":id,:updated_at,reg_no,noncandidate_committee_name,election_period,date,amount,"
        "independent_expenditure,support_oppose,candidate_name_s"
    ),
}


def _escape_soql(value: str) -> str:
    return value.replace("'", "''")


class HiCscHttpClient:
    """Polite, strictly TLS-verified Socrata SODA client for Hawaii CSC Open Data."""

    def __init__(
        self,
        *,
        base_url: str = HI_SOCRATA_BASE,
        portal_url: str = HI_PORTAL_BASE,
        user_agent: str | None = None,
        app_token: str | None = None,
        timeout_seconds: float = 120.0,
        min_request_interval_seconds: float = 0.15,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.portal_url = portal_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.app_token = app_token or os.environ.get("HI_OPEN_DATA_APP_TOKEN")
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self._last_req_ts = 0.0

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        if self.app_token:
            headers["X-App-Token"] = self.app_token

        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=20.0),
            follow_redirects=True,
            headers=headers,
        )

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_req_ts
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def query_soda(self, dataset_id: str, params: dict[str, str | int]) -> list[dict[str, Any]]:
        url = f"{self.base_url}/{dataset_id}.json"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(url, params=params)
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(1.5 * (2**attempt))
                    continue
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, list) else []
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

    def stream_csv_to_file(
        self,
        dataset_id: str,
        dest_path: Path,
        *,
        params: dict[str, str | int],
    ) -> tuple[str, int]:
        """Stream a Socrata CSV export directly to disk in 64KB chunks; return (sha256, size_bytes)."""
        url = f"{self.base_url}/{dataset_id}.csv"
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            tmp_path = dest_path.with_suffix(".csv.part")
            hasher = hashlib.sha256()
            size_bytes = 0
            try:
                with self._client.stream(
                    "GET",
                    url,
                    params=params,
                    headers={"Accept": "text/csv"},
                    timeout=httpx.Timeout(300.0, connect=20.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        for chunk in resp.iter_bytes(chunk_size=65536):
                            if not chunk:
                                continue
                            fh.write(chunk)
                            hasher.update(chunk)
                            size_bytes += len(chunk)
                tmp_path.replace(dest_path)
                return hasher.hexdigest(), size_bytes
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                tmp_path.unlink(missing_ok=True)
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return "", 0

    def fetch_dataset_updated_at(self, dataset_id: str = HI_CAND_CONTRIB_DS) -> datetime | None:
        """Read official Socrata rowsUpdatedAt metadata timestamp."""
        url = f"{self.portal_url}/api/views/{dataset_id}.json"
        try:
            self._pace()
            resp = self._client.get(url, timeout=20.0)
            resp.raise_for_status()
            meta = resp.json()
            ts = meta.get("rowsUpdatedAt")
            if isinstance(ts, (int, float)) and ts > 0:
                return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None
        return None

    def fetch_latest_updated_at(self) -> datetime | None:
        """Return newest rowsUpdatedAt across all 6 Hawaii CSC datasets."""
        latest: datetime | None = None
        for dataset_id in HI_DATASETS.values():
            ts = self.fetch_dataset_updated_at(dataset_id)
            if ts is not None and (latest is None or ts > latest):
                latest = ts
        return latest

    def fetch_recent_transactions(
        self,
        *,
        limit_per_dataset: int = 500,
        cycle_year: int = 2026,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fast Tier: query newest :updated_at rows across the 4 primary HI CSC datasets."""
        where_clause = (
            f"date >= '{cycle_year}-01-01T00:00:00' AND date < '{cycle_year + 1}-01-01T00:00:00'"
        )
        per_ds = max(1, min(limit_per_dataset, 2000))
        out: dict[str, list[dict[str, Any]]] = {}
        for role, select_cols in _FAST_SELECT_BY_ROLE.items():
            dsid = HI_DATASETS[role]
            out[role] = self.query_soda(
                dsid,
                {
                    "$select": select_cols,
                    "$where": where_clause,
                    "$order": ":updated_at DESC, date DESC",
                    "$limit": per_ds,
                },
            )
        return out

    def fetch_committee_period_transactions(
        self,
        *,
        reg_no: str,
        election_period: str,
        cycle_year: int = 2026,
    ) -> dict[str, list[dict[str, Any]]]:
        """Fetch all cycle-year rows for one (reg_no, election_period) across relevant HI datasets."""
        reg_clean = _escape_soql(reg_no.strip())
        ep_clean = _escape_soql(election_period.strip())
        where_clause = (
            f"reg_no='{reg_clean}' AND election_period='{ep_clean}' "
            f"AND date >= '{cycle_year}-01-01T00:00:00' AND date < '{cycle_year + 1}-01-01T00:00:00'"
        )
        upper_reg = reg_no.strip().upper()
        if upper_reg.startswith("CC"):
            roles = (
                "cand_contributions",
                "cand_expenditures",
                "cand_loans",
                "cand_other_receipts",
            )
        elif upper_reg.startswith("NC"):
            roles = ("nc_contributions", "nc_expenditures")
        else:
            roles = tuple(HI_DATASETS.keys())

        out: dict[str, list[dict[str, Any]]] = {}
        for role in roles:
            dsid = HI_DATASETS[role]
            rows = self.query_soda(
                dsid,
                {
                    "$where": where_clause,
                    "$limit": 50000,
                },
            )
            if rows:
                out[role] = rows
        return out

    def download_hi_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        max_reports: int | None = None,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Stream full-cycle Hawaii CSC Socrata CSVs directly to disk for all 6 core datasets.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("HI_CSC_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, fname in HI_DATASET_FILES.items():
                p = override_dir / fname
                if p.exists():
                    extracted[role] = p
                    raw = p.read_bytes()
                    hasher.update(role.encode("utf-8"))
                    hasher.update(raw)
                    total_size += len(raw)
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

        snapshot_dir = dest_dir / f"hi_csc_{cycle_year}_snapshot"
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        where_clause = (
            f"date >= '{cycle_year}-01-01T00:00:00' AND date < '{cycle_year + 1}-01-01T00:00:00'"
        )
        row_limit = (
            max(2000, max_reports * 40) if (max_reports and max_reports > 0) else 500000
        )

        extracted_paths: dict[str, Path] = {}
        combined_hasher = hashlib.sha256()
        total_bytes = 0

        for role, dataset_id in HI_DATASETS.items():
            out_path = snapshot_dir / HI_DATASET_FILES[role]
            sha, size_bytes = self.stream_csv_to_file(
                dataset_id,
                out_path,
                params={
                    "$where": where_clause,
                    "$limit": row_limit,
                },
            )
            extracted_paths[role] = out_path
            combined_hasher.update(f"{role}:{sha}".encode("utf-8"))
            total_bytes += size_bytes

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=snapshot_dir,
            file_sha256=combined_hasher.hexdigest(),
            size_bytes=total_bytes,
            deduplicated=False,
            extracted_files=extracted_paths,
            remote_last_modified=archive.remote_last_modified,
        )

"""Polite streaming HTTP client for Kentucky KREF public CSV exports (`secure.kentucky.gov/kref/publicsearch`)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

KY_KREF_BASE = "https://secure.kentucky.gov/kref/publicsearch"

KY_ELECTION_DATES_PATH = "/GetAllElectionDates"
KY_IE_ELECTION_DATES_PATH = "/GetAllIEElectionDates"
KY_EXPORT_ORGS_PATH = "/Home/ExportOrganizationSearch"
KY_EXPORT_CANDS_PATH = "/ExportSearch"
KY_EXPORT_CONTRIBS_PATH = "/ExportContributors"
KY_EXPORT_EXPENDS_PATH = "/Export"
KY_EXPORT_IES_PATH = "/IndependentExpenditureSearch/ExportIndependentExpenditures"

_DATE_TOKEN_RE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")


def parse_kref_election_date(raw: str) -> date | None:
    """Parse KREF 'M/D/YYYY' or 'MM/DD/YYYY 00:00:00' election date token."""
    m = _DATE_TOKEN_RE.search((raw or "").strip())
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None


def format_kref_query_date(d: date) -> str:
    """Format a Python date into KREF's required 'MM/DD/YYYY 00:00:00' query parameter."""
    return f"{d.month:02d}/{d.day:02d}/{d.year:04d} 00:00:00"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def discover_local_kref_files(directory: Path) -> dict[str, Path]:
    """Discover canonical KREF CSV files inside a local directory or snapshot folder."""
    extracted: dict[str, Path] = {}
    if not directory.exists():
        return extracted

    for path in sorted(directory.glob("*.csv")):
        stem = path.stem.lower()
        if stem == "organizations":
            extracted["organizations"] = path
        elif stem.startswith("candidates_"):
            extracted[stem] = path
        elif stem == "candidates":
            extracted["candidates"] = path
        elif stem.startswith("contributors_org"):
            extracted["contributors_org"] = path
        elif stem.startswith("contributors_"):
            extracted[stem] = path
        elif stem == "contributors":
            extracted["contributors"] = path
        elif stem.startswith("expenditures_cal"):
            extracted["expenditures_cal"] = path
        elif stem.startswith("expenditures_"):
            extracted[stem] = path
        elif stem == "expenditures":
            extracted["expenditures"] = path
        elif stem.startswith("ie_"):
            suffix = stem.removeprefix("ie_")
            extracted[f"independent_expenditures_{suffix}"] = path
        elif stem.startswith("independent_expenditures"):
            extracted[stem] = path
    return extracted


class KyKrefHttpClient:
    """
    Polite, strictly TLS-verified streaming HTTP client for Kentucky KREF publicsearch CSV exports.

    Enforces <= 1 req/s pacing (default 1.05s interval), honest identifying User-Agent,
    strict TLS verification, and optional disk caching under `data/ky_kref/{year}/`.
    """

    def __init__(
        self,
        *,
        base_url: str = KY_KREF_BASE,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
        min_request_interval_seconds: float = 1.05,
        max_retries: int = 3,
        cache_max_age_hours: float = 6.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.min_interval = min_request_interval_seconds
        self.max_retries = max_retries
        self.cache_max_age_hours = cache_max_age_hours
        self._last_req_ts = 0.0

        client_kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout_seconds, connect=30.0),
            "follow_redirects": True,
            "verify": True,
            "headers": {
                "User-Agent": self.user_agent,
                "Accept": "text/csv, application/json, text/html, */*",
            },
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_req_ts
        if self._last_req_ts > 0 and elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed)
        self._last_req_ts = time.monotonic()

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = f"{self.base_url}{path}"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                resp = self._client.get(
                    url,
                    params=params,
                    headers={"Accept": "application/json, text/plain, */*"},
                    timeout=httpx.Timeout(60.0, connect=20.0),
                )
                if resp.status_code in (429, 500, 502, 503, 504):
                    time.sleep(2.0 * (2**attempt))
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

    def discover_cycle_election_dates(self, cycle_year: int) -> tuple[list[date], list[date]]:
        """
        Dynamically discover all election dates in `cycle_year` from KREF's official
        `GetAllElectionDates` and `GetAllIEElectionDates` dropdown APIs.

        Returns `(all_election_dates, ie_election_dates)`, both sorted chronologically.
        """
        raw_all = self._get_json(KY_ELECTION_DATES_PATH)
        raw_ie = self._get_json(KY_IE_ELECTION_DATES_PATH)

        all_dates: set[date] = set()
        if isinstance(raw_all, list):
            for item in raw_all:
                dt = parse_kref_election_date(str(item))
                if dt is not None and dt.year == cycle_year:
                    all_dates.add(dt)

        ie_dates: set[date] = set()
        if isinstance(raw_ie, list):
            for item in raw_ie:
                dt = parse_kref_election_date(str(item))
                if dt is not None and dt.year == cycle_year:
                    ie_dates.add(dt)
                    all_dates.add(dt)

        # Ensure every election date in cycle_year is checked for IEs too if GetAllIEElectionDates omits any
        effective_ie = sorted(ie_dates or all_dates)
        return sorted(all_dates), effective_ie

    def stream_csv_to_file(
        self,
        path: str,
        dest_path: Path,
        *,
        params: dict[str, str] | None = None,
    ) -> tuple[str, int]:
        """Stream a KREF CSV export directly to disk in 64KB chunks; return (sha256, size_bytes)."""
        url = f"{self.base_url}{path}"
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
                    headers={"Accept": "text/csv, text/plain, */*"},
                    timeout=httpx.Timeout(300.0, connect=30.0),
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

    def fetch_recent_csv_rows(
        self,
        *,
        lookback_days: int = 14,
        as_of: date | None = None,
    ) -> dict[str, list[dict[str, str]]]:
        """Fast Tier: fetch recent contributions, expenditures, and IEs over a short date window."""
        end_dt = as_of or datetime.now(timezone.utc).date()
        start_dt = end_dt - timedelta(days=max(1, lookback_days))
        min_s = format_kref_query_date(start_dt)
        max_s = format_kref_query_date(end_dt)

        queries: list[tuple[str, str, dict[str, str]]] = [
            (
                "contributors",
                KY_EXPORT_CONTRIBS_PATH,
                {
                    "MinimalDate": min_s,
                    "MaximalDate": max_s,
                    "ContributionSearchType": "All",
                },
            ),
            (
                "expenditures",
                KY_EXPORT_EXPENDS_PATH,
                {
                    "MinimalDate": min_s,
                    "MaximalDate": max_s,
                },
            ),
            (
                "independent_expenditures",
                KY_EXPORT_IES_PATH,
                {
                    "MinimalDate": min_s,
                    "MaximalDate": max_s,
                },
            ),
        ]

        out: dict[str, list[dict[str, str]]] = {}
        for role, path, params in queries:
            url = f"{self.base_url}{path}"
            self._pace()
            resp = self._client.get(
                url,
                params=params,
                headers={"Accept": "text/csv, text/plain, */*"},
                timeout=httpx.Timeout(120.0, connect=20.0),
            )
            resp.raise_for_status()
            text = resp.content.decode("utf-8-sig", errors="replace")
            out[role] = list(csv.DictReader(io.StringIO(text)))
        return out

    def _can_reuse_snapshot_cache(self, snapshot_dir: Path, expected_roles: list[str]) -> bool:
        if self.cache_max_age_hours <= 0:
            return False
        meta_path = snapshot_dir / "manifest.json"
        if not meta_path.exists():
            return False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            fetched_raw = meta.get("fetched_at")
            if not fetched_raw:
                return False
            fetched_at = datetime.fromisoformat(fetched_raw)
            age_hours = (datetime.now(timezone.utc) - fetched_at).total_seconds() / 3600.0
            if age_hours > self.cache_max_age_hours:
                return False
            files = meta.get("files", {})
            if not isinstance(files, dict) or not files:
                return False
            for role in expected_roles:
                fname = files.get(role)
                if not fname or not (snapshot_dir / fname).exists():
                    return False
            return True
        except Exception:
            return False

    def download_ky_cycle_snapshot(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        election_dates: list[date],
        ie_election_dates: list[date],
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download all full-cycle Kentucky KREF CSVs for `cycle_year` into disk cache
        `dest_dir/ky_kref_{cycle_year}_snapshot/` (or load deterministically from `local_dir_override`).
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("KY_KREF_LOCAL_DIR", "").strip()
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            # Allow pointing at either the snapshot dir directly or its parent cycle dir
            candidate_dir = override_dir
            extracted = discover_local_kref_files(candidate_dir)
            if not extracted and (candidate_dir / f"ky_kref_{cycle_year}_snapshot").exists():
                candidate_dir = candidate_dir / f"ky_kref_{cycle_year}_snapshot"
                extracted = discover_local_kref_files(candidate_dir)
            hasher = hashlib.sha256()
            total_size = 0
            for role, p in sorted(extracted.items()):
                h = _sha256_file(p)
                hasher.update(f"{role}:{h}".encode("utf-8"))
                total_size += p.stat().st_size
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=candidate_dir,
                file_sha256=hasher.hexdigest(),
                size_bytes=total_size,
                deduplicated=True,
                extracted_files=extracted,
                remote_last_modified=archive.remote_last_modified or datetime.now(timezone.utc),
            )

        snapshot_dir = dest_dir / f"ky_kref_{cycle_year}_snapshot"
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        # Build full download plan: org directory + per-election candidates/contribs/expends/IEs +
        # standing PAC/organization calendar-year contributions & expenditures
        jan1 = format_kref_query_date(date(cycle_year, 1, 1))
        dec31 = format_kref_query_date(date(cycle_year, 12, 31))

        plan: list[tuple[str, str, str, dict[str, str]]] = [
            ("organizations", "organizations.csv", KY_EXPORT_ORGS_PATH, {}),
        ]
        for ed in sorted(set(election_dates)):
            tag = f"{ed.year:04d}_{ed.month:02d}_{ed.day:02d}"
            ed_param = format_kref_query_date(ed)
            plan.append(
                (
                    f"candidates_{tag}",
                    f"candidates_{tag}.csv",
                    KY_EXPORT_CANDS_PATH,
                    {"ElectionDate": ed_param, "ExemptionStatus": "All"},
                )
            )
            plan.append(
                (
                    f"contributors_{tag}",
                    f"contributors_{tag}.csv",
                    KY_EXPORT_CONTRIBS_PATH,
                    {"ElectionDate": ed_param, "ContributionSearchType": "All"},
                )
            )
            plan.append(
                (
                    f"expenditures_{tag}",
                    f"expenditures_{tag}.csv",
                    KY_EXPORT_EXPENDS_PATH,
                    {"ElectionDate": ed_param},
                )
            )

        # Standing PAC / Executive Committee / IE-Only Committee calendar-year contributions & expenditures
        plan.append(
            (
                "contributors_org",
                f"contributors_org_{cycle_year}.csv",
                KY_EXPORT_CONTRIBS_PATH,
                {
                    "MinimalDate": jan1,
                    "MaximalDate": dec31,
                    "ContributionSearchType": "Organization",
                },
            )
        )
        plan.append(
            (
                "expenditures_cal",
                f"expenditures_cal_{cycle_year}.csv",
                KY_EXPORT_EXPENDS_PATH,
                {
                    "MinimalDate": jan1,
                    "MaximalDate": dec31,
                },
            )
        )

        for ed in sorted(set(ie_election_dates)):
            tag = f"{ed.year:04d}_{ed.month:02d}_{ed.day:02d}"
            ed_param = format_kref_query_date(ed)
            plan.append(
                (
                    f"independent_expenditures_{tag}",
                    f"ie_{tag}.csv",
                    KY_EXPORT_IES_PATH,
                    {"ElectionDate": ed_param},
                )
            )

        expected_roles = [role for role, _, _, _ in plan]
        if self._can_reuse_snapshot_cache(snapshot_dir, expected_roles):
            meta = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_bytes = 0
            for role, fname, _, _ in plan:
                fpath = snapshot_dir / fname
                extracted[role] = fpath
                sha = _sha256_file(fpath)
                hasher.update(f"{role}:{sha}".encode("utf-8"))
                total_bytes += fpath.stat().st_size
            fetched_ts = datetime.fromisoformat(meta["fetched_at"])
            return DownloadedArchive(
                archive_name=archive.archive_name,
                source_system=source_system,
                local_path=snapshot_dir,
                file_sha256=hasher.hexdigest(),
                size_bytes=total_bytes,
                deduplicated=True,
                extracted_files=extracted,
                remote_last_modified=fetched_ts,
            )

        extracted_paths: dict[str, Path] = {}
        combined_hasher = hashlib.sha256()
        total_bytes = 0
        file_map: dict[str, str] = {}
        sha_map: dict[str, str] = {}

        for role, fname, path, params in plan:
            out_path = snapshot_dir / fname
            sha, size_bytes = self.stream_csv_to_file(path, out_path, params=params)
            extracted_paths[role] = out_path
            file_map[role] = fname
            sha_map[role] = sha
            combined_hasher.update(f"{role}:{sha}".encode("utf-8"))
            total_bytes += size_bytes

        fetched_now = datetime.now(timezone.utc)
        manifest_payload = {
            "source_system": source_system,
            "cycle_year": cycle_year,
            "fetched_at": fetched_now.isoformat(),
            "election_dates": [d.isoformat() for d in sorted(set(election_dates))],
            "ie_election_dates": [d.isoformat() for d in sorted(set(ie_election_dates))],
            "files": file_map,
            "sha256": sha_map,
            "total_bytes": total_bytes,
        }
        (snapshot_dir / "manifest.json").write_text(
            json.dumps(manifest_payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=snapshot_dir,
            file_sha256=combined_hasher.hexdigest(),
            size_bytes=total_bytes,
            deduplicated=False,
            extracted_files=extracted_paths,
            remote_last_modified=fetched_now,
        )

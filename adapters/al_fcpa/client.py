"""Polite HTTP client, dynamic catalog resolver, and ZIP extractor for Alabama FCPA."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

AL_FCPA_BASE_URL = "https://fcpa.alabamavotes.gov"
AL_FCPA_CATALOG_PATH = "/page.request.do"
AL_FCPA_CATALOG_PAGE = "com.acf.common.page.transactiondatadownloadsresults"
AL_FCPA_DOWNLOAD_PAGE = "getTransactionData"
AL_TZ = ZoneInfo("America/Chicago")

# Maps Alabama catalog DATATYPE label -> (file_role, canonical archive suffix)
AL_DATATYPE_MAP: dict[str, tuple[str, str]] = {
    "Cash Contribution": ("cash_contributions", "CashContributionsExtract.csv.zip"),
    "In-Kind Contribution": ("inkind_contributions", "InKindContributionsExtract.csv.zip"),
    "Other Receipts": ("other_receipts", "OtherReceiptsExtract.csv.zip"),
    "Expenditure": ("expenditures", "ExpendituresExtract.csv.zip"),
}

AL_ROLE_ORDER: tuple[tuple[str, str, str], ...] = (
    ("cash_contributions", "Cash Contribution", "CashContributionsExtract.csv.zip"),
    ("inkind_contributions", "In-Kind Contribution", "InKindContributionsExtract.csv.zip"),
    ("other_receipts", "Other Receipts", "OtherReceiptsExtract.csv.zip"),
    ("expenditures", "Expenditure", "ExpendituresExtract.csv.zip"),
)

# Direct extracted CSV stems emitted inside upstream Alabama ZIPs (e.g. `2026_CashContributionsExtract1.csv`)
AL_ROLE_EXTRACTED_PATTERNS: dict[str, tuple[str, ...]] = {
    "cash_contributions": ("{year}_CashContributionsExtract1.csv", "{year}_CashContributionsExtract.csv"),
    "inkind_contributions": ("{year}_InKindContributionsExtract1.csv", "{year}_InKindContributionsExtract.csv"),
    "other_receipts": ("{year}_OtherReceiptsExtract1.csv", "{year}_OtherReceiptsExtract.csv"),
    "expenditures": ("{year}_ExpendituresExtract1.csv", "{year}_ExpendituresExtract.csv"),
}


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


def parse_al_catalog_timestamp(raw: str | None) -> datetime | None:
    """Parse Alabama catalog timestamps (`DEC 08, 2026 02:34 AM`, `Dec 8, 2026, 2:34:00 AM`) in CT -> UTC."""
    if not raw:
        return None
    s = " ".join(str(raw).split()).strip()
    if not s:
        return None
    for fmt in (
        "%b %d, %Y, %I:%M:%S %p",
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y, %I:%M:%S %p",
        "%B %d, %Y %I:%M %p",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
    ):
        try:
            naive = datetime.strptime(s, fmt)
            return naive.replace(tzinfo=AL_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


class AlFcpaHttpClient:
    """
    Polite downloader for Alabama FCPA bulk annual transaction ZIPs.

    Dynamically resolves current `DOWNLOAD` IDs from the official FCPA JSON catalog
    so archive IDs never break across agency rebuilds, caches ZIPs on disk keyed by
    remote `LASTUPDATED` / `Last-Modified` + SHA-256, and enforces strict TLS verification.
    """

    def __init__(
        self,
        *,
        base_url: str = AL_FCPA_BASE_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 300.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or get_settings().user_agent
        client_kwargs: dict[str, object] = {
            "timeout": httpx.Timeout(timeout_seconds, connect=20.0),
            "follow_redirects": True,
            "verify": True,
            "headers": {"User-Agent": self.user_agent},
        }
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)  # type: ignore[arg-type]

    def close(self) -> None:
        self._client.close()

    def catalog_url(self, *, page_size: int = 100, page_number: int = 1) -> str:
        return (
            f"{self.base_url}{AL_FCPA_CATALOG_PATH}"
            f"?page={AL_FCPA_CATALOG_PAGE}"
            f"&pageSize={page_size}&pageNumber={page_number}&sortDirection=DESC&sortBy=year"
        )

    def download_url(self, download_id: int | str) -> str:
        return f"{self.base_url}{AL_FCPA_CATALOG_PATH}?page={AL_FCPA_DOWNLOAD_PAGE}&id={download_id}"

    def fetch_catalog_entries(self, cycle_year: int) -> list[dict[str, Any]]:
        """Query the live FCPA download catalog JSON and return entries matching `cycle_year`."""
        matched: list[dict[str, Any]] = []
        for page_num in range(1, 6):
            resp = self._client.get(self.catalog_url(page_size=100, page_number=page_num))
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not payload.get("success"):
                raise ValueError(f"Unexpected AL FCPA catalog payload on page {page_num}")
            data = payload.get("data") or {}
            items = data.get("list") or []
            if not items:
                break
            for item in items:
                try:
                    yr = int(item.get("YEAR"))
                except (TypeError, ValueError):
                    continue
                if yr == cycle_year:
                    matched.append(item)
            if len(matched) >= len(AL_DATATYPE_MAP) or len(items) < 100:
                break
        return matched

    def download_and_extract_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        local_dir_override: Path | None = None,
    ) -> DownloadedArchive:
        """Download (or reuse cached/local) Alabama FCPA ZIP and extract its CSV member(s)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        role = archive.file_roles[0] if archive.file_roles else "cash_contributions"
        cycle_year = archive.cycle_year or 2026

        env_override = os.environ.get("AL_FCPA_LOCAL_DIR", "").strip()
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        deduplicated = False
        remote_last_mod = archive.remote_last_modified
        local_zip = dest_dir / archive.archive_name
        meta_path = dest_dir / f"{archive.archive_name}.meta.json"

        # Support local directory override containing either raw CSVs (direct or extracted/) or ZIPs
        if override_dir is not None and override_dir.exists():
            candidate_csv_names = [
                pat.format(year=cycle_year)
                for pat in AL_ROLE_EXTRACTED_PATTERNS.get(role, ())
            ]
            candidate_csv_names.append(archive.archive_name.removesuffix(".zip"))
            for cname in candidate_csv_names:
                for direct_csv in (override_dir / cname, override_dir / "extracted" / cname):
                    if direct_csv.exists():
                        return DownloadedArchive(
                            archive_name=archive.archive_name,
                            source_system=source_system,
                            local_path=direct_csv,
                            file_sha256=_sha256_file(direct_csv),
                            size_bytes=direct_csv.stat().st_size,
                            deduplicated=True,
                            extracted_files={role: direct_csv},
                            remote_last_modified=remote_last_mod,
                        )
            for zip_cand in (
                override_dir / archive.archive_name,
                override_dir / archive.archive_name.replace(".csv.zip", ".zip"),
            ):
                if zip_cand.exists():
                    local_zip = zip_cand
                    deduplicated = True
                    break

        if not deduplicated:
            cached_meta: dict[str, object] = {}
            if meta_path.exists():
                try:
                    cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except Exception:
                    cached_meta = {}

            need_download = not local_zip.exists() or local_zip.stat().st_size == 0
            if not need_download and remote_last_mod is not None:
                cached_ts = (
                    cached_meta.get("catalog_last_updated_utc")
                    or cached_meta.get("last_modified")
                    or ""
                )
                cached_raw = cached_meta.get("last_updated_raw") or cached_meta.get("last_updated")
                if cached_ts:
                    if cached_ts != remote_last_mod.isoformat():
                        need_download = True
                elif cached_raw:
                    parsed_cached = parse_al_catalog_timestamp(str(cached_raw))
                    if parsed_cached is None or parsed_cached != remote_last_mod:
                        need_download = True
                else:
                    need_download = True

            if need_download:
                tmp_path = dest_dir / f".{archive.archive_name}.part"
                with self._client.stream("GET", archive.url) as resp:
                    resp.raise_for_status()
                    hdr_last_mod = _parse_http_datetime(resp.headers.get("Last-Modified"))
                    if hdr_last_mod is not None:
                        remote_last_mod = hdr_last_mod
                    with tmp_path.open("wb") as out:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            if chunk:
                                out.write(chunk)
                tmp_path.replace(local_zip)
                file_sha = _sha256_file(local_zip)
                meta_path.write_text(
                    json.dumps(
                        {
                            "catalog_last_updated_utc": (
                                remote_last_mod.isoformat() if remote_last_mod else ""
                            ),
                            "url": archive.url,
                            "size_bytes": local_zip.stat().st_size,
                            "sha256": file_sha,
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            else:
                deduplicated = True

        file_sha = _sha256_file(local_zip)
        size_bytes = local_zip.stat().st_size
        extract_dir = dest_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        extracted_files: dict[str, Path] = {}
        with zipfile.ZipFile(local_zip, "r") as zf:
            csv_members = sorted(n for n in zf.namelist() if n.lower().endswith(".csv"))
            if not csv_members:
                raise ValueError(f"AL FCPA ZIP '{local_zip}' contains no .csv member")

            if len(csv_members) == 1:
                member_name = csv_members[0]
                target_path = extract_dir / Path(member_name).name
                if not target_path.exists() or not deduplicated:
                    with zf.open(member_name, "r") as src, target_path.open("wb") as dst:
                        while True:
                            buf = src.read(1024 * 1024)
                            if not buf:
                                break
                            dst.write(buf)
                extracted_files[role] = target_path
            else:
                # If Alabama splits a large year across Extract1.csv, Extract2.csv, ...,
                # merge seamlessly skipping duplicate headers on subsequent parts.
                merged_name = archive.archive_name.removesuffix(".zip")
                target_path = extract_dir / merged_name
                if not target_path.exists() or not deduplicated:
                    with target_path.open("wb") as dst:
                        for idx, member_name in enumerate(csv_members):
                            with zf.open(member_name, "r") as src:
                                if idx > 0:
                                    src.readline()  # Skip repeated CSV header
                                while True:
                                    buf = src.read(1024 * 1024)
                                    if not buf:
                                        break
                                    dst.write(buf)
                extracted_files[role] = target_path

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

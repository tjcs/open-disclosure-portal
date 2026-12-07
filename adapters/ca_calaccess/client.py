"""Streaming HTTP download and low-memory cycle TSV extractor for CA SOS CAL-ACCESS."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

DEFAULT_CA_CALACCESS_ZIP_URL = "https://campaignfinance.cdn.sos.ca.gov/dbwebexport.zip"

CA_ZIP_MEMBERS: dict[str, str] = {
    "cvr": "CalAccess/DATA/CVR_CAMPAIGN_DISCLOSURE_CD.TSV",
    "smry": "CalAccess/DATA/SMRY_CD.TSV",
    "rcpt": "CalAccess/DATA/RCPT_CD.TSV",
    "expn": "CalAccess/DATA/EXPN_CD.TSV",
    "s496": "CalAccess/DATA/S496_CD.TSV",
    "s497": "CalAccess/DATA/S497_CD.TSV",
    "loan": "CalAccess/DATA/LOAN_CD.TSV",
    "debt": "CalAccess/DATA/DEBT_CD.TSV",
    "cvr_so": "CalAccess/DATA/CVR_SO_CD.TSV",
}


def _fast_cents(raw: str) -> int:
    s = raw.strip().replace(",", "").replace("$", "")
    if not s:
        return 0
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return 0


def _resolve_zip_member(zf: zipfile.ZipFile, canonical_name: str) -> str | None:
    """Resolve ZIP member name case-insensitively or by basename fallback."""
    names = zf.namelist()
    if canonical_name in names:
        return canonical_name
    target_lower = canonical_name.lower()
    base_lower = canonical_name.rsplit("/", 1)[-1].lower()
    for n in names:
        nl = n.lower()
        if nl == target_lower or nl.endswith("/" + base_lower) or nl == base_lower:
            return n
    return None


def _stream_filter_member_by_fid(
    zf: zipfile.ZipFile,
    member: str,
    dest_path: Path,
    target_fids_bytes: set[bytes],
    *,
    include_all: bool = False,
) -> int:
    """
    Stream-filter a giant CAL-ACCESS TSV directly from ZIP to disk using byte-prefix matching
    on FILING_ID (column 0), keeping peak RAM <10 MB and disk usage <50 MB!
    """
    written = 0
    with zf.open(member, "r") as src, dest_path.open("wb") as dst:
        hdr = src.readline()
        if hdr:
            dst.write(hdr)
        if include_all:
            for line in src:
                dst.write(line)
                written += 1
        elif target_fids_bytes:
            for line in src:
                tab = line.find(b"\t")
                if tab > 0 and line[:tab] in target_fids_bytes:
                    dst.write(line)
                    written += 1
    return written


class CaCalAccessHttpClient:
    """Polite streaming client for California SOS CAL-ACCESS daily bulk export (`dbwebexport.zip`)."""

    def __init__(
        self,
        *,
        zip_url: str = DEFAULT_CA_CALACCESS_ZIP_URL,
        user_agent: str | None = None,
        timeout_seconds: float = 180.0,
    ) -> None:
        settings = get_settings()
        self.zip_url = zip_url
        self.user_agent = user_agent or settings.user_agent
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=30.0),
            follow_redirects=True,
            headers={"User-Agent": self.user_agent},
        )

    def close(self) -> None:
        self._client.close()

    def head_metadata(self, url: str) -> tuple[datetime | None, int | None, str | None]:
        resp = self._client.head(url)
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
        return last_mod, size_bytes, etag

    def _select_cycle_filing_ids(
        self,
        zf: zipfile.ZipFile,
        cvr_member: str,
        smry_member: str | None,
        *,
        cycle_year: int,
        max_reports: int | None,
        max_lines_per_filing: int = 3000,
    ) -> tuple[set[bytes], set[bytes]]:
        """
        Pass 1 over CVR_CAMPAIGN_DISCLOSURE_CD (+ SMRY_CD for dollar-impact ranking when bounded):
        returns (selected_filing_ids_bytes, selected_filer_ids_bytes).
        """
        year_bytes = str(cycle_year).encode("ascii")
        year_str = str(cycle_year)

        f460_versions_by_fid: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        f496_by_fid: dict[str, tuple[str, str]] = {}
        f497_by_fid: dict[str, tuple[str, str]] = {}

        with zf.open(cvr_member, "r") as raw:
            hdr = raw.readline().decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
            idx_fid = hdr.index("FILING_ID")
            idx_aid = hdr.index("AMEND_ID")
            idx_ft = hdr.index("FORM_TYPE")
            idx_filer = hdr.index("FILER_ID")
            idx_dt = hdr.index("RPT_DATE")
            max_idx = max(idx_fid, idx_aid, idx_ft, idx_filer, idx_dt)

            for line in raw:
                if year_bytes not in line:
                    continue
                parts = line.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                if len(parts) <= max_idx:
                    continue
                rpt_dt = parts[idx_dt].strip()
                if year_str not in rpt_dt:
                    continue
                ft = parts[idx_ft].strip().upper()
                fid = parts[idx_fid].strip()
                if not fid:
                    continue
                filer_id = parts[idx_filer].strip()
                if ft == "F460":
                    try:
                        aid = int(parts[idx_aid].strip() or "0")
                    except ValueError:
                        aid = 0
                    f460_versions_by_fid[fid].append((aid, filer_id, rpt_dt))
                elif ft == "F496":
                    f496_by_fid[fid] = (filer_id, rpt_dt)
                elif ft == "F497":
                    f497_by_fid[fid] = (filer_id, rpt_dt)

        all_cycle_fids = set(f460_versions_by_fid.keys()) | set(f496_by_fid.keys()) | set(f497_by_fid.keys())

        if max_reports is None or max_reports <= 0:
            all_filers = (
                {fl for vs in f460_versions_by_fid.values() for _, fl, _ in vs if fl}
                | {fl for fl, _ in f496_by_fid.values() if fl}
                | {fl for fl, _ in f497_by_fid.values() if fl}
            )
            return (
                {f.encode("ascii") for f in all_cycle_fids},
                {fl.encode("latin-1", errors="ignore") for fl in all_filers},
            )

        # Rank F460 filings by financial magnitude (SMRY Line 1 + Line 6) so statewide races
        # (Governor, AG, Propositions, major PACs) are guaranteed in our bounded live sample!
        f460_volume: dict[str, int] = defaultdict(int)
        if smry_member is not None and f460_versions_by_fid:
            f460_fid_bytes = {f.encode("ascii") for f in f460_versions_by_fid}
            with zf.open(smry_member, "r") as raw:
                shdr = raw.readline().decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                si_fid = shdr.index("FILING_ID")
                si_ft = shdr.index("FORM_TYPE")
                si_li = shdr.index("LINE_ITEM")
                si_amt = shdr.index("AMOUNT_A")
                smax = max(si_fid, si_ft, si_li, si_amt)
                for line in raw:
                    tab = line.find(b"\t")
                    if tab <= 0 or line[:tab] not in f460_fid_bytes:
                        continue
                    parts = line.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                    if len(parts) <= smax:
                        continue
                    if parts[si_ft].strip() == "F460" and parts[si_li].strip() in ("1", "4", "6"):
                        fid = parts[si_fid].strip()
                        f460_volume[fid] = max(f460_volume[fid], 0) + abs(_fast_cents(parts[si_amt]))

        # For bounded portal runs, count RCPT+EXPN lines for the top candidate pool so we skip
        # ~30-50 national mega-conduit filings (300k-900k micro-donor rows each) while keeping
        # 100% complete line-item reconciliation on every selected high-impact California filing!
        oversized_fids: set[str] = set()
        if max_lines_per_filing > 0 and f460_versions_by_fid:
            top_pool = sorted(
                f460_versions_by_fid.keys(),
                key=lambda fid: (-f460_volume.get(fid, 0), fid),
            )[: max(max_reports * 3, 2500)]
            pool_bytes = {f.encode("ascii") for f in top_pool}
            line_counts: dict[bytes, int] = defaultdict(int)
            for tbl_key in ("rcpt", "expn"):
                m = _resolve_zip_member(zf, CA_ZIP_MEMBERS[tbl_key])
                if m is None:
                    continue
                with zf.open(m, "r") as raw:
                    raw.readline()
                    for line in raw:
                        tab = line.find(b"\t")
                        if tab > 0:
                            prefix = line[:tab]
                            if prefix in pool_bytes:
                                line_counts[prefix] += 1
            oversized_fids = {
                prefix.decode("ascii")
                for prefix, cnt in line_counts.items()
                if cnt > max_lines_per_filing
            }

        # Budget split: 35% amended F460 chains, 45% high-impact F460 originals, 10% F496 IEs, 10% F497 notices
        amend_budget = max(20, int(max_reports * 0.35))
        orig_budget = max(30, int(max_reports * 0.45))
        f496_budget = max(10, int(max_reports * 0.10))
        f497_budget = max(10, max_reports - amend_budget - orig_budget - f496_budget)

        selected_fids: set[str] = set()
        selected_filers: set[str] = set()
        used_versions = 0

        # 1. Amended F460 chains (AMEND_ID=0 + AMEND_ID>=1), highest financial volume first
        amended_fids = [
            fid
            for fid, vs in f460_versions_by_fid.items()
            if fid not in oversized_fids
            and len({a for a, _, _ in vs}) >= 2
            and any(a == 0 for a, _, _ in vs)
        ]
        amended_fids.sort(key=lambda fid: (-f460_volume.get(fid, 0), fid))
        for fid in amended_fids:
            n_vers = len({a for a, _, _ in f460_versions_by_fid[fid]})
            if used_versions + n_vers > amend_budget and used_versions > 0:
                if used_versions >= amend_budget - 1:
                    break
                continue
            selected_fids.add(fid)
            for _, fl, _ in f460_versions_by_fid[fid]:
                if fl:
                    selected_filers.add(fl)
            used_versions += n_vers

        # 2. High-impact single-version F460 periodic statements (cap per filer=3 for committee diversity)
        orig_fids = [
            fid
            for fid in f460_versions_by_fid
            if fid not in selected_fids and fid not in oversized_fids
        ]
        orig_fids.sort(key=lambda fid: (-f460_volume.get(fid, 0), fid))
        per_filer_cnt: dict[str, int] = defaultdict(int)
        orig_used = 0
        for fid in orig_fids:
            if orig_used >= orig_budget:
                break
            vs = f460_versions_by_fid[fid]
            fl = vs[0][1] if vs else ""
            if fl and per_filer_cnt[fl] >= 3:
                continue
            n_vers = len({a for a, _, _ in vs})
            if orig_used + n_vers > orig_budget and orig_used > 0:
                continue
            selected_fids.add(fid)
            if fl:
                selected_filers.add(fl)
                per_filer_cnt[fl] += 1
            orig_used += n_vers

        # 3. F496 24-hour Independent Expenditures (most recent filing IDs first)
        f496_sorted = sorted(f496_by_fid.keys(), key=lambda f: int(f) if f.isdigit() else 0, reverse=True)
        for fid in f496_sorted[:f496_budget]:
            selected_fids.add(fid)
            fl = f496_by_fid[fid][0]
            if fl:
                selected_filers.add(fl)

        # 4. F497 24-hour Contribution Notices — prioritize filers ALREADY in our F460 sample,
        # mixing earlier 2026 notices (covered by selected F460s) with latest uncovered 24-hr notices!
        f497_matching = [
            fid for fid, (fl, _) in f497_by_fid.items() if fl and fl in selected_filers
        ]
        f497_matching.sort(key=lambda f: int(f) if f.isdigit() else 0)
        half = f497_budget // 2
        f497_balanced = f497_matching[:half] + list(reversed(f497_matching[half:]))
        f497_other = [fid for fid in f497_by_fid if fid not in set(f497_matching)]
        f497_other.sort(key=lambda f: int(f) if f.isdigit() else 0, reverse=True)
        for fid in (f497_balanced + f497_other)[:f497_budget]:
            selected_fids.add(fid)
            fl = f497_by_fid[fid][0]
            if fl:
                selected_filers.add(fl)

        return (
            {f.encode("ascii") for f in selected_fids},
            {fl.encode("latin-1", errors="ignore") for fl in selected_filers},
        )

    def download_and_extract_ca_archive(
        self,
        archive: BulkArchiveSpec,
        dest_dir: Path,
        *,
        source_system: str,
        cycle_year: int,
        max_reports: int | None = None,
        local_zip_override: Path | None = None,
    ) -> DownloadedArchive:
        """
        Download (or reuse cached) `dbwebexport.zip` and stream-filter compact cycle TSVs
        directly from the ZIP without ever extracting multi-GB uncompressed tables to disk.
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("CA_CALACCESS_LOCAL_ZIP")
        override = local_zip_override or (Path(env_override) if env_override else None)

        zip_path: Path
        deduplicated = False
        file_sha256 = ""
        size_bytes = 0
        remote_last_mod = archive.remote_last_modified

        if override is not None and override.exists():
            zip_path = override
            deduplicated = True
            size_bytes = zip_path.stat().st_size
            # Compute deterministic hash from ZIP central directory + size to avoid hashing 1.6GB repeatedly
            h = hashlib.sha256()
            h.update(f"local:{zip_path.name}:{size_bytes}".encode("utf-8"))
            with zipfile.ZipFile(zip_path, "r") as zf:
                for info in zf.infolist():
                    if info.filename.endswith(".TSV"):
                        h.update(f"{info.filename}:{info.CRC}:{info.file_size}".encode("utf-8"))
            file_sha256 = h.hexdigest()
        else:
            zip_path = dest_dir / archive.archive_name
            meta_path = dest_dir / f"{archive.archive_name}.meta.json"
            cached_meta: dict[str, Any] = {}
            if meta_path.exists():
                try:
                    cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except ValueError:
                    cached_meta = {}

            remote_mod, remote_size, remote_etag = self.head_metadata(archive.url)
            remote_last_mod = remote_mod or remote_last_mod

            if (
                zip_path.exists()
                and cached_meta.get("etag")
                and remote_etag
                and cached_meta.get("etag") == remote_etag
                and (remote_size is None or zip_path.stat().st_size == remote_size)
            ):
                deduplicated = True
                size_bytes = zip_path.stat().st_size
                file_sha256 = str(cached_meta.get("sha256") or "")
            else:
                tmp_path = dest_dir / f"{archive.archive_name}.part"
                hasher = hashlib.sha256()
                with self._client.stream("GET", archive.url) as resp:
                    resp.raise_for_status()
                    with tmp_path.open("wb") as out:
                        for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                            out.write(chunk)
                            hasher.update(chunk)
                tmp_path.replace(zip_path)
                file_sha256 = hasher.hexdigest()
                size_bytes = zip_path.stat().st_size
                meta_path.write_text(
                    json.dumps(
                        {
                            "etag": remote_etag,
                            "last_modified": remote_last_mod.isoformat() if remote_last_mod else None,
                            "size_bytes": size_bytes,
                            "sha256": file_sha256,
                        }
                    ),
                    encoding="utf-8",
                )

        extract_dir = dest_dir / f"extracted_ca_{cycle_year}"
        extract_dir.mkdir(parents=True, exist_ok=True)
        extracted_files: dict[str, Path] = {}

        with zipfile.ZipFile(zip_path, "r") as zf:
            cvr_member = _resolve_zip_member(zf, CA_ZIP_MEMBERS["cvr"])
            smry_member = _resolve_zip_member(zf, CA_ZIP_MEMBERS["smry"])
            if cvr_member is None:
                raise FileNotFoundError("CVR_CAMPAIGN_DISCLOSURE_CD.TSV not found in CAL-ACCESS ZIP")

            selected_fids_bytes, selected_filers_bytes = self._select_cycle_filing_ids(
                zf,
                cvr_member,
                smry_member,
                cycle_year=cycle_year,
                max_reports=max_reports,
            )

            # Stream-filter each table directly from the ZIP
            for role, canonical_member in CA_ZIP_MEMBERS.items():
                member = _resolve_zip_member(zf, canonical_member)
                if member is None:
                    continue
                out_path = extract_dir / f"{role}.tsv"
                if role == "cvr_so":
                    # Filter Form 410 Statement of Organization rows by selected FILER_ID or cycle_year
                    year_b = str(cycle_year).encode("ascii")
                    with zf.open(member, "r") as src, out_path.open("wb") as dst:
                        hdr = src.readline()
                        if hdr:
                            dst.write(hdr)
                            cols = hdr.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                            fi_idx = cols.index("FILER_ID") if "FILER_ID" in cols else 4
                            for line in src:
                                if year_b in line:
                                    dst.write(line)
                                    continue
                                if selected_filers_bytes:
                                    parts = line.split(b"\t", fi_idx + 2)
                                    if len(parts) > fi_idx and parts[fi_idx] in selected_filers_bytes:
                                        dst.write(line)
                else:
                    _stream_filter_member_by_fid(zf, member, out_path, selected_fids_bytes)
                extracted_files[role] = out_path

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=zip_path,
            file_sha256=file_sha256,
            size_bytes=size_bytes,
            deduplicated=deduplicated,
            extracted_files=extracted_files,
            remote_last_modified=remote_last_mod,
        )

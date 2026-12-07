"""Polite Socrata SODA HTTP client for Washington Public Disclosure Commission (data.wa.gov)."""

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

WA_SOCRATA_BASE = "https://data.wa.gov/resource"
WA_COMMITTEES_DS = "3h9x-7bvm"  # Campaign Finance Summary
WA_REPORTS_DS = "7qr9-q2c9"     # Campaign Finance Reporting History (C3/C4/C6 + metadata JSON)
WA_CONTRIBS_DS = "kv7h-kjye"    # Contributions to Candidates and Political Committees
WA_EXPEND_DS = "tijg-9zyp"      # Expenditures by Candidates and Political Committees
WA_IES_DS = "67cp-h962"         # Independent Campaign Expenditures (Form C6)

WA_DATASET_FILES: dict[str, str] = {
    "committees": "committees.json",
    "reports": "reports.json",
    "contribs": "contribs.json",
    "expend": "expend.json",
    "ies": "ies.json",
}


class WaPdcHttpClient:
    """Polite, retry-capable Socrata SODA v2 client for Washington PDC open datasets."""

    def __init__(
        self,
        *,
        base_url: str = WA_SOCRATA_BASE,
        user_agent: str | None = None,
        app_token: str | None = None,
        timeout_seconds: float = 60.0,
        min_request_interval_seconds: float = 0.08,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.base_url = base_url.rstrip("/")
        self.user_agent = user_agent or settings.user_agent
        self.app_token = app_token or os.environ.get("WA_PDC_APP_TOKEN")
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

    def query_soda(
        self,
        dataset_id: str,
        params: dict[str, str | int],
    ) -> list[dict[str, Any]]:
        """Execute a Socrata SODA query with exponential backoff on transient failures."""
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
                    time.sleep(1.2 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

    def paginate_soda(
        self,
        dataset_id: str,
        *,
        where: str,
        order: str = ":id",
        page_size: int = 10000,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        """Paginate a Socrata dataset cleanly using deterministic $order + $offset."""
        results: list[dict[str, Any]] = []
        offset = 0
        while True:
            limit = page_size
            if max_rows is not None:
                remaining = max_rows - len(results)
                if remaining <= 0:
                    break
                limit = min(limit, remaining)
            batch = self.query_soda(
                dataset_id,
                {
                    "$where": where,
                    "$order": order,
                    "$limit": limit,
                    "$offset": offset,
                },
            )
            if not batch:
                break
            results.extend(batch)
            if len(batch) < limit:
                break
            offset += len(batch)
        return results

    def fetch_latest_receipt_timestamp(self, cycle_year: int) -> datetime | None:
        """Query the latest receipt_date in 7qr9-q2c9 for manifest source_data_through_at."""
        rows = self.query_soda(
            WA_REPORTS_DS,
            {
                "$select": "max(receipt_date) as max_dt",
                "$where": f"election_year='{cycle_year}'",
            },
        )
        if not rows or not rows[0].get("max_dt"):
            return None
        raw = str(rows[0]["max_dt"]).strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    def fetch_recent_reports(
        self,
        *,
        limit: int = 200,
        cycle_year: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fast Tier: fetch the latest C4/C3/C6 filings from 7qr9-q2c9."""
        clauses = ["origin in ('C4','C3','C6')"]
        if cycle_year is not None:
            clauses.append(f"election_year='{cycle_year}'")
        return self.query_soda(
            WA_REPORTS_DS,
            {
                "$where": " AND ".join(clauses),
                "$order": "receipt_date DESC, report_number DESC",
                "$limit": max(1, min(limit, 2000)),
            },
        )

    def fetch_reports_by_numbers(self, report_numbers: list[str]) -> list[dict[str, Any]]:
        """Fetch specific report_number rows from 7qr9-q2c9 in batched IN(...) queries."""
        rows: list[dict[str, Any]] = []
        clean_ids = sorted({r.strip() for r in report_numbers if r and r.strip()})
        for idx in range(0, len(clean_ids), 80):
            chunk = clean_ids[idx : idx + 80]
            in_list = ",".join(f"'{r}'" for r in chunk)
            rows.extend(
                self.query_soda(
                    WA_REPORTS_DS,
                    {
                        "$where": f"report_number in ({in_list})",
                        "$limit": 500,
                    },
                )
            )
        return rows

    def fetch_lines_for_reports(
        self,
        dataset_id: str,
        report_numbers: list[str],
    ) -> list[dict[str, Any]]:
        """Fetch all rows for the given report_numbers from kv7h-kjye, tijg-9zyp, or 67cp-h962."""
        rows: list[dict[str, Any]] = []
        clean_ids = sorted({r.strip() for r in report_numbers if r and r.strip()})
        for idx in range(0, len(clean_ids), 60):
            chunk = clean_ids[idx : idx + 60]
            in_list = ",".join(f"'{r}'" for r in chunk)
            rows.extend(
                self.paginate_soda(
                    dataset_id,
                    where=f"report_number in ({in_list})",
                    order=":id",
                    page_size=20000,
                )
            )
        return rows

    def download_wa_cycle_snapshot(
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
        Build a verified local JSON snapshot for Washington PDC `cycle_year`.

        Supports `local_dir_override` (or env `WA_PDC_LOCAL_DIR`) for deterministic offline tests.
        When `max_reports` is set, fetches a balanced high-impact sample of:
          - ~25% amended C4 chains (including every ancestor in `amends_report` for full diffs)
          - ~45% recent active C4 periodic statements
          - ~20% active C3 bank deposit fast notices (preferring committees with C4s so Notice Coverage links!)
          - ~10% C6 independent expenditure reports (populating v_targeted_ies For/Against!)
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        env_override = os.environ.get("WA_PDC_LOCAL_DIR")
        override_dir = local_dir_override or (Path(env_override) if env_override else None)

        if override_dir is not None and override_dir.exists():
            extracted: dict[str, Path] = {}
            hasher = hashlib.sha256()
            total_size = 0
            for role, fname in WA_DATASET_FILES.items():
                p = override_dir / fname
                if p.exists():
                    extracted[role] = p
                    raw_bytes = p.read_bytes()
                    hasher.update(role.encode("utf-8"))
                    hasher.update(raw_bytes)
                    total_size += len(raw_bytes)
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

        snapshot_dir = dest_dir / f"wa_pdc_{cycle_year}_snapshot"
        snapshot_dir.mkdir(parents=True, exist_ok=True)

        # 1. Fetch all active committees for cycle_year (WA has ~2,500 committees/cycle)
        committees = self.paginate_soda(
            WA_COMMITTEES_DS,
            where=f"election_year='{cycle_year}'",
            order="committee_id ASC",
            page_size=10000,
        )

        # 2. Fetch reports (full cycle or balanced high-impact sample)
        if max_reports is not None and max_reports > 0:
            amended_budget = max(20, int(max_reports * 0.25))
            c4_budget = max(40, int(max_reports * 0.45))
            c3_budget = max(20, int(max_reports * 0.20))
            c6_budget = max(10, max_reports - amended_budget - c4_budget - c3_budget)

            # 2a. Amended C4 reports + walk ancestor chain so diffs have original & amended versions
            amended_c4s = self.query_soda(
                WA_REPORTS_DS,
                {
                    "$where": (
                        f"election_year='{cycle_year}' AND origin='C4' "
                        "AND amends_report IS NOT NULL AND amended_by_report IS NULL "
                        "AND metadata IS NOT NULL"
                    ),
                    "$order": "receipt_date DESC, report_number DESC",
                    "$limit": max(10, amended_budget // 2),
                },
            )
            reports_by_no: dict[str, dict[str, Any]] = {
                str(r["report_number"]): r for r in amended_c4s if r.get("report_number")
            }

            # Walk amends_report pointers (up to 4 hops) to fetch original + intermediate versions
            frontier = {
                str(r["amends_report"]).strip()
                for r in amended_c4s
                if r.get("amends_report") and str(r["amends_report"]).strip() not in reports_by_no
            }
            for _ in range(4):
                if not frontier:
                    break
                ancestors = self.fetch_reports_by_numbers(sorted(frontier))
                next_frontier: set[str] = set()
                for anc in ancestors:
                    rno = str(anc.get("report_number") or "").strip()
                    if rno and rno not in reports_by_no:
                        reports_by_no[rno] = anc
                        prev = str(anc.get("amends_report") or "").strip()
                        if prev and prev not in reports_by_no:
                            next_frontier.add(prev)
                frontier = next_frontier

            # 2b. Recent active C4 periodic reports (leave room for C3 + C6 budgets)
            c4_cap = max(10, max_reports - len(reports_by_no) - c3_budget - c6_budget)
            active_c4s = self.query_soda(
                WA_REPORTS_DS,
                {
                    "$where": (
                        f"election_year='{cycle_year}' AND origin='C4' "
                        "AND amended_by_report IS NULL AND metadata IS NOT NULL"
                    ),
                    "$order": "receipt_date DESC, report_number DESC",
                    "$limit": c4_cap + 150,
                },
            )
            added_c4 = 0
            for r in active_c4s:
                rno = str(r.get("report_number") or "").strip()
                if not rno or rno in reports_by_no:
                    continue
                reports_by_no[rno] = r
                added_c4 += 1
                if added_c4 >= c4_cap:
                    break

            # 2c. Active C3 deposit notices — prioritize committees already in our C4 sample
            # so Notice Coverage Rule links C3 -> covering C4 cleanly!
            c4_committee_ids = sorted(
                {
                    str(r.get("committee_id")).strip()
                    for r in reports_by_no.values()
                    if r.get("origin") == "C4" and r.get("committee_id")
                }
            )[:120]
            c3_rows: list[dict[str, Any]] = []
            if c4_committee_ids:
                cid_in = ",".join(f"'{cid}'" for cid in c4_committee_ids)
                c3_rows = self.query_soda(
                    WA_REPORTS_DS,
                    {
                        "$where": (
                            f"election_year='{cycle_year}' AND origin='C3' "
                            f"AND amended_by_report IS NULL AND metadata IS NOT NULL "
                            f"AND committee_id in ({cid_in})"
                        ),
                        "$order": "receipt_date DESC, report_number DESC",
                        "$limit": c3_budget,
                    },
                )
            if len(c3_rows) < c3_budget:
                extra_c3 = self.query_soda(
                    WA_REPORTS_DS,
                    {
                        "$where": (
                            f"election_year='{cycle_year}' AND origin='C3' "
                            "AND amended_by_report IS NULL AND metadata IS NOT NULL"
                        ),
                        "$order": "receipt_date DESC, report_number DESC",
                        "$limit": c3_budget - len(c3_rows),
                    },
                )
                c3_rows.extend(extra_c3)
            for r in c3_rows[:c3_budget]:
                rno = str(r.get("report_number") or "").strip()
                if rno and rno not in reports_by_no:
                    reports_by_no[rno] = r

            # 2d. C6 independent expenditure reports
            c6_rows = self.query_soda(
                WA_REPORTS_DS,
                {
                    "$where": f"election_year='{cycle_year}' AND origin='C6'",
                    "$order": "receipt_date DESC, report_number DESC",
                    "$limit": c6_budget,
                },
            )
            for r in c6_rows:
                rno = str(r.get("report_number") or "").strip()
                if rno and rno not in reports_by_no:
                    reports_by_no[rno] = r

            reports = list(reports_by_no.values())

            # 3a. Bounded run: fetch itemized rows strictly for selected report_numbers
            c3_c4_active_rnos = [
                str(r["report_number"]).strip()
                for r in reports
                if r.get("origin") in ("C3", "C4")
                and r.get("report_number")
                and not r.get("amended_by_report")
            ]
            c4_active_rnos = [
                str(r["report_number"]).strip()
                for r in reports
                if r.get("origin") == "C4"
                and r.get("report_number")
                and not r.get("amended_by_report")
            ]
            c6_rnos = [
                str(r["report_number"]).strip().removeprefix("C6-").removeprefix("c6-")
                for r in reports
                if r.get("origin") == "C6" and r.get("report_number")
            ]

            contribs = (
                self.fetch_lines_for_reports(WA_CONTRIBS_DS, c3_c4_active_rnos)
                if c3_c4_active_rnos
                else []
            )
            expend = (
                self.fetch_lines_for_reports(WA_EXPEND_DS, c4_active_rnos)
                if c4_active_rnos
                else []
            )
            ies = (
                self.fetch_lines_for_reports(WA_IES_DS, c6_rnos)
                if c6_rnos
                else []
            )
        else:
            # Full-cycle run: paginate directly by election_year (~15 HTTP requests total vs 1,000+ IN-lists!)
            reports = self.paginate_soda(
                WA_REPORTS_DS,
                where=f"election_year='{cycle_year}' AND origin in ('C4','C3','C6')",
                order="receipt_date ASC, report_number ASC",
                page_size=25000,
            )
            contribs = self.paginate_soda(
                WA_CONTRIBS_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                page_size=50000,
            )
            expend = self.paginate_soda(
                WA_EXPEND_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                page_size=50000,
            )
            ies = self.paginate_soda(
                WA_IES_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                page_size=50000,
            )

        payloads: dict[str, list[dict[str, Any]]] = {
            "committees": committees,
            "reports": reports,
            "contribs": contribs,
            "expend": expend,
            "ies": ies,
        }

        extracted_files: dict[str, Path] = {}
        hasher = hashlib.sha256()
        total_size = 0
        for role, rows in payloads.items():
            fpath = snapshot_dir / WA_DATASET_FILES[role]
            encoded = json.dumps(rows, separators=(",", ":"), sort_keys=True).encode("utf-8")
            fpath.write_bytes(encoded)
            extracted_files[role] = fpath
            hasher.update(role.encode("utf-8"))
            hasher.update(encoded)
            total_size += len(encoded)

        return DownloadedArchive(
            archive_name=archive.archive_name,
            source_system=source_system,
            local_path=snapshot_dir,
            file_sha256=hasher.hexdigest(),
            size_bytes=total_size,
            deduplicated=False,
            extracted_files=extracted_files,
            remote_last_modified=archive.remote_last_modified,
        )

"""Polite Socrata SODA HTTP client for Washington Public Disclosure Commission (data.wa.gov)."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import ssl
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import httpx

try:
    import certifi as _certifi
except ImportError:  # pragma: no cover
    _certifi = None

from adapters.base import BulkArchiveSpec, DownloadedArchive
from odp.config import get_settings

WA_SOCRATA_BASE = "https://data.wa.gov/resource"
WA_COMMITTEES_DS = "3h9x-7bvm"  # Campaign Finance Summary
WA_REPORTS_DS = "7qr9-q2c9"     # Campaign Finance Reporting History (C3/C4/C6 + metadata JSON)
WA_CONTRIBS_DS = "kv7h-kjye"    # Contributions to Candidates and Political Committees
WA_EXPEND_DS = "tijg-9zyp"      # Expenditures by Candidates and Political Committees
WA_IES_DS = "67cp-h962"         # Independent Campaign Expenditures (Form C6)
WA_LOANS_DS = "d2ig-r3q4"       # Loans to Candidates and Political Committees (Schedule L.1-L.3)
WA_CALENDAR_DS = "uwe8-9un3"    # Official PDC Reporting Dates (holiday/weekend-adjusted)

WA_DATASET_FILES: dict[str, str] = {
    "committees": "committees.json",
    "reports": "reports.json",
    "contribs": "contribs.json",
    "expend": "expend.json",
    "ies": "ies.json",
    "loans": "loans.json",
    "userdata": "userdata.json",
}

WA_USERDATA_URL_TEMPLATE = "https://my.pdc.wa.gov/public/service/reports/{report_number}/userdata"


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
        self.userdata_min_interval = 1.02  # Strictly obey <= 1 req/s on my.pdc.wa.gov/public/
        self.max_retries = max_retries
        self._last_req_ts = 0.0
        self._last_userdata_ts = 0.0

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

    def fetch_soda_csv(
        self,
        dataset_id: str,
        *,
        where: str,
        order: str = ":id",
        limit: int = 500000,
    ) -> list[dict[str, Any]]:
        """
        Stream a full-cycle Socrata dataset over CSV in a single HTTP request (~10x faster than
        deep $offset JSON pagination while returning identical SODA column names).
        """
        url = f"{self.base_url}/{dataset_id}.csv"
        params: dict[str, str | int] = {
            "$where": where,
            "$order": order,
            "$limit": limit,
        }
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._pace()
            try:
                rows: list[dict[str, Any]] = []
                with self._client.stream(
                    "GET",
                    url,
                    params=params,
                    headers={"Accept": "text/csv"},
                    timeout=httpx.Timeout(180.0, connect=20.0),
                ) as resp:
                    if resp.status_code in (429, 500, 502, 503, 504):
                        time.sleep(2.0 * (2**attempt))
                        continue
                    resp.raise_for_status()
                    text_chunks = [chunk for chunk in resp.iter_text()]
                reader = csv.DictReader(io.StringIO("".join(text_chunks)))
                for row in reader:
                    rows.append({k: (v if v != "" else None) for k, v in row.items() if k})
                return rows
            except (httpx.HTTPError, csv.Error, ValueError) as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(2.0 * (2**attempt))
                    continue
                raise
        if last_exc:
            raise last_exc
        return []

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

    def fetch_report_userdata(
        self,
        report_number: str,
        *,
        cache_dir: Path | None = None,
    ) -> dict[str, Any] | None:
        """
        Fetch full version-specific JSON from https://my.pdc.wa.gov/public/service/reports/{id}/userdata.

        Anonymous endpoint permitted by my.pdc.wa.gov/robots.txt (/public/). Uses stdlib urllib.request
        with an honest identifying User-Agent, strict <= 1 req/sec pacing, and optional disk caching so
        superseded reports retain their original line items across amendments.
        """
        rno = str(report_number).strip()
        if not rno or not rno.isdigit():
            return None

        cache_path: Path | None = None
        if cache_dir is not None:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache_path = cache_dir / f"{rno}.json"
            if cache_path.exists():
                try:
                    cached = json.loads(cache_path.read_text(encoding="utf-8"))
                    return cached if isinstance(cached, dict) else None
                except ValueError:
                    pass

        elapsed = time.monotonic() - self._last_userdata_ts
        if elapsed < self.userdata_min_interval:
            time.sleep(self.userdata_min_interval - elapsed)
        self._last_userdata_ts = time.monotonic()

        url = WA_USERDATA_URL_TEMPLATE.format(report_number=rno)
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "application/json",
            },
        )
        ssl_ctx = (
            ssl.create_default_context(cafile=_certifi.where())
            if _certifi is not None
            else ssl.create_default_context()
        )
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, context=ssl_ctx, timeout=25.0) as resp:
                    if resp.status != 200:
                        return None
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if not isinstance(data, dict) or not isinstance(data.get("user_data"), dict):
                        return None
                    if cache_path is not None:
                        cache_path.write_text(
                            json.dumps(data, separators=(",", ":")), encoding="utf-8"
                        )
                    return data
            except urllib.error.HTTPError as exc:
                if exc.code in (429, 500, 502, 503, 504) and attempt == 0:
                    time.sleep(2.0)
                    continue
                return None
            except (urllib.error.URLError, TimeoutError, ValueError):
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                return None
        return None

    def fetch_recent_reports(
        self,
        *,
        limit: int = 200,
        cycle_year: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fast Tier: fetch latest updated C4/C3/C6 filings ordered by Socrata :updated_at DESC."""
        clauses = ["origin in ('C4','C3','C6')"]
        if cycle_year is not None:
            clauses.append(f"election_year='{cycle_year}'")
        return self.query_soda(
            WA_REPORTS_DS,
            {
                "$where": " AND ".join(clauses),
                "$order": ":updated_at DESC, report_number DESC",
                "$limit": max(1, min(limit, 2000)),
            },
        )

    def fetch_reporting_calendar(self, cycle_year: int) -> list[dict[str, Any]]:
        """Fetch official holiday/weekend-adjusted C-4 due dates from PDC dataset uwe8-9un3."""
        return self.query_soda(
            WA_CALENDAR_DS,
            {
                "$where": (
                    f"report_type='C4' AND due_date >= '{cycle_year}-01-01' "
                    f"AND due_date <= '{cycle_year + 1}-02-01'"
                ),
                "$order": "due_date ASC",
                "$limit": 200,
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
        max_userdata_fetches: int = 200,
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
            loans = (
                self.fetch_lines_for_reports(WA_LOANS_DS, c3_c4_active_rnos)
                if c3_c4_active_rnos
                else []
            )
        else:
            # Full-cycle run: stream full-cycle Socrata CSVs in 5 single requests (~60s vs 11m!)
            reports = self.fetch_soda_csv(
                WA_REPORTS_DS,
                where=f"election_year='{cycle_year}' AND origin in ('C4','C3','C6')",
                order="receipt_date ASC, report_number ASC",
                limit=500000,
            )
            contribs = self.fetch_soda_csv(
                WA_CONTRIBS_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                limit=1000000,
            )
            expend = self.fetch_soda_csv(
                WA_EXPEND_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                limit=1000000,
            )
            ies = self.fetch_soda_csv(
                WA_IES_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                limit=500000,
            )
            loans = self.fetch_soda_csv(
                WA_LOANS_DS,
                where=f"election_year='{cycle_year}'",
                order=":id",
                limit=500000,
            )

        # 4. Backfill line items from my.pdc.wa.gov/public/service/reports/{id}/userdata (<= 1 req/s,
        #    disk-cached) for:
        #    (a) Any active C3/C4 where Socrata kv7h-kjye/tijg-9zyp + d2ig-r3q4 still disagrees with
        #        metadata.sums (e.g., D-PYMT debt payments omitted by tijg-9zyp, credit_expenditures
        #        mixed into A/GT50, pre-2024 expenses_under_50, or C3 unexported small/personal sums);
        #    (b) Superseded C3/C4 versions (amended_by_report IS NOT NULL) whose line items Socrata
        #        purged once amended, prioritized newest-first, plus direct active replacement C4s so
        #        both sides of recent C4->C4 diffs carry complete lines & C3-DEP misc_receipts!
        userdata_map: dict[str, Any] = {}
        userdata_cache_dir = dest_dir / "userdata_cache"

        def _cents(val: Any) -> int:
            if val is None or val == "":
                return 0
            try:
                return int(
                    (Decimal(str(val).strip().replace(",", "").replace("$", "")) * 100).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
            except InvalidOperation:
                return 0

        def _load_or_fetch_userdata(rno: str, *, budget: list[int]) -> bool:
            if rno in userdata_map:
                return True
            cached_file = userdata_cache_dir / f"{rno}.json"
            if cached_file.exists():
                ud = self.fetch_report_userdata(rno, cache_dir=userdata_cache_dir)
                if ud is not None:
                    userdata_map[rno] = ud
                    return True
                return False
            if budget[0] <= 0:
                return False
            ud = self.fetch_report_userdata(rno, cache_dir=userdata_cache_dir)
            budget[0] -= 1
            if ud is not None:
                userdata_map[rno] = ud
                return True
            return False

        # 4a. Identify active C3/C4 Socrata reconciliation edge cases (~140 reports in an entire cycle)
        c3_socrata_in: dict[str, int] = defaultdict(int)
        c4_socrata_inkind: dict[str, int] = defaultdict(int)
        for row in contribs:
            rno = str(row.get("report_number") or "").strip()
            orig = str(row.get("origin") or "").strip().upper()
            if not rno or orig in ("L.2", "C.1", "C.2", "C.3"):
                continue
            amt = _cents(row.get("amount"))
            c3_socrata_in[rno] += amt
            if orig == "B.1" or str(row.get("cash_or_in_kind") or "").lower().startswith("in-kind"):
                c4_socrata_inkind[rno] += amt
        for row in loans:
            rno = str(row.get("report_number") or "").strip()
            if not rno:
                continue
            if (
                str(row.get("transaction_type") or "").strip() == "Received"
                and str(row.get("cash_or_in_kind") or "").strip() == "Cash"
                and str(row.get("carry_forward_loan") or "").strip() != "Yes"
            ):
                c3_socrata_in[rno] += _cents(row.get("amount"))
        c4_socrata_out: dict[str, int] = defaultdict(int)
        for row in expend:
            rno = str(row.get("report_number") or "").strip()
            orig = str(row.get("origin") or "").strip().upper()
            if not rno or orig in ("L.2", "C.1", "C.2", "C.3"):
                continue
            c4_socrata_out[rno] += _cents(row.get("amount"))

        reconcile_rnos: list[str] = []
        for r in reports:
            rno = str(r.get("report_number") or "").strip()
            orig = str(r.get("origin") or "").strip().upper()
            if not rno or not rno.isdigit() or r.get("amended_by_report") or orig not in ("C3", "C4"):
                continue
            raw_meta = r.get("metadata")
            if not raw_meta:
                continue
            try:
                parsed_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else raw_meta
                sums = parsed_meta.get("sums") if isinstance(parsed_meta, dict) else None
            except ValueError:
                sums = None
            if not isinstance(sums, dict):
                continue
            if orig == "C3":
                cover_in = sum(
                    _cents((sums.get(k) or {}).get("amount"))
                    for k in ("itemized_contributions", "small", "personal", "anonymous", "loans", "misc_auction")
                )
                if c3_socrata_in.get(rno, 0) != cover_in:
                    reconcile_rnos.append(rno)
            else:
                exp_s = sums.get("expenditures") if isinstance(sums.get("expenditures"), dict) else {}
                rcp_s = sums.get("receipts") if isinstance(sums.get("receipts"), dict) else {}
                cover_out = _cents((exp_s.get("total_expenditures") or {}).get("amount"))
                credit_exp = _cents((exp_s.get("credit_expenditures") or {}).get("amount"))
                cover_ik = _cents((rcp_s.get("inkind_receipts") or {}).get("amount"))
                out_diff = cover_out - c4_socrata_out.get(rno, 0)
                if (out_diff != 0 and not (credit_exp != 0 and out_diff == -credit_exp)) or (
                    c4_socrata_inkind.get(rno, 0) != cover_ik
                ):
                    reconcile_rnos.append(rno)

        reconcile_budget = [max(500, max_userdata_fetches)]
        for rno in reconcile_rnos:
            _load_or_fetch_userdata(rno, budget=reconcile_budget)

        # 4b. Fetch superseded C3/C4 reports + newest active replacement C4s (up to max_userdata_fetches)
        if max_userdata_fetches > 0:
            superseded_candidates = [
                r
                for r in reports
                if r.get("origin") in ("C4", "C3")
                and r.get("report_number")
                and r.get("amended_by_report")
                and str(r["report_number"]).strip().isdigit()
            ]
            superseded_candidates.sort(
                key=lambda r: (str(r.get("receipt_date") or ""), str(r.get("report_number") or "")),
                reverse=True,
            )
            superseded_budget = [max_userdata_fetches]
            active_replacements_to_fetch: list[str] = []
            for r in superseded_candidates:
                rno = str(r["report_number"]).strip()
                ok = _load_or_fetch_userdata(rno, budget=superseded_budget)
                if ok and r.get("origin") == "C4" and len(active_replacements_to_fetch) < 40:
                    rep = str(r.get("amended_by_report") or "").strip()
                    if rep.isdigit() and rep not in userdata_map:
                        active_replacements_to_fetch.append(rep)
            # Also attach userdata (for C3-DEP misc_receipts) on newest active C4 replacements
            replacement_budget = [min(40, max_userdata_fetches // 4)]
            for rep_rno in active_replacements_to_fetch:
                _load_or_fetch_userdata(rep_rno, budget=replacement_budget)

        payloads: dict[str, Any] = {
            "committees": committees,
            "reports": reports,
            "contribs": contribs,
            "expend": expend,
            "ies": ies,
            "loans": loans,
            "userdata": userdata_map,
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

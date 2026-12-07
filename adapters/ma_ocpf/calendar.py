"""Massachusetts OCPF filing deadlines, statutory calendar rules, and non-filer referral loader."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.ma_ocpf.client import MaOcpfHttpClient
from adapters.ma_ocpf.parser import MA_SOURCE_SYSTEM, clean_cpf_id, clean_str, parse_ocpf_date

MA_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class StatutoryDeadline:
    code: str
    description: str
    report_family: str
    filing_year: int
    period_start: date | None
    period_end: date | None
    due_at: datetime
    source_note: str


def next_business_day(d: date) -> date:
    """Roll Saturday/Sunday statutory deadlines to Monday per M.G.L. c. 4 s. 9."""
    if d.weekday() == 5:  # Saturday -> Monday
        return d + timedelta(days=2)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _end_of_day_utc(d: date) -> datetime:
    """Convert MA local filing deadline date (11:59 PM ET) to UTC."""
    return datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=MA_TZ).astimezone(timezone.utc)


def _map_deadline_family(description: str, code: str = "") -> str:
    txt = f"{description} {code}".lower()
    if "year-end" in txt or "year end" in txt or "-ye" in txt:
        return "year_end"
    if "pre-primary" in txt or "pre primary" in txt or "pre-preliminary" in txt:
        return "pre_primary"
    if "pre-election" in txt or "pre election" in txt:
        return "pre_election"
    if "post-election" in txt or "post election" in txt:
        return "post_election"
    if "mid-year" in txt or "mid year" in txt:
        return "other"
    return "other"


def statutory_ma_deadlines(cycle_year: int) -> list[StatutoryDeadline]:
    """Statutory MA OCPF baseline filing deadlines (M.G.L. c. 55 s. 18)."""
    return [
        StatutoryDeadline(
            code=f"01-{cycle_year}-YE",
            description=f"{cycle_year} Year-End",
            report_family="year_end",
            filing_year=cycle_year,
            period_start=date(cycle_year, 1, 1),
            period_end=date(cycle_year, 12, 31),
            due_at=_end_of_day_utc(next_business_day(date(cycle_year + 1, 1, 20))),
            source_note="M.G.L. c. 55 s. 18 statutory Year-End deadline (Jan 20, next business day)",
        )
    ]


def fetch_official_deadlines(
    client: MaOcpfHttpClient,
    cycle_year: int,
) -> list[StatutoryDeadline]:
    """Fetch official deadlines from api.ocpf.us/filingDeadlines, augmented by statutory rules."""
    deadlines_by_key: dict[tuple[str, date], StatutoryDeadline] = {}

    for rule in statutory_ma_deadlines(cycle_year):
        deadlines_by_key[(rule.report_family, rule.due_at.date())] = rule

    try:
        payload = client.get_json("/filingDeadlines")
    except Exception:
        payload = None

    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_year = item.get("reportYear")
            if raw_year is not None and str(raw_year).isdigit() and int(raw_year) != cycle_year:
                continue
            due_date = parse_ocpf_date(item.get("deadlineDisplay"))
            if due_date is None:
                continue
            desc = clean_str(item.get("description")) or clean_str(
                item.get("filingPeriodTypeDescription")
            ) or "OCPF Filing Deadline"
            code = clean_str(item.get("code")) or ""
            family = _map_deadline_family(desc, code)
            deadlines_by_key[(family, due_date)] = StatutoryDeadline(
                code=code or f"OCPF-{cycle_year}-{family}",
                description=desc,
                report_family=family,
                filing_year=cycle_year,
                period_start=parse_ocpf_date(item.get("startDateDisplay")),
                period_end=parse_ocpf_date(item.get("endDateDisplay")),
                due_at=_end_of_day_utc(due_date),
                source_note=f"OCPF /filingDeadlines ({code or desc})",
            )

    return sorted(deadlines_by_key.values(), key=lambda d: d.due_at)


def fetch_nonfiler_rules(client: MaOcpfHttpClient) -> list[ExpectedFilingRule]:
    """Fetch official non-filer referrals from api.ocpf.us/legal/nonfilers."""
    try:
        payload = client.get_json("/legal/nonfilers")
    except Exception:
        return []

    if not isinstance(payload, list):
        return []

    rules: list[ExpectedFilingRule] = []
    seen: set[tuple[str, str, int, datetime]] = set()

    for item in payload:
        if not isinstance(item, dict):
            continue
        cpf_id = clean_cpf_id(item.get("cpfId"))
        if not cpf_id:
            continue
        committee_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{cpf_id}"
        referral_date = clean_str(item.get("referralDate")) or ""
        expected_reports = item.get("expectedReports") or []
        if not isinstance(expected_reports, list):
            continue
        for er in expected_reports:
            if not isinstance(er, dict):
                continue
            rep_desc = clean_str(er.get("reportTypeDescription")) or "Year-End Report"
            raw_year = er.get("reportYear")
            if raw_year is None or not str(raw_year).isdigit():
                continue
            rep_year = int(raw_year)
            family = _map_deadline_family(rep_desc)
            if family == "year_end":
                p_start = date(rep_year, 1, 1)
                p_end = date(rep_year, 12, 31)
                due_at = _end_of_day_utc(date(rep_year + 1, 1, 20))
            else:
                p_start = date(rep_year, 1, 1)
                p_end = date(rep_year, 12, 31)
                due_at = _end_of_day_utc(date(rep_year + 1, 1, 20))

            dedupe_key = (committee_ns_id, family, rep_year, due_at)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            note = (
                f"OCPF /legal/nonfilers referral (referred {referral_date})"
                if referral_date
                else "OCPF /legal/nonfilers referral"
            )
            rules.append(
                ExpectedFilingRule(
                    source_system=MA_SOURCE_SYSTEM,
                    committee_ns_id=committee_ns_id,
                    report_family=family,
                    filing_year=rep_year,
                    period_start=p_start,
                    period_end=p_end,
                    due_at=due_at,
                    export_lag_grace_hours=24,
                    source_note=note,
                    status_hint="missing_overdue",
                )
            )
    return rules


def build_expected_filing_calendar(
    client: MaOcpfHttpClient,
    cycle_year: int,
    *,
    active_committee_ns_ids: list[str] | None = None,
    cached_all_filers_path: Path | None = None,
) -> list[ExpectedFilingRule]:
    """Build ExpectedFilingRule list combining OCPF deadlines and official non-filer referrals."""
    rules: list[ExpectedFilingRule] = []
    seen: set[tuple[str, str, int, datetime]] = set()

    for nf_rule in fetch_nonfiler_rules(client):
        key = (
            nf_rule.committee_ns_id,
            nf_rule.report_family,
            nf_rule.filing_year,
            nf_rule.due_at,
        )
        if key not in seen:
            seen.add(key)
            rules.append(nf_rule)

    deadlines = fetch_official_deadlines(client, cycle_year)
    committee_ids: list[str] = list(active_committee_ns_ids or [])

    if not committee_ids and cached_all_filers_path and cached_all_filers_path.exists():
        from adapters.ma_ocpf.parser import parse_all_filers_tsv

        for comm in parse_all_filers_tsv(cached_all_filers_path):
            if comm.is_active and comm.committee_type != "bank":
                committee_ids.append(comm.committee_ns_id)

    for committee_ns_id in committee_ids:
        for dl in deadlines:
            # Universal statutory obligation across active MA non-bank committees is Year-End
            if dl.report_family != "year_end":
                continue
            key = (committee_ns_id, dl.report_family, dl.filing_year, dl.due_at)
            if key in seen:
                continue
            seen.add(key)
            rules.append(
                ExpectedFilingRule(
                    source_system=MA_SOURCE_SYSTEM,
                    committee_ns_id=committee_ns_id,
                    report_family=dl.report_family,
                    filing_year=dl.filing_year,
                    period_start=dl.period_start,
                    period_end=dl.period_end,
                    due_at=dl.due_at,
                    export_lag_grace_hours=24,
                    source_note=dl.source_note,
                    status_hint="upcoming",
                )
            )

    return rules

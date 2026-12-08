"""New Mexico SOS CFIS 2026 statutory filing calendar (America/Denver MT)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.nm_cfis.parser import NM_SOURCE_SYSTEM

NM_TZ = ZoneInfo("America/Denver")

# Observed New Mexico state holidays in 2026-2027 affecting business-day rollover
_NM_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 10, 12),
        date(2026, 11, 11),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
    }
)


def _next_business_day(d: date) -> date:
    cur = d
    while cur.weekday() >= 5 or cur in _NM_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _mt_end_of_day_utc(d: date) -> datetime:
    rolled = _next_business_day(d)
    local_dt = datetime(rolled.year, rolled.month, rolled.day, 23, 59, 59, tzinfo=NM_TZ)
    return local_dt.astimezone(timezone.utc)


def build_nm_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate New Mexico SOS CFIS 2026 Campaign Reporting Act deadlines (NMSA 1978 § 1-19-29)
    in Mountain Time (`America/Denver`) with next-business-day rollover.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    if not selected:
        return []

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "pre_primary",
            date(cycle_year - 1, 10, 7),
            date(cycle_year, 4, 6),
            _mt_end_of_day_utc(date(cycle_year, 4, 13)),
            f"NM CFIS {cycle_year} First Primary Report (Second Monday in April)",
        ),
        (
            "pre_primary",
            date(cycle_year, 4, 7),
            date(cycle_year, 5, 4),
            _mt_end_of_day_utc(date(cycle_year, 5, 11)),
            f"NM CFIS {cycle_year} Second Primary Report (Second Monday in May)",
        ),
        (
            "pre_primary",
            date(cycle_year, 5, 5),
            date(cycle_year, 5, 26),
            _mt_end_of_day_utc(date(cycle_year, 5, 28)),
            f"NM CFIS {cycle_year} Third Primary Report (Thursday before Primary)",
        ),
        (
            "pre_primary",
            date(cycle_year, 5, 27),
            date(cycle_year, 6, 27),
            _mt_end_of_day_utc(date(cycle_year, 7, 2)),
            f"NM CFIS {cycle_year} Fourth Primary Report (30 Days Post-Primary)",
        ),
        (
            "pre_election",
            date(cycle_year, 6, 28),
            date(cycle_year, 9, 7),
            _mt_end_of_day_utc(date(cycle_year, 9, 14)),
            f"NM CFIS {cycle_year} First General Report (Second Monday in September)",
        ),
        (
            "pre_election",
            date(cycle_year, 9, 8),
            date(cycle_year, 10, 5),
            _mt_end_of_day_utc(date(cycle_year, 10, 12)),
            f"NM CFIS {cycle_year} Second General Report (Second Monday in October)",
        ),
        (
            "pre_election",
            date(cycle_year, 10, 6),
            date(cycle_year, 10, 27),
            _mt_end_of_day_utc(date(cycle_year, 10, 29)),
            f"NM CFIS {cycle_year} Third General Report (Thursday before General)",
        ),
        (
            "pre_election",
            date(cycle_year, 10, 28),
            date(cycle_year, 12, 3),
            _mt_end_of_day_utc(date(cycle_year, 12, 3)),
            f"NM CFIS {cycle_year} Fourth General Report (30 Days Post-General)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=NM_SOURCE_SYSTEM,
                    committee_ns_id=cid,
                    report_family=family,
                    filing_year=cycle_year,
                    period_start=p_start,
                    period_end=p_end,
                    due_at=due_at,
                    export_lag_grace_hours=24,
                    source_note=note,
                )
            )
    return rules

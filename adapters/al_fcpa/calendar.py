"""Official Alabama Fair Campaign Practices Act (FCPA) statutory filing calendar (America/Chicago)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

AL_TZ = ZoneInfo("America/Chicago")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last_day = date(year, month, py_calendar.monthrange(year, month)[1])
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _al_holidays(year: int) -> frozenset[date]:
    """Alabama statutory state holidays observed by the Secretary of State (Ala. Code § 1-3-8)."""
    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            _nth_weekday(year, 1, 0, 3),           # MLK Jr. / Robert E. Lee Day
            _nth_weekday(year, 2, 0, 3),           # George Washington / Thomas Jefferson Day
            _nth_weekday(year, 4, 0, 4),           # Confederate Memorial Day (4th Mon of Apr)
            _last_weekday(year, 5, 0),             # National Memorial Day
            _nth_weekday(year, 6, 0, 1),           # Jefferson Davis Birthday (1st Mon of Jun)
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            _nth_weekday(year, 9, 0, 1),           # Labor Day
            _nth_weekday(year, 10, 0, 2),          # Columbus Day / American Indian Heritage Day
            date(year, 11, 11),                    # Veterans Day
            _nth_weekday(year, 11, 3, 4),          # Thanksgiving Day
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    holidays = _al_holidays(d.year) | _al_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _nth_business_day_of_month(year: int, month: int, n: int) -> date:
    """Return the n-th Alabama business day of `(year, month)`."""
    holidays = _al_holidays(year)
    cur = date(year, month, 1)
    seen = 0
    while True:
        if cur.weekday() < 5 and cur not in holidays:
            seen += 1
            if seen == n:
                return cur
        cur += timedelta(days=1)


def _end_of_day_al_utc(d: date) -> datetime:
    """Alabama FCPA electronic reports are due by 11:59:59 PM CT (Ala. Code § 17-5-8)."""
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=AL_TZ).astimezone(timezone.utc)


def build_al_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Alabama FCPA statutory filing deadlines (Ala. Code § 17-5-8) in
    `America/Chicago` (CT) with weekend/holiday rollover and 24-hour export-lag grace.

    Alabama FCPA statutory schedule (Ala. Code § 17-5-8(a)-(b)):
      - Prior-Year Annual Report: closes Dec 31 of `cycle_year - 1`, due Jan 31 of `cycle_year`
      - Election-Year Monthly Reports (Jan-Nov): close end of each month, due the 2nd business
        day of the subsequent month (Ala. Code § 17-5-8(a)(1))
      - Year-End Annual Report: closes Dec 31 of `cycle_year`, due Jan 31 of `cycle_year + 1`
        (Ala. Code § 17-5-8(b))
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year - 1, 1, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_al_utc(date(cycle_year, 1, 31)),
            f"AL FCPA {cycle_year - 1} Annual Report (Ala. Code § 17-5-8(b))",
        ),
    ]

    if cycle_year % 2 == 0:
        for month in range(1, 12):
            last_day = py_calendar.monthrange(cycle_year, month)[1]
            p_start = date(cycle_year, month, 1)
            p_end = date(cycle_year, month, last_day)
            due_day = _nth_business_day_of_month(cycle_year, month + 1, 2)
            month_name = py_calendar.month_name[month]
            deadlines.append(
                (
                    "monthly",
                    p_start,
                    p_end,
                    _end_of_day_al_utc(due_day),
                    f"AL FCPA {month_name} {cycle_year} Monthly Report (Ala. Code § 17-5-8(a)(1))",
                )
            )

    deadlines.append(
        (
            "year_end",
            date(cycle_year, 12, 1) if cycle_year % 2 == 0 else date(cycle_year, 1, 1),
            date(cycle_year, 12, 31),
            _end_of_day_al_utc(date(cycle_year + 1, 1, 31)),
            f"AL FCPA {cycle_year} Year-End / Annual Report (Ala. Code § 17-5-8(b))",
        )
    )

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="al_fcpa",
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

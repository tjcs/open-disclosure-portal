"""Official Idaho Secretary of State statutory filing calendar (Idaho Code § 67-6607)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

ID_TZ = ZoneInfo("America/Boise")

# Major federal & Idaho state holidays affecting business-day deadline rollover
def _id_holidays(year: int) -> frozenset[date]:
    def nth_weekday(y: int, m: int, wd: int, n: int) -> date:
        d = date(y, m, 1)
        offset = (wd - d.weekday()) % 7
        return d + timedelta(days=offset + 7 * (n - 1))

    def last_weekday(y: int, m: int, wd: int) -> date:
        last_day = py_calendar.monthrange(y, m)[1]
        d = date(y, m, last_day)
        offset = (d.weekday() - wd) % 7
        return d - timedelta(days=offset)

    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            nth_weekday(year, 1, 0, 3),            # MLK / Idaho Human Rights Day (3rd Mon Jan)
            nth_weekday(year, 2, 0, 3),            # Presidents' Day (3rd Mon Feb)
            last_weekday(year, 5, 0),              # Memorial Day (last Mon May)
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            nth_weekday(year, 9, 0, 1),            # Labor Day (1st Mon Sep)
            nth_weekday(year, 10, 0, 2),           # Columbus Day (2nd Mon Oct)
            date(year, 11, 11),                    # Veterans Day
            nth_weekday(year, 11, 3, 4),           # Thanksgiving (4th Thu Nov)
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    holidays = _id_holidays(d.year) | _id_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _end_of_day_id_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=ID_TZ).astimezone(timezone.utc)


def build_id_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Idaho SOS statutory monthly & year-end filing deadlines (Idaho Code § 67-6607)
    in America/Boise (MT) with weekend/holiday rollover and 24-hour export-lag grace.

    Under Idaho's Sunshine Law (Idaho Code § 67-6607), election-year candidates, political
    committees, and central committees file monthly reports by the 10th of each following
    month (Jan–Nov monthly, Dec / Year-End due Jan 10 of the following year).
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    month_names = (
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    )

    deadlines: list[tuple[str, date, date, datetime, str]] = []
    for month in range(1, 13):
        last_day = py_calendar.monthrange(cycle_year, month)[1]
        p_start = date(cycle_year, month, 1)
        p_end = date(cycle_year, month, last_day)
        due_year = cycle_year + 1 if month == 12 else cycle_year
        due_month = 1 if month == 12 else month + 1
        due_at = _end_of_day_id_utc(date(due_year, due_month, 10))
        family = "year_end" if month == 12 else "monthly"
        label = (
            f"ID SOS {cycle_year} December / Year-End Monthly Report (Idaho Code § 67-6607)"
            if month == 12
            else f"ID SOS {cycle_year} {month_names[month - 1]} Monthly Report (Idaho Code § 67-6607)"
        )
        deadlines.append((family, p_start, p_end, due_at, label))

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="id_sos",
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

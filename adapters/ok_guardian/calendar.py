"""Official Oklahoma Ethics Commission statutory filing calendar (74 O.S. ch. 62, App. Rules 2.100–2.101, America/Chicago)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

OK_TZ = ZoneInfo("America/Chicago")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _first_tuesday_after_first_monday(year: int, month: int) -> date:
    first_monday = _nth_weekday(year, month, 0, 1)
    return first_monday + timedelta(days=1)


def _ok_holidays(year: int) -> frozenset[date]:
    last_may = date(year, 5, py_calendar.monthrange(year, 5)[1])
    memorial = last_may - timedelta(days=(last_may.weekday() - 0) % 7)
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            _nth_weekday(year, 1, 0, 3),           # MLK Day
            _nth_weekday(year, 2, 0, 3),           # Presidents' Day
            memorial,                              # Memorial Day
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            _nth_weekday(year, 9, 0, 1),           # Labor Day
            date(year, 11, 11),                    # Veterans Day
            thanksgiving,                          # Thanksgiving Day
            thanksgiving + timedelta(days=1),      # Day after Thanksgiving (OK state holiday)
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    """Roll weekend or Oklahoma state/federal holiday deadlines to the next business day."""
    holidays = _ok_holidays(d.year) | _ok_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _end_of_day_ok_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=OK_TZ).astimezone(
        timezone.utc
    )


def build_ok_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Oklahoma Ethics Commission statutory periodic & pre-election deadlines
    (74 O.S. ch. 62, App. Rules 2.100–2.101) in `America/Chicago` (CT) with business-day rollover.

    Oklahoma general-election-year schedule:
      - Prior-year Q4 / Year-End Quarterly Report: Oct 1 – Dec 31 (prior year), due Jan 31
      - Q1 Quarterly Report: Jan 1 – Mar 31, due Apr 30
      - Pre-Primary Report: closes 15 days before Primary (3rd Tue of June), due 8 days before Primary
      - Q2 Quarterly Report: Apr 1 – Jun 30, due Jul 31
      - Pre-Runoff Primary Report: closes 15 days before Runoff (4th Tue of August), due 8 days before Runoff
      - Pre-General Report: closes 15 days before General (1st Tue after 1st Mon of Nov), due 8 days before General
      - Year-End / Q4 Quarterly Report: Oct 1 – Dec 31, due Jan 31 of cycle_year + 1
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    primary_date = _nth_weekday(cycle_year, 6, 1, 3)                    # 3rd Tuesday of June (2026-06-16)
    pre_primary_end = primary_date - timedelta(days=15)                 # 2026-06-01
    pre_primary_due = primary_date - timedelta(days=8)                  # 2026-06-08

    runoff_date = _nth_weekday(cycle_year, 8, 1, 4)                     # 4th Tuesday of August (2026-08-25)
    pre_runoff_start = pre_primary_end + timedelta(days=1)
    pre_runoff_end = runoff_date - timedelta(days=15)                   # 2026-08-10
    pre_runoff_due = runoff_date - timedelta(days=8)                    # 2026-08-17

    general_date = _first_tuesday_after_first_monday(cycle_year, 11)    # 2026-11-03
    pre_general_start = pre_runoff_end + timedelta(days=1)
    pre_general_end = general_date - timedelta(days=15)                 # 2026-10-19
    pre_general_due = general_date - timedelta(days=8)                  # 2026-10-26

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year - 1, 10, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_ok_utc(date(cycle_year, 1, 31)),
            f"OK Guardian {cycle_year - 1} Q4 / Year-End Quarterly Report (OK Ethics Rule 2.100)",
        ),
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _end_of_day_ok_utc(date(cycle_year, 4, 30)),
            f"OK Guardian {cycle_year} Q1 Quarterly Report (OK Ethics Rule 2.100)",
        ),
        (
            "pre_primary",
            date(cycle_year, 4, 1),
            pre_primary_end,
            _end_of_day_ok_utc(pre_primary_due),
            f"OK Guardian {cycle_year} Pre-Primary Election Report (OK Ethics Rule 2.101)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _end_of_day_ok_utc(date(cycle_year, 7, 31)),
            f"OK Guardian {cycle_year} Q2 Quarterly Report (OK Ethics Rule 2.100)",
        ),
        (
            "runoff",
            pre_runoff_start,
            pre_runoff_end,
            _end_of_day_ok_utc(pre_runoff_due),
            f"OK Guardian {cycle_year} Pre-Runoff Primary Report (OK Ethics Rule 2.101)",
        ),
        (
            "pre_election",
            pre_general_start,
            pre_general_end,
            _end_of_day_ok_utc(pre_general_due),
            f"OK Guardian {cycle_year} Pre-General Election Report (OK Ethics Rule 2.101)",
        ),
        (
            "year_end",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _end_of_day_ok_utc(date(cycle_year + 1, 1, 31)),
            f"OK Guardian {cycle_year} Q4 / Year-End Quarterly Report (OK Ethics Rule 2.100)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="ok_guardian",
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

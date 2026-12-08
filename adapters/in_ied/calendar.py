"""Official Indiana Election Division statutory filing calendar (Ind. Code § 3-9-5, America/Indianapolis)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

IN_TZ = ZoneInfo("America/Indiana/Indianapolis")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _first_tuesday_after_first_monday(year: int, month: int) -> date:
    first_monday = _nth_weekday(year, month, 0, 1)
    return first_monday + timedelta(days=1)


def _in_holidays(year: int) -> frozenset[date]:
    last_may = date(year, 5, py_calendar.monthrange(year, 5)[1])
    memorial = last_may - timedelta(days=(last_may.weekday() - 0) % 7)
    primary_day = _first_tuesday_after_first_monday(year, 5)
    general_day = _first_tuesday_after_first_monday(year, 11)
    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            _nth_weekday(year, 1, 0, 3),           # MLK Day
            primary_day,                           # Indiana Primary Election Day (state holiday)
            memorial,                              # Memorial Day
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            _nth_weekday(year, 9, 0, 1),           # Labor Day
            _nth_weekday(year, 10, 0, 2),          # Columbus Day
            general_day,                           # General Election Day (state holiday)
            date(year, 11, 11),                    # Veterans Day
            _nth_weekday(year, 11, 3, 4),          # Thanksgiving
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    holidays = _in_holidays(d.year) | _in_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _noon_in_utc(d: date) -> datetime:
    """Indiana statutory campaign finance reports are due at 12:00 noon ET (Ind. Code § 3-9-5-7)."""
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 12, 0, 0, tzinfo=IN_TZ).astimezone(timezone.utc)


def build_in_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Indiana Election Division statutory filing deadlines (Ind. Code § 3-9-5)
    in America/Indianapolis (ET) with weekend/holiday rollover and 24-hour export-lag grace.

    Indiana statutory schedule (Ind. Code §§ 3-9-5-6, 3-9-5-7, 3-9-5-10):
      - Prior-year Annual Report: due 3rd Wednesday of January (12:00 noon ET)
      - Pre-Primary Report: closes 25 days before primary (1st Tue after 1st Mon of May), due 18 days before
      - Pre-Election Report: closes 25 days before general (1st Tue after 1st Mon of Nov), due 18 days before
      - Year-End Annual Report: closes Dec 31, due 3rd Wednesday of January of cycle_year + 1 (12:00 noon ET)
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    prior_annual_due = _nth_weekday(cycle_year, 1, 2, 3)         # 3rd Wednesday of Jan
    primary_date = _first_tuesday_after_first_monday(cycle_year, 5)
    pre_primary_end = primary_date - timedelta(days=25)
    pre_primary_due = primary_date - timedelta(days=18)

    general_date = _first_tuesday_after_first_monday(cycle_year, 11)
    pre_general_start = pre_primary_end + timedelta(days=1)
    pre_general_end = general_date - timedelta(days=25)
    pre_general_due = general_date - timedelta(days=18)

    year_end_start = pre_general_end + timedelta(days=1)
    year_end_due = _nth_weekday(cycle_year + 1, 1, 2, 3)         # 3rd Wednesday of next Jan

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year - 1, 1, 1),
            date(cycle_year - 1, 12, 31),
            _noon_in_utc(prior_annual_due),
            f"IN IED {cycle_year - 1} Annual Report (Ind. Code § 3-9-5-10)",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            pre_primary_end,
            _noon_in_utc(pre_primary_due),
            f"IN IED {cycle_year} Pre-Primary Report (Ind. Code § 3-9-5-6)",
        ),
        (
            "pre_election",
            pre_general_start,
            pre_general_end,
            _noon_in_utc(pre_general_due),
            f"IN IED {cycle_year} Pre-Election Report (Ind. Code § 3-9-5-6)",
        ),
        (
            "year_end",
            year_end_start,
            date(cycle_year, 12, 31),
            _noon_in_utc(year_end_due),
            f"IN IED {cycle_year} Annual / Year-End Report (Ind. Code § 3-9-5-10)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="in_ied",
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

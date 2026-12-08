"""Official Louisiana Campaign Finance Disclosure Act statutory filing calendar (America/Chicago)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

LA_TZ = ZoneInfo("America/Chicago")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last_day = date(year, month, py_calendar.monthrange(year, month)[1])
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _first_tuesday_after_first_monday(year: int, month: int) -> date:
    return _nth_weekday(year, month, 0, 1) + timedelta(days=1)


def _la_holidays(year: int) -> frozenset[date]:
    """Louisiana statutory state holidays (La. R.S. 1:55)."""
    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            _nth_weekday(year, 1, 0, 3),           # MLK Jr. Day
            _nth_weekday(year, 2, 0, 3),           # Presidents' Day
            _last_weekday(year, 5, 0),             # Memorial Day
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            _nth_weekday(year, 9, 0, 1),           # Labor Day
            date(year, 11, 11),                    # Veterans Day
            _nth_weekday(year, 11, 3, 4),          # Thanksgiving Day
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    holidays = _la_holidays(d.year) | _la_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _end_of_day_la_utc(d: date) -> datetime:
    """Louisiana electronic campaign finance reports are due by 11:59:59 PM CT (La. R.S. 18:1495.4)."""
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=LA_TZ).astimezone(timezone.utc)


def build_la_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Louisiana Board of Ethics statutory filing deadlines (La. R.S. 18:1491.6,
    La. R.S. 18:1495.4) in `America/Chicago` (CT) with weekend/holiday rollover and
    24-hour export-lag grace.

    Statutory milestones:
      - Prior-Year Annual / Supplemental Report (`ANN`/`SUP`): closes Dec 31 of `cycle_year - 1`,
        due Feb 15 of `cycle_year` (La. R.S. 18:1491.6(E); 18:1495.4(E))
      - 30th Day Prior to Open Primary (`30P`): closes 40 days before Nov election, due 30 days before
      - 10th Day Prior to Open Primary (`10P`): closes 20 days before Nov election, due 10 days before
      - 10th Day Prior to General / Runoff (`10G`): closes 20 days before 1st Sat of Dec, due 10 days before
      - Year-End Annual Report (`ANN`): closes Dec 31 of `cycle_year`, due Feb 15 of `cycle_year + 1`
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    nov_election = _first_tuesday_after_first_monday(cycle_year, 11)
    dec_runoff = _nth_weekday(cycle_year, 12, 5, 1)  # 1st Saturday of December

    p30_end = nov_election - timedelta(days=40)
    p30_due = nov_election - timedelta(days=30)

    p10_start = p30_end + timedelta(days=1)
    p10_end = nov_election - timedelta(days=20)
    p10_due = nov_election - timedelta(days=10)

    g10_start = p10_end + timedelta(days=1)
    g10_end = dec_runoff - timedelta(days=20)
    g10_due = dec_runoff - timedelta(days=10)

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year - 1, 1, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_la_utc(date(cycle_year, 2, 15)),
            f"LA Ethics {cycle_year - 1} Annual / Supplemental Report (La. R.S. 18:1491.6(E))",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            p30_end,
            _end_of_day_la_utc(p30_due),
            f"LA Ethics {cycle_year} 30-Day Pre-Primary Report (30P, La. R.S. 18:1495.4(B)(4))",
        ),
        (
            "pre_primary",
            p10_start,
            p10_end,
            _end_of_day_la_utc(p10_due),
            f"LA Ethics {cycle_year} 10-Day Pre-Primary Report (10P, La. R.S. 18:1495.4(B)(5))",
        ),
        (
            "pre_election",
            g10_start,
            g10_end,
            _end_of_day_la_utc(g10_due),
            f"LA Ethics {cycle_year} 10-Day Pre-General Report (10G, La. R.S. 18:1495.4(B)(6))",
        ),
        (
            "year_end",
            g10_end + timedelta(days=1),
            date(cycle_year, 12, 31),
            _end_of_day_la_utc(date(cycle_year + 1, 2, 15)),
            f"LA Ethics {cycle_year} Annual Report (La. R.S. 18:1491.6(E); 18:1495.4(E))",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="la_ethics",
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

"""South Carolina State Ethics Commission statutory filing calendar (America/New_York ET)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

SC_SOURCE_SYSTEM = "sc_ethics"
SC_TZ = ZoneInfo("America/New_York")


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th occurrence (1-indexed) of `weekday` (Mon=0..Sun=6) in `(year, month)`."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of `weekday` (Mon=0..Sun=6) in `(year, month)`."""
    if month == 12:
        nxt = date(year + 1, 1, 1)
    else:
        nxt = date(year, month + 1, 1)
    last_day = nxt - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _sc_state_holidays(year: int) -> frozenset[date]:
    """South Carolina state legal holidays (S.C. Code Ann. § 53-5-10)."""
    holidays = {
        date(year, 1, 1),                          # New Year's Day
        _nth_weekday_of_month(year, 1, 0, 3),      # MLK Jr. Day (3rd Mon Jan)
        _nth_weekday_of_month(year, 2, 0, 3),      # Presidents' Day (3rd Mon Feb)
        date(year, 5, 10),                         # Confederate Memorial Day (SC Code § 53-5-10)
        _last_weekday_of_month(year, 5, 0),        # National Memorial Day (last Mon May)
        date(year, 7, 4),                          # Independence Day
        _nth_weekday_of_month(year, 9, 0, 1),      # Labor Day (1st Mon Sep)
        date(year, 11, 11),                        # Veterans Day
        _nth_weekday_of_month(year, 11, 3, 4),     # Thanksgiving (4th Thu Nov)
        _nth_weekday_of_month(year, 11, 3, 4) + timedelta(days=1),  # Day after Thanksgiving
        date(year, 12, 24),                        # Christmas Eve (SC state holiday)
        date(year, 12, 25),                        # Christmas Day
        date(year, 12, 26),                        # Day after Christmas (SC state holiday)
    }
    return frozenset(holidays)


def _next_business_day(d: date) -> date:
    """Roll weekend or SC state holiday deadlines forward to the next business day."""
    cur = d
    holidays = _sc_state_holidays(cur.year) | _sc_state_holidays(cur.year + 1)
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _et_end_of_day_utc(d: date) -> datetime:
    """Return 23:59:59 America/New_York (ET) on the business-day-adjusted date as UTC."""
    rolled = _next_business_day(d)
    return datetime(rolled.year, rolled.month, rolled.day, 23, 59, 59, tzinfo=SC_TZ).astimezone(
        timezone.utc
    )


def _sc_primary_date(cycle_year: int) -> date:
    """South Carolina statewide primary: 2nd Tuesday in June (S.C. Code Ann. § 7-13-40)."""
    return _nth_weekday_of_month(cycle_year, 6, 1, 2)


def _sc_general_election_date(cycle_year: int) -> date:
    """General election: first Tuesday after the first Monday in November."""
    first_mon = _nth_weekday_of_month(cycle_year, 11, 0, 1)
    return first_mon + timedelta(days=1)


def build_sc_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate South Carolina State Ethics Commission statutory campaign disclosure deadlines
    (S.C. Code Ann. § 8-13-1308) in Eastern Time (`America/New_York`) with weekend/SC-holiday
    rollover and a 24-hour export-lag grace window:
      - Quarterly reports due Jan 10 (prior Q4), Apr 10 (Q1), Jul 10 (Q2), Oct 10 (Q3),
        and Jan 10 of cycle_year+1 (Q4)
      - Pre-Election (Primary) report due 15 days before the 2nd Tuesday in June (covering
        through 20 days before the election)
      - Pre-Election (General) report due 15 days before the General Election (covering
        through 20 days before the election)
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
            "quarterly",
            date(cycle_year - 1, 10, 1),
            date(cycle_year - 1, 12, 31),
            _et_end_of_day_utc(date(cycle_year, 1, 10)),
            f"SC Ethics {cycle_year - 1} Quarter 4 Report due Jan 10 (S.C. Code § 8-13-1308)",
        ),
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _et_end_of_day_utc(date(cycle_year, 4, 10)),
            f"SC Ethics {cycle_year} Quarter 1 Report due Apr 10 (S.C. Code § 8-13-1308)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _et_end_of_day_utc(date(cycle_year, 7, 10)),
            f"SC Ethics {cycle_year} Quarter 2 Report due Jul 10 (S.C. Code § 8-13-1308)",
        ),
        (
            "quarterly",
            date(cycle_year, 7, 1),
            date(cycle_year, 9, 30),
            _et_end_of_day_utc(date(cycle_year, 10, 10)),
            f"SC Ethics {cycle_year} Quarter 3 Report due Oct 10 (S.C. Code § 8-13-1308)",
        ),
        (
            "quarterly",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _et_end_of_day_utc(date(cycle_year + 1, 1, 10)),
            f"SC Ethics {cycle_year} Quarter 4 Report due Jan 10, {cycle_year + 1} (S.C. Code § 8-13-1308)",
        ),
    ]

    if cycle_year % 2 == 0:
        primary_dt = _sc_primary_date(cycle_year)
        general_dt = _sc_general_election_date(cycle_year)
        deadlines.extend(
            [
                (
                    "pre_primary",
                    date(cycle_year, 4, 1),
                    primary_dt - timedelta(days=20),
                    _et_end_of_day_utc(primary_dt - timedelta(days=15)),
                    f"SC Ethics {cycle_year} Pre-Election (Primary) Report due 15 days before {primary_dt.isoformat()} (S.C. Code § 8-13-1308)",
                ),
                (
                    "pre_election",
                    date(cycle_year, 7, 1),
                    general_dt - timedelta(days=20),
                    _et_end_of_day_utc(general_dt - timedelta(days=15)),
                    f"SC Ethics {cycle_year} Pre-Election (General) Report due 15 days before {general_dt.isoformat()} (S.C. Code § 8-13-1308)",
                ),
            ]
        )

    deadlines.sort(key=lambda x: x[3])

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=SC_SOURCE_SYSTEM,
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

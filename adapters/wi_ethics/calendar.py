"""Official Wisconsin Ethics Commission statutory filing calendar (Wis. Stat. § 11.0204, CT)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.wi_ethics.parser import WI_SOURCE_SYSTEM

WI_TZ = ZoneInfo("America/Chicago")

# 2025–2027 Wisconsin legal holidays affecting filing rollover (Wis. Stat. § 990.001(4))
_WI_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2025, 1, 1),    # New Year's Day
        date(2025, 1, 20),   # MLK Jr. Day
        date(2025, 5, 26),   # Memorial Day
        date(2025, 7, 4),    # Independence Day
        date(2025, 9, 1),    # Labor Day
        date(2025, 11, 27),  # Thanksgiving Day
        date(2025, 12, 24),  # Christmas Eve (WI state holiday)
        date(2025, 12, 25),  # Christmas Day
        date(2025, 12, 31),  # New Year's Eve (WI state holiday)
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 5, 25),   # Memorial Day
        date(2026, 7, 3),    # Independence Day observed
        date(2026, 7, 4),    # Independence Day
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 26),  # Thanksgiving Day
        date(2026, 12, 24),  # Christmas Eve (WI state holiday)
        date(2026, 12, 25),  # Christmas Day
        date(2026, 12, 31),  # New Year's Eve (WI state holiday)
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # MLK Jr. Day
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Wisconsin legal holiday deadlines to the next business day."""
    cur = d
    while cur.weekday() >= 5 or cur in _WI_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _end_of_day_wi_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=WI_TZ).astimezone(
        timezone.utc
    )


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """Return the n-th occurrence (1-indexed) of `weekday` (Mon=0..Sun=6) in `(year, month)`."""
    first = date(year, month, 1)
    delta = (weekday - first.weekday()) % 7
    return first + timedelta(days=delta + (n - 1) * 7)


def _wi_spring_primary_date(cycle_year: int) -> date:
    """Wisconsin Spring Primary is the 3rd Tuesday in February (Wis. Stat. § 5.02(22))."""
    return _nth_weekday_of_month(cycle_year, 2, 1, 3)


def _wi_spring_election_date(cycle_year: int) -> date:
    """Wisconsin Spring Election is the 1st Tuesday in April (Wis. Stat. § 5.02(21))."""
    return _nth_weekday_of_month(cycle_year, 4, 1, 1)


def _wi_fall_primary_date(cycle_year: int) -> date:
    """Wisconsin Partisan Primary is the 2nd Tuesday in August (Wis. Stat. § 5.02(12s))."""
    return _nth_weekday_of_month(cycle_year, 8, 1, 2)


def _wi_general_election_date(cycle_year: int) -> date:
    """General Election is the Tuesday after the 1st Monday in November."""
    nov1 = date(cycle_year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    return nov1 + timedelta(days=days_to_mon + 1)


def _wi_september_report_due(cycle_year: int) -> date:
    """Wisconsin September Report is due the 4th Monday in September (Wis. Stat. § 11.0204(1)(a)4)."""
    return _nth_weekday_of_month(cycle_year, 9, 0, 4)


def build_wi_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate official Wisconsin Ethics Commission statutory reporting deadlines
    (Wis. Stat. § 11.0204 / § 11.0304 / § 11.0404) in canonical America/Chicago (CT)
    with weekend/Wisconsin-holiday rollover and 24h export grace.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    spring_primary = _wi_spring_primary_date(cycle_year)
    spring_election = _wi_spring_election_date(cycle_year)

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year - 1, 7, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_wi_utc(date(cycle_year, 1, 15)),
            f"WI Ethics {cycle_year} January Continuing Report (Wis. Stat. § 11.0204)",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            spring_primary - timedelta(days=15),
            _end_of_day_wi_utc(spring_primary - timedelta(days=8)),
            f"WI Ethics {cycle_year} Spring Pre-Primary Report (Primary {spring_primary.isoformat()})",
        ),
        (
            "pre_election",
            date(cycle_year, 1, 1),
            spring_election - timedelta(days=15),
            _end_of_day_wi_utc(spring_election - timedelta(days=8)),
            f"WI Ethics {cycle_year} Spring Pre-Election Report (Election {spring_election.isoformat()})",
        ),
        (
            "semiannual",
            date(cycle_year, 1, 1),
            date(cycle_year, 6, 30),
            _end_of_day_wi_utc(date(cycle_year, 7, 15)),
            f"WI Ethics {cycle_year} July Continuing Report (Wis. Stat. § 11.0204)",
        ),
    ]

    if cycle_year % 2 == 0:
        fall_primary = _wi_fall_primary_date(cycle_year)
        general = _wi_general_election_date(cycle_year)
        sept_due = _wi_september_report_due(cycle_year)
        deadlines.extend(
            [
                (
                    "pre_primary",
                    date(cycle_year, 7, 1),
                    fall_primary - timedelta(days=15),
                    _end_of_day_wi_utc(fall_primary - timedelta(days=8)),
                    f"WI Ethics {cycle_year} Fall Pre-Primary Report (Primary {fall_primary.isoformat()})",
                ),
                (
                    "quarterly",
                    date(cycle_year, 7, 1),
                    sept_due - timedelta(days=5),
                    _end_of_day_wi_utc(sept_due),
                    f"WI Ethics {cycle_year} September Report (Wis. Stat. § 11.0204(1)(a)4)",
                ),
                (
                    "pre_election",
                    date(cycle_year, 7, 1),
                    general - timedelta(days=15),
                    _end_of_day_wi_utc(general - timedelta(days=8)),
                    f"WI Ethics {cycle_year} Fall Pre-Election Report (General {general.isoformat()})",
                ),
            ]
        )

    deadlines.append(
        (
            "semiannual",
            date(cycle_year, 7, 1),
            date(cycle_year, 12, 31),
            _end_of_day_wi_utc(date(cycle_year + 1, 1, 15)),
            f"WI Ethics {cycle_year + 1} January Continuing Report (Wis. Stat. § 11.0204)",
        )
    )

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=WI_SOURCE_SYSTEM,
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

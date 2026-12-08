"""Official Iowa IECDB statutory filing calendar (Iowa Code § 68A.402, America/Chicago CT)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.ia_iecdb.parser import IA_SOURCE_SYSTEM

IA_TZ = ZoneInfo("America/Chicago")

# 2025–2027 Iowa statutory holidays (Iowa Code § 1C.1 / § 4.1(34))
_IA_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2025, 1, 1),    # New Year's Day
        date(2025, 1, 20),   # MLK Jr. Day
        date(2025, 5, 26),   # Memorial Day
        date(2025, 7, 4),    # Independence Day
        date(2025, 9, 1),    # Labor Day
        date(2025, 11, 11),  # Veterans Day
        date(2025, 11, 27),  # Thanksgiving Day
        date(2025, 11, 28),  # Friday after Thanksgiving (Iowa state holiday)
        date(2025, 12, 25),  # Christmas Day
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 5, 25),   # Memorial Day
        date(2026, 7, 3),    # Independence Day observed
        date(2026, 7, 4),    # Independence Day
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 11),  # Veterans Day
        date(2026, 11, 26),  # Thanksgiving Day
        date(2026, 11, 27),  # Friday after Thanksgiving (Iowa state holiday)
        date(2026, 12, 25),  # Christmas Day
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # MLK Jr. Day
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Iowa state holiday deadlines to the next business day (Iowa Code § 4.1(34))."""
    cur = d
    while cur.weekday() >= 5 or cur in _IA_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _end_of_day_ia_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    # Iowa electronic reports filed via Web Reporting System are due by 11:59:59 PM CT
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=IA_TZ).astimezone(
        timezone.utc
    )


def _iowa_primary_date(cycle_year: int) -> date:
    """Iowa Primary Election is the 1st Tuesday after the 1st Monday in June (Iowa Code § 43.7)."""
    jun1 = date(cycle_year, 6, 1)
    days_to_mon = (0 - jun1.weekday()) % 7
    first_mon = jun1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def _iowa_general_date(cycle_year: int) -> date:
    """General Election is the 1st Tuesday after the 1st Monday in November."""
    nov1 = date(cycle_year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    first_mon = nov1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def build_ia_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate official Iowa IECDB statutory disclosure deadlines (Iowa Code § 68A.402)
    in canonical America/Chicago (CT) with weekend/Iowa-holiday rollover and 168h
    (weekly Data Hub export) grace period.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    is_even = cycle_year % 2 == 0
    if is_even:
        primary = _iowa_primary_date(cycle_year)
        general = _iowa_general_date(cycle_year)
        # Statutory election-year quarterly / pre-election schedule (Iowa Code § 68A.402(2)(a)):
        # - Jan 19 (prior year-end, covers prior Oct 15 - Dec 31)
        # - May 19 (Pre-Primary / Q1-May, covers Jan 1 - May 14)
        # - Jul 19 (Post-Primary / Q2, covers May 15 - Jul 14)
        # - Oct 19 (Pre-General / Q3, covers Jul 15 - Oct 14)
        # - Jan 19 of next year (Year-End / Q4, covers Oct 15 - Dec 31)
        deadlines: list[tuple[str, date, date, datetime, str]] = [
            (
                "year_end",
                date(cycle_year - 1, 10, 15),
                date(cycle_year - 1, 12, 31),
                _end_of_day_ia_utc(date(cycle_year, 1, 19)),
                f"IA IECDB {cycle_year - 1} Year-End Report (due Jan 19, {cycle_year}, Iowa Code § 68A.402)",
            ),
            (
                "pre_primary",
                date(cycle_year, 1, 1),
                date(cycle_year, 5, 14),
                _end_of_day_ia_utc(date(cycle_year, 5, 19)),
                f"IA IECDB {cycle_year} May 19 Pre-Primary Report (Primary {primary.isoformat()}, Iowa Code § 68A.402)",
            ),
            (
                "quarterly",
                date(cycle_year, 5, 15),
                date(cycle_year, 7, 14),
                _end_of_day_ia_utc(date(cycle_year, 7, 19)),
                f"IA IECDB {cycle_year} July 19 Quarterly Report (Iowa Code § 68A.402)",
            ),
            (
                "pre_election",
                date(cycle_year, 7, 15),
                date(cycle_year, 10, 14),
                _end_of_day_ia_utc(date(cycle_year, 10, 19)),
                f"IA IECDB {cycle_year} October 19 Pre-General Report (General {general.isoformat()}, Iowa Code § 68A.402)",
            ),
            (
                "year_end",
                date(cycle_year, 10, 15),
                date(cycle_year, 12, 31),
                _end_of_day_ia_utc(date(cycle_year + 1, 1, 19)),
                f"IA IECDB {cycle_year} Year-End Report (due Jan 19, {cycle_year + 1}, Iowa Code § 68A.402)",
            ),
        ]
    else:
        deadlines = [
            (
                "year_end",
                date(cycle_year, 1, 1),
                date(cycle_year, 12, 31),
                _end_of_day_ia_utc(date(cycle_year + 1, 1, 19)),
                f"IA IECDB {cycle_year} Non-Election Annual Report (due Jan 19, {cycle_year + 1}, Iowa Code § 68A.402)",
            ),
        ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=IA_SOURCE_SYSTEM,
                    committee_ns_id=cid,
                    report_family=family,
                    filing_year=cycle_year,
                    period_start=p_start,
                    period_end=p_end,
                    due_at=due_at,
                    export_lag_grace_hours=168,
                    source_note=note,
                )
            )
    return rules

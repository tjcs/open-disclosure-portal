"""Official Illinois State Board of Elections statutory D-2 quarterly calendar (10 ILCS 5/9-10)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

IL_SOURCE_SYSTEM = "il_isbe"
IL_TZ = ZoneInfo("America/Chicago")


def _observed_holidays(year: int) -> set[date]:
    """Return fixed + floating US/Illinois statutory holidays that can affect 15th-day deadlines."""
    holidays: set[date] = set()
    # New Year's Day (Jan 1)
    holidays.add(date(year, 1, 1))
    # MLK Day: 3rd Monday of January (Jan 15..21)
    jan1 = date(year, 1, 1)
    first_mon_jan = jan1 + timedelta(days=(0 - jan1.weekday()) % 7)
    holidays.add(first_mon_jan + timedelta(days=14))
    # Independence Day (Jul 4) & Christmas (Dec 25)
    holidays.add(date(year, 7, 4))
    holidays.add(date(year, 12, 25))
    return holidays


def next_il_business_day(d: date) -> date:
    """Roll Saturday, Sunday, or statutory holiday deadlines to the next business day (5 ILCS 70/1.11)."""
    holidays = _observed_holidays(d.year) | _observed_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _end_of_day_ct_to_utc(d: date) -> datetime:
    """Convert Illinois Central Time 23:59:59 deadline to UTC."""
    return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=IL_TZ).astimezone(timezone.utc)


def build_il_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Illinois State Board of Elections quarterly D-2 filing deadlines (Jan 15, Apr 15,
    Jul 15, Oct 15, and Jan 15 of cycle_year+1) in America/Chicago with next-business-day rollover.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "quarterly",
            date(cycle_year - 1, 10, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_ct_to_utc(next_il_business_day(date(cycle_year, 1, 15))),
            f"IL ISBE {cycle_year - 1} Q4 / {cycle_year} January Quarterly D-2 (10 ILCS 5/9-10)",
        ),
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _end_of_day_ct_to_utc(next_il_business_day(date(cycle_year, 4, 15))),
            f"IL ISBE {cycle_year} Q1 / April Quarterly D-2 (10 ILCS 5/9-10)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _end_of_day_ct_to_utc(next_il_business_day(date(cycle_year, 7, 15))),
            f"IL ISBE {cycle_year} Q2 / July Quarterly D-2 (10 ILCS 5/9-10)",
        ),
        (
            "quarterly",
            date(cycle_year, 7, 1),
            date(cycle_year, 9, 30),
            _end_of_day_ct_to_utc(next_il_business_day(date(cycle_year, 10, 15))),
            f"IL ISBE {cycle_year} Q3 / October Quarterly D-2 (10 ILCS 5/9-10)",
        ),
        (
            "quarterly",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _end_of_day_ct_to_utc(next_il_business_day(date(cycle_year + 1, 1, 15))),
            f"IL ISBE {cycle_year} Q4 / {cycle_year + 1} January Quarterly D-2 (10 ILCS 5/9-10)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=IL_SOURCE_SYSTEM,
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

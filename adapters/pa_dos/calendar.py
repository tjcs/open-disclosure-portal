"""Official Pennsylvania DOS statutory campaign finance filing calendar (25 P.S. § 3246, America/New_York)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.pa_dos.parser import PA_SOURCE_SYSTEM

PA_TZ = ZoneInfo("America/New_York")

_PA_HOLIDAYS_2026: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 7, 4),
        date(2026, 9, 7),
        date(2026, 10, 12),
        date(2026, 11, 11),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
        date(2027, 1, 18),
    }
)


def _next_business_day(d: date) -> date:
    cur = d
    while cur.weekday() >= 5 or cur in _PA_HOLIDAYS_2026:
        cur += timedelta(days=1)
    return cur


def _end_of_day_pa_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=PA_TZ).astimezone(
        timezone.utc
    )


def build_pa_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Pennsylvania DOS Cycle 1–7 statutory filing deadlines (25 P.S. § 3246)
    in America/New_York (ET) for active PA committees.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    # 2026 PA Primary: May 19, 2026; General Election: Nov 3, 2026
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 30),
            _end_of_day_pa_utc(date(cycle_year, 4, 7)),
            f"PA DOS {cycle_year} Cycle 1: 6th Tuesday Pre-Primary (25 P.S. § 3246)",
        ),
        (
            "pre_primary",
            date(cycle_year, 3, 31),
            date(cycle_year, 5, 4),
            _end_of_day_pa_utc(date(cycle_year, 5, 8)),
            f"PA DOS {cycle_year} Cycle 2: 2nd Friday Pre-Primary (25 P.S. § 3246)",
        ),
        (
            "post_election",
            date(cycle_year, 5, 5),
            date(cycle_year, 6, 8),
            _end_of_day_pa_utc(date(cycle_year, 6, 18)),
            f"PA DOS {cycle_year} Cycle 3: 30-Day Post-Primary (25 P.S. § 3246)",
        ),
        (
            "pre_election",
            date(cycle_year, 6, 9),
            date(cycle_year, 9, 14),
            _end_of_day_pa_utc(date(cycle_year, 9, 22)),
            f"PA DOS {cycle_year} Cycle 4: 6th Tuesday Pre-General (25 P.S. § 3246)",
        ),
        (
            "pre_election",
            date(cycle_year, 9, 15),
            date(cycle_year, 10, 19),
            _end_of_day_pa_utc(date(cycle_year, 10, 23)),
            f"PA DOS {cycle_year} Cycle 5: 2nd Friday Pre-General (25 P.S. § 3246)",
        ),
        (
            "post_election",
            date(cycle_year, 10, 20),
            date(cycle_year, 11, 23),
            _end_of_day_pa_utc(date(cycle_year, 12, 3)),
            f"PA DOS {cycle_year} Cycle 6: 30-Day Post-General (25 P.S. § 3246)",
        ),
        (
            "year_end",
            date(cycle_year, 11, 24),
            date(cycle_year, 12, 31),
            _end_of_day_pa_utc(date(cycle_year + 1, 1, 31)),
            f"PA DOS {cycle_year} Cycle 7: Annual Report (25 P.S. § 3246)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=PA_SOURCE_SYSTEM,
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

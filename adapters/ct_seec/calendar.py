"""Connecticut SEEC eCRIS 2026 statutory filing calendar (America/New_York ET)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.ct_seec.parser import CT_SOURCE_SYSTEM

CT_TZ = ZoneInfo("America/New_York")

_CT_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 12),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 9, 7),
        date(2026, 10, 12),
        date(2026, 11, 11),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
    }
)


def _next_business_day(d: date) -> date:
    cur = d
    while cur.weekday() >= 5 or cur in _CT_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _et_end_of_day_utc(d: date) -> datetime:
    rolled = _next_business_day(d)
    local_dt = datetime(rolled.year, rolled.month, rolled.day, 23, 59, 59, tzinfo=CT_TZ)
    return local_dt.astimezone(timezone.utc)


def build_ct_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate CT SEEC statutory periodic deadlines (C.G.S. § 9-608: Jan 10, Apr 10, Jul 10, Oct 10,
    plus 7th day preceding Primary / General) in Eastern Time (`America/New_York`).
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
            f"CT SEEC {cycle_year} January 10 Filing (C.G.S. § 9-608)",
        ),
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _et_end_of_day_utc(date(cycle_year, 4, 10)),
            f"CT SEEC {cycle_year} April 10 Filing (C.G.S. § 9-608)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _et_end_of_day_utc(date(cycle_year, 7, 10)),
            f"CT SEEC {cycle_year} July 10 Filing (C.G.S. § 9-608)",
        ),
        (
            "pre_primary",
            date(cycle_year, 7, 1),
            date(cycle_year, 8, 2),
            _et_end_of_day_utc(date(cycle_year, 8, 4)),
            f"CT SEEC {cycle_year} 7th Day Preceding Primary Filing (C.G.S. § 9-608)",
        ),
        (
            "quarterly",
            date(cycle_year, 7, 1),
            date(cycle_year, 9, 30),
            _et_end_of_day_utc(date(cycle_year, 10, 10)),
            f"CT SEEC {cycle_year} October 10 Filing (C.G.S. § 9-608)",
        ),
        (
            "pre_election",
            date(cycle_year, 10, 1),
            date(cycle_year, 10, 25),
            _et_end_of_day_utc(date(cycle_year, 10, 27)),
            f"CT SEEC {cycle_year} 7th Day Preceding General Election Filing (C.G.S. § 9-608)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=CT_SOURCE_SYSTEM,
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

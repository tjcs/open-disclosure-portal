"""Official Colorado SOS TRACER statutory filing calendar (C.R.S. § 1-45-108, America/Denver)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.co_tracer.parser import CO_SOURCE_SYSTEM

CO_TZ = ZoneInfo("America/Denver")

# Major 2026 federal/Colorado holidays affecting business-day rollover
_CO_HOLIDAYS_2026: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),
        date(2026, 7, 4),
        date(2026, 9, 7),
        date(2026, 10, 5),   # Frances Xavier Cabrini Day (CO state holiday, 1st Mon Oct)
        date(2026, 11, 11),
        date(2026, 11, 26),
        date(2026, 12, 25),
        date(2027, 1, 1),
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Colorado state/federal holiday deadlines to the next business day."""
    cur = d
    while cur.weekday() >= 5 or cur in _CO_HOLIDAYS_2026:
        cur += timedelta(days=1)
    return cur


def _end_of_day_co_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=CO_TZ).astimezone(
        timezone.utc
    )


def build_co_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Colorado SOS TRACER statutory periodic & election deadlines (C.R.S. § 1-45-108)
    in America/Denver (MT) with weekend/holiday business-day rollover.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    # Colorado general election year statutory checkpoints (Quarterly + Pre-Primary + Pre/Post-General)
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "quarterly",
            date(cycle_year - 1, 10, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_co_utc(date(cycle_year, 1, 15)),
            f"CO TRACER {cycle_year} Q4/Year-End Report (C.R.S. § 1-45-108)",
        ),
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _end_of_day_co_utc(date(cycle_year, 4, 15)),
            f"CO TRACER {cycle_year} Q1 Quarterly Report (C.R.S. § 1-45-108)",
        ),
        (
            "pre_primary",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 17),
            _end_of_day_co_utc(date(cycle_year, 6, 22)),
            f"CO TRACER {cycle_year} Pre-Primary Report (C.R.S. § 1-45-108)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _end_of_day_co_utc(date(cycle_year, 7, 15)),
            f"CO TRACER {cycle_year} Q2 Quarterly Report (C.R.S. § 1-45-108)",
        ),
        (
            "pre_election",
            date(cycle_year, 7, 1),
            date(cycle_year, 10, 14),
            _end_of_day_co_utc(date(cycle_year, 10, 19)),
            f"CO TRACER {cycle_year} Pre-General Report (C.R.S. § 1-45-108)",
        ),
        (
            "post_election",
            date(cycle_year, 10, 15),
            date(cycle_year, 11, 28),
            _end_of_day_co_utc(date(cycle_year, 12, 3)),
            f"CO TRACER {cycle_year} 30-Day Post-General Report (C.R.S. § 1-45-108)",
        ),
        (
            "quarterly",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _end_of_day_co_utc(date(cycle_year + 1, 1, 15)),
            f"CO TRACER {cycle_year + 1} Year-End Quarterly Report (C.R.S. § 1-45-108)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=CO_SOURCE_SYSTEM,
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

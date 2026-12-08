"""Official Oregon SOS ORESTAR statutory deadlines (ORS 260.057, America/Los_Angeles PT)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.or_orestar.parser import OR_SOURCE_SYSTEM

OR_TZ = ZoneInfo("America/Los_Angeles")

# 2026–2027 Oregon state & federal holidays affecting business-day rollover (ORS 187.010 / 260.057)
_OR_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 2, 16),   # Presidents' Day
        date(2026, 5, 25),   # Memorial Day
        date(2026, 6, 19),   # Juneteenth
        date(2026, 7, 3),    # Independence Day observed
        date(2026, 7, 4),    # Independence Day
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 11),  # Veterans Day
        date(2026, 11, 26),  # Thanksgiving Day
        date(2026, 12, 25),  # Christmas Day
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # MLK Jr. Day
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Oregon holiday deadlines to the next business day."""
    cur = d
    while cur.weekday() >= 5 or cur in _OR_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _end_of_day_or_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=OR_TZ).astimezone(
        timezone.utc
    )


def _oregon_primary_date(cycle_year: int) -> date:
    """Oregon Primary Election is the 3rd Tuesday in May (ORS 254.056)."""
    may1 = date(cycle_year, 5, 1)
    days_to_tue = (1 - may1.weekday()) % 7
    first_tue = may1 + timedelta(days=days_to_tue)
    return first_tue + timedelta(days=14)


def _oregon_general_date(cycle_year: int) -> date:
    """General Election is the Tuesday after the 1st Monday in November."""
    nov1 = date(cycle_year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    first_mon = nov1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def build_or_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Oregon ORESTAR statutory continuous-reporting checkpoints (ORS 260.057) in
    America/Los_Angeles (PT) with weekend/holiday rollover and 24-hour export grace.

    Oregon uses continuous transaction reporting (30 calendar days normally; 7 calendar days
    during the 42-day pre-primary and pre-general windows before the May Primary and Nov General).
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    primary = _oregon_primary_date(cycle_year)
    general = _oregon_general_date(cycle_year)

    # ORS 260.057 42-day pre-election 7-day reporting windows & 30-day statutory checkpoints
    pre_primary_window_start = primary - timedelta(days=42)
    pre_general_window_start = general - timedelta(days=42)

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "periodic",
            date(cycle_year - 1, 12, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_or_utc(date(cycle_year, 1, 30)),
            f"OR ORESTAR {cycle_year} Year-End 30-Day Continuous Filing Checkpoint (ORS 260.057)",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            pre_primary_window_start,
            _end_of_day_or_utc(pre_primary_window_start + timedelta(days=7)),
            f"OR ORESTAR {cycle_year} Pre-Primary 7-Day Window Opening Checkpoint (ORS 260.057)",
        ),
        (
            "pre_primary",
            pre_primary_window_start + timedelta(days=1),
            primary - timedelta(days=7),
            _end_of_day_or_utc(primary),
            f"OR ORESTAR {cycle_year} Primary Election 7-Day Filing Deadline (ORS 260.057)",
        ),
        (
            "post_election",
            primary - timedelta(days=6),
            primary,
            _end_of_day_or_utc(primary + timedelta(days=30)),
            f"OR ORESTAR {cycle_year} Post-Primary 30-Day Filing Checkpoint (ORS 260.057)",
        ),
        (
            "pre_election",
            primary + timedelta(days=1),
            pre_general_window_start,
            _end_of_day_or_utc(pre_general_window_start + timedelta(days=7)),
            f"OR ORESTAR {cycle_year} Pre-General 7-Day Window Opening Checkpoint (ORS 260.057)",
        ),
        (
            "pre_election",
            pre_general_window_start + timedelta(days=1),
            general - timedelta(days=7),
            _end_of_day_or_utc(general),
            f"OR ORESTAR {cycle_year} General Election 7-Day Filing Deadline (ORS 260.057)",
        ),
        (
            "post_election",
            general - timedelta(days=6),
            general,
            _end_of_day_or_utc(general + timedelta(days=30)),
            f"OR ORESTAR {cycle_year} Post-General 30-Day Filing Checkpoint (ORS 260.057)",
        ),
        (
            "periodic",
            general + timedelta(days=1),
            date(cycle_year, 12, 31),
            _end_of_day_or_utc(date(cycle_year + 1, 1, 30)),
            f"OR ORESTAR {cycle_year + 1} Year-End 30-Day Filing Checkpoint (ORS 260.057)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=OR_SOURCE_SYSTEM,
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

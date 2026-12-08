"""Official Kentucky KREF statutory filing calendar (KRS 121.180, America/New_York ET)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.ky_kref.parser import KY_SOURCE_SYSTEM

# Frankfort, KY (KREF headquarters) is in Eastern Time
KY_TZ = ZoneInfo("America/New_York")

# 2026–2027 Kentucky statutory & federal holidays affecting business-day rollover (KRS 2.110)
_KY_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 2, 16),   # Presidents' Day
        date(2026, 4, 3),    # Good Friday (KY state holiday half-day / office closure)
        date(2026, 5, 25),   # Memorial Day
        date(2026, 6, 19),   # Juneteenth
        date(2026, 7, 3),    # Independence Day observed
        date(2026, 7, 4),    # Independence Day
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 11),  # Veterans Day
        date(2026, 11, 26),  # Thanksgiving Day
        date(2026, 11, 27),  # Day after Thanksgiving (KY state holiday)
        date(2026, 12, 24),  # Christmas Eve (KY state holiday)
        date(2026, 12, 25),  # Christmas Day
        date(2026, 12, 31),  # New Year's Eve (KY state holiday)
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # MLK Jr. Day
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Kentucky state/federal holiday deadlines to the next business day."""
    cur = d
    while cur.weekday() >= 5 or cur in _KY_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _end_of_day_ky_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=KY_TZ).astimezone(
        timezone.utc
    )


def ky_primary_election_date(cycle_year: int) -> date:
    """Kentucky Primary Election is the 1st Tuesday after the 3rd Monday in May (KRS 118.025(3))."""
    may1 = date(cycle_year, 5, 1)
    days_to_mon = (0 - may1.weekday()) % 7
    third_mon = may1 + timedelta(days=days_to_mon + 14)
    return third_mon + timedelta(days=1)


def ky_general_election_date(cycle_year: int) -> date:
    """Kentucky General Election is the 1st Tuesday after the 1st Monday in November (KRS 118.025(4))."""
    nov1 = date(cycle_year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    first_mon = nov1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def build_ky_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    committee_types_by_ns_id: Mapping[str, str] | None = None,
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Kentucky KREF statutory reporting deadlines (KRS 121.180) in
    `America/New_York` (Eastern Time — Frankfort, KY) with weekend/KY-holiday rollover
    and 24-hour export lag grace.

    Supports candidate pre/post-election deadlines (30-Day Pre, 15-Day Pre, 30-Day Post,
    60-Day Post), permanent committee quarterly deadlines (Q1-Q4), and party executive
    committee semi-annual deadlines (H1-H2).
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    primary = ky_primary_election_date(cycle_year)
    general = ky_general_election_date(cycle_year)

    candidate_deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "pre_primary",
            primary - timedelta(days=59),
            primary - timedelta(days=30),
            _end_of_day_ky_utc(primary - timedelta(days=30)),
            f"KY KREF {cycle_year} 30-Day Pre-Primary Report (KRS 121.180(3))",
        ),
        (
            "pre_primary",
            primary - timedelta(days=29),
            primary - timedelta(days=15),
            _end_of_day_ky_utc(primary - timedelta(days=15)),
            f"KY KREF {cycle_year} 15-Day Pre-Primary Report (KRS 121.180(3))",
        ),
        (
            "post_election",
            primary - timedelta(days=14),
            primary + timedelta(days=30),
            _end_of_day_ky_utc(primary + timedelta(days=30)),
            f"KY KREF {cycle_year} 30-Day Post-Primary Report (KRS 121.180(4))",
        ),
        (
            "pre_election",
            general - timedelta(days=105),
            general - timedelta(days=60),
            _end_of_day_ky_utc(general - timedelta(days=60)),
            f"KY KREF {cycle_year} 60-Day Pre-General Report (KRS 121.180(3))",
        ),
        (
            "pre_election",
            general - timedelta(days=59),
            general - timedelta(days=30),
            _end_of_day_ky_utc(general - timedelta(days=30)),
            f"KY KREF {cycle_year} 30-Day Pre-General Report (KRS 121.180(3))",
        ),
        (
            "pre_election",
            general - timedelta(days=29),
            general - timedelta(days=15),
            _end_of_day_ky_utc(general - timedelta(days=15)),
            f"KY KREF {cycle_year} 15-Day Pre-General Report (KRS 121.180(3))",
        ),
        (
            "post_election",
            general - timedelta(days=14),
            general + timedelta(days=30),
            _end_of_day_ky_utc(general + timedelta(days=30)),
            f"KY KREF {cycle_year} 30-Day Post-General Report (KRS 121.180(4))",
        ),
    ]

    pac_quarterly_deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _end_of_day_ky_utc(date(cycle_year, 4, 15)),
            f"KY KREF {cycle_year} Q1 Quarterly Report (KRS 121.180(6)(a))",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _end_of_day_ky_utc(date(cycle_year, 7, 15)),
            f"KY KREF {cycle_year} Q2 Quarterly Report (KRS 121.180(6)(a))",
        ),
        (
            "quarterly",
            date(cycle_year, 7, 1),
            date(cycle_year, 9, 30),
            _end_of_day_ky_utc(date(cycle_year, 10, 15)),
            f"KY KREF {cycle_year} Q3 Quarterly Report (KRS 121.180(6)(a))",
        ),
        (
            "quarterly",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _end_of_day_ky_utc(date(cycle_year + 1, 1, 15)),
            f"KY KREF {cycle_year} Q4 Quarterly Report (KRS 121.180(6)(a))",
        ),
    ]

    party_semiannual_deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year, 1, 1),
            date(cycle_year, 6, 30),
            _end_of_day_ky_utc(date(cycle_year, 7, 31)),
            f"KY KREF {cycle_year} H1 Semi-Annual Executive Committee Report (KRS 121.180(6)(b))",
        ),
        (
            "semiannual",
            date(cycle_year, 7, 1),
            date(cycle_year, 12, 31),
            _end_of_day_ky_utc(date(cycle_year + 1, 1, 31)),
            f"KY KREF {cycle_year} H2 Semi-Annual Executive Committee Report (KRS 121.180(6)(b))",
        ),
    ]

    type_map = committee_types_by_ns_id or {}
    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        ctype = type_map.get(cid, "candidate")
        if ctype == "party":
            schedule = party_semiannual_deadlines
        elif ctype in ("pac", "caucus"):
            schedule = pac_quarterly_deadlines
        else:
            schedule = candidate_deadlines

        for family, p_start, p_end, due_at, note in schedule:
            rules.append(
                ExpectedFilingRule(
                    source_system=KY_SOURCE_SYSTEM,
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

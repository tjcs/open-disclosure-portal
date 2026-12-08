"""Official Hawaii Campaign Spending Commission statutory filing calendar (HRS § 11-334/336, HST)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.hi_csc.parser import HI_SOURCE_SYSTEM

HI_TZ = ZoneInfo("Pacific/Honolulu")

# 2026–2027 Hawaii state & federal holidays affecting business-day rollover (HRS § 1-29)
_HI_HOLIDAYS: frozenset[date] = frozenset(
    {
        date(2026, 1, 1),    # New Year's Day
        date(2026, 1, 19),   # MLK Jr. Day
        date(2026, 2, 16),   # Presidents' Day
        date(2026, 3, 26),   # Prince Jonah Kuhio Kalanianaole Day
        date(2026, 4, 3),    # Good Friday (HI state holiday)
        date(2026, 5, 25),   # Memorial Day
        date(2026, 6, 11),   # King Kamehameha I Day
        date(2026, 6, 19),   # Juneteenth
        date(2026, 7, 3),    # Independence Day observed
        date(2026, 7, 4),    # Independence Day
        date(2026, 8, 21),   # Statehood Day (3rd Friday in August)
        date(2026, 9, 7),    # Labor Day
        date(2026, 11, 3),   # General Election Day (HI state holiday)
        date(2026, 11, 11),  # Veterans Day
        date(2026, 11, 26),  # Thanksgiving Day
        date(2026, 12, 25),  # Christmas Day
        date(2027, 1, 1),    # New Year's Day
        date(2027, 1, 18),   # MLK Jr. Day
    }
)


def _next_business_day(d: date) -> date:
    """Roll weekend or Hawaii state/federal holiday deadlines to the next business day."""
    cur = d
    while cur.weekday() >= 5 or cur in _HI_HOLIDAYS:
        cur += timedelta(days=1)
    return cur


def _end_of_day_hi_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=HI_TZ).astimezone(
        timezone.utc
    )


def _hawaii_primary_date(cycle_year: int) -> date:
    """Hawaii Primary Election is the 2nd Saturday in August (HRS § 12-2)."""
    aug1 = date(cycle_year, 8, 1)
    days_to_sat = (5 - aug1.weekday()) % 7
    first_sat = aug1 + timedelta(days=days_to_sat)
    return first_sat + timedelta(days=7)


def _hawaii_general_date(cycle_year: int) -> date:
    """General Election is the Tuesday after the 1st Monday in November."""
    nov1 = date(cycle_year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    first_mon = nov1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def build_hi_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Hawaii CSC statutory reporting deadlines (HRS § 11-334 & § 11-336) in
    Pacific/Honolulu (HST) with weekend/Hawaii-holiday rollover and 24h export grace.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    primary = _hawaii_primary_date(cycle_year)
    general = _hawaii_general_date(cycle_year)

    # Statutory Hawaii election-year deadlines:
    # - Supplemental (prior H2): Jan 31
    # - Preliminary Primary: 10 calendar days before Primary (covers through 15 days before Primary)
    # - Final Primary: 20 calendar days after Primary
    # - Preliminary General: 10 calendar days before General (covers through 15 days before General)
    # - Final Election Period: 30 calendar days after General
    # - Supplemental (post-election): Jan 31 of next year
    prelim_primary_end = primary - timedelta(days=15)
    prelim_primary_due = primary - timedelta(days=10)
    final_primary_due = primary + timedelta(days=20)
    prelim_general_end = general - timedelta(days=15)
    prelim_general_due = general - timedelta(days=10)
    final_general_due = general + timedelta(days=30)

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year - 1, 7, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_hi_utc(date(cycle_year, 1, 31)),
            f"HI CSC {cycle_year} January Supplemental Report (HRS § 11-334(c))",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            prelim_primary_end,
            _end_of_day_hi_utc(prelim_primary_due),
            f"HI CSC {cycle_year} Preliminary Primary Report (10 days pre-primary, HRS § 11-334)",
        ),
        (
            "post_election",
            prelim_primary_end + timedelta(days=1),
            primary,
            _end_of_day_hi_utc(final_primary_due),
            f"HI CSC {cycle_year} Final Primary Report (20 days post-primary, HRS § 11-334)",
        ),
        (
            "pre_election",
            primary + timedelta(days=1),
            prelim_general_end,
            _end_of_day_hi_utc(prelim_general_due),
            f"HI CSC {cycle_year} Preliminary General Report (10 days pre-general, HRS § 11-334)",
        ),
        (
            "post_election",
            prelim_general_end + timedelta(days=1),
            general,
            _end_of_day_hi_utc(final_general_due),
            f"HI CSC {cycle_year} Final Election Period Report (30 days post-general, HRS § 11-334)",
        ),
        (
            "semiannual",
            general + timedelta(days=1),
            date(cycle_year, 12, 31),
            _end_of_day_hi_utc(date(cycle_year + 1, 1, 31)),
            f"HI CSC {cycle_year + 1} January Supplemental Report (HRS § 11-334(c))",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=HI_SOURCE_SYSTEM,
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

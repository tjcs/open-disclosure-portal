"""Official Nebraska NADC statutory filing calendar (Neb. Rev. Stat. §§ 49-1459 to 49-1463, America/Chicago)."""

from __future__ import annotations

import calendar as py_calendar
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

NE_TZ = ZoneInfo("America/Chicago")


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last_day = date(year, month, py_calendar.monthrange(year, month)[1])
    return last_day - timedelta(days=(last_day.weekday() - weekday) % 7)


def _first_tuesday_after_first_monday(year: int, month: int) -> date:
    return _nth_weekday(year, month, 0, 1) + timedelta(days=1)


def _first_tuesday_after_second_monday(year: int, month: int) -> date:
    return _nth_weekday(year, month, 0, 2) + timedelta(days=1)


def _ne_holidays(year: int) -> frozenset[date]:
    thanksgiving = _nth_weekday(year, 11, 3, 4)
    return frozenset(
        {
            date(year, 1, 1),                      # New Year's Day
            _nth_weekday(year, 1, 0, 3),           # MLK Day
            _nth_weekday(year, 2, 0, 3),           # Presidents' Day
            _last_weekday(year, 4, 4),             # Arbor Day (Nebraska statutory holiday, last Fri Apr)
            _last_weekday(year, 5, 0),             # Memorial Day
            date(year, 6, 19),                     # Juneteenth
            date(year, 7, 4),                      # Independence Day
            _nth_weekday(year, 9, 0, 1),           # Labor Day
            _nth_weekday(year, 10, 0, 2),          # Indigenous Peoples' / Columbus Day
            date(year, 11, 11),                    # Veterans Day
            thanksgiving,                          # Thanksgiving Day
            thanksgiving + timedelta(days=1),      # Day after Thanksgiving (NE state holiday)
            date(year, 12, 25),                    # Christmas Day
        }
    )


def _next_business_day(d: date) -> date:
    """Roll weekend or Nebraska state/federal holiday deadlines to the next business day."""
    holidays = _ne_holidays(d.year) | _ne_holidays(d.year + 1)
    cur = d
    while cur.weekday() >= 5 or cur in holidays:
        cur += timedelta(days=1)
    return cur


def _end_of_day_ne_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=NE_TZ).astimezone(
        timezone.utc
    )


def build_ne_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Nebraska Accountability and Disclosure Commission (NADC) statutory deadlines
    (Neb. Rev. Stat. §§ 49-1459, 49-1462, 49-1463) in `America/Chicago` (CT) with business-day rollover.

    Nebraska general-election-year schedule:
      - Prior-Year Annual Statement: Jan 1 – Dec 31 (prior year), due Jan 31 (rolls to Feb 2, 2026)
      - 1st Pre-Primary Statement: closes 35 days before Primary (1st Tue after 2nd Mon May), due 30 days before
      - 2nd Pre-Primary Statement: closes 15 days before Primary, due 10 days before
      - Post-Primary Statement: closes 35 days after Primary, due 40 days after
      - 1st Pre-General Statement: closes 35 days before General (1st Tue after 1st Mon Nov), due 30 days before
      - 2nd Pre-General Statement: closes 15 days before General, due 10 days before
      - Post-General Statement: closes 35 days after General, due 40 days after
      - Year-End Annual Statement: due Jan 31 of cycle_year + 1
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )

    primary_date = _first_tuesday_after_second_monday(cycle_year, 5)    # 2026-05-12
    p1_end = primary_date - timedelta(days=35)                          # 2026-04-07
    p1_due = primary_date - timedelta(days=30)                          # 2026-04-12 -> rolls to 2026-04-13
    p2_start = p1_end + timedelta(days=1)
    p2_end = primary_date - timedelta(days=15)                          # 2026-04-27
    p2_due = primary_date - timedelta(days=10)                          # 2026-05-02 -> rolls to 2026-05-04
    pp_start = p2_end + timedelta(days=1)
    pp_end = primary_date + timedelta(days=35)                          # 2026-06-16
    pp_due = primary_date + timedelta(days=40)                          # 2026-06-21 -> rolls to 2026-06-22

    general_date = _first_tuesday_after_first_monday(cycle_year, 11)    # 2026-11-03
    g1_start = pp_end + timedelta(days=1)
    g1_end = general_date - timedelta(days=35)                          # 2026-09-29
    g1_due = general_date - timedelta(days=30)                          # 2026-10-04 -> rolls to 2026-10-05
    g2_start = g1_end + timedelta(days=1)
    g2_end = general_date - timedelta(days=15)                          # 2026-10-19
    g2_due = general_date - timedelta(days=10)                          # 2026-10-24 -> rolls to 2026-10-26
    pg_start = g2_end + timedelta(days=1)
    pg_end = general_date + timedelta(days=35)                          # 2026-12-08
    pg_due = general_date + timedelta(days=40)                          # 2026-12-13 -> rolls to 2026-12-14

    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year - 1, 1, 1),
            date(cycle_year - 1, 12, 31),
            _end_of_day_ne_utc(date(cycle_year, 1, 31)),
            f"NE NADC {cycle_year - 1} Annual Campaign Statement (Neb. Rev. Stat. § 49-1462)",
        ),
        (
            "pre_primary",
            date(cycle_year, 1, 1),
            p1_end,
            _end_of_day_ne_utc(p1_due),
            f"NE NADC {cycle_year} 1st Pre-Primary Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "pre_primary",
            p2_start,
            p2_end,
            _end_of_day_ne_utc(p2_due),
            f"NE NADC {cycle_year} 2nd Pre-Primary Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "post_election",
            pp_start,
            pp_end,
            _end_of_day_ne_utc(pp_due),
            f"NE NADC {cycle_year} Post-Primary Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "pre_election",
            g1_start,
            g1_end,
            _end_of_day_ne_utc(g1_due),
            f"NE NADC {cycle_year} 1st Pre-General Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "pre_election",
            g2_start,
            g2_end,
            _end_of_day_ne_utc(g2_due),
            f"NE NADC {cycle_year} 2nd Pre-General Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "post_election",
            pg_start,
            pg_end,
            _end_of_day_ne_utc(pg_due),
            f"NE NADC {cycle_year} Post-General Statement (Neb. Rev. Stat. § 49-1459)",
        ),
        (
            "year_end",
            pg_end + timedelta(days=1),
            date(cycle_year, 12, 31),
            _end_of_day_ne_utc(date(cycle_year + 1, 1, 31)),
            f"NE NADC {cycle_year} Annual Campaign Statement (Neb. Rev. Stat. § 49-1462)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="ne_nadc",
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

"""Official North Dakota Secretary of State statutory filing calendar (N.D.C.C. ch. 16.1-08.1)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

ND_TZ = ZoneInfo("America/Chicago")

# Official ND SOS statutory election-year pre-primary & pre-general deadlines (verified against
# ND CFRS `ReportingSchedule_2026.csv` and N.D.C.C. §§ 16.1-08.1-02.1, 16.1-08.1-02.3, 16.1-08.1-02.4).
# Primary = 2nd Tuesday in June; General = 1st Tuesday after 1st Monday in November;
# Pre-Primary & Pre-General statements are due on the 32nd day before the election (covering Jan 1
# through the 40th day before the election).
_KNOWN_ND_ELECTION_DATES: dict[int, tuple[date, date, date, date]] = {
    # cycle_year: (pre_primary_end, pre_primary_due, pre_general_end, pre_general_due)
    2026: (date(2026, 4, 30), date(2026, 5, 8), date(2026, 9, 24), date(2026, 10, 2)),
    2028: (date(2028, 5, 4), date(2028, 5, 12), date(2028, 9, 28), date(2028, 10, 6)),
}


def _next_business_day(d: date) -> date:
    """Roll weekend deadlines forward to Monday per ND filing notice."""
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _end_of_day_nd_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=ND_TZ).astimezone(timezone.utc)


def _second_tuesday_of_june(year: int) -> date:
    first = date(year, 6, 1)
    offset = (1 - first.weekday()) % 7  # Tuesday == 1
    return first + timedelta(days=offset + 7)


def _general_election_day(year: int) -> date:
    first = date(year, 11, 1)
    offset_mon = (0 - first.weekday()) % 7  # Monday == 0
    return first + timedelta(days=offset_mon + 1)


def _nd_election_window_dates(cycle_year: int) -> tuple[date, date, date, date]:
    if cycle_year in _KNOWN_ND_ELECTION_DATES:
        return _KNOWN_ND_ELECTION_DATES[cycle_year]
    primary = _second_tuesday_of_june(cycle_year)
    general = _general_election_day(cycle_year)
    return (
        primary - timedelta(days=40),
        primary - timedelta(days=32),
        general - timedelta(days=40),
        general - timedelta(days=32),
    )


def build_nd_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate North Dakota SOS statutory filing deadlines (N.D.C.C. ch. 16.1-08.1)
    in America/Chicago (CT) with weekend business-day rollover and 24-hour export-lag grace.

    Even-numbered election cycles (e.g. 2026) include the prior-year Year-End statement (due
    January 31 of `cycle_year`), Pre-Primary, Pre-General, and current-year Year-End statement.
    Odd-numbered off-years include the annual Year-End statement.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines: list[tuple[str, int, date, date, datetime, str]] = []

    if cycle_year % 2 == 0:
        pp_end, pp_due, pg_end, pg_due = _nd_election_window_dates(cycle_year)
        prior_yr = cycle_year - 1
        deadlines.extend(
            [
                (
                    "year_end",
                    prior_yr,
                    date(prior_yr, 1, 1),
                    date(prior_yr, 12, 31),
                    _end_of_day_nd_utc(date(cycle_year, 1, 31)),
                    f"ND SOS {prior_yr} Year-End Report (N.D.C.C. ch. 16.1-08.1)",
                ),
                (
                    "pre_primary",
                    cycle_year,
                    date(cycle_year, 1, 1),
                    pp_end,
                    _end_of_day_nd_utc(pp_due),
                    f"ND SOS {cycle_year} Pre-Primary Report (32 days pre-primary; N.D.C.C. ch. 16.1-08.1)",
                ),
                (
                    "pre_election",
                    cycle_year,
                    date(cycle_year, 1, 1),
                    pg_end,
                    _end_of_day_nd_utc(pg_due),
                    f"ND SOS {cycle_year} Pre-General Report (32 days pre-general; N.D.C.C. ch. 16.1-08.1)",
                ),
            ]
        )

    deadlines.append(
        (
            "year_end",
            cycle_year,
            date(cycle_year, 1, 1),
            date(cycle_year, 12, 31),
            _end_of_day_nd_utc(date(cycle_year + 1, 1, 31)),
            f"ND SOS {cycle_year} Year-End Report (N.D.C.C. ch. 16.1-08.1)",
        )
    )

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, fyear, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="nd_sos",
                    committee_ns_id=cid,
                    report_family=family,
                    filing_year=fyear,
                    period_start=p_start,
                    period_end=p_end,
                    due_at=due_at,
                    export_lag_grace_hours=24,
                    source_note=note,
                )
            )
    return rules

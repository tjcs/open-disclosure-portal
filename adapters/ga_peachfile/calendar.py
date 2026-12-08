"""Official Georgia Ethics Commission (PeachFile) statutory CCDR filing calendar."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

GA_TZ = ZoneInfo("America/New_York")


def _next_business_day(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _end_of_day_ga_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=GA_TZ).astimezone(timezone.utc)


def build_ga_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Georgia Ethics Commission statutory CCDR deadlines (O.C.G.A. § 21-5-34)
    in America/New_York (ET) with weekend business-day rollover and a 24-hour export-lag grace.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "year_end",
            date(cycle_year, 1, 1),
            date(cycle_year, 1, 31),
            _end_of_day_ga_utc(date(cycle_year, 1, 31)),
            f"GA PeachFile {cycle_year} Jan 31 CCDR (O.C.G.A. § 21-5-34)",
        ),
        (
            "quarterly",
            date(cycle_year, 2, 1),
            date(cycle_year, 4, 30),
            _end_of_day_ga_utc(date(cycle_year, 4, 30)),
            f"GA PeachFile {cycle_year} Apr 30 CCDR (O.C.G.A. § 21-5-34)",
        ),
        (
            "quarterly",
            date(cycle_year, 5, 1),
            date(cycle_year, 7, 31),
            _end_of_day_ga_utc(date(cycle_year, 7, 31)),
            f"GA PeachFile {cycle_year} Jul 31 CCDR (O.C.G.A. § 21-5-34)",
        ),
        (
            "pre_election",
            date(cycle_year, 8, 1),
            date(cycle_year, 10, 20),
            _end_of_day_ga_utc(date(cycle_year, 10, 20)),
            f"GA PeachFile {cycle_year} Oct 20 CCDR (O.C.G.A. § 21-5-34)",
        ),
        (
            "year_end",
            date(cycle_year, 10, 21),
            date(cycle_year, 12, 31),
            _end_of_day_ga_utc(date(cycle_year, 12, 31)),
            f"GA PeachFile {cycle_year} Dec 31 CCDR (O.C.G.A. § 21-5-34)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="ga_peachfile",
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

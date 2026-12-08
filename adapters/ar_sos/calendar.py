"""Official Arkansas Secretary of State statutory filing calendar (Ark. Code Ann. § 7-6-207)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule

AR_TZ = ZoneInfo("America/Chicago")


def _next_business_day(d: date) -> date:
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _end_of_day_ar_utc(d: date) -> datetime:
    adj = _next_business_day(d)
    return datetime(adj.year, adj.month, adj.day, 23, 59, 59, tzinfo=AR_TZ).astimezone(timezone.utc)


def build_ar_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Arkansas SOS statutory filing deadlines (Ark. Code Ann. § 7-6-207)
    in America/Chicago (CT) with weekend business-day rollover and a 24-hour export-lag grace.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "quarterly",
            date(cycle_year, 1, 1),
            date(cycle_year, 3, 31),
            _end_of_day_ar_utc(date(cycle_year, 4, 15)),
            f"AR SOS {cycle_year} Q1 Quarterly Report (Ark. Code Ann. § 7-6-207)",
        ),
        (
            "quarterly",
            date(cycle_year, 4, 1),
            date(cycle_year, 6, 30),
            _end_of_day_ar_utc(date(cycle_year, 7, 15)),
            f"AR SOS {cycle_year} Q2 Quarterly Report (Ark. Code Ann. § 7-6-207)",
        ),
        (
            "quarterly",
            date(cycle_year, 7, 1),
            date(cycle_year, 9, 30),
            _end_of_day_ar_utc(date(cycle_year, 10, 15)),
            f"AR SOS {cycle_year} Q3 Quarterly Report (Ark. Code Ann. § 7-6-207)",
        ),
        (
            "pre_election",
            date(cycle_year, 10, 1),
            date(cycle_year, 10, 24),
            _end_of_day_ar_utc(date(cycle_year, 10, 27)),
            f"AR SOS {cycle_year} October Pre-Election Report (Ark. Code Ann. § 7-6-207)",
        ),
        (
            "year_end",
            date(cycle_year, 10, 1),
            date(cycle_year, 12, 31),
            _end_of_day_ar_utc(date(cycle_year + 1, 1, 15)),
            f"AR SOS {cycle_year} Q4 / Year-End Report (Ark. Code Ann. § 7-6-207)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system="ar_sos",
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

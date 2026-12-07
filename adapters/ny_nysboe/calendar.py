"""Official New York State Board of Elections statutory filing calendar (NY Elec. Law Art. 14)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timezone

from adapters.base import ExpectedFilingRule
from adapters.ny_nysboe.parser import NY_SOURCE_SYSTEM


def build_ny_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate universal NY NYSBOE statutory periodic filing deadlines (January 15 & July 15
    Periodic reports under NY Election Law § 14-108) for active committees, with a 24-hour
    export-lag grace window.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year - 1, 7, 12),
            date(cycle_year, 1, 11),
            datetime(cycle_year, 1, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"NYSBOE {cycle_year} January Periodic Report (NY Elec. Law § 14-108)",
        ),
        (
            "semiannual",
            date(cycle_year, 1, 12),
            date(cycle_year, 7, 11),
            datetime(cycle_year, 7, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"NYSBOE {cycle_year} July Periodic Report (NY Elec. Law § 14-108)",
        ),
        (
            "semiannual",
            date(cycle_year, 7, 12),
            date(cycle_year + 1, 1, 11),
            datetime(cycle_year + 1, 1, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"NYSBOE {cycle_year + 1} January Periodic Report (NY Elec. Law § 14-108)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=NY_SOURCE_SYSTEM,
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

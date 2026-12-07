"""Official Washington PDC statutory C-4 reporting calendar (RCW 42.17A.235)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timezone

from adapters.base import ExpectedFilingRule
from adapters.wa_pdc.parser import WA_SOURCE_SYSTEM


def build_wa_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate key Washington PDC statutory C-4 periodic deadlines (RCW 42.17A.235)
    for active full-reporting WA committees, with a 24-hour export-lag grace window.
    """
    selected = list(active_committee_ns_ids)[:max_committees] if max_committees else list(active_committee_ns_ids)
    # Statutory key C-4 reporting milestones across an election year:
    # - Monthly C-4 due 10th of the following month (sampled at major election-year checkpoints)
    # - 21-day Pre-Primary, 7-day Pre-Primary, Post-Primary (Sep 10),
    # - 21-day Pre-General, 7-day Pre-General, Post-General (Dec 10)
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "monthly",
            date(cycle_year, 5, 1),
            date(cycle_year, 5, 31),
            datetime(cycle_year, 6, 10, 23, 59, 59, tzinfo=timezone.utc),
            f"WA PDC {cycle_year} May Monthly C-4 (RCW 42.17A.235)",
        ),
        (
            "pre_primary",
            date(cycle_year, 6, 1),
            date(cycle_year, 7, 13),
            datetime(cycle_year, 7, 14, 23, 59, 59, tzinfo=timezone.utc),
            f"WA PDC {cycle_year} 21-Day Pre-Primary C-4 (RCW 42.17A.235)",
        ),
        (
            "pre_election",
            date(cycle_year, 9, 1),
            date(cycle_year, 10, 12),
            datetime(cycle_year, 10, 13, 23, 59, 59, tzinfo=timezone.utc),
            f"WA PDC {cycle_year} 21-Day Pre-General C-4 (RCW 42.17A.235)",
        ),
        (
            "post_election",
            date(cycle_year, 10, 27),
            date(cycle_year, 11, 30),
            datetime(cycle_year, 12, 10, 23, 59, 59, tzinfo=timezone.utc),
            f"WA PDC {cycle_year} Post-General C-4 (RCW 42.17A.235)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=WA_SOURCE_SYSTEM,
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

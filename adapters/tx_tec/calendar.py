"""Official Texas Ethics Commission statutory filing calendar (2026-2027)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timezone

from adapters.base import ExpectedFilingRule
from adapters.tx_tec.parser import TX_SOURCE_SYSTEM


def build_tx_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Texas Ethics Commission statutory semiannual deadlines (Jan 15 & Jul 15)
    for active TX committees, with a 24-hour export-lag grace window.
    """
    selected = list(active_committee_ns_ids)[:max_committees] if max_committees else list(active_committee_ns_ids)
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year - 1, 7, 1),
            date(cycle_year - 1, 12, 31),
            datetime(cycle_year, 1, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"TEC {cycle_year} January Semiannual Report (Tex. Elec. Code Ch. 254)",
        ),
        (
            "semiannual",
            date(cycle_year, 1, 1),
            date(cycle_year, 6, 30),
            datetime(cycle_year, 7, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"TEC {cycle_year} July Semiannual Report (Tex. Elec. Code Ch. 254)",
        ),
        (
            "semiannual",
            date(cycle_year, 7, 1),
            date(cycle_year, 12, 31),
            datetime(cycle_year + 1, 1, 15, 23, 59, 59, tzinfo=timezone.utc),
            f"TEC {cycle_year + 1} January Semiannual Report (Tex. Elec. Code Ch. 254)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=TX_SOURCE_SYSTEM,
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

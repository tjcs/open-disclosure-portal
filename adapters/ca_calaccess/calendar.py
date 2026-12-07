"""Official California FPPC statutory Form 460 semiannual calendar (Gov. Code Ch. 4)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timezone

from adapters.base import ExpectedFilingRule
from adapters.ca_calaccess.parser import CA_SOURCE_SYSTEM


def build_ca_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate California FPPC statutory semiannual Form 460 deadlines (Jan 31 & Jul 31)
    for active state committees, with a 24-hour export-lag grace window.
    """
    selected = list(active_committee_ns_ids)[:max_committees] if max_committees else list(active_committee_ns_ids)
    deadlines: list[tuple[str, date, date, datetime, str]] = [
        (
            "semiannual",
            date(cycle_year - 1, 7, 1),
            date(cycle_year - 1, 12, 31),
            datetime(cycle_year, 1, 31, 23, 59, 59, tzinfo=timezone.utc),
            f"CA FPPC {cycle_year} January Semiannual Form 460 (Gov. Code s. 84200)",
        ),
        (
            "semiannual",
            date(cycle_year, 1, 1),
            date(cycle_year, 6, 30),
            datetime(cycle_year, 7, 31, 23, 59, 59, tzinfo=timezone.utc),
            f"CA FPPC {cycle_year} July Semiannual Form 460 (Gov. Code s. 84200)",
        ),
        (
            "semiannual",
            date(cycle_year, 7, 1),
            date(cycle_year, 12, 31),
            datetime(cycle_year + 1, 1, 31, 23, 59, 59, tzinfo=timezone.utc),
            f"CA FPPC {cycle_year + 1} January Semiannual Form 460 (Gov. Code s. 84200)",
        ),
    ]

    rules: list[ExpectedFilingRule] = []
    for cid in selected:
        for family, p_start, p_end, due_at, note in deadlines:
            rules.append(
                ExpectedFilingRule(
                    source_system=CA_SOURCE_SYSTEM,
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

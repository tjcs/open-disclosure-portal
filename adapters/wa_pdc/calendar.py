"""Official Washington PDC statutory C-4 reporting calendar (RCW 29B.25.090 + dataset uwe8-9un3)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from adapters.base import ExpectedFilingRule
from adapters.wa_pdc.parser import WA_SOURCE_SYSTEM, classify_wa_c4_family, parse_wa_date

WA_TZ = ZoneInfo("America/Los_Angeles")

# Statewide election-year C-4 period types in PDC dataset uwe8-9un3 (excludes Feb/Apr special elections)
_STATEWIDE_ELECTION_LABELS: dict[str, str] = {
    "TwentyOneDayPrePrimary": "21-Day Pre-Primary C-4",
    "SevenDayPrePrimary": "7-Day Pre-Primary C-4",
    "PostPrimary": "Post-Primary C-4",
    "TwentyOneDayPreGeneral": "21-Day Pre-General C-4",
    "SevenDayPreGeneral": "7-Day Pre-General C-4",
    "PostGeneral": "Post-General C-4",
}

# Key non-election monthly checkpoints (includes holiday/weekend-shifted Apr, Sep, Dec deadlines)
_KEY_MONTHLY_MONTHS = frozenset({4, 5, 9, 12})


def _end_of_day_wa_utc(d: date) -> datetime:
    """Convert WA local statutory deadline date (11:59:59 PM Pacific Time) to UTC."""
    return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=WA_TZ).astimezone(timezone.utc)


def _fallback_static_deadlines(cycle_year: int) -> list[tuple[str, date, date, datetime, str]]:
    """Deterministic fallback statutory C-4 milestones when uwe8-9un3 is unavailable (e.g., offline tests)."""
    return [
        (
            "monthly",
            date(cycle_year, 5, 1),
            date(cycle_year, 5, 31),
            _end_of_day_wa_utc(date(cycle_year, 6, 10)),
            f"WA PDC {cycle_year} May Monthly C-4 (RCW 29B.25.090)",
        ),
        (
            "pre_primary",
            date(cycle_year, 6, 1),
            date(cycle_year, 7, 13),
            _end_of_day_wa_utc(date(cycle_year, 7, 14)),
            f"WA PDC {cycle_year} 21-Day Pre-Primary C-4 (RCW 29B.25.090)",
        ),
        (
            "pre_election",
            date(cycle_year, 9, 1),
            date(cycle_year, 10, 12),
            _end_of_day_wa_utc(date(cycle_year, 10, 13)),
            f"WA PDC {cycle_year} 21-Day Pre-General C-4 (RCW 29B.25.090)",
        ),
        (
            "post_election",
            date(cycle_year, 10, 27),
            date(cycle_year, 11, 30),
            _end_of_day_wa_utc(date(cycle_year, 12, 10)),
            f"WA PDC {cycle_year} Post-General C-4 (RCW 29B.25.090)",
        ),
    ]


def parse_wa_calendar_deadlines(
    calendar_rows: Sequence[dict[str, Any]],
    cycle_year: int,
) -> list[tuple[str, date, date, datetime, str]]:
    """
    Parse official holiday- and weekend-adjusted C-4 due dates from WA PDC Socrata `uwe8-9un3`.

    Excludes February/April local special-election-only windows (`TwentyOneDayPreElection`,
    `SevenDayPreElection`, `PostElection`) so statewide committees are never falsely marked missing.
    """
    deadlines: list[tuple[str, date, date, datetime, str]] = []
    seen: set[tuple[str, date, date, date]] = set()

    for row in calendar_rows:
        if (str(row.get("report_type") or "").strip().upper()) != "C4":
            continue
        ptype = str(row.get("reporting_period_type") or "").strip()
        p_start = parse_wa_date(row.get("start_date"))
        p_end = parse_wa_date(row.get("end_date"))
        due_d = parse_wa_date(row.get("due_date"))
        if not p_start or not p_end or not due_d:
            continue

        family: str | None = None
        label: str | None = None
        if ptype in _STATEWIDE_ELECTION_LABELS and p_end.year == cycle_year:
            family = classify_wa_c4_family(p_start, p_end)
            label = _STATEWIDE_ELECTION_LABELS[ptype]
        elif ptype == "Monthly" and p_start.year == cycle_year and p_start.month in _KEY_MONTHLY_MONTHS:
            family = classify_wa_c4_family(p_start, p_end)
            label = f"{p_start.strftime('%B')} Monthly C-4"

        if not family or not label:
            continue

        dedupe_key = (family, p_start, p_end, due_d)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        deadlines.append(
            (
                family,
                p_start,
                p_end,
                _end_of_day_wa_utc(due_d),
                f"WA PDC {cycle_year} {label} (RCW 29B.25.090; uwe8-9un3 due {due_d.isoformat()})",
            )
        )

    deadlines.sort(key=lambda item: (item[3], item[1], item[0]))
    return deadlines


def build_wa_expected_filing_calendar(
    cycle_year: int,
    *,
    active_committee_ns_ids: Sequence[str],
    calendar_rows: Sequence[dict[str, Any]] | None = None,
    max_committees: int | None = None,
) -> list[ExpectedFilingRule]:
    """
    Generate Washington PDC statutory C-4 periodic deadlines (RCW 29B.25.090) using official
    holiday/weekend-adjusted due dates from `uwe8-9un3` (falling back to statutory defaults offline)
    for active full-reporting WA committees, with a 24-hour export-lag grace window.
    """
    selected = (
        list(active_committee_ns_ids)[:max_committees]
        if max_committees
        else list(active_committee_ns_ids)
    )
    deadlines = (
        parse_wa_calendar_deadlines(calendar_rows, cycle_year) if calendar_rows else []
    )
    if not deadlines:
        deadlines = _fallback_static_deadlines(cycle_year)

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

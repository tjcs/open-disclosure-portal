"""Canonical parser converting South Carolina Ethics (`sc_ethics`) JSON snapshots into ODP DTOs."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from adapters._ethics_portal.address import (
    clean_str,
    normalize_state,
    sanitize_city_field,
    sanitize_zip_code,
)
from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.sc_ethics.client import (
    SC_ETHICS_PORTAL_BASE,
    is_submitted_detail,
    parse_sc_datetime,
    version_sort_rank,
)
from odp.models import compute_row_fingerprint

SC_SOURCE_SYSTEM = "sc_ethics"
SC_TZ = ZoneInfo("America/New_York")

_NON_INDIVIDUAL_RE = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|BANK|"
    r"ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"FRIENDS OF|CITIZENS FOR|ELECT|CAMPAIGN|SOCIETY|FOUNDATION|CHURCH|"
    r"COMPANY|CO\.|LTD|LLP|PLLC|P\.A\.|INC\.|WALMART|STAPLES|SIGNS)\b",
    re.IGNORECASE,
)

_COMMITTEE_RE = re.compile(
    r"\b(PAC|COMMITTEE|PARTY|DEMOCRATIC|REPUBLICAN|FRIENDS OF|CITIZENS FOR|CAUCUS|FUND)\b",
    re.IGNORECASE,
)

_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def official_committee_url(agency_filer_id: str) -> str:
    """Return official SC Ethics public candidate/campaign reports URL."""
    clean_id = agency_filer_id.strip()
    if not clean_id:
        return f"{SC_ETHICS_PORTAL_BASE}/public/candidates-public-officials"
    if "-" in clean_id:
        person_id, office_id = clean_id.split("-", 1)
        if person_id.isdigit() and office_id.isdigit():
            return (
                f"{SC_ETHICS_PORTAL_BASE}/public/candidates-public-officials/person/"
                f"campaign-disclosure-reports/reports?personId={person_id}&officeId={office_id}"
            )
    return (
        f"{SC_ETHICS_PORTAL_BASE}/public/candidates-public-officials/person/"
        f"profile?personId={clean_id}"
    )


def official_filing_url(
    agency_filing_id: str,
    is_misc: bool = False,
    *,
    person_id: str | int | None = None,
    campaign_id: str | int | None = None,
) -> str:
    """Return official SC Ethics public report detail URL."""
    clean_id = str(agency_filing_id or "").strip()
    if not clean_id:
        return f"{SC_ETHICS_PORTAL_BASE}/public/campaign-reports/reports"
    if person_id is not None and campaign_id is not None:
        return (
            f"{SC_ETHICS_PORTAL_BASE}/public/candidates-public-officials/person/"
            f"campaign-disclosure-reports/report-detail"
            f"?personId={person_id}&officeId={campaign_id}&reportId={clean_id}"
        )
    return (
        f"{SC_ETHICS_PORTAL_BASE}/public/candidates-public-officials/person/"
        f"campaign-disclosure-reports/report-detail?reportId={clean_id}"
    )


def parse_sc_cents(raw: Any) -> int:
    """Parse numeric or string dollar amount into exact integer cents via Decimal ROUND_HALF_UP."""
    if raw is None or raw == "":
        return 0
    if isinstance(raw, bool):
        return 0
    s = str(raw).strip().replace("$", "").replace(",", "")
    if not s:
        return 0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return 0
    cents = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -abs(cents) if neg else cents


def parse_sc_date(raw: Any) -> date | None:
    """Parse SC Ethics date values (`Jun 03, 2026`, `December 08, 2026`, `10/1/2026`, ISO)."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.startswith("0001-01-01") or s.startswith("1900-01-01"):
        return None
    if "T" in s:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_sc_filing_period(raw: Any) -> tuple[date | None, date | None]:
    """Parse SC `filingPeriod` string like `'4/23/2026 - 6/30/2026'` into `(start, end)`."""
    s = clean_str(raw)
    if not s or "-" not in s:
        return None, None
    parts = [p.strip() for p in s.split("-", 1)]
    if len(parts) != 2:
        return None, None
    start = parse_sc_date(parts[0])
    end = parse_sc_date(parts[1])
    if start and end and end < start:
        return end, start
    return start, end


def classify_sc_report_family(
    report_type: str | None,
    report_name: str | None = None,
    election_type: str | None = None,
) -> tuple[str, bool]:
    """
    Classify SC Ethics campaign report type into canonical `(report_family, is_fast_notice)`.

    SC combines Q3 + Pre-Election (General) into `Quarter 3 & Pre-Election (General) Report 2026`
    spanning `7/1 - 10/14`, which overlaps `Quarter 4` (`10/1 - 12/31`), and allows candidates to
    file a separate closing `& Final` report over the same quarter. Checking `final` first, then
    `pre-election`, then `initial`, then `quarter` keeps all distinct statutory report slots
    cleanly disjoint while matching statutory calendar rules.
    """
    rt = f"{report_type or ''} {report_name or ''}".lower()
    et = (election_type or "").strip().lower()

    if "final" in rt:
        return "final", False
    if "pre-election" in rt or "pre election" in rt:
        if "primary" in rt or (et == "primary" and "general" not in rt):
            return "pre_primary", False
        return "pre_election", False
    if "initial" in rt:
        return "initial", False
    if "quarter" in rt or re.search(r"\bq[1-4]\b", rt):
        return "quarterly", False
    if "runoff" in rt:
        return "runoff", False
    if "special" in rt:
        return "special_election", False
    return "periodic", False


def _normalize_report_type_id(report_type: str | None) -> str:
    s = clean_str(report_type) or "Campaign Disclosure Report"
    slug = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").upper()
    return slug[:64] or "CAMPAIGN_REPORT"


def _parse_candidate_name(
    index_name: str | None,
    detail_filer_name: str | None,
) -> tuple[str, str | None, str | None]:
    """Return `(display_name, first_name, last_name)` from SC index & detail candidate names."""
    idx_s = clean_str(index_name)
    det_s = clean_str(detail_filer_name)
    first_name: str | None = None
    last_name: str | None = None

    if idx_s and "," in idx_s:
        last_part, rest = [p.strip() for p in idx_s.split(",", 1)]
        last_name = clean_str(last_part)
        if rest:
            tokens = rest.split()
            first_name = clean_str(tokens[0]) if tokens else None
    elif det_s:
        tokens = det_s.split()
        if len(tokens) >= 2:
            first_name = clean_str(tokens[0])
            last_name = clean_str(tokens[-1])

    if det_s:
        display = det_s
    elif first_name and last_name:
        display = f"{first_name} {last_name}"
    else:
        display = idx_s or "SC Candidate"
    return display, first_name, last_name


def _infer_entity_kind(
    name: str,
    *,
    occupation: str | None = None,
    is_vendor: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    if _COMMITTEE_RE.search(name):
        return "committee"
    if _NON_INDIVIDUAL_RE.search(name):
        return "organization"
    occ = clean_str(occupation)
    if occ and occ.lower() not in ("n/a", "none", "unknown", "-"):
        return "individual"
    if is_vendor:
        return "organization"
    # Two or three word alphabetic personal name heuristic when not matching org keywords
    tokens = [t for t in name.replace(".", "").split() if t]
    if 2 <= len(tokens) <= 4 and all(re.match(r"^[A-Za-z'-]+$", t) for t in tokens):
        return "individual"
    return "unknown"


def _join_street(*parts: Any) -> str | None:
    cleaned = [c for c in (clean_str(p) for p in parts) if c]
    if not cleaned:
        return None
    # Deduplicate identical adjacent street tokens
    dedup: list[str] = []
    seen: set[str] = set()
    for part in cleaned:
        key = part.lower()
        if key not in seen:
            seen.add(key)
            dedup.append(part)
    return ", ".join(dedup) if dedup else None


_SAFE_CITY_NAMES: frozenset[str] = frozenset(
    {
        "gray court",
        "washington court house",
        "king and queen court house",
        "cape may court house",
        "fairfax court house",
        "hanover court house",
        "king william court house",
        "prince george court house",
        "stafford court house",
        "surry court house",
        "sussex court house",
        "old forge way",
        "cross road",
        "high road",
        "kings way",
        "fair way",
        "mid way",
        "green way",
    }
)

_EXTRA_CITY_STREET_RE = re.compile(
    r"(?:"
    r"\b(?:ROAD|STREET|AVENUE|BOULEVARD|DRIVE|LANE|COURT|CIRCLE|PARKWAY|HIGHWAY|TRAIL|TERRACE|PLACE|WAY)\b\.?\s*$"
    r"|\b(?:BOX|APT|SUITE|STE|UNIT|BLDG|FLOOR|ROOM)\b"
    r")",
    re.IGNORECASE,
)


def _sanitize_address_fields(
    *,
    address1: Any,
    address2: Any,
    city: Any,
    state: Any,
    zip_code: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Return `(raw_street_address, clean_city, clean_state, clean_zip)` enforcing strict
    residential street-address isolation (street tokens NEVER leak into city/state/zip).
    """
    clean_city, leaked_from_city = sanitize_city_field(city)
    if (
        clean_city
        and clean_city.lower() not in _SAFE_CITY_NAMES
        and _EXTRA_CITY_STREET_RE.search(clean_city)
    ):
        leaked_from_city = _join_street(leaked_from_city, clean_city)
        clean_city = None
    clean_state = normalize_state(state)
    clean_zip = sanitize_zip_code(zip_code)
    raw_street = _join_street(address1, address2, leaked_from_city)
    return raw_street, clean_city, clean_state, clean_zip


def _extract_overview_maps(
    detail: dict[str, Any],
) -> tuple[dict[str, int], dict[str, int], dict[str, tuple[int, int]]]:
    """Extract exact integer-cent maps for `overview.income`, `overview.expenditures`, and `overview.totals`."""
    ov = detail.get("overview") if isinstance(detail.get("overview"), dict) else {}
    income_map: dict[str, int] = {}
    for row in ov.get("income") or []:
        if isinstance(row, dict) and row.get("type"):
            income_map[str(row["type"]).strip()] = parse_sc_cents(row.get("filingPeriod"))

    exp_map: dict[str, int] = {}
    for row in ov.get("expenditures") or []:
        if isinstance(row, dict) and row.get("type"):
            exp_map[str(row["type"]).strip()] = parse_sc_cents(row.get("filingPeriod"))

    totals_map: dict[str, tuple[int, int]] = {}
    for row in ov.get("totals") or []:
        if isinstance(row, dict) and row.get("totalType"):
            totals_map[str(row["totalType"]).strip()] = (
                parse_sc_cents(row.get("startingBalance")),
                parse_sc_cents(row.get("endingBalance")),
            )

    return income_map, exp_map, totals_map


def _resolve_chain_root_and_prev(
    report_id: int,
    detail: dict[str, Any],
    *,
    known_submitted_ids: set[int] | None = None,
) -> tuple[int, str | None, bool]:
    """
    Determine `(root_report_id, previous_agency_filing_id, is_amendment_version)` from `detail["versions"]`.

    Orders versions deterministically (`Original Report` -> `Amendment 1` -> `Amendment 2` ...).
    When `known_submitted_ids` is supplied (Verified Tier full chain), links strictly to the
    immediately preceding SUBMITTED version in the chain so unsubmitted gaps never dangle.
    """
    versions = detail.get("versions")
    if not isinstance(versions, list) or not versions:
        is_amend = bool(detail.get("isAmendment"))
        return report_id, None, is_amend

    entries: list[tuple[tuple[int, int], int, str]] = []
    seen_ids: set[int] = set()
    for v in versions:
        if not isinstance(v, dict):
            continue
        try:
            vid = int(v.get("id"))
        except (TypeError, ValueError):
            continue
        if vid <= 0 or vid in seen_ids:
            continue
        seen_ids.add(vid)
        entries.append((version_sort_rank(v), vid, str(v.get("name") or "").strip()))

    if not entries:
        return report_id, None, bool(detail.get("isAmendment"))

    entries.sort(key=lambda x: x[0])

    # Filter to versions <= report_id rank (or known_submitted_ids when provided)
    cur_pos = next((i for i, (_, vid, _) in enumerate(entries) if vid == report_id), None)
    if known_submitted_ids is not None:
        chain = [e for e in entries if e[1] in known_submitted_ids or e[1] == report_id]
    elif cur_pos is not None:
        chain = entries[: cur_pos + 1]
    else:
        chain = [e for e in entries if e[1] <= report_id]
        if not any(e[1] == report_id for e in chain):
            chain.append(((10**6, report_id), report_id, ""))

    if not chain:
        return report_id, None, bool(detail.get("isAmendment"))

    root_id = chain[0][1]
    idx_in_chain = next((i for i, (_, vid, _) in enumerate(chain) if vid == report_id), 0)
    if idx_in_chain > 0:
        prev_id = str(chain[idx_in_chain - 1][1])
        return root_id, prev_id, True
    return root_id, None, False


def _committee_from_index(
    index_row: dict[str, Any],
    detail: dict[str, Any] | None = None,
) -> CommitteeDTO:
    cand_filer_id = str(index_row.get("candidateFilerId") or "").strip()
    campaign_id = str(index_row.get("campaignId") or "").strip()
    report_id = str(index_row.get("reportId") or "").strip()

    if campaign_id:
        committee_ns_id = f"{SC_SOURCE_SYSTEM}:campaign:{campaign_id}"
        agency_filer_id = f"{cand_filer_id}-{campaign_id}" if cand_filer_id else campaign_id
    elif cand_filer_id:
        committee_ns_id = f"{SC_SOURCE_SYSTEM}:filer:{cand_filer_id}"
        agency_filer_id = cand_filer_id
    else:
        committee_ns_id = f"{SC_SOURCE_SYSTEM}:report_filer:{report_id}"
        agency_filer_id = report_id

    display_name, first_name, last_name = _parse_candidate_name(
        index_row.get("candidateName"),
        detail.get("filerName") if isinstance(detail, dict) else None,
    )
    office = clean_str(index_row.get("office"))
    election_type = clean_str(
        index_row.get("electionType")
        or (detail.get("electionType") if isinstance(detail, dict) else None)
    )
    related_cand = f"{SC_SOURCE_SYSTEM}:filer:{cand_filer_id}" if cand_filer_id else None

    return CommitteeDTO(
        committee_ns_id=committee_ns_id,
        source_system=SC_SOURCE_SYSTEM,
        agency_filer_id=agency_filer_id,
        name=display_name,
        candidate_first_name=first_name,
        candidate_last_name=last_name,
        account_type_code=election_type,
        committee_type="candidate",
        office_sought=office,
        state="SC",
        is_active=True,
        related_candidate_ns_id=related_cand,
        official_url=official_committee_url(agency_filer_id),
    )


def _infer_filing_year(
    index_row: dict[str, Any],
    detail: dict[str, Any],
    period_start: date | None,
    period_end: date | None,
    default_year: int = 2026,
) -> int:
    if period_end is not None:
        return period_end.year
    if period_start is not None:
        return period_start.year
    rt = f"{detail.get('reportType') or ''} {index_row.get('reportName') or ''}"
    m = _YEAR_RE.search(rt)
    if m:
        return int(m.group(1))
    raw_ey = str(index_row.get("electionyear") or "").strip()
    if raw_ey.isdigit():
        return int(raw_ey)
    return default_year


def _parse_detail_lines(
    *,
    version_id: str,
    report_id: int,
    detail: dict[str, Any],
    filer_display_name: str,
    file_sha256: str = "",
) -> list[ReportedLineDTO]:
    """Parse all itemized contributions, account credits, expenditures, and loans for one report version."""
    lines: list[ReportedLineDTO] = []

    # 1. Contributions (Cash + In-Kind + Personal + Debt Setoff — included in cover raised_cents)
    contrib_block = detail.get("contributions") if isinstance(detail.get("contributions"), dict) else {}
    contrib_details = contrib_block.get("details") if isinstance(contrib_block.get("details"), list) else []
    contrib_seq: dict[str, int] = defaultdict(int)
    for idx, item in enumerate(contrib_details, 1):
        if not isinstance(item, dict):
            continue
        amount_cents = parse_sc_cents(item.get("amount"))
        cid_raw = str(item.get("contributorId") or idx)
        contrib_seq[cid_raw] += 1
        item_id = f"contrib:{cid_raw}:{contrib_seq[cid_raw]}"

        tx_date = parse_sc_date(item.get("dateSort")) or parse_sc_date(item.get("date"))
        name = clean_str(item.get("contributor")) or "Unknown Contributor"
        occ = clean_str(item.get("occupation"))
        desc = clean_str(item.get("description"))
        is_personal = (
            (occ is not None and occ.lower() == "personal")
            or (desc is not None and "personal contribution" in desc.lower())
        )
        tx_code = "PERS_CONTRIB" if is_personal else "CONTRIB"
        tx_desc = "Personal Contribution" if is_personal else "Campaign Contribution"

        raw_street, clean_city, clean_state, clean_zip = _sanitize_address_fields(
            address1=item.get("address"),
            address2=item.get("address2"),
            city=item.get("city"),
            state=item.get("state"),
            zip_code=item.get("zip"),
        )
        ent_kind = "individual" if is_personal else _infer_entity_kind(name, occupation=occ)
        fp = compute_row_fingerprint(
            schedule="receipts",
            tx_code=tx_code,
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="in",
            participant_name=name,
            city=clean_city,
            state=clean_state,
            zip_code=clean_zip,
            purpose_description=desc,
            is_subitem=False,
            is_excluded_from_cover=False,
        )
        lines.append(
            ReportedLineDTO(
                version_id=version_id,
                source_system=SC_SOURCE_SYSTEM,
                agency_item_id=item_id,
                schedule="receipts",
                tx_code=tx_code,
                tx_code_desc=tx_desc,
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="in",
                is_subitem=False,
                is_excluded_from_cover=False,
                participant_role="contributor",
                entity_kind=ent_kind,
                participant_name=name,
                reported_occupation=occ,
                city=clean_city,
                state=clean_state,
                zip_code=clean_zip,
                raw_street_address=raw_street,
                purpose_description=desc,
                row_fingerprint=fp,
                dataset_name="report_details",
                row_locator=f"report:{report_id}:contributions:{idx}",
                file_sha256=file_sha256,
            )
        )

    # 2. Account Credits (interest, bank refunds, rebates — included in cover raised_cents)
    credit_block = detail.get("accountCredits") if isinstance(detail.get("accountCredits"), dict) else {}
    credit_details = credit_block.get("details") if isinstance(credit_block.get("details"), list) else []
    credit_seq: dict[str, int] = defaultdict(int)
    for idx, item in enumerate(credit_details, 1):
        if not isinstance(item, dict):
            continue
        amount_cents = parse_sc_cents(item.get("amount"))
        pid_raw = str(item.get("paidById") or idx)
        credit_seq[pid_raw] += 1
        item_id = f"credit:{pid_raw}:{credit_seq[pid_raw]}"

        tx_date = parse_sc_date(item.get("dateSort")) or parse_sc_date(item.get("date"))
        name = clean_str(item.get("paidBy")) or "Account Credit"
        desc = clean_str(item.get("description"))
        raw_street, clean_city, clean_state, clean_zip = _sanitize_address_fields(
            address1=item.get("address"),
            address2=item.get("address2"),
            city=item.get("city"),
            state=item.get("state"),
            zip_code=item.get("zip"),
        )
        ent_kind = _infer_entity_kind(name, is_vendor=True)
        fp = compute_row_fingerprint(
            schedule="account_credits",
            tx_code="ACCT_CREDIT",
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="in",
            participant_name=name,
            city=clean_city,
            state=clean_state,
            zip_code=clean_zip,
            purpose_description=desc,
            is_subitem=False,
            is_excluded_from_cover=False,
        )
        lines.append(
            ReportedLineDTO(
                version_id=version_id,
                source_system=SC_SOURCE_SYSTEM,
                agency_item_id=item_id,
                schedule="account_credits",
                tx_code="ACCT_CREDIT",
                tx_code_desc="Account Credit",
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="in",
                is_subitem=False,
                is_excluded_from_cover=False,
                participant_role="filer_bank" if "bank" in name.lower() else "other",
                entity_kind=ent_kind,
                participant_name=name,
                city=clean_city,
                state=clean_state,
                zip_code=clean_zip,
                raw_street_address=raw_street,
                purpose_description=desc,
                row_fingerprint=fp,
                dataset_name="report_details",
                row_locator=f"report:{report_id}:accountCredits:{idx}",
                file_sha256=file_sha256,
            )
        )

    # 3. Expenditures (Expenditures + Returned Contributions + In-Kind Expenditures — included in cover spent_cents)
    exp_block = detail.get("expenditures") if isinstance(detail.get("expenditures"), dict) else {}
    exp_details = exp_block.get("details") if isinstance(exp_block.get("details"), list) else []
    exp_seq: dict[str, int] = defaultdict(int)
    for idx, item in enumerate(exp_details, 1):
        if not isinstance(item, dict):
            continue
        amount_cents = parse_sc_cents(item.get("amount"))
        vid_raw = str(item.get("paidToId") or idx)
        exp_seq[vid_raw] += 1
        item_id = f"expend:{vid_raw}:{exp_seq[vid_raw]}"

        tx_date = parse_sc_date(item.get("dateSort")) or parse_sc_date(item.get("date"))
        name = clean_str(item.get("paidTo")) or "Unknown Payee"
        desc = clean_str(item.get("description"))
        is_returned = desc is not None and "returned contribution" in desc.lower()
        tx_code = "RET_CONTRIB" if is_returned else "EXPEND"
        tx_desc = "Returned Contribution" if is_returned else "Campaign Expenditure"

        raw_street, clean_city, clean_state, clean_zip = _sanitize_address_fields(
            address1=item.get("address"),
            address2=item.get("address2"),
            city=item.get("city"),
            state=item.get("state"),
            zip_code=item.get("zip"),
        )
        ent_kind = _infer_entity_kind(name, is_vendor=True)
        fp = compute_row_fingerprint(
            schedule="expenditures",
            tx_code=tx_code,
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="out",
            participant_name=name,
            city=clean_city,
            state=clean_state,
            zip_code=clean_zip,
            purpose_description=desc,
            is_subitem=False,
            is_excluded_from_cover=False,
        )
        lines.append(
            ReportedLineDTO(
                version_id=version_id,
                source_system=SC_SOURCE_SYSTEM,
                agency_item_id=item_id,
                schedule="expenditures",
                tx_code=tx_code,
                tx_code_desc=tx_desc,
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="out",
                is_subitem=False,
                is_excluded_from_cover=False,
                participant_role="payee",
                entity_kind=ent_kind,
                participant_name=name,
                city=clean_city,
                state=clean_state,
                zip_code=clean_zip,
                raw_street_address=raw_street,
                purpose_description=desc,
                row_fingerprint=fp,
                dataset_name="report_details",
                row_locator=f"report:{report_id}:expenditures:{idx}",
                file_sha256=file_sha256,
            )
        )

    # 4. Loans (excluded from operating raised/spent totals; tracked separately in loans_cents & debts_cents)
    loans_block = detail.get("loans") if isinstance(detail.get("loans"), dict) else {}
    loan_groups: list[tuple[str, str]] = [
        ("commercialLoans", "comm"),
        ("personalLoans", "pers"),
    ]
    # Only read allLoans as fallback if both commercialLoans and personalLoans are completely empty
    has_split_loans = any(
        isinstance(loans_block.get(gk), dict)
        and any(loans_block[gk].get(sub) for sub in ("newLoans", "paymentsThisPeriod", "repaidForgivenInFull"))
        for gk, _ in loan_groups
    )
    if not has_split_loans and isinstance(loans_block.get("allLoans"), dict):
        loan_groups.append(("allLoans", "all"))

    for group_key, prefix in loan_groups:
        grp = loans_block.get(group_key)
        if not isinstance(grp, dict):
            continue
        is_personal_grp = prefix == "pers"

        # 4a. New loans received this period
        for idx, item in enumerate(grp.get("newLoans") or [], 1):
            if not isinstance(item, dict):
                continue
            amount_cents = parse_sc_cents(item.get("loanAmount"))
            tx_date = parse_sc_date(item.get("originationDate"))
            lender_name = clean_str(item.get("lender")) or (
                filer_display_name if is_personal_grp else "Commercial Lender"
            )
            tx_code = "LOAN_PERS" if is_personal_grp else "LOAN_COMM"
            tx_desc = "Personal Loan Received" if is_personal_grp else "Commercial Loan Received"
            notes: list[str] = []
            if item.get("term"):
                notes.append(f"Term: {clean_str(item.get('term'))}")
            if item.get("interestRate") not in (None, ""):
                notes.append(f"Rate: {item.get('interestRate')}")
            if item.get("isFullyForgiven"):
                notes.append("Fully Forgiven")
            elif item.get("isPartiallyForgiven"):
                notes.append("Partially Forgiven")
            purpose = "; ".join(notes) if notes else None
            fp = compute_row_fingerprint(
                schedule="loans",
                tx_code=tx_code,
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="in",
                participant_name=lender_name,
                purpose_description=purpose,
                is_subitem=False,
                is_excluded_from_cover=True,
            )
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=SC_SOURCE_SYSTEM,
                    agency_item_id=f"loan:{prefix}:new:{idx}",
                    schedule="loans",
                    tx_code=tx_code,
                    tx_code_desc=tx_desc,
                    tx_date=tx_date,
                    amount_cents=amount_cents,
                    direction="in",
                    is_subitem=False,
                    is_excluded_from_cover=True,
                    participant_role="lender",
                    entity_kind="individual" if is_personal_grp else _infer_entity_kind(lender_name, is_vendor=True),
                    participant_name=lender_name,
                    purpose_description=purpose,
                    row_fingerprint=fp,
                    dataset_name="report_details",
                    row_locator=f"report:{report_id}:loans:{group_key}:newLoans:{idx}",
                    file_sha256=file_sha256,
                )
            )

        # 4b. Loan payments made this period
        for idx, item in enumerate(grp.get("paymentsThisPeriod") or [], 1):
            if not isinstance(item, dict):
                continue
            amount_cents = parse_sc_cents(
                item.get("amountPaid")
                if item.get("amountPaid") not in (None, "")
                else item.get("amount")
            )
            if amount_cents == 0 and item.get("principal"):
                amount_cents = parse_sc_cents(item.get("principal")) + parse_sc_cents(
                    item.get("interestPaid")
                )
            tx_date = (
                parse_sc_date(item.get("paymentDate"))
                or parse_sc_date(item.get("date"))
                or parse_sc_date(item.get("originationDate"))
            )
            lender_name = clean_str(item.get("lender")) or (
                filer_display_name if is_personal_grp else "Commercial Lender"
            )
            purpose = "Loan payment"
            if item.get("interestPaid"):
                purpose = f"Loan payment (interest: {item.get('interestPaid')})"
            fp = compute_row_fingerprint(
                schedule="loans",
                tx_code="LOAN_PAY",
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="out",
                participant_name=lender_name,
                purpose_description=purpose,
                is_subitem=False,
                is_excluded_from_cover=True,
            )
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=SC_SOURCE_SYSTEM,
                    agency_item_id=f"loan:{prefix}:pay:{idx}",
                    schedule="loans",
                    tx_code="LOAN_PAY",
                    tx_code_desc="Loan Payment",
                    tx_date=tx_date,
                    amount_cents=amount_cents,
                    direction="out",
                    is_subitem=False,
                    is_excluded_from_cover=True,
                    participant_role="lender",
                    entity_kind="individual" if is_personal_grp else _infer_entity_kind(lender_name, is_vendor=True),
                    participant_name=lender_name,
                    purpose_description=purpose,
                    row_fingerprint=fp,
                    dataset_name="report_details",
                    row_locator=f"report:{report_id}:loans:{group_key}:paymentsThisPeriod:{idx}",
                    file_sha256=file_sha256,
                )
            )

        # 4c. Loans repaid or forgiven in full
        for idx, item in enumerate(grp.get("repaidForgivenInFull") or [], 1):
            if not isinstance(item, dict):
                continue
            amount_cents = parse_sc_cents(item.get("amountPaid"))
            if amount_cents == 0:
                amount_cents = parse_sc_cents(item.get("principal"))
            tx_date = parse_sc_date(item.get("finalPayment")) or parse_sc_date(
                item.get("originationDate")
            )
            lender_name = clean_str(item.get("lender")) or (
                filer_display_name if is_personal_grp else "Commercial Lender"
            )
            forgiven_flag = bool(item.get("loanFullyForgiven") or item.get("isFullyForgiven"))
            partial_flag = bool(
                item.get("loanPartiallyForgiven") or item.get("isPartiallyForgiven")
            )
            if forgiven_flag:
                purpose = "Loan forgiven in full"
            elif partial_flag:
                purpose = "Loan partially forgiven / closed"
            else:
                purpose = "Loan repaid in full"
            fp = compute_row_fingerprint(
                schedule="loans",
                tx_code="LOAN_REPAID",
                tx_date=tx_date,
                amount_cents=amount_cents,
                direction="info",
                participant_name=lender_name,
                purpose_description=purpose,
                is_subitem=False,
                is_excluded_from_cover=True,
            )
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=SC_SOURCE_SYSTEM,
                    agency_item_id=f"loan:{prefix}:repaid:{idx}",
                    schedule="loans",
                    tx_code="LOAN_REPAID",
                    tx_code_desc="Loan Repaid or Forgiven in Full",
                    tx_date=tx_date,
                    amount_cents=amount_cents,
                    direction="info",
                    is_subitem=False,
                    is_excluded_from_cover=True,
                    participant_role="lender",
                    entity_kind="individual" if is_personal_grp else _infer_entity_kind(lender_name, is_vendor=True),
                    participant_name=lender_name,
                    purpose_description=purpose,
                    row_fingerprint=fp,
                    dataset_name="report_details",
                    row_locator=f"report:{report_id}:loans:{group_key}:repaidForgivenInFull:{idx}",
                    file_sha256=file_sha256,
                )
            )

    return lines


def build_sc_report_bundle_from_detail(
    *,
    report_id: int,
    index_row: dict[str, Any],
    detail: dict[str, Any],
    tier: Literal["fast", "verified"] = "verified",
    known_submitted_ids: set[int] | None = None,
    canonical_logical_report: LogicalReportDTO | None = None,
    is_tip_version: bool = True,
    file_sha256: str = "",
) -> ParsedReportBundle:
    """Build a complete `ParsedReportBundle` (committee, logical report, version, lines) for one SC version."""
    committee = _committee_from_index(index_row, detail)
    period_start, period_end = parse_sc_filing_period(detail.get("filingPeriod"))
    report_type = clean_str(detail.get("reportType")) or clean_str(index_row.get("reportName")) or "Campaign Disclosure Report"
    report_family, is_fast_notice = classify_sc_report_family(
        report_type,
        index_row.get("reportName"),
        detail.get("electionType") or index_row.get("electionType"),
    )
    filing_year = _infer_filing_year(index_row, detail, period_start, period_end)

    root_id, prev_filing_id, is_amend = _resolve_chain_root_and_prev(
        report_id,
        detail,
        known_submitted_ids=known_submitted_ids,
    )
    logical_report_id = (
        canonical_logical_report.logical_report_id
        if canonical_logical_report is not None
        else f"{SC_SOURCE_SYSTEM}:logical:{root_id}"
    )
    logical_report = (
        canonical_logical_report
        if canonical_logical_report is not None
        else LogicalReportDTO(
            logical_report_id=logical_report_id,
            source_system=SC_SOURCE_SYSTEM,
            committee_ns_id=committee.committee_ns_id,
            report_family=report_family,
            agency_report_type_id=_normalize_report_type_id(report_type),
            agency_report_type_desc=report_type,
            is_fast_notice=is_fast_notice,
            filing_year=filing_year,
            period_start=period_start,
            period_end=period_end,
        )
    )

    # Filed timestamp: exact `lastUpdated` on the tip version, or `overview.submittedDate` on prior versions
    ov = detail.get("overview") if isinstance(detail.get("overview"), dict) else {}
    agency_filed_at: datetime | None = None
    if is_tip_version:
        agency_filed_at = parse_sc_datetime(index_row.get("lastUpdated"))
    if agency_filed_at is None:
        sub_d = parse_sc_date(ov.get("submittedDate"))
        if sub_d is not None:
            agency_filed_at = datetime(sub_d.year, sub_d.month, sub_d.day, 12, 0, 0, tzinfo=SC_TZ).astimezone(
                timezone.utc
            )

    income_map, exp_map, totals_map = _extract_overview_maps(detail)

    # Operating raised = Cash + In-kind + Personal + Debt Setoff + Account Credits
    # (Loans are tracked separately in loans_cents / debts_cents; exact penny match to itemized lines!)
    contrib_total_cents = (
        income_map.get("Cash Contributions", 0)
        + income_map.get("In-kind Contributions", 0)
        + income_map.get("Personal Contributions", 0)
        + income_map.get("Debt Setoff Funds", 0)
    )
    account_credits_cents = income_map.get("Account Credits", 0)
    raised_cents = contrib_total_cents + account_credits_cents
    loans_cents = income_map.get("Loans", 0)
    inkind_cents = income_map.get("In-kind Contributions", 0)

    # Operating spent = Expenditures + Returned Contributions + In-Kind Expenditures
    # (Loan repayments are excluded from operating spent and reflected in ending cash/loan balances)
    spent_cents = (
        exp_map.get("Expenditures", 0)
        + exp_map.get("Returned Contributions", 0)
        + exp_map.get("In-Kind Expenditures", 0)
    )

    contrib_block = detail.get("contributions") if isinstance(detail.get("contributions"), dict) else {}
    credit_block = detail.get("accountCredits") if isinstance(detail.get("accountCredits"), dict) else {}
    exp_block = detail.get("expenditures") if isinstance(detail.get("expenditures"), dict) else {}

    agency_itemized_raised_cents = parse_sc_cents(contrib_block.get("contributionsTotal")) + parse_sc_cents(
        credit_block.get("accountCreditsTotal")
    )
    agency_itemized_spent_cents = parse_sc_cents(exp_block.get("expendituresTotal"))

    beginning_balance_cents: int | None = None
    cash_on_hand_cents: int | None = None
    if "Campaign Funds" in totals_map:
        beginning_balance_cents, cash_on_hand_cents = totals_map["Campaign Funds"]
    debts_cents = totals_map["Loans"][1] if "Loans" in totals_map else 0

    version_id = f"{SC_SOURCE_SYSTEM}:report:{report_id}"
    lines = _parse_detail_lines(
        version_id=version_id,
        report_id=report_id,
        detail=detail,
        filer_display_name=committee.name,
        file_sha256=file_sha256,
    )

    # If SC records a loan balance / loan cash movement that adjusts Campaign Funds without
    # an explicit loan detail object (e.g., loan originated & closed or balance-adjusted),
    # record an explicit excluded loan-adjustment note so cover balance differences are transparent.
    excluded_schedules: list[str] = []
    if loans_cents != 0 or debts_cents != 0 or exp_map.get("Total", 0) != spent_cents:
        excluded_schedules.append("loans")

    version = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=logical_report_id,
        source_system=SC_SOURCE_SYSTEM,
        agency_filing_id=str(report_id),
        agency_amendment_id="",
        previous_agency_filing_id=prev_filing_id,
        version_status="full_replacement" if (prev_filing_id or is_amend) else "original",
        amendment_reason="Amended Campaign Disclosure Report" if (prev_filing_id or is_amend) else None,
        agency_filed_at=agency_filed_at,
        tier=tier,
        is_verified=(tier == "verified"),
        beginning_balance_cents=beginning_balance_cents,
        raised_cents=raised_cents,
        spent_cents=spent_cents,
        cash_on_hand_cents=cash_on_hand_cents,
        loans_cents=loans_cents,
        debts_cents=debts_cents,
        inkind_cents=inkind_cents,
        unitemized_raised_cents=0,
        unitemized_spent_cents=0,
        agency_itemized_raised_cents=agency_itemized_raised_cents,
        agency_itemized_spent_cents=agency_itemized_spent_cents,
        official_url=official_filing_url(
            str(report_id),
            person_id=index_row.get("candidateFilerId"),
            campaign_id=index_row.get("campaignId"),
        ),
        dataset_name="report_details",
        row_locator=f"report:{report_id}",
        file_sha256=file_sha256,
        excluded_schedules=excluded_schedules,
    )

    return ParsedReportBundle(
        committee=committee,
        logical_report=logical_report,
        version=version,
        lines=lines,
        file_sha256=file_sha256,
    )


def parse_sc_recent_stubs(
    rows: Sequence[dict[str, Any]],
    *,
    cycle_year: int = 2026,
) -> list[RecentFilingStub]:
    """Convert raw `POST /Candidate/Report/Public/Campaign/Get/Reports` rows into Fast Tier stubs."""
    stubs: list[RecentFilingStub] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_rid = row.get("reportId")
        try:
            rid = int(raw_rid)
        except (TypeError, ValueError):
            continue
        if rid <= 0:
            continue

        committee = _committee_from_index(row)
        report_name = clean_str(row.get("reportName")) or "Campaign Disclosure Report"
        report_family, is_fast_notice = classify_sc_report_family(
            report_name,
            report_name,
            row.get("electionType"),
        )
        m_yr = _YEAR_RE.search(report_name)
        filing_year = int(m_yr.group(1)) if m_yr else cycle_year
        stubs.append(
            RecentFilingStub(
                source_system=SC_SOURCE_SYSTEM,
                agency_filing_id=str(rid),
                agency_amendment_id="",
                agency_filer_id=committee.agency_filer_id,
                committee_ns_id=committee.committee_ns_id,
                committee_name=committee.name,
                agency_report_type_id=_normalize_report_type_id(report_name),
                agency_report_type_desc=report_name,
                report_family=report_family,
                is_fast_notice=is_fast_notice,
                filing_year=filing_year,
                agency_filed_at=parse_sc_datetime(row.get("lastUpdated")),
                is_amendment=False,
                official_url=official_filing_url(
                    str(rid),
                    person_id=row.get("candidateFilerId"),
                    campaign_id=row.get("campaignId"),
                ),
                raw_payload=row,
            )
        )
    return stubs


def _expand_jsonl_record(
    record: dict[str, Any],
    *,
    file_sha256: str = "",
) -> list[ParsedReportBundle]:
    """
    Expand one JSONL record `{reportId, index, detail, prior_versions}` into chronologically
    ordered `ParsedReportBundle`s (Original Report -> Amendment 1 -> ... -> Tip Version),
    sharing one canonical `LogicalReportDTO` across the entire amendment chain.
    """
    index_row = record.get("index")
    tip_detail = record.get("detail")
    if not isinstance(index_row, dict) or not isinstance(tip_detail, dict):
        return []
    try:
        tip_rid = int(record.get("reportId") or index_row.get("reportId"))
    except (TypeError, ValueError):
        return []
    if tip_rid <= 0:
        return []

    # Collect all submitted versions in this chain (prior versions + tip)
    by_vid: dict[int, dict[str, Any]] = {}
    for pv in record.get("prior_versions") or []:
        if not isinstance(pv, dict):
            continue
        pdet = pv.get("detail")
        try:
            pvid = int(pv.get("reportId"))
        except (TypeError, ValueError):
            continue
        if pvid > 0 and isinstance(pdet, dict) and is_submitted_detail(pdet):
            by_vid[pvid] = pdet

    if is_submitted_detail(tip_detail) or not by_vid:
        by_vid[tip_rid] = tip_detail

    known_submitted_ids = set(by_vid.keys())

    # Order versions strictly by SC `versions[]` rank (Original -> Amendment 1 -> Amendment 2 -> ...)
    rank_lookup: dict[int, tuple[int, int]] = {}
    for v in tip_detail.get("versions") or []:
        if isinstance(v, dict):
            try:
                vid = int(v.get("id"))
                rank_lookup[vid] = version_sort_rank(v)
            except (TypeError, ValueError):
                continue

    ordered_vids = sorted(
        by_vid.keys(),
        key=lambda vid: rank_lookup.get(vid, (10**6, vid)),
    )

    # Compute canonical LogicalReportDTO from the tip version (latest submitted version)
    tip_bundle = build_sc_report_bundle_from_detail(
        report_id=ordered_vids[-1],
        index_row=index_row,
        detail=by_vid[ordered_vids[-1]],
        tier="verified",
        known_submitted_ids=known_submitted_ids,
        is_tip_version=(ordered_vids[-1] == tip_rid),
        file_sha256=file_sha256,
    )
    canonical_lr = tip_bundle.logical_report

    bundles: list[ParsedReportBundle] = []
    for vid in ordered_vids[:-1]:
        bundles.append(
            build_sc_report_bundle_from_detail(
                report_id=vid,
                index_row=index_row,
                detail=by_vid[vid],
                tier="verified",
                known_submitted_ids=known_submitted_ids,
                canonical_logical_report=canonical_lr,
                is_tip_version=(vid == tip_rid),
                file_sha256=file_sha256,
            )
        )
    bundles.append(tip_bundle)
    return bundles


def _chain_sort_key(chain: list[ParsedReportBundle]) -> tuple[datetime, int]:
    tip = chain[-1].version
    filed_at = tip.agency_filed_at or datetime(1970, 1, 1, tzinfo=timezone.utc)
    try:
        rid = int(tip.agency_filing_id)
    except ValueError:
        rid = 0
    return (filed_at, rid)


def _resolve_campaign_overlaps(
    campaign_chains: list[list[ParsedReportBundle]],
) -> list[ParsedReportBundle]:
    """
    Resolve unlinked same-campaign overlapping period re-filings (e.g., SC's
    `ReOpen/Finalized/Campaign` workflow or duplicate unlinked re-submissions) by
    chaining the chronologically later filing onto the overlapping prior chain tip via
    `previous_agency_filing_id` and shared `logical_report_id`.
    """
    if len(campaign_chains) <= 1:
        return [b for ch in campaign_chains for b in ch]

    ordered_chains = sorted(campaign_chains, key=_chain_sort_key)
    # Track active tips per report_family: list of [period_start, period_end, logical_report_id, tip_filing_id]
    active_by_family: dict[str, list[list[Any]]] = defaultdict(list)
    resolved_bundles: list[ParsedReportBundle] = []

    for chain in ordered_chains:
        tip_lr = chain[-1].logical_report
        p_start = tip_lr.period_start
        p_end = tip_lr.period_end
        fam = tip_lr.report_family

        matched_entry: list[Any] | None = None
        if not tip_lr.is_fast_notice and p_start is not None and p_end is not None:
            for entry in reversed(active_by_family[fam]):
                e_start, e_end = entry[0], entry[1]
                if e_start <= p_end and p_start <= e_end:
                    matched_entry = entry
                    break

        if matched_entry is not None:
            shared_lr_id: str = matched_entry[2]
            prior_tip_fid: str = matched_entry[3]
            updated_lr = tip_lr.model_copy(update={"logical_report_id": shared_lr_id})
            relinked: list[ParsedReportBundle] = []
            for idx, b in enumerate(chain):
                v_updates: dict[str, Any] = {"logical_report_id": shared_lr_id}
                if idx == 0:
                    v_updates["previous_agency_filing_id"] = prior_tip_fid
                    v_updates["version_status"] = "full_replacement"
                    if not b.version.amendment_reason:
                        v_updates["amendment_reason"] = (
                            "Re-filed or reopened report replacing overlapping period"
                        )
                relinked.append(
                    b.model_copy(
                        update={
                            "logical_report": updated_lr,
                            "version": b.version.model_copy(update=v_updates),
                        }
                    )
                )
            matched_entry[0] = min(matched_entry[0], p_start)
            matched_entry[1] = max(matched_entry[1], p_end)
            matched_entry[3] = relinked[-1].version.agency_filing_id
            resolved_bundles.extend(relinked)
        else:
            if not tip_lr.is_fast_notice and p_start is not None and p_end is not None:
                active_by_family[fam].append(
                    [p_start, p_end, tip_lr.logical_report_id, chain[-1].version.agency_filing_id]
                )
            resolved_bundles.extend(chain)

    return resolved_bundles


def iter_sc_ethics_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 400,
) -> Iterator[ParsedBatch]:
    """
    Stream validated South Carolina Ethics JSONL snapshot in bounded `ParsedBatch` chunks,
    flushing on `committee_ns_id` (`campaignId`) boundaries so same-campaign overlapping
    re-filings/reopenings chain deterministically with zero unresolved conflicts.
    """
    details_path = file_paths.get("report_details")
    if details_path is None or not details_path.exists():
        return

    committees_buf: dict[str, CommitteeDTO] = {}
    lrs_buf: dict[str, LogicalReportDTO] = {}
    versions_buf: list[ReportVersionDTO] = []
    lines_buf: list[ReportedLineDTO] = []
    seen_version_ids: set[str] = set()
    latest_ts: datetime | None = None
    records_in_chunk = 0

    current_cid: str | None = None
    current_campaign_chains: list[list[ParsedReportBundle]] = []

    def _absorb_campaign() -> None:
        nonlocal latest_ts, records_in_chunk, current_campaign_chains
        if not current_campaign_chains:
            return
        resolved = _resolve_campaign_overlaps(current_campaign_chains)
        records_in_chunk += len(current_campaign_chains)
        current_campaign_chains = []
        for b in resolved:
            if b.version.version_id in seen_version_ids:
                continue
            seen_version_ids.add(b.version.version_id)
            committees_buf[b.committee.committee_ns_id] = b.committee
            lrs_buf[b.logical_report.logical_report_id] = b.logical_report
            versions_buf.append(b.version)
            lines_buf.extend(b.lines)
            if b.version.agency_filed_at and (
                latest_ts is None or b.version.agency_filed_at > latest_ts
            ):
                latest_ts = b.version.agency_filed_at

    def _flush() -> ParsedBatch:
        nonlocal committees_buf, lrs_buf, versions_buf, lines_buf, records_in_chunk
        batch = ParsedBatch(
            source_system=SC_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_ts,
            committees=list(committees_buf.values()),
            logical_reports=list(lrs_buf.values()),
            versions=versions_buf,
            lines=lines_buf,
        )
        committees_buf = {}
        lrs_buf = {}
        versions_buf = []
        lines_buf = []
        records_in_chunk = 0
        return batch

    with details_path.open("r", encoding="utf-8") as fh:
        for raw_line in fh:
            s = raw_line.strip()
            if not s:
                continue
            record = json.loads(s)
            if not isinstance(record, dict):
                continue
            bundles = _expand_jsonl_record(record)
            if not bundles:
                continue
            cid = bundles[0].committee.committee_ns_id
            if current_cid is not None and cid != current_cid:
                _absorb_campaign()
                if records_in_chunk >= max(1, chunk_size):
                    yield _flush()
            current_cid = cid
            current_campaign_chains.append(bundles)

    _absorb_campaign()
    if versions_buf or committees_buf:
        yield _flush()


def parse_sc_ethics_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse validated SC Ethics snapshot files into a single consolidated `ParsedBatch`."""
    committees: dict[str, CommitteeDTO] = {}
    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_sc_ethics_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=1000,
    ):
        for c in chunk.committees:
            committees[c.committee_ns_id] = c
        for lr in chunk.logical_reports:
            logical_reports[lr.logical_report_id] = lr
        versions.extend(chunk.versions)
        lines.extend(chunk.lines)
        if chunk.source_data_through_at and (
            latest_ts is None or chunk.source_data_through_at > latest_ts
        ):
            latest_ts = chunk.source_data_through_at

    return ParsedBatch(
        source_system=SC_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
    )

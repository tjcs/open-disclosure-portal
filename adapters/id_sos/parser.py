"""Canonical parser converting Idaho SOS Sunshine bulk CSVs and API catalog into ODP DTOs."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from adapters._ethics_portal.address import (
    clean_excel_str,
    clean_str,
    normalize_state,
    sanitize_city_field,
    sanitize_zip_code,
)
from adapters._ethics_portal.version_tree import (
    VersionNode,
    VersionTreeIndex,
    build_version_tree_from_catalog,
    normalize_report_name,
    parse_ethics_bool,
    parse_ethics_cents,
    parse_ethics_date,
    parse_ethics_datetime,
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
from adapters.id_sos.schemas import iter_id_csv_rows
from odp.models import compute_row_fingerprint

ID_SOURCE_SYSTEM = "id_sos"
ID_TZ = ZoneInfo("America/Boise")
ID_PORTAL_BASE = "https://sunshine.voteidaho.gov"

_NON_INDIVIDUAL_RE = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|BANK|"
    r"ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)
_LEADING_YEAR_RE = re.compile(r"^(20\d{2})\b")


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{ID_PORTAL_BASE}/public/filer/{clean_id}" if clean_id else f"{ID_PORTAL_BASE}/"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    clean_id = agency_filing_id.strip()
    return f"{ID_PORTAL_BASE}/public/report/{clean_id}" if clean_id else f"{ID_PORTAL_BASE}/"


def map_id_committee_type(
    filer_type_code: str | None,
    filer_type: str | None,
) -> str:
    code = (filer_type_code or "").strip().upper()
    ft = (filer_type or "").strip().lower()
    if code in ("IEXPR", "ELECM") or "independent expenditure" in ft or "electioneering" in ft:
        return "ie_pac"
    if code in ("CENC", "PTY") or "central committee" in ft or "party" in ft:
        return "party"
    if code in ("DPTSG",) or "signature gatherer" in ft or "ballot" in ft or "initiative" in ft:
        return "ballot_question"
    if code == "CAN" or "candidate" in ft:
        return "candidate"
    if code in ("PAC", "SBNBE") or "political committee" in ft or "pac" in ft or "committee" in ft:
        return "pac"
    return "other"


def classify_id_report_family(
    report_name: str,
    report_type: str,
    report_type_code: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[str, bool]:
    """Return `(report_family, is_fast_notice)` for an Idaho SOS Sunshine report."""
    rn = (report_name or "").lower()
    rt = (report_type or "").lower()
    rtc = (report_type_code or "").upper()

    if (
        rtc in ("FPTCR", "FPF500R")
        or "timed contribution" in rn
        or "timed contribution" in rt
        or "first $500" in rn
        or "first $500" in rt
    ):
        return "deposit_notice", True
    if (
        rtc in ("FPIER", "FPECR")
        or "independent expenditure" in rn
        or "independent expenditure" in rt
        or "electioneering" in rn
        or "electioneering" in rt
    ):
        return "ie_misc", True
    if "december monthly" in rn or "annual" in rn or "year-end" in rn or "year end" in rn:
        return "year_end", False
    if "pre-primary" in rn or "pre primary" in rn:
        return "pre_primary", False
    if "pre-election" in rn or "pre election" in rn:
        return "pre_election", False
    if "post-election" in rn or "final" in rn:
        return "post_election", False
    if "monthly" in rn:
        return "monthly", False
    if "quarterly" in rn:
        return "quarterly", False
    if start_date and end_date:
        span = (end_date - start_date).days
        if span >= 55:
            return "quarterly", False
        if span >= 20:
            return "monthly", False
    return "periodic", False


def _infer_entity_kind(
    raw_type: str | None,
    name: str,
    *,
    has_person_parts: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    t = (raw_type or "").strip().lower()
    if t in ("person", "individual", "self", "candidate"):
        return "individual"
    if any(k in t for k in ("committee", "pac", "party", "central")):
        return "committee"
    if any(k in t for k in ("company", "business", "corp", "llc", "organization", "union")):
        return "organization"
    if has_person_parts and not _NON_INDIVIDUAL_RE.search(name):
        return "individual"
    if _NON_INDIVIDUAL_RE.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if has_person_parts:
        return "individual"
    return "unknown"


def _join_person_or_company(
    last: str | None,
    first: str | None,
    company: str | None,
) -> tuple[str | None, str | None, str | None, bool]:
    comp = clean_str(company)
    l_s = clean_str(last)
    f_s = clean_str(first)
    if comp:
        return comp, None, None, False
    if f_s and l_s:
        return f"{f_s} {l_s}", f_s, l_s, True
    if f_s:
        return f_s, f_s, None, True
    if l_s:
        return l_s, None, l_s, False
    return None, None, None, False


def _join_street(line1: Any, line2: Any) -> str | None:
    p1 = clean_excel_str(line1)
    p2 = clean_excel_str(line2)
    parts = [p for p in (p1, p2) if p]
    return ", ".join(parts) if parts else None


def _normalize_id_state(raw: Any) -> str | None:
    st = normalize_state(raw)
    if not st:
        return None
    if len(st) == 2 and st.isalpha():
        return st
    return None


def _committee_from_catalog_item(item: dict[str, Any]) -> CommitteeDTO | None:
    eid = str(item.get("filerEntityId") or item.get("filerEntityID") or "").strip()
    if not eid:
        return None
    name = clean_str(item.get("filerName")) or f"ID Filer {eid}"
    district = clean_str(item.get("districtName")) or clean_str(item.get("jurisdictionName"))
    return CommitteeDTO(
        committee_ns_id=f"{ID_SOURCE_SYSTEM}:filer:{eid}",
        source_system=ID_SOURCE_SYSTEM,
        agency_filer_id=eid,
        name=name,
        candidate_first_name=clean_str(item.get("filerFirstName")),
        candidate_last_name=clean_str(item.get("filerLastName")),
        account_type_code=clean_str(item.get("filerTypeCode")),
        committee_type=map_id_committee_type(
            clean_str(item.get("filerTypeCode")),
            clean_str(item.get("filerType")),
        ),
        office_sought=clean_str(item.get("officeName")),
        district_name=district,
        state="ID",
        is_active=True,
        official_url=official_committee_url(eid),
    )


def _slug_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_report_name(text)).strip("_")[:64] or "report"


def _is_prior_cycle_catalog_item(item: dict[str, Any], cycle_year: int) -> bool:
    """
    Exclude prior-cycle reports (e.g. `2025 Annual Report` or `2025 December Monthly Report`
    filed in Jan 2026) from the 2026 tree because Idaho's `year=2026` bulk CSV only exports
    2026-cycle transactions; prior-cycle reports live in `year=2025`.
    """
    rname = clean_str(item.get("reportName")) or ""
    m = _LEADING_YEAR_RE.match(rname)
    if m and int(m.group(1)) < cycle_year:
        return True
    end_d = parse_ethics_date(item.get("endDate"))
    if end_d is not None and end_d.year < cycle_year:
        return True
    return False


def _parse_id_tcon_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction Id")) or str(row_idx)
    tx_type = clean_str(row.get("Transaction Type")) or "Contribution"
    tx_sub = clean_str(row.get("Transaction Sub Type")) or ""
    tl = tx_type.lower()
    sl = tx_sub.lower()

    amount_cents = parse_ethics_cents(row.get("Transaction Amount"))
    tx_date = parse_ethics_date(row.get("Transaction Date"))

    schedule = "receipts"
    tx_code = "TCON"
    direction: Literal["in", "out", "info"] = "in"
    is_excluded = False
    participant_role: Literal["contributor", "lender", "other"] = "contributor"

    if "loan forgiven" in tl:
        schedule = "loans"
        tx_code = "TLFORG"
        direction = "info"
        is_excluded = True
        participant_role = "lender"
    elif "loan" in tl:
        schedule = "loans"
        tx_code = "TLOAN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "return" in tl:
        schedule = "receipts"
        tx_code = "TRCON"
        direction = "in"
        is_excluded = True
    elif "in-kind" in sl:
        schedule = "inkind"
        tx_code = "TINK"
        direction = "in"
        is_excluded = True
    elif "unitemized" in sl:
        schedule = "receipts"
        tx_code = "TCON_U"
        direction = "in"
        is_excluded = False
    elif "interest" in sl:
        schedule = "receipts"
        tx_code = "TINT"
        direction = "in"
        is_excluded = False
    elif "anonymous" in sl:
        schedule = "receipts"
        tx_code = "TCON_ANON"
        direction = "in"
        is_excluded = False

    full_name, p_first, p_last, has_person = _join_person_or_company(
        row.get("Contributor Last Name"),
        row.get("Contributor First Name"),
        row.get("Contributor Company Name"),
    )
    if "unitemized" in sl and not full_name:
        participant_name = "Unitemized Contributions"
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    elif "anonymous" in sl and not full_name:
        participant_name = "Anonymous Contribution"
        entity_kind = "unknown"
    else:
        participant_name = full_name or f"ID {tx_type}"
        entity_kind = _infer_entity_kind(
            clean_str(row.get("Contributor Type")),
            participant_name,
            has_person_parts=has_person,
        )

    # CRITICAL PRIVACY: Contributor Address Line 1/2 + any leaked city street -> raw_street_address ONLY!
    raw_street = _join_street(
        row.get("Contributor Address Line 1"),
        row.get("Contributor Address Line 2"),
    )
    city, leaked_city_street = sanitize_city_field(row.get("Contributor Address City"))
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )
    state = _normalize_id_state(row.get("Contributor Address State"))
    zip_code = sanitize_zip_code(row.get("Contributor Address Zip Code"))

    purpose = clean_str(row.get("Transaction Description")) or clean_str(tx_sub) or tx_type

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=None,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )
    return ReportedLineDTO(
        version_id=version_id,
        source_system=ID_SOURCE_SYSTEM,
        agency_item_id=f"tcon:{tx_id}:{row_idx}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_sub or tx_type,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=p_first if entity_kind == "individual" else None,
        participant_last_name=p_last if entity_kind == "individual" else None,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="tcon",
        row_locator=f"tcon:{row_idx}",
    )


def _is_id_ie_split_row(row: dict[str, str]) -> bool:
    """Return True when an Idaho IE/EC row is a target-allocation split row."""
    tl = (clean_str(row.get("Transaction Type")) or "").lower()
    if "independent expenditure" not in tl and "electioneering" not in tl:
        return False
    return bool(
        clean_str(row.get("Amount Applied"))
        or clean_str(row.get("Candidate Supported/Opposed"))
        or clean_str(row.get("Measure Supported/Opposed"))
    )


def _parse_id_texp_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
    *,
    has_ie_parent: bool = False,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction Id")) or str(row_idx)
    tx_type = clean_str(row.get("Transaction Type")) or "Expenditure"
    tx_sub = clean_str(row.get("Transaction Sub Type")) or ""
    tl = tx_type.lower()
    sl = tx_sub.lower()

    tx_date = parse_ethics_date(row.get("Transaction Date"))
    is_ie_type = "independent expenditure" in tl or "electioneering" in tl
    is_split = _is_id_ie_split_row(row)

    schedule = "expenditures"
    tx_code = "TEXP"
    direction: Literal["in", "out", "info"] = "out"
    is_subitem = False
    is_excluded = False
    participant_role: Literal["payee", "targeted_candidate", "ballot_question"] = "payee"
    targeted_candidate_name: str | None = None
    is_supported: bool | None = None

    if is_ie_type:
        cand_target = clean_str(row.get("Candidate Supported/Opposed"))
        meas_target = clean_str(row.get("Measure Supported/Opposed"))
        stance = clean_str(row.get("Stance"))
        if stance:
            st_l = stance.lower()
            if "support" in st_l:
                is_supported = True
            elif "oppose" in st_l:
                is_supported = False

        if is_split:
            raw_applied = clean_str(row.get("Amount Applied"))
            amount_cents = (
                parse_ethics_cents(raw_applied)
                if raw_applied is not None
                else parse_ethics_cents(row.get("Transaction Amount"))
            )
            targeted_candidate_name = cand_target or meas_target
            participant_role = "targeted_candidate" if cand_target else (
                "ballot_question" if meas_target else "payee"
            )
            if has_ie_parent:
                # Parent IE row already carries Transaction Amount into spent_cents;
                # mark allocation split as ie_direct subitem so spent_cents is never double-counted.
                schedule = "ie_direct"
                tx_code = "TIE_SPLIT"
                is_subitem = True
                is_excluded = True
            else:
                # Orphan split-only IE (e.g. Amended='Y' rows emitted without a separate parent row):
                # each split carries its allocated Amount Applied directly into spent_cents.
                schedule = "ie_misc"
                tx_code = "TIE"
                is_subitem = False
                is_excluded = False
        else:
            amount_cents = parse_ethics_cents(row.get("Transaction Amount"))
            schedule = "ie_misc"
            tx_code = "TIE"
            is_subitem = False
            is_excluded = False
    else:
        amount_cents = parse_ethics_cents(row.get("Transaction Amount"))
        if "loan payment" in tl:
            schedule = "loans"
            tx_code = "TLPAY"
            direction = "out"
            is_excluded = True
        elif tl == "debt":
            schedule = "debts"
            tx_code = "TDEBT"
            direction = "info"
            is_excluded = True
        elif "debt payment" in tl:
            schedule = "debts"
            tx_code = "TDPAY"
            direction = "out"
            is_excluded = True
        elif "return" in tl:
            schedule = "expenditures"
            tx_code = "TREXP"
            direction = "out"
            is_excluded = True
        elif "in-kind" in sl:
            schedule = "inkind"
            tx_code = "TINKE"
            direction = "out"
            is_excluded = True
        elif "unitemized" in sl:
            schedule = "expenditures"
            tx_code = "TEXP_U"
            direction = "out"
            is_excluded = False

    full_name, p_first, p_last, has_person = _join_person_or_company(
        row.get("Payee Last Name"),
        row.get("Payee First Name"),
        row.get("Payee Company Name"),
    )
    if "unitemized" in sl and not full_name:
        participant_name = "Unitemized Expenditures"
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    else:
        participant_name = full_name or targeted_candidate_name or f"ID {tx_type}"
        entity_kind = _infer_entity_kind(
            clean_str(row.get("Payee Type")),
            participant_name,
            has_person_parts=has_person,
        )

    # CRITICAL PRIVACY: Payee Address Line 1/2 + any leaked city street -> raw_street_address ONLY!
    raw_street = _join_street(
        row.get("Payee Address Line 1"),
        row.get("Payee Address Line 2"),
    )
    city, leaked_city_street = sanitize_city_field(row.get("Payee Address City"))
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )
    state = _normalize_id_state(row.get("Payee Address State"))
    zip_code = sanitize_zip_code(row.get("Payee Address Zip Code"))

    purpose_parts = [
        p
        for p in (
            clean_str(row.get("Purpose")),
            clean_str(row.get("Transaction Description")),
        )
        if p
    ]
    purpose = " — ".join(dict.fromkeys(purpose_parts)) if purpose_parts else (tx_sub or tx_type)

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=None,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
    )
    item_suffix = "split" if is_split else "p"
    return ReportedLineDTO(
        version_id=version_id,
        source_system=ID_SOURCE_SYSTEM,
        agency_item_id=f"texp:{tx_id}:{item_suffix}:{row_idx}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_sub or tx_type,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=p_first if entity_kind == "individual" else None,
        participant_last_name=p_last if entity_kind == "individual" else None,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="texp",
        row_locator=f"texp:{row_idx}",
    )


def parse_id_recent_stubs(
    items: list[dict[str, Any]],
    *,
    cycle_year: int = 2026,
    prior_guid_by_calendar: dict[str, str] | None = None,
) -> list[RecentFilingStub]:
    """Convert Idaho `GetPublicFilingReports` page items into Fast Tier `RecentFilingStub`s."""
    stubs: list[RecentFilingStub] = []
    seen_guids: set[str] = set()
    for item in items:
        guid = clean_str(item.get("filerReportGuid"))
        eid = str(item.get("filerEntityId") or item.get("filerEntityID") or "").strip()
        if not guid or not eid or guid in seen_guids:
            continue
        seen_guids.add(guid)

        rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
        rtype = clean_str(item.get("reportType")) or rname
        rtc = clean_str(item.get("reportTypeCode")) or ""
        p_start = parse_ethics_date(item.get("startDate"))
        p_end = parse_ethics_date(item.get("endDate"))
        due_d = parse_ethics_date(item.get("dueDate"))
        filed_at = parse_ethics_datetime(
            item.get("sortFiledDate") or item.get("filedDate"),
            default_tz=ID_TZ,
        )
        fy = p_end.year if p_end else (due_d.year if due_d else (filed_at.year if filed_at else cycle_year))
        family, is_notice = classify_id_report_family(rname, rtype, rtc, p_start, p_end)

        ver_id = item.get("filerReportVersionId") or item.get("filerReportVersionID") or 1
        is_amd = (
            "amend" in (clean_str(item.get("reportStatus")) or "").lower()
            or "amend" in (clean_str(item.get("reportVersion")) or "").lower()
            or (isinstance(ver_id, int) and ver_id > 1)
        )
        cal_guid = clean_str(item.get("filerFilingCalendarGuid"))
        prior_guid: str | None = None
        if prior_guid_by_calendar and cal_guid:
            cand = prior_guid_by_calendar.get(cal_guid)
            if cand and cand != guid:
                prior_guid = cand
        if prior_guid is None and (is_amd or item.get("hasChild")):
            prior_guid = f"{guid}:orig"

        comm_name = clean_str(item.get("filerName")) or f"ID Filer {eid}"
        stubs.append(
            RecentFilingStub(
                source_system=ID_SOURCE_SYSTEM,
                agency_filing_id=guid,
                agency_amendment_id=str(ver_id),
                agency_filer_id=eid,
                committee_ns_id=f"{ID_SOURCE_SYSTEM}:filer:{eid}",
                committee_name=comm_name,
                agency_report_type_id=(rtc or rtype)[:32],
                agency_report_type_desc=rname,
                report_family=family,
                is_fast_notice=is_notice,
                filing_year=fy,
                period_start=p_start,
                period_end=p_end,
                agency_filed_at=filed_at,
                is_amendment=is_amd,
                previous_agency_filing_id=prior_guid,
                raised_cents=0,
                spent_cents=0,
                official_url=official_filing_url(guid),
                raw_payload=item,
            )
        )
    return stubs


def build_id_report_bundle_from_item(
    item: dict[str, Any],
    *,
    tier: Literal["fast", "verified"] = "fast",
    prior_guid: str | None = None,
) -> ParsedReportBundle | None:
    """Build a cover-level `ParsedReportBundle` from an Idaho `GetPublicFilingReports` item."""
    guid = clean_str(item.get("filerReportGuid"))
    eid = str(item.get("filerEntityId") or item.get("filerEntityID") or "").strip()
    if not guid or not eid:
        return None
    comm = _committee_from_catalog_item(item)
    if comm is None:
        return None

    rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
    rtype = clean_str(item.get("reportType")) or rname
    rtc = clean_str(item.get("reportTypeCode")) or ""
    p_start = parse_ethics_date(item.get("startDate"))
    p_end = parse_ethics_date(item.get("endDate"))
    due_d = parse_ethics_date(item.get("dueDate"))
    filed_at = parse_ethics_datetime(
        item.get("sortFiledDate") or item.get("filedDate"),
        default_tz=ID_TZ,
    )
    fy = p_end.year if p_end else (due_d.year if due_d else (filed_at.year if filed_at else 2026))
    family, is_notice = classify_id_report_family(rname, rtype, rtc, p_start, p_end)

    cal_guid = clean_str(item.get("filerFilingCalendarGuid")) or guid
    lr_id = f"{ID_SOURCE_SYSTEM}:logical:{cal_guid}"
    ver_id = item.get("filerReportVersionId") or item.get("filerReportVersionID") or 1
    is_amd = (
        "amend" in (clean_str(item.get("reportStatus")) or "").lower()
        or "amend" in (clean_str(item.get("reportVersion")) or "").lower()
        or (isinstance(ver_id, int) and ver_id > 1)
    )
    if prior_guid and prior_guid != guid:
        prev_guid: str | None = prior_guid
    elif is_amd or item.get("hasChild"):
        prev_guid = f"{guid}:orig"
    else:
        prev_guid = None

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=ID_SOURCE_SYSTEM,
        committee_ns_id=comm.committee_ns_id,
        report_family=family,
        agency_report_type_id=(rtc or rtype)[:32],
        agency_report_type_desc=rname,
        is_fast_notice=is_notice,
        filing_year=fy,
        period_start=p_start,
        period_end=p_end,
    )
    excluded = ["paper_keyed_only"] if item.get("isPaperFile") else []
    rv = ReportVersionDTO(
        version_id=f"{ID_SOURCE_SYSTEM}:report:{guid}",
        logical_report_id=lr_id,
        source_system=ID_SOURCE_SYSTEM,
        agency_filing_id=guid,
        agency_amendment_id=str(ver_id),
        previous_agency_filing_id=prev_guid,
        version_status="full_replacement" if is_amd else "original",
        agency_filed_at=filed_at,
        tier=tier,
        is_verified=(tier == "verified"),
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=None,
        official_url=official_filing_url(guid),
        dataset_name="fast_index" if tier == "fast" else "catalog",
        excluded_schedules=excluded,
    )
    return ParsedReportBundle(committee=comm, logical_report=lr, version=rv, lines=[])


def iter_id_sos_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 400,
) -> Iterator[ParsedBatch]:
    """Stream-parse Idaho SOS Sunshine catalog + TCON/TEXP CSVs into `ParsedBatch` chunks."""
    catalog_items: list[dict[str, Any]] = []
    if "catalog" in file_paths and file_paths["catalog"].exists():
        raw_cat = json.loads(file_paths["catalog"].read_text(encoding="utf-8"))
        if isinstance(raw_cat, list):
            catalog_items = [x for x in raw_cat if isinstance(x, dict)]

    # Exclude prior-cycle reports (e.g. `2025 Annual Report` filed Jan 2026) from the base 2026 tree
    # while keeping `all_tree` as fallback for any edge-case report referenced directly by CSV rows.
    cycle_catalog = [
        item for item in catalog_items if not _is_prior_cycle_catalog_item(item, cycle_year)
    ]
    tree: VersionTreeIndex = build_version_tree_from_catalog(
        cycle_catalog,
        default_tz=ID_TZ,
        cycle_year=cycle_year,
    )
    all_tree: VersionTreeIndex = build_version_tree_from_catalog(
        catalog_items,
        default_tz=ID_TZ,
        cycle_year=None,
    )

    committees: dict[str, CommitteeDTO] = {}
    for item in cycle_catalog:
        comm = _committee_from_catalog_item(item)
        if comm is not None:
            committees[comm.committee_ns_id] = comm
    all_committees_lookup: dict[str, CommitteeDTO] = {}
    for item in catalog_items:
        comm = _committee_from_catalog_item(item)
        if comm is not None:
            all_committees_lookup[comm.committee_ns_id] = comm

    lines_by_guid: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    synthetic_chains: dict[str, list[VersionNode]] = {}
    orig_nodes_for_amended: dict[str, VersionNode] = {}

    def _ensure_csv_committee(eid: str, row: dict[str, str]) -> None:
        ns_id = f"{ID_SOURCE_SYSTEM}:filer:{eid}"
        if ns_id in committees:
            return
        if ns_id in all_committees_lookup:
            committees[ns_id] = all_committees_lookup[ns_id]
            return
        name = clean_str(row.get("Campaign Name")) or clean_str(row.get("Filing Entity Name")) or f"ID Filer {eid}"
        reg_type = clean_str(row.get("Registration Type"))
        committees[ns_id] = CommitteeDTO(
            committee_ns_id=ns_id,
            source_system=ID_SOURCE_SYSTEM,
            agency_filer_id=eid,
            name=name,
            committee_type=map_id_committee_type(None, reg_type),
            state="ID",
            is_active=True,
            official_url=official_committee_url(eid),
        )

    def _resolve_id_node(row: dict[str, str]) -> VersionNode | None:
        eid = clean_str(row.get("Filing Entity ID"))
        if not eid:
            return None
        _ensure_csv_committee(eid, row)

        rname = clean_str(row.get("Report Name")) or clean_str(row.get("Timed Report Name")) or ""
        fdate = clean_str(row.get("Report Filed Date")) or clean_str(row.get("Timed Report Date")) or ""
        if not rname:
            return None
        is_amd = parse_ethics_bool(row.get("Amended"))

        node = tree.resolve_bulk_row(
            filer_entity_id=eid,
            report_name=rname,
            filed_date_raw=fdate,
            is_amended=is_amd,
        )
        if node is None:
            node = all_tree.resolve_bulk_row(
                filer_entity_id=eid,
                report_name=rname,
                filed_date_raw=fdate,
                is_amended=is_amd,
            )
            if node is not None and node.filer_report_guid not in tree.by_guid:
                chain_all = all_tree.chains.get(node.filer_filing_calendar_guid, [node])
                tree.chains[node.filer_filing_calendar_guid] = chain_all
                for n in chain_all:
                    tree.by_guid[n.filer_report_guid] = n

        if node is not None:
            # If CSV contains both Amended='N' and Amended='Y' rows against an amended tip,
            # attach Amended='N' rows onto a deterministic prior v1 node for real before/after diffs.
            if not is_amd and node.is_amended and node.previous_filer_report_guid is None:
                # Only split onto :orig if we actually see Amended='Y' rows OR only when needed;
                # Wait: in Idaho bulk CSVs, nearly ALL rows have Amended='N' even when the report
                # in GetPublicFilingReports has reportStatus='Amended' (version 2+ tip!).
                # So Amended='N' rows represent the CURRENT tip's active transactions — attach them
                # directly to `node` (the active tip) so totals are NEVER zeroed on amended tips!
                return node
            return node

        filed_d = parse_ethics_date(fdate)
        ymd = filed_d.isoformat() if filed_d else "undated"
        slug = _slug_key(rname)
        synth_guid = f"csv:{eid}:{slug}:{ymd}:{'A' if is_amd else 'O'}"
        if synth_guid in tree.by_guid:
            return tree.by_guid[synth_guid]

        cal_guid = f"csvcal:{eid}:{slug}"
        filed_at = parse_ethics_datetime(fdate, default_tz=ID_TZ)
        is_timed = "timed" in rname.lower() or "independent expenditure" in rname.lower() or "electioneering" in rname.lower()
        synth = VersionNode(
            filer_report_guid=synth_guid,
            filer_filing_calendar_guid=cal_guid,
            filer_entity_id=eid,
            filer_registration_guid="",
            filer_report_id=None,
            version_num=2 if is_amd else 1,
            report_name=rname,
            report_type=rname if is_timed else "Campaign Finance Disclosure Report",
            report_type_code="FPTCR" if "timed" in rname.lower() else ("FPIER" if "independent" in rname.lower() else "FPCFDR"),
            report_status="Amended" if is_amd else "Original",
            filing_cycle_year=cycle_year,
            start_date=None,
            end_date=None,
            due_date=None,
            filed_at=filed_at,
            filed_date_ymd=ymd if ymd != "undated" else "",
            is_amended=is_amd,
            is_no_activity=False,
            is_paper_file=False,
            is_latest=True,
        )
        tree.by_guid[synth_guid] = synth
        synthetic_chains.setdefault(cal_guid, []).append(synth)
        return synth

    if "tcon" in file_paths and file_paths["tcon"].exists():
        for idx, row in enumerate(iter_id_csv_rows(file_paths["tcon"]), start=1):
            node = _resolve_id_node(row)
            if node is None:
                continue
            vid = f"{ID_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_id_tcon_row(row, vid, idx))

    if "texp" in file_paths and file_paths["texp"].exists():
        # Two-pass parse of TEXP so every IE split row knows whether a parent IE row exists
        # for the same `(node.filer_report_guid, Transaction Id)` (zero double-counting!).
        resolved_texp: list[tuple[int, VersionNode, dict[str, str]]] = []
        ie_parents_present: set[tuple[str, str]] = set()
        for idx, row in enumerate(iter_id_csv_rows(file_paths["texp"]), start=1):
            node = _resolve_id_node(row)
            if node is None:
                continue
            resolved_texp.append((idx, node, row))
            tl = (clean_str(row.get("Transaction Type")) or "").lower()
            if ("independent expenditure" in tl or "electioneering" in tl) and not _is_id_ie_split_row(row):
                tid = clean_str(row.get("Transaction Id")) or str(idx)
                ie_parents_present.add((node.filer_report_guid, tid))

        for idx, node, row in resolved_texp:
            vid = f"{ID_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            tid = clean_str(row.get("Transaction Id")) or str(idx)
            has_parent = (node.filer_report_guid, tid) in ie_parents_present
            lines_by_guid[node.filer_report_guid].append(
                _parse_id_texp_row(row, vid, idx, has_ie_parent=has_parent)
            )

    # For catalog chains where hasChild=True (amended tip with version_num > 1 and no prior node
    # in the chain yet), synthesize a deterministic superseded prior node (`:orig`) with
    # `superseded_lines_omitted_in_bulk_export` so full amendment lineage is auditable.
    for cal_guid, chain in tree.chains.items():
        if len(chain) == 1 and chain[0].is_amended and chain[0].raw_item.get("hasChild"):
            tip = chain[0]
            orig_guid = f"{tip.filer_report_guid}:orig"
            if orig_guid not in orig_nodes_for_amended:
                orig_node = VersionNode(
                    filer_report_guid=orig_guid,
                    filer_filing_calendar_guid=cal_guid,
                    filer_entity_id=tip.filer_entity_id,
                    filer_registration_guid=tip.filer_registration_guid,
                    filer_report_id=tip.filer_report_id,
                    version_num=1,
                    report_name=tip.report_name,
                    report_type=tip.report_type,
                    report_type_code=tip.report_type_code,
                    report_status="Original",
                    filing_cycle_year=tip.filing_cycle_year,
                    start_date=tip.start_date,
                    end_date=tip.end_date,
                    due_date=tip.due_date,
                    filed_at=(
                        datetime.fromtimestamp(tip.filed_at.timestamp() - 1, tz=timezone.utc)
                        if tip.filed_at
                        else None
                    ),
                    filed_date_ymd=tip.filed_date_ymd,
                    is_amended=False,
                    is_no_activity=False,
                    is_paper_file=tip.is_paper_file,
                    previous_filer_report_guid=None,
                    is_latest=False,
                    raw_item=tip.raw_item,
                )
                orig_nodes_for_amended[orig_guid] = orig_node
                chain.insert(0, orig_node)
                tip.previous_filer_report_guid = orig_guid

    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    all_chains: list[tuple[str, list[VersionNode]]] = list(tree.chains.items())
    for cal_guid, s_chain in synthetic_chains.items():
        s_chain.sort(key=lambda n: (n.version_num, n.filed_at or min_dt, n.filer_report_guid))
        for i, n in enumerate(s_chain):
            n.previous_filer_report_guid = s_chain[i - 1].filer_report_guid if i > 0 else None
            n.is_latest = i == len(s_chain) - 1
        all_chains.append((cal_guid, s_chain))

    seen_periods: dict[tuple[str, str], list[tuple[date, date]]] = defaultdict(list)
    all_committees_list = list(committees.values())
    emitted_committees = False

    lr_buf: list[LogicalReportDTO] = []
    rv_buf: list[ReportVersionDTO] = []
    line_buf: list[ReportedLineDTO] = []
    chain_count = 0

    for cal_guid, chain in all_chains:
        tip = chain[-1]
        if not tip.filer_entity_id:
            continue
        comm_ns_id = f"{ID_SOURCE_SYSTEM}:filer:{tip.filer_entity_id}"
        if comm_ns_id not in committees:
            committees[comm_ns_id] = CommitteeDTO(
                committee_ns_id=comm_ns_id,
                source_system=ID_SOURCE_SYSTEM,
                agency_filer_id=tip.filer_entity_id,
                name=f"ID Filer {tip.filer_entity_id}",
                committee_type="other",
                state="ID",
                official_url=official_committee_url(tip.filer_entity_id),
            )
            all_committees_list.append(committees[comm_ns_id])

        family, is_notice = classify_id_report_family(
            tip.report_name,
            tip.report_type,
            tip.report_type_code,
            tip.start_date,
            tip.end_date,
        )
        p_start, p_end = tip.start_date, tip.end_date
        if not is_notice and p_start is not None and p_end is not None:
            existing_wins = seen_periods[(comm_ns_id, family)]
            if any(ws <= p_end and p_start <= we for ws, we in existing_wins):
                p_start, p_end = None, None
            else:
                existing_wins.append((p_start, p_end))

        lr_id = f"{ID_SOURCE_SYSTEM}:logical:{cal_guid}"
        fy = (
            tip.filing_cycle_year
            or (tip.end_date.year if tip.end_date else None)
            or (tip.due_date.year if tip.due_date else None)
            or cycle_year
        )
        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=ID_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family=family,
            agency_report_type_id=(tip.report_type_code or tip.report_type or "FPCFDR")[:32],
            agency_report_type_desc=tip.report_name,
            is_fast_notice=is_notice,
            filing_year=fy,
            period_start=p_start,
            period_end=p_end,
        )
        lr_buf.append(lr)

        for idx, node in enumerate(chain):
            v_lines = lines_by_guid.get(node.filer_report_guid, [])
            raised = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.direction == "in" and not ln.is_subitem and not ln.is_excluded_from_cover
            )
            spent = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.direction == "out" and not ln.is_subitem and not ln.is_excluded_from_cover
            )
            loans = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TLOAN")
            debts = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TDEBT")
            inkind = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TINK")
            unitem_raised = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TCON_U")
            unitem_spent = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TEXP_U")

            excluded_scheds: list[str] = []
            if node.is_paper_file and not v_lines:
                excluded_scheds.append("paper_keyed_only")
            elif not node.is_latest and not v_lines and not node.is_no_activity:
                excluded_scheds.append("superseded_lines_omitted_in_bulk_export")

            rv_buf.append(
                ReportVersionDTO(
                    version_id=f"{ID_SOURCE_SYSTEM}:report:{node.filer_report_guid}",
                    logical_report_id=lr_id,
                    source_system=ID_SOURCE_SYSTEM,
                    agency_filing_id=node.filer_report_guid,
                    agency_amendment_id=str(node.version_num),
                    previous_agency_filing_id=node.previous_filer_report_guid,
                    version_status="full_replacement" if idx > 0 or node.is_amended else "original",
                    agency_filed_at=node.filed_at,
                    tier="verified",
                    is_verified=True,
                    raised_cents=raised,
                    spent_cents=spent,
                    cash_on_hand_cents=None,
                    loans_cents=loans,
                    debts_cents=debts,
                    inkind_cents=inkind,
                    unitemized_raised_cents=unitem_raised,
                    unitemized_spent_cents=unitem_spent,
                    official_url=official_filing_url(node.filer_report_guid),
                    dataset_name="tcon" if v_lines else "catalog",
                    row_locator=f"guid:{node.filer_report_guid}",
                    excluded_schedules=excluded_scheds,
                )
            )
            line_buf.extend(v_lines)

        chain_count += 1
        if chain_count >= chunk_size:
            yield ParsedBatch(
                source_system=ID_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                committees=(all_committees_list if not emitted_committees else []),
                logical_reports=lr_buf,
                versions=rv_buf,
                lines=line_buf,
            )
            emitted_committees = True
            lr_buf = []
            rv_buf = []
            line_buf = []
            chain_count = 0

    if lr_buf or not emitted_committees:
        yield ParsedBatch(
            source_system=ID_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            committees=(all_committees_list if not emitted_committees else []),
            logical_reports=lr_buf,
            versions=rv_buf,
            lines=line_buf,
        )


def parse_id_sos_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Idaho SOS Sunshine bulk files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    for chunk in iter_id_sos_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=100000,
    ):
        committees.extend(chunk.committees)
        lrs.extend(chunk.logical_reports)
        versions.extend(chunk.versions)
        lines.extend(chunk.lines)
    return ParsedBatch(
        source_system=ID_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

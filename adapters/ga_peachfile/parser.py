"""Canonical parser converting Georgia PeachFile bulk CSVs and API catalog into ODP DTOs."""

from __future__ import annotations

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
from adapters._ethics_portal.schemas import iter_ethics_csv_rows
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
from odp.models import compute_row_fingerprint

GA_SOURCE_SYSTEM = "ga_peachfile"
GA_TZ = ZoneInfo("America/New_York")
GA_PORTAL_BASE = "https://peachfile.ethics.ga.gov"

_NON_INDIVIDUAL_RE = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|BANK|"
    r"ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{GA_PORTAL_BASE}/public/filer/{clean_id}" if clean_id else f"{GA_PORTAL_BASE}/"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    clean_id = agency_filing_id.strip()
    return f"{GA_PORTAL_BASE}/public/report/{clean_id}" if clean_id else f"{GA_PORTAL_BASE}/"


def map_ga_committee_type(
    filer_type_code: str | None,
    filer_type: str | None,
    subtype: str | None = None,
) -> str:
    code = (filer_type_code or "").strip().upper()
    ft = (filer_type or "").strip().lower()
    sub = (subtype or "").strip().lower()
    if "independent" in sub or "independent" in ft or code in ("IC", "INDCOM"):
        return "ie_pac"
    if "party" in ft or "party" in sub or code in ("PTY", "PARTY"):
        return "party"
    if "ballot" in ft or "referendum" in ft or "constitutional" in ft:
        return "ballot_question"
    if code in ("CAN", "CC") or "candidate" in ft:
        return "candidate"
    if "leadership" in sub or "pac" in ft or "non-candidate" in ft or "committee" in ft:
        return "pac"
    return "other"


def classify_ga_report_family(
    report_name: str,
    report_type: str,
    report_type_code: str = "",
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[str, bool]:
    """Return `(report_family, is_fast_notice)` for a GA PeachFile report."""
    rn = (report_name or "").lower()
    rt = (report_type or "").lower()
    rtc = (report_type_code or "").upper()

    if (
        "two business day" in rt
        or "two business day" in rn
        or "two day" in rt
        or "two day" in rn
        or "tdr" in rtc
    ):
        return "deposit_notice", True
    if "independent expenditure" in rt and "ccdr" not in rn:
        return "ie_misc", True
    if "special" in rn or "sd " in rn or "hd " in rn or "15 days prior" in rn:
        return "special_election", False
    if "primary" in rn and ("prior" in rn or "pre" in rn):
        return "pre_primary", False
    if "runoff" in rn:
        return "runoff", False
    if "prior" in rn or "pre" in rn or "oct 20" in rn or "oct 25" in rn:
        return "pre_election", False
    if "post" in rn or "final" in rn:
        return "post_election", False
    if "jan 31" in rn or "dec 31" in rn or "year end" in rn or "annual" in rn:
        return "year_end", False
    if "semiannual" in rn or "jun 30" in rn:
        return "semiannual", False
    if "apr 30" in rn or "jul 31" in rn or "sep 30" in rn or "quarter" in rn:
        return "quarterly", False
    if start_date and end_date:
        span = (end_date - start_date).days
        if span >= 150:
            return "semiannual", False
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
    if any(k in t for k in ("individual", "self", "spouse", "dependent", "candidate / candidate")):
        if "committee" not in t:
            return "individual"
    if any(k in t for k in ("committee", "pac", "party")):
        return "committee"
    if any(k in t for k in ("corporation", "business", "financial", "lobbyist", "organization")):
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


def _join_person_or_org(last: str | None, first: str | None, middle: str | None) -> tuple[str | None, bool]:
    l_s = clean_str(last)
    f_s = clean_str(first)
    m_s = clean_str(middle)
    if f_s or m_s:
        full = " ".join(p for p in (f_s, m_s, l_s) if p)
        return full or None, True
    if l_s:
        return l_s, False
    return None, False


def _join_street(line1: Any, line2: Any) -> str | None:
    p1 = clean_excel_str(line1)
    p2 = clean_excel_str(line2)
    parts = [p for p in (p1, p2) if p]
    return ", ".join(parts) if parts else None


def _committee_from_catalog_item(item: dict[str, Any]) -> CommitteeDTO | None:
    eid = str(item.get("filerEntityId") or "").strip()
    if not eid:
        return None
    name = (
        clean_str(item.get("candidateCommitteeName"))
        or clean_str(item.get("filerName"))
        or f"GA Filer {eid}"
    )
    district = clean_str(item.get("districtName")) or clean_str(item.get("jurisdictionName"))
    return CommitteeDTO(
        committee_ns_id=f"{GA_SOURCE_SYSTEM}:filer:{eid}",
        source_system=GA_SOURCE_SYSTEM,
        agency_filer_id=eid,
        name=name,
        candidate_first_name=clean_str(item.get("filerFirstName")),
        candidate_last_name=clean_str(item.get("filerLastName")),
        account_type_code=clean_str(item.get("filerTypeCode")),
        committee_type=map_ga_committee_type(
            clean_str(item.get("filerTypeCode")),
            clean_str(item.get("filerType")),
        ),
        office_sought=clean_str(item.get("officeName")),
        district_name=district,
        party=clean_str(item.get("partyAffiliationName")) or clean_str(item.get("partyAffiliationCode")),
        state="GA",
        is_active=bool(item.get("isActive", True)),
        official_url=official_committee_url(eid),
    )


def _slug_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_report_name(text)).strip("_")[:64] or "report"


def _parse_ga_tcon_row(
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

    if "loan received" in tl:
        schedule = "loans"
        tx_code = "TLOAN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "loan payment" in tl:
        schedule = "loans"
        tx_code = "TLPAY"
        direction = "out"
        is_excluded = True
        participant_role = "lender"
    elif "loan forgiven" in tl:
        schedule = "loans"
        tx_code = "TLFORG"
        direction = "info"
        is_excluded = True
        participant_role = "lender"
    elif "return contribution" in tl:
        schedule = "receipts"
        tx_code = "TRCON"
        direction = "in"
        is_excluded = True
    elif "interest" in tl:
        schedule = "receipts"
        tx_code = "TINT"
        direction = "in"
        is_excluded = False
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

    contrib_name, has_person = _join_person_or_org(
        row.get("Contributor Last Name"),
        row.get("Contributor First Name"),
        row.get("Contributor Middle Name"),
    )
    loan_resp_name, loan_person = _join_person_or_org(
        row.get("Person Responsible for Loan Repayment Last Name"),
        row.get("Person Responsible for Loan Repayment First Name"),
        row.get("Person Responsible for Loan Repayment Middle Name"),
    )
    fin_inst = clean_str(row.get("Financial Institution Name"))

    if "unitemized" in sl and not contrib_name:
        participant_name = "Unitemized Contributions"
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
        p_first, p_last = None, None
    elif "anonymous" in sl and not contrib_name:
        participant_name = "Anonymous Contributions"
        entity_kind = "unknown"
        p_first, p_last = None, None
    else:
        participant_name = contrib_name or fin_inst or loan_resp_name or f"GA {tx_type}"
        use_person = has_person if contrib_name else loan_person
        entity_kind = _infer_entity_kind(
            clean_str(row.get("Contributor Type")),
            participant_name,
            has_person_parts=use_person,
        )
        p_first = clean_str(row.get("Contributor First Name")) if contrib_name else clean_str(row.get("Person Responsible for Loan Repayment First Name"))
        p_last = clean_str(row.get("Contributor Last Name")) if contrib_name else clean_str(row.get("Person Responsible for Loan Repayment Last Name"))

    # CRITICAL PRIVACY: BOTH Contributor Address AND Person Responsible for Loan Repayment Address -> raw_street_address ONLY!
    raw_street = _join_street(
        row.get("Contributor Address Line 1"),
        row.get("Contributor Address Line 2"),
    ) or _join_street(
        row.get("Person Responsible for Loan Repayment Address line 1"),
        row.get("Person Responsible for Loan Repayment Address line 2"),
    )
    if clean_str(row.get("Contributor Address City")) or clean_str(row.get("Contributor Address State")):
        city, leaked_city_street = sanitize_city_field(row.get("Contributor Address City"))
        state = normalize_state(row.get("Contributor Address State"))
        zip_code = sanitize_zip_code(row.get("Contributor Address Zip Code"))
    else:
        city, leaked_city_street = sanitize_city_field(row.get("Person Responsible for Loan Repayment City"))
        state = normalize_state(row.get("Person Responsible for Loan Repayment State"))
        zip_code = sanitize_zip_code(row.get("Person Responsible for Loan Repayment Zip Code"))
    if leaked_city_street and not raw_street:
        raw_street = leaked_city_street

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
        source_system=GA_SOURCE_SYSTEM,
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
        reported_employer=clean_str(row.get("Contributor/Person Responsible for Loan Employer")),
        reported_occupation=clean_str(row.get("Contributor/Person Responsible for Loan Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="tcon",
        row_locator=f"tcon:{row_idx}",
    )


def _parse_ga_texp_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction ID")) or str(row_idx)
    tx_type = clean_str(row.get("Transaction Type")) or "Expenditure"
    tx_sub = clean_str(row.get("Transaction Sub Type")) or ""
    tl = tx_type.lower()
    sl = tx_sub.lower()

    raw_tx_amt = clean_str(row.get("Transaction Amount"))
    raw_end_amt = clean_str(row.get("End Recipient Transaction Amount"))
    cand_ie = clean_str(row.get("Candidate/Measure Mentioned in the Independent Expenditure"))
    stance = clean_str(row.get("Stance"))
    is_supported: bool | None = None
    if stance:
        st_l = stance.lower()
        if "support" in st_l:
            is_supported = True
        elif "oppose" in st_l:
            is_supported = False

    tx_date = parse_ethics_date(row.get("Transaction Date"))

    # Case 1: End Recipient subitem row (Credit Card / Reimbursement breakdown)
    if not raw_tx_amt and raw_end_amt:
        amount_cents = parse_ethics_cents(raw_end_amt)
        end_name, has_person = _join_person_or_org(
            row.get("End Recipient Last Name"),
            row.get("End Recipient First Name"),
            row.get("End Recipient Middle Name"),
        )
        participant_name = end_name or "End Recipient"
        entity_kind = _infer_entity_kind(
            clean_str(row.get("End Recipient Type")),
            participant_name,
            has_person_parts=has_person,
        )
        # CRITICAL PRIVACY: End Recipient Address 1 & 2 -> raw_street_address ONLY!
        raw_street = _join_street(row.get("End Recipient Address 1"), row.get("End Recipient Address 2"))
        city, leaked_city_street = sanitize_city_field(row.get("End Recipient City"))
        if leaked_city_street and not raw_street:
            raw_street = leaked_city_street
        state = normalize_state(row.get("End Recipient State"))
        zip_code = sanitize_zip_code(row.get("End Recipient Zip Code"))
        purpose = clean_str(row.get("End Recipient Transaction Description")) or clean_str(row.get("Purpose")) or tx_sub or tx_type

        fp = compute_row_fingerprint(
            schedule="subvendor",
            tx_code="TSUBV",
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="out",
            participant_name=participant_name,
            city=city,
            state=state,
            zip_code=zip_code,
            purpose_description=purpose,
            tender_type=None,
            is_subitem=True,
            is_excluded_from_cover=True,
        )
        return ReportedLineDTO(
            version_id=version_id,
            source_system=GA_SOURCE_SYSTEM,
            agency_item_id=f"texp:{tx_id}:sub:{row_idx}",
            schedule="subvendor",
            tx_code="TSUBV",
            tx_code_desc="End Recipient Subitem",
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="out",
            is_subitem=True,
            is_excluded_from_cover=True,
            participant_role="payee",
            entity_kind=entity_kind,
            participant_name=participant_name,
            participant_first_name=clean_str(row.get("End Recipient First Name")) if entity_kind == "individual" else None,
            participant_last_name=clean_str(row.get("End Recipient Last Name")) if entity_kind == "individual" else None,
            reported_occupation=clean_str(row.get("End Recipient Occupation")),
            city=city,
            state=state,
            zip_code=zip_code,
            raw_street_address=raw_street,
            purpose_description=purpose,
            row_fingerprint=fp,
            dataset_name="texp",
            row_locator=f"texp:{row_idx}",
        )

    # Case 2: IE candidate-target split subitem (no Transaction Amount, carries Candidate/Measure Mentioned)
    is_ie_split = not raw_tx_amt and ("independent" in tl or bool(cand_ie) or bool(stance))
    amount_cents = 0 if is_ie_split else parse_ethics_cents(raw_tx_amt)

    payee_name, has_person = _join_person_or_org(
        row.get("Payee Last Name"),
        row.get("Payee First Name"),
        row.get("Payee Middle Name"),
    )
    if "unitemized" in sl and not payee_name:
        participant_name = "Unitemized Expenditures"
        entity_kind = "unknown"
    else:
        participant_name = payee_name or cand_ie or f"GA {tx_type}"
        entity_kind = _infer_entity_kind(
            clean_str(row.get("Payee Type")),
            participant_name,
            has_person_parts=has_person,
        )

    # CRITICAL PRIVACY: Payee Address Line 1 & 2 (and fallback End Recipient Address 1/2) -> raw_street_address ONLY!
    raw_street = _join_street(row.get("Payee Address Line 1"), row.get("Payee Address Line 2")) or _join_street(
        row.get("End Recipient Address 1"), row.get("End Recipient Address 2")
    )
    city, leaked_city_street = sanitize_city_field(row.get("Payee Address City"))
    if leaked_city_street and not raw_street:
        raw_street = leaked_city_street
    state = normalize_state(row.get("Payee Address State"))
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

    if is_ie_split:
        schedule = "ie_direct"
        tx_code = "TIE_SPLIT"
        is_subitem = True
        is_excluded = True
    elif "independent expenditure" in tl or cand_ie is not None or stance is not None:
        schedule = "ie_misc"
        tx_code = "TIE"
        is_subitem = False
        is_excluded = False
    elif "return expenditure" in tl:
        schedule = "expenditures"
        tx_code = "TREXP"
        is_subitem = False
        is_excluded = True
    elif "in-kind" in sl:
        schedule = "inkind"
        tx_code = "TINKE"
        is_subitem = False
        is_excluded = True
    else:
        schedule = "expenditures"
        tx_code = "TEXP"
        is_subitem = False
        is_excluded = False

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=None,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
    )
    return ReportedLineDTO(
        version_id=version_id,
        source_system=GA_SOURCE_SYSTEM,
        agency_item_id=f"texp:{tx_id}:{'split' if is_ie_split else 'p'}:{row_idx}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_sub or tx_type,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
        participant_role="targeted_candidate" if is_ie_split else "payee",
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=clean_str(row.get("Payee First Name")) if entity_kind == "individual" else None,
        participant_last_name=clean_str(row.get("Payee Last Name")) if entity_kind == "individual" else None,
        targeted_candidate_name=cand_ie,
        is_supported=is_supported,
        reported_employer=clean_str(row.get("Payee Employer")),
        reported_occupation=clean_str(row.get("Payee Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="texp",
        row_locator=f"texp:{row_idx}",
    )


def _parse_ga_tinvt_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction ID")) or str(row_idx)
    amount_cents = parse_ethics_cents(row.get("Investment Transaction Amount"))
    tx_date = parse_ethics_date(row.get("Transaction Date"))
    inst_name, has_person = _join_person_or_org(
        row.get("Institution/Person Holding Account Details Last Name"),
        row.get("Institution/Person Holding Account Details First Name"),
        row.get("Institution/Person Holding Account Details Middle Name"),
    )
    participant_name = (
        inst_name
        or clean_str(row.get("Investment Name"))
        or clean_str(row.get("Person(s) Involved in Transaction"))
        or "Investment Institution"
    )
    entity_kind = _infer_entity_kind(
        clean_str(row.get("Type of Institution/Person Holding Account Details")),
        participant_name,
        has_person_parts=has_person,
    )
    # CRITICAL PRIVACY: Institution/Person Holding Account Details Address 1/2 -> raw_street_address ONLY!
    # NEVER store Investment Account Number!
    raw_street = _join_street(
        row.get("Institution/Person Holding Account Details Address 1"),
        row.get("Institution/Person Holding Account Details Address 2"),
    )
    city, leaked_city_street = sanitize_city_field(row.get("Institution/Person Holding Account Details City"))
    if leaked_city_street and not raw_street:
        raw_street = leaked_city_street
    state = normalize_state(row.get("Institution/Person Holding Account Details State"))
    zip_code = sanitize_zip_code(row.get("Institution/Person Holding Account Details Zip Code"))
    purpose = clean_str(row.get("Investment Description")) or clean_str(row.get("Investment Name")) or "Investment"

    fp = compute_row_fingerprint(
        schedule="investments",
        tx_code="TINVT",
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="info",
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=None,
        is_subitem=False,
        is_excluded_from_cover=True,
    )
    return ReportedLineDTO(
        version_id=version_id,
        source_system=GA_SOURCE_SYSTEM,
        agency_item_id=f"tinvt:{tx_id}:{row_idx}",
        schedule="investments",
        tx_code="TINVT",
        tx_code_desc="Investment",
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="info",
        is_subitem=False,
        is_excluded_from_cover=True,
        participant_role="other",
        entity_kind=entity_kind,
        participant_name=participant_name,
        reported_employer=clean_str(row.get("Person Holding Account Details Employer")),
        reported_occupation=clean_str(row.get("Person Holding Account Details Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="tinvt",
        row_locator=f"tinvt:{row_idx}",
    )


def parse_ga_recent_stubs(items: list[dict[str, Any]], *, cycle_year: int = 2026) -> list[RecentFilingStub]:
    """Convert GA `GetFilerReport` page items into Fast Tier `RecentFilingStub`s."""
    stubs: list[RecentFilingStub] = []
    for item in items:
        guid = clean_str(item.get("filerReportGuid"))
        eid = str(item.get("filerEntityId") or "").strip()
        if not guid or not eid:
            continue
        raw_cy = item.get("filingCycleYear")
        fy = int(str(raw_cy)) if raw_cy is not None and str(raw_cy).strip().isdigit() else cycle_year
        rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
        rtype = clean_str(item.get("reportType")) or rname
        rtcode = clean_str(item.get("reportTypeCode")) or "CCDR"
        p_start = parse_ethics_date(item.get("startDate"))
        p_end = parse_ethics_date(item.get("endDate"))
        family, is_notice = classify_ga_report_family(rname, rtype, rtcode, p_start, p_end)
        filed_at = parse_ethics_datetime(item.get("filedDate"), default_tz=GA_TZ)

        prev_guid: str | None = None
        child_res = item.get("childResults")
        if isinstance(child_res, dict) and isinstance(child_res.get("items"), list):
            children = sorted(
                [c for c in child_res["items"] if isinstance(c, dict) and c.get("filerReportGuid")],
                key=lambda c: int(c.get("filerReportVersionID") or 1),
            )
            for idx, ch in enumerate(children):
                if str(ch.get("filerReportGuid")) == guid and idx > 0:
                    prev_guid = str(children[idx - 1]["filerReportGuid"])
                    break

        is_amd = bool(prev_guid) or bool(item.get("isAmended")) or "amend" in (clean_str(item.get("reportStatus")) or "").lower()
        ver_str = str(item.get("reportVersionId") or item.get("filerReportVersionID") or "1")
        comm_name = (
            clean_str(item.get("candidateCommitteeName"))
            or clean_str(item.get("filerName"))
            or f"GA Filer {eid}"
        )
        stubs.append(
            RecentFilingStub(
                source_system=GA_SOURCE_SYSTEM,
                agency_filing_id=guid,
                agency_amendment_id=ver_str,
                agency_filer_id=eid,
                committee_ns_id=f"{GA_SOURCE_SYSTEM}:filer:{eid}",
                committee_name=comm_name,
                agency_report_type_id=rtcode,
                agency_report_type_desc=rname,
                report_family=family,
                is_fast_notice=is_notice,
                filing_year=fy,
                period_start=p_start,
                period_end=p_end,
                agency_filed_at=filed_at,
                is_amendment=is_amd,
                previous_agency_filing_id=prev_guid,
                raised_cents=0,
                spent_cents=0,
                official_url=official_filing_url(guid),
                raw_payload=item,
            )
        )
    return stubs


def build_ga_report_bundle_from_item(
    item: dict[str, Any],
    *,
    tier: Literal["fast", "verified"] = "fast",
) -> ParsedReportBundle | None:
    """Build a `ParsedReportBundle` from a GA `GetFilerReport` item (cover-only Fast Tier)."""
    guid = clean_str(item.get("filerReportGuid"))
    eid = str(item.get("filerEntityId") or "").strip()
    if not guid or not eid:
        return None
    comm = _committee_from_catalog_item(item)
    if comm is None:
        return None

    rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
    rtype = clean_str(item.get("reportType")) or rname
    rtcode = clean_str(item.get("reportTypeCode")) or "CCDR"
    p_start = parse_ethics_date(item.get("startDate"))
    p_end = parse_ethics_date(item.get("endDate"))
    family, is_notice = classify_ga_report_family(rname, rtype, rtcode, p_start, p_end)
    raw_cy = item.get("filingCycleYear")
    fy = int(str(raw_cy)) if raw_cy is not None and str(raw_cy).strip().isdigit() else (p_end.year if p_end else 2026)

    cal_guid = clean_str(item.get("filerFilingCalendarGuid"))
    prev_guid: str | None = None
    child_res = item.get("childResults")
    if isinstance(child_res, dict) and isinstance(child_res.get("items"), list):
        children = sorted(
            [c for c in child_res["items"] if isinstance(c, dict) and c.get("filerReportGuid")],
            key=lambda c: int(c.get("filerReportVersionID") or 1),
        )
        for idx, ch in enumerate(children):
            if str(ch.get("filerReportGuid")) == guid:
                cal_guid = clean_str(ch.get("filerFilingCalendarGuid")) or cal_guid
                if idx > 0:
                    prev_guid = str(children[idx - 1]["filerReportGuid"])
                break

    lr_id = f"{GA_SOURCE_SYSTEM}:logical:{cal_guid or guid}"
    is_amd = bool(prev_guid) or bool(item.get("isAmended")) or "amend" in (clean_str(item.get("reportStatus")) or "").lower()
    filed_at = parse_ethics_datetime(item.get("filedDate"), default_tz=GA_TZ)

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=GA_SOURCE_SYSTEM,
        committee_ns_id=comm.committee_ns_id,
        report_family=family,
        agency_report_type_id=rtcode,
        agency_report_type_desc=rname,
        is_fast_notice=is_notice,
        filing_year=fy,
        period_start=p_start,
        period_end=p_end,
    )
    excluded = ["paper_keyed_only"] if item.get("isPaperFile") else []
    rv = ReportVersionDTO(
        version_id=f"{GA_SOURCE_SYSTEM}:report:{guid}",
        logical_report_id=lr_id,
        source_system=GA_SOURCE_SYSTEM,
        agency_filing_id=guid,
        agency_amendment_id=str(item.get("reportVersionId") or item.get("filerReportVersionID") or "1"),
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


def iter_ga_peachfile_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 400,
) -> Iterator[ParsedBatch]:
    """Stream-parse GA PeachFile catalog + TCON/TEXP/TINVT CSVs into `ParsedBatch` chunks."""
    import json

    catalog_items: list[dict[str, Any]] = []
    if "catalog" in file_paths and file_paths["catalog"].exists():
        raw_cat = json.loads(file_paths["catalog"].read_text(encoding="utf-8"))
        if isinstance(raw_cat, list):
            catalog_items = [x for x in raw_cat if isinstance(x, dict)]

    tree: VersionTreeIndex = build_version_tree_from_catalog(
        catalog_items,
        default_tz=GA_TZ,
        cycle_year=cycle_year,
    )

    committees: dict[str, CommitteeDTO] = {}
    for item in catalog_items:
        comm = _committee_from_catalog_item(item)
        if comm is not None:
            committees[comm.committee_ns_id] = comm

    # Also index committees across VersionNodes (respecting cycle_year)
    lines_by_guid: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    synthetic_chains: dict[str, list[VersionNode]] = {}
    tx_parent_guid: dict[str, str] = {}
    deferred_ie_splits: list[tuple[int, dict[str, str]]] = []
    quarantined_filings: dict[str, str] = {}

    def _ensure_csv_committee(eid: str, row: dict[str, str]) -> None:
        ns_id = f"{GA_SOURCE_SYSTEM}:filer:{eid}"
        if ns_id in committees:
            return
        name = (
            clean_str(row.get("Campaign Committee Name"))
            or clean_str(row.get("Filing Entity Name"))
            or f"GA Filer {eid}"
        )
        reg_type = clean_str(row.get("Registration Type"))
        reg_sub = clean_str(row.get("Registration Subtype")) or clean_str(row.get("Registration Sub-Type"))
        committees[ns_id] = CommitteeDTO(
            committee_ns_id=ns_id,
            source_system=GA_SOURCE_SYSTEM,
            agency_filer_id=eid,
            name=name,
            account_type_code=reg_type,
            committee_type=map_ga_committee_type(None, reg_type, reg_sub),
            state="GA",
            is_active=True,
            official_url=official_committee_url(eid),
        )

    def _resolve_or_synth_node(
        row: dict[str, str],
        *,
        id_col: str,
        rep_col: str,
    ) -> VersionNode | None:
        eid = clean_str(row.get(id_col))
        if not eid:
            return None
        _ensure_csv_committee(eid, row)

        rname = clean_str(row.get(rep_col)) or ""
        fdate = clean_str(row.get("Report Filed Date")) or ""
        if not rname:
            rname = clean_str(row.get("Timed Report Name")) or ""
            fdate = clean_str(row.get("Timed Report Filed Date")) or fdate
        if not rname:
            return None

        is_amd = parse_ethics_bool(row.get("Amended"))
        node = tree.resolve_bulk_row(
            filer_entity_id=eid,
            report_name=rname,
            filed_date_raw=fdate,
            is_amended=is_amd,
        )
        if node is not None:
            return node

        filed_d = parse_ethics_date(fdate)
        ymd = filed_d.isoformat() if filed_d else "undated"
        slug = _slug_key(rname)
        synth_guid = f"csv:{eid}:{slug}:{ymd}:{'A' if is_amd else 'O'}"
        if synth_guid in tree.by_guid:
            return tree.by_guid[synth_guid]

        cal_guid = f"csvcal:{eid}:{slug}"
        filed_at = parse_ethics_datetime(fdate, default_tz=GA_TZ)
        synth = VersionNode(
            filer_report_guid=synth_guid,
            filer_filing_calendar_guid=cal_guid,
            filer_entity_id=eid,
            filer_registration_guid="",
            filer_report_id=None,
            version_num=2 if is_amd else 1,
            report_name=rname,
            report_type="Two Business Day Report" if "two business day" in rname.lower() else "Campaign Contribution Disclosure Report",
            report_type_code="TDR" if "two business day" in rname.lower() else "FPCFDR",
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
        for idx, row in enumerate(iter_ethics_csv_rows(file_paths["tcon"]), start=1):
            node = _resolve_or_synth_node(row, id_col="Filing Entity ID", rep_col="Disclosure Report Name")
            if node is None:
                continue
            vid = f"{GA_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_ga_tcon_row(row, vid, idx))

    if "texp" in file_paths and file_paths["texp"].exists():
        for idx, row in enumerate(iter_ethics_csv_rows(file_paths["texp"]), start=1):
            node = _resolve_or_synth_node(row, id_col="Filing Entity Id", rep_col="Report Name")
            tx_id = clean_str(row.get("Transaction ID")) or ""
            if node is None:
                if tx_id and (
                    clean_str(row.get("Candidate/Measure Mentioned in the Independent Expenditure"))
                    or clean_str(row.get("Stance"))
                    or clean_str(row.get("End Recipient Transaction Amount"))
                ):
                    deferred_ie_splits.append((idx, row))
                continue
            if tx_id:
                tx_parent_guid.setdefault(tx_id, node.filer_report_guid)
            vid = f"{GA_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_ga_texp_row(row, vid, idx))

    for idx, row in deferred_ie_splits:
        tx_id = clean_str(row.get("Transaction ID")) or ""
        parent_guid = tx_parent_guid.get(tx_id)
        if not parent_guid:
            continue
        vid = f"{GA_SOURCE_SYSTEM}:report:{parent_guid}"
        lines_by_guid[parent_guid].append(_parse_ga_texp_row(row, vid, idx))

    if "tinvt" in file_paths and file_paths["tinvt"].exists():
        for idx, row in enumerate(iter_ethics_csv_rows(file_paths["tinvt"]), start=1):
            node = _resolve_or_synth_node(row, id_col="Filing Entity Id", rep_col="Report Name")
            if node is None:
                continue
            vid = f"{GA_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_ga_tinvt_row(row, vid, idx))

    # Link synthetic chains cleanly
    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    all_chains: list[tuple[str, list[VersionNode]]] = list(tree.chains.items())
    for cal_guid, s_chain in synthetic_chains.items():
        s_chain.sort(key=lambda n: (n.version_num, n.filed_at or min_dt, n.filer_report_guid))
        for i, n in enumerate(s_chain):
            n.previous_filer_report_guid = s_chain[i - 1].filer_report_guid if i > 0 else None
            n.is_latest = i == len(s_chain) - 1
        all_chains.append((cal_guid, s_chain))

    # Guard against BulkLineageIndex Rule 3 false overlaps when a single filerEntityId has
    # two distinct calendar chains in the same report_family with overlapping dates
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
        comm_ns_id = f"{GA_SOURCE_SYSTEM}:filer:{tip.filer_entity_id}"
        if comm_ns_id not in committees:
            committees[comm_ns_id] = CommitteeDTO(
                committee_ns_id=comm_ns_id,
                source_system=GA_SOURCE_SYSTEM,
                agency_filer_id=tip.filer_entity_id,
                name=f"GA Filer {tip.filer_entity_id}",
                committee_type="other",
                state="GA",
                official_url=official_committee_url(tip.filer_entity_id),
            )
            all_committees_list.append(committees[comm_ns_id])

        family, is_notice = classify_ga_report_family(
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

        lr_id = f"{GA_SOURCE_SYSTEM}:logical:{cal_guid}"
        fy = tip.filing_cycle_year or (tip.end_date.year if tip.end_date else cycle_year)
        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=GA_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family=family,
            agency_report_type_id=tip.report_type_code or "CCDR",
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
            loans = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.tx_code == "TLOAN"
            )
            inkind = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.tx_code == "TINK"
            )
            excluded_scheds: list[str] = []
            if node.is_paper_file and not v_lines:
                excluded_scheds.append("paper_keyed_only")
            elif not node.is_latest and not v_lines and not node.is_no_activity:
                excluded_scheds.append("superseded_lines_omitted_in_bulk_export")

            rv_buf.append(
                ReportVersionDTO(
                    version_id=f"{GA_SOURCE_SYSTEM}:report:{node.filer_report_guid}",
                    logical_report_id=lr_id,
                    source_system=GA_SOURCE_SYSTEM,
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
                    inkind_cents=inkind,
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
                source_system=GA_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                committees=(all_committees_list if not emitted_committees else []),
                logical_reports=lr_buf,
                versions=rv_buf,
                lines=line_buf,
                quarantined_filings=quarantined_filings if not emitted_committees else {},
            )
            emitted_committees = True
            lr_buf = []
            rv_buf = []
            line_buf = []
            chain_count = 0

    if lr_buf or not emitted_committees:
        yield ParsedBatch(
            source_system=GA_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            committees=(all_committees_list if not emitted_committees else []),
            logical_reports=lr_buf,
            versions=rv_buf,
            lines=line_buf,
            quarantined_filings=quarantined_filings if not emitted_committees else {},
        )


def parse_ga_peachfile_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse GA PeachFile bulk files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    q_filings: dict[str, str] = {}
    for chunk in iter_ga_peachfile_parsed_batches(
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
        q_filings.update(chunk.quarantined_filings)
    return ParsedBatch(
        source_system=GA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
        quarantined_filings=q_filings,
    )

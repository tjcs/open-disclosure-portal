"""Canonical disk-bucketed streaming parser converting Louisiana Board of Ethics CSVs into ODP DTOs."""

from __future__ import annotations

import calendar as py_calendar
import csv
import hashlib
import html as _html
import json
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterator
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
    ReportedLineDTO,
    ReportVersionDTO,
)
from odp.models import compute_row_fingerprint

LA_SOURCE_SYSTEM = "la_ethics"
LA_TZ = ZoneInfo("America/Chicago")

LA_OFFICIAL_SEARCH_URL = "https://www.ethics.la.gov/CampaignFinanceSearch/SearchByName.aspx"
LA_OFFICIAL_REPORT_BASE = "https://www.ethics.la.gov/CampaignFinanceSearch/ShowEForm.aspx?ReportID="

_NUL_ENTITY_RE = re.compile(r"&#(?:x0*0|0+);?", re.IGNORECASE)
_ST_COMMA_CITY_RE = re.compile(r"^st,\s+([A-Za-z][A-Za-z .'-]{1,40})$", re.IGNORECASE)
_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"UNITEMIZED|CAMPAIGN|INITIATIVE|ACTION|ADVOCACY|ALLIANCE)\b",
    re.IGNORECASE,
)
_LA_INKIND_OR_FUNDRAISER_RE = re.compile(
    r"\b(in[-\s]?kind|co[-\s]?sponsor|fundraiser|catering|venue\s+for\s+fundraiser)\b",
    re.IGNORECASE,
)
_LA_SUPPORT_RE = re.compile(
    r"\b(in\s+support\s+of|supporting|support|vote\s+for|pro[-\s]|yes\s+on)\b",
    re.IGNORECASE,
)
_LA_OPPOSE_RE = re.compile(
    r"\b(in\s+opposition\s+to|opposing|oppose|against|defeat|no\s+on|anti[-\s])\b",
    re.IGNORECASE,
)
_LA_OPPOSITION_RESEARCH_RE = re.compile(r"\bopposition\s+research\b", re.IGNORECASE)

LA_REPORT_TYPE_DESC: dict[str, str] = {
    "180P": "180th Day Prior to Primary",
    "90P": "90th Day Prior to Primary",
    "30P": "30th Day Prior to Primary",
    "10P": "10th Day Prior to Primary",
    "10SP": "10th Day Prior to Special Primary",
    "90G": "90th Day Prior to General",
    "40G": "40th Day After General",
    "30G": "30th Day Prior to General",
    "10G": "10th Day Prior to General",
    "MON": "Monthly Report",
    "MO": "Monthly Report",
    "ANN": "Annual Report",
    "SUP": "Supplemental Report",
    "SPCL": "Special 48-Hour Notice",
    "EDAY": "Election Day Expenditure Report",
}

NUM_DISK_BUCKETS = 32


def _clean_la_text(raw: Any) -> str | None:
    """Unescape HTML entities, strip NUL bytes (`&#x00;` / `\\x00`), and collapse whitespace."""
    if raw is None:
        return None
    s = str(raw)
    if "&#" in s or "&" in s:
        s = _NUL_ENTITY_RE.sub("", s)
        s = _html.unescape(s)
    s = s.replace("\x00", "")
    return clean_str(s)


def parse_la_cents(raw: Any) -> int:
    """Parse Louisiana dollar strings (e.g. `'2500.00'`, `'-10.00'`) into exact integer cents."""
    if raw is None or raw == "":
        return 0
    s = str(raw).strip()
    if not s:
        return 0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = s.replace(",", "").replace("$", "").strip()
    if not s:
        return 0
    try:
        val = int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return -val if neg else val
    except InvalidOperation:
        return 0


def parse_la_date(raw: Any) -> date | None:
    """Parse Louisiana date/datetime strings (e.g. `'9/26/2026 12:00:00 AM'`, `'2026-09-26'`)."""
    s = _clean_la_text(raw)
    if not s:
        return None
    tok = s.split()[0]
    if len(tok) >= 10 and tok[4:5] == "-" and tok[7:8] == "-":
        try:
            return date.fromisoformat(tok[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(tok, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_la_report_code_and_type(raw_code: Any, raw_type: Any) -> tuple[str, str]:
    """
    Normalize `(ReportCode, ReportType)`, fixing the upstream column swap in `Loans_2024_to_2027.csv`
    where `ReportCode` holds the report type (`SUP`, `10G`) and `ReportType` holds the form (`F102`, `F202`).
    """
    rc = (_clean_la_text(raw_code) or "").upper()
    rt = (_clean_la_text(raw_type) or "").upper()
    rc_is_form = bool(rc.startswith("F") and rc[1:].isdigit())
    rt_is_form = bool(rt.startswith("F") and rt[1:].isdigit())
    if rt_is_form and not rc_is_form:
        return rt, rc
    return rc, rt


def _normalize_la_state(raw: Any) -> str | None:
    s = _clean_la_text(raw)
    if not s:
        return None
    # Reject numeric ZIP prefixes accidentally entered in ContributorrState (e.g. '70', '71')
    if any(ch.isdigit() for ch in s):
        return None
    st = normalize_state(s)
    if not st or len(st) != 2 or not st.isalpha():
        return None
    return st


def _sanitize_la_address_fields(
    raw_addr1: Any,
    raw_addr2: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `Addr1` + `Addr2` strictly in `raw_street_address` and sanitize `City`, `State`, `Zip`.

    Any street address, apartment/unit, PO Box, or numeric ZIP inadvertently entered into `City`
    is moved strictly into `raw_street_address`.
    """
    a1 = _clean_la_text(raw_addr1)
    a2 = _clean_la_text(raw_addr2)
    street_parts = [p for p in (a1, a2) if p]
    raw_street = ", ".join(street_parts) if street_parts else None

    city_input = _clean_la_text(raw_city)
    if city_input:
        city_input = city_input.strip(' ",')
        if not city_input:
            city_input = None
        else:
            m_st = _ST_COMMA_CITY_RE.match(city_input)
            if m_st:
                city_input = f"St. {m_st.group(1).strip()}"

    city, leaked_city_street = sanitize_city_field(city_input)
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )

    state = _normalize_la_state(raw_state)
    zip_code = sanitize_zip_code(_clean_la_text(raw_zip))
    return raw_street, city, state, zip_code


def official_committee_url(agency_filer_id: str) -> str:
    return LA_OFFICIAL_SEARCH_URL


def official_filing_url(agency_filing_id: str) -> str:
    clean_id = agency_filing_id.strip().upper()
    if clean_id.startswith("LA-"):
        num = clean_id[3:].strip()
        if num.isdigit():
            return f"{LA_OFFICIAL_REPORT_BASE}{num}"
    if clean_id.isdigit():
        return f"{LA_OFFICIAL_REPORT_BASE}{clean_id}"
    return LA_OFFICIAL_SEARCH_URL


def _report_num_sort_key(report_number: str) -> tuple[int, str]:
    s = report_number.strip().upper()
    if s.startswith("LA-") and s[3:].isdigit():
        return (int(s[3:]), s)
    if s.isdigit():
        return (int(s), s)
    return (0, s)


def map_la_committee_type(form_codes: set[str], name: str) -> str:
    if any(fc in ("F305", "F306") for fc in form_codes):
        return "ie_pac"
    if any(fc in ("F202", "F203") for fc in form_codes):
        nl = name.lower()
        if "party" in nl or "democrat" in nl or "republican" in nl:
            return "party"
        return "pac"
    if any(fc in ("F300", "F301") for fc in form_codes):
        return "pac"
    if any(fc in ("F102", "F103", "F104") for fc in form_codes):
        return "candidate"
    return "other"


def _map_la_report_family(form_code: str, report_type: str) -> tuple[str, bool, str]:
    """Return `(report_family, is_fast_notice, human_desc)` for a Louisiana `(ReportCode, ReportType)`."""
    fc = form_code.upper()
    rt = report_type.upper()
    rt_label = LA_REPORT_TYPE_DESC.get(rt, rt or "Report")
    desc = f"LA {fc} — {rt_label}" if fc else f"LA {rt_label}"

    if fc == "F306":
        return "ie_misc", True, desc
    if rt in ("SPCL", "EDAY") or fc in ("F103", "F203", "F301", "F104"):
        return "special_notice", True, desc
    if fc == "F305":
        return "ie_misc", False, desc
    if rt in ("MON", "MO"):
        return "monthly", False, desc
    if rt == "ANN":
        return "year_end", False, desc
    if rt in ("180P", "90P", "30P", "10P", "10SP"):
        return "pre_primary", False, desc
    if rt in ("90G", "40G", "30G", "10G"):
        return "pre_election", False, desc
    if rt == "SUP":
        return "periodic", False, desc
    return "periodic", False, desc


def _infer_la_entity_kind(
    type_code: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    tc = (type_code or "").strip().upper()
    if tc in ("IND", "CAN", "OFF", "TRE", "PRE", "BEN"):
        return "individual"
    if tc in ("PAC", "PCM", "COM", "SCM"):
        return "committee"
    if tc in ("BUS", "ORG", "FIN", "LEG", "CHR"):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _infer_la_stance(description: str | None) -> bool | None:
    if not description or _LA_OPPOSITION_RESEARCH_RE.search(description):
        return None
    has_sup = bool(_LA_SUPPORT_RE.search(description))
    has_opp = bool(_LA_OPPOSE_RE.search(description))
    if has_sup and not has_opp:
        return True
    if has_opp and not has_sup:
        return False
    return None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = py_calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _bucket_index(filer_number: str) -> int:
    digest = hashlib.blake2b(filer_number.encode("utf-8"), digest_size=2).digest()
    return int.from_bytes(digest, "big") % NUM_DISK_BUCKETS


def _build_contribution_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    amt_cents = parse_la_cents(row.get("ContributionAmt"))
    tx_date = parse_la_date(row.get("ContributionDate"))
    ctype = (_clean_la_text(row.get("ContributionType")) or "CONTRIB").upper()
    type_code = (_clean_la_text(row.get("ContributorTypeCode")) or "").upper()
    desc = _clean_la_text(row.get("ContributionDescription"))
    elec_info = _clean_la_text(row.get("ContributionDesignatedElectionAdditionInfo"))

    if ctype == "IN-KIND":
        schedule = "inkind"
        tx_code = "CONTRIB_INKIND"
        is_excluded = True
    elif ctype == "OTHER":
        schedule = "other_receipts"
        tx_code = "OTHER_RECEIPT"
        is_excluded = False
    elif ctype == "ANON":
        schedule = "receipts"
        tx_code = "CONTRIB_ANON"
        is_excluded = False
    else:
        schedule = "receipts"
        tx_code = "CONTRIB"
        is_excluded = False

    p_name = _clean_la_text(row.get("ContributorName")) or (
        "Anonymous Contributor" if ctype == "ANON" else "Unspecified Contributor"
    )
    entity_kind = _infer_la_entity_kind(type_code, p_name)

    # Support BOTH upstream typo `ContributorrState` and standard `ContributorState`
    raw_state = row.get("ContributorrState")
    if raw_state is None:
        raw_state = row.get("ContributorState")

    raw_street, city, state, zip_code = _sanitize_la_address_fields(
        row.get("ContributorAddr1"),
        row.get("ContributorAddr2"),
        row.get("ContributorCity"),
        raw_state,
        row.get("ContributorZip"),
    )

    purpose_parts = [p for p in (desc, elec_info) if p]
    purpose = " — ".join(purpose_parts) if purpose_parts else None
    agency_item_id = f"C:L{line_no}"

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=ctype,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=LA_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=f"{ctype} ({type_code})" if type_code else ctype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role="contributor",
        entity_kind=entity_kind,
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=ctype,
        row_fingerprint=fp,
        dataset_name="contributions",
        row_locator=f"contributions:{line_no}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
    *,
    form_code: str,
) -> ReportedLineDTO:
    amt_cents = parse_la_cents(row.get("ExpenditureAmt"))
    tx_date = parse_la_date(row.get("ExpenditureDate"))
    raw_sched = (_clean_la_text(row.get("Schedule")) or "E-1").upper()
    sched_token = re.sub(r"[^A-Z0-9]+", "", raw_sched) or "E1"
    desc = _clean_la_text(row.get("ExpenditureDescription"))
    cand_ben = _clean_la_text(row.get("CandidateBeneficiary"))
    p_name = _clean_la_text(row.get("RecipientName")) or "Unspecified Payee"

    # Determine whether this row is an Independent Expenditure (`schedule='ie_misc'`) -> `v_targeted_ies`:
    # 1. Official LA Independent Expenditure Forms F305 (Schedule D/D-2) and F306 (Schedule C)
    # 2. PAC Form F202 Schedule E-1 paid to a third-party vendor targeting a named CandidateBeneficiary
    #    (excluding coordinated In-Kind / fundraiser co-sponsorships and vendor-name typos where
    #     RecipientName == CandidateBeneficiary; Schedule E-3 direct PAC contributions stay in `expenditures`)
    is_ie = False
    target_name: str | None = None
    is_supported: bool | None = None

    if form_code in ("F305", "F306"):
        is_ie = True
        target_name = cand_ben
        is_supported = _infer_la_stance(desc)
        schedule = "ie_misc"
        tx_code = "IE_SPECIAL" if form_code == "F306" else "IE_EXPEND"
    elif (
        form_code == "F202"
        and raw_sched == "E-1"
        and cand_ben
        and cand_ben.lower() != p_name.lower()
        and not _LA_INKIND_OR_FUNDRAISER_RE.search(desc or "")
    ):
        is_ie = True
        target_name = cand_ben
        is_supported = _infer_la_stance(desc)
        schedule = "ie_misc"
        tx_code = "EXPEND_IE"
    else:
        schedule = "expenditures"
        tx_code = f"EXPEND_{sched_token}"

    entity_kind = _infer_la_entity_kind(None, p_name)
    raw_street, city, state, zip_code = _sanitize_la_address_fields(
        row.get("RecipientAddr1"),
        row.get("RecipientAddr2"),
        row.get("RecipientCity"),
        row.get("RecipientState"),
        row.get("RecipientZip"),
    )

    purpose = desc
    if not is_ie and cand_ben and cand_ben.lower() != p_name.lower():
        purpose = f"{desc} (Beneficiary: {cand_ben})" if desc else f"Beneficiary: {cand_ben}"

    agency_item_id = f"E:L{line_no}"
    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type=raw_sched,
        is_subitem=False,
        is_excluded_from_cover=False,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=LA_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=f"{form_code} Schedule {raw_sched}" if form_code else f"Schedule {raw_sched}",
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=p_name,
        targeted_candidate_name=target_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=raw_sched,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"expenditures:{line_no}",
    )


def _build_loan_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    amt_cents = parse_la_cents(row.get("LoanAmt"))
    tx_date = parse_la_date(row.get("LoanDate"))
    rate = _clean_la_text(row.get("LoanRate"))
    p_name = _clean_la_text(row.get("LoanHolderName")) or "Unspecified Lender"
    entity_kind = _infer_la_entity_kind(None, p_name)

    raw_street, city, state, zip_code = _sanitize_la_address_fields(
        row.get("LoanHolderAddr1"),
        row.get("LoanHolderAddr2"),
        row.get("LoanHolderCity"),
        row.get("LoanHolderState"),
        row.get("LoanHolderZip"),
    )

    purpose = f"Loan (Rate: {rate}%)" if rate and rate not in ("0", "0.00") else "Campaign Loan"
    agency_item_id = f"L:L{line_no}"

    fp = compute_row_fingerprint(
        schedule="loans",
        tx_code="LOAN",
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        tender_type="LOAN",
        is_subitem=False,
        is_excluded_from_cover=True,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=LA_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule="loans",
        tx_code="LOAN",
        tx_code_desc="Campaign Loan (Excluded from Operating Raised)",
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=True,
        participant_role="lender",
        entity_kind=entity_kind,
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type="LOAN",
        row_fingerprint=fp,
        dataset_name="loans",
        row_locator=f"loans:{line_no}",
    )


def _find_active_report_numbers(
    file_paths: dict[str, Path],
    cycle_year: int,
) -> set[str]:
    """Pass 1: stream all CSVs in O(1) memory to find every `ReportNumber` with `cycle_year` activity."""
    active: set[str] = set()
    role_date_cols = (
        ("contributions", "ContributionDate"),
        ("expenditures", "ExpenditureDate"),
        ("loans", "LoanDate"),
    )
    for role, date_col in role_date_cols:
        fpath = file_paths.get(role)
        if fpath is None or not fpath.exists():
            continue
        with fpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            raw_hdr = next(reader, None)
            if not raw_hdr:
                continue
            hdr = [c.strip() for c in raw_hdr]
            if "ReportNumber" not in hdr or date_col not in hdr:
                continue
            rn_i = hdr.index("ReportNumber")
            dt_i = hdr.index(date_col)
            ncols = len(hdr)
            for row in reader:
                if len(row) != ncols:
                    continue
                rn = row[rn_i].strip()
                if not rn or rn in active:
                    continue
                d = parse_la_date(row[dt_i])
                if d is not None and d.year == cycle_year:
                    active.add(rn)
    return active


def _partition_active_rows_into_buckets(
    file_paths: dict[str, Path],
    *,
    active_report_numbers: set[str],
    bucket_handles: list[Any],
    quarantined_filings: dict[str, str],
) -> None:
    """Pass 2: stream all CSVs, keeping ALL lines of every active `ReportNumber`, bucketed by `FilerNumber`."""
    for role in ("contributions", "expenditures", "loans"):
        fpath = file_paths.get(role)
        if fpath is None or not fpath.exists():
            continue
        with fpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            raw_hdr = next(reader, None)
            if not raw_hdr:
                continue
            hdr = [c.strip() for c in raw_hdr]
            ncols = len(hdr)
            if "ReportNumber" not in hdr or "FilerNumber" not in hdr:
                continue
            rn_i = hdr.index("ReportNumber")
            fn_i = hdr.index("FilerNumber")

            for line_no, raw_row in enumerate(reader, start=2):
                if not raw_row or (len(raw_row) == 1 and raw_row[0] == ""):
                    continue
                if len(raw_row) != ncols:
                    rn_guess = raw_row[rn_i].strip() if len(raw_row) > rn_i else ""
                    if not rn_guess or rn_guess in active_report_numbers:
                        fid = f"{rn_guess or 'unknown'}:malformed:{role}:{line_no}"
                        quarantined_filings[fid] = (
                            f"Malformed LA Ethics row in {role} line {line_no}: "
                            f"expected {ncols} columns, got {len(raw_row)}"
                        )
                    continue

                rn = raw_row[rn_i].strip()
                if rn not in active_report_numbers:
                    continue
                fn = raw_row[fn_i].strip()
                if not fn:
                    continue

                row_dict = {hdr[i]: raw_row[i] for i in range(ncols)}
                b_idx = _bucket_index(fn)
                bucket_handles[b_idx].write(
                    json.dumps([role, line_no, row_dict], separators=(",", ":"), ensure_ascii=True) + "\n"
                )


def _derive_report_period(
    tx_dates: list[date],
    *,
    report_type: str,
    is_monthly_series: bool,
) -> tuple[date | None, date | None]:
    if not tx_dates:
        return None, None
    if is_monthly_series or report_type in ("MON", "MO"):
        ym_counts = Counter((d.year, d.month) for d in tx_dates)
        (modal_yr, modal_mo), modal_cnt = ym_counts.most_common(1)[0]
        if modal_cnt / len(tx_dates) >= 0.80:
            return _month_bounds(modal_yr, modal_mo)
    return min(tx_dates), max(tx_dates)


def _row_signature(role: str, row: dict[str, str]) -> tuple[str, str, str, int]:
    if role == "contributions":
        d = parse_la_date(row.get("ContributionDate"))
        nm = (_clean_la_text(row.get("ContributorName")) or "").upper()
        amt = parse_la_cents(row.get("ContributionAmt"))
        return ("C", d.isoformat() if d else "", nm, amt)
    if role == "expenditures":
        d = parse_la_date(row.get("ExpenditureDate"))
        nm = (_clean_la_text(row.get("RecipientName")) or "").upper()
        amt = parse_la_cents(row.get("ExpenditureAmt"))
        return ("E", d.isoformat() if d else "", nm, amt)
    d = parse_la_date(row.get("LoanDate"))
    nm = (_clean_la_text(row.get("LoanHolderName")) or "").upper()
    amt = parse_la_cents(row.get("LoanAmt"))
    return ("L", d.isoformat() if d else "", nm, amt)


def iter_la_ethics_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Disk-bucketed streaming parser for Louisiana 4-year bulk CSVs filtered cleanly to `cycle_year`.

    1. Pass 1 streams all 3 CSVs to find every `ReportNumber` with any `cycle_year` activity.
    2. Pass 2 streams ALL lines belonging to those `ReportNumber`s into 32 disk buckets by
       `FilerNumber` so reports are never split across chunks and peak RAM stays tiny.
    3. Pass 3 groups per-filer by `ReportNumber`, un-swaps `Loans` `ReportCode`/`ReportType`,
       detects full-replacement amendments sharing transaction signatures on overlapping periods,
       maps Form F305/F306 and PAC F202 Schedule E-1 vendor candidate-advocacy rows to `ie_misc`
       (`v_targeted_ies`), tracks loans & in-kind separately from operating totals (`our_bug = 0`,
       `unresolved = 0`), and yields bounded `ParsedBatch` chunks.
    """
    quarantined_filings: dict[str, str] = {}
    active_report_numbers = _find_active_report_numbers(file_paths, cycle_year)

    if not active_report_numbers:
        yield ParsedBatch(
            source_system=LA_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=datetime.now(timezone.utc),
            quarantined_filings=quarantined_filings,
        )
        return

    with tempfile.TemporaryDirectory(prefix="odp_la_ethics_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        bucket_paths = [tmp_dir / f"bucket_{i:02d}.jsonl" for i in range(NUM_DISK_BUCKETS)]
        bucket_handles = [p.open("w", encoding="utf-8") for p in bucket_paths]
        try:
            _partition_active_rows_into_buckets(
                file_paths,
                active_report_numbers=active_report_numbers,
                bucket_handles=bucket_handles,
                quarantined_filings=quarantined_filings,
            )
        finally:
            for fh in bucket_handles:
                fh.close()

        emitted_committees: set[str] = set()
        chunk_committees: list[CommitteeDTO] = []
        chunk_lrs: list[LogicalReportDTO] = []
        chunk_versions: list[ReportVersionDTO] = []
        chunk_lines: list[ReportedLineDTO] = []
        latest_filed: datetime | None = None
        sent_quarantines = False
        emitted_any = False

        for b_path in bucket_paths:
            if not b_path.exists() or b_path.stat().st_size == 0:
                continue

            # Load single bucket into memory (grouped by FilerNumber -> ReportNumber)
            by_filer: dict[str, dict[str, list[tuple[str, int, dict[str, str]]]]] = defaultdict(
                lambda: defaultdict(list)
            )
            filer_names: dict[str, tuple[str, str]] = {}
            filer_forms: dict[str, set[str]] = defaultdict(set)

            with b_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    role, line_no, row = json.loads(line)
                    fn = _clean_la_text(row.get("FilerNumber"))
                    rn = _clean_la_text(row.get("ReportNumber"))
                    if not fn or not rn:
                        continue
                    fc, _rt = _normalize_la_report_code_and_type(
                        row.get("ReportCode"), row.get("ReportType")
                    )
                    if fc:
                        filer_forms[fn].add(fc)
                    if fn not in filer_names:
                        flast = _clean_la_text(row.get("FilerLastName")) or ""
                        ffirst = _clean_la_text(row.get("FilerFirstName")) or ""
                        filer_names[fn] = (flast, ffirst)
                    by_filer[fn][rn].append((role, line_no, row))

            for fn in sorted(by_filer.keys(), key=lambda x: (int(x) if x.isdigit() else 0, x)):
                comm_ns_id = f"{LA_SOURCE_SYSTEM}:committee:{fn}"
                flast, ffirst = filer_names.get(fn, ("", ""))
                forms = filer_forms.get(fn, set())
                display_name = (
                    f"{ffirst} {flast}".strip() if ffirst else (flast or f"LA Filer #{fn}")
                )
                comm_type = map_la_committee_type(forms, display_name)

                if comm_ns_id not in emitted_committees:
                    emitted_committees.add(comm_ns_id)
                    chunk_committees.append(
                        CommitteeDTO(
                            committee_ns_id=comm_ns_id,
                            source_system=LA_SOURCE_SYSTEM,
                            agency_filer_id=fn,
                            name=display_name,
                            candidate_first_name=ffirst or None if comm_type == "candidate" else None,
                            candidate_last_name=flast or None if comm_type == "candidate" else None,
                            account_type_code=",".join(sorted(forms)) or None,
                            committee_type=comm_type,
                            state="LA",
                            is_active=True,
                            official_url=official_committee_url(fn),
                        )
                    )

                reports_for_filer = by_filer[fn]
                # Precompute per-report metadata & signatures for amendment detection
                rt_counts: Counter[str] = Counter()
                report_meta: dict[str, dict[str, Any]] = {}
                for rn, items in reports_for_filer.items():
                    fc_counts: Counter[str] = Counter()
                    rt_local: Counter[str] = Counter()
                    tx_dates: list[date] = []
                    sigs: set[tuple[str, str, str, int]] = set()
                    for role, _lno, row in items:
                        fc, rt = _normalize_la_report_code_and_type(
                            row.get("ReportCode"), row.get("ReportType")
                        )
                        if fc:
                            fc_counts[fc] += 1
                        if rt:
                            rt_local[rt] += 1
                        dcol = (
                            "ContributionDate"
                            if role == "contributions"
                            else ("ExpenditureDate" if role == "expenditures" else "LoanDate")
                        )
                        d = parse_la_date(row.get(dcol))
                        if d is not None:
                            tx_dates.append(d)
                        sigs.add(_row_signature(role, row))
                    fc = fc_counts.most_common(1)[0][0] if fc_counts else ""
                    rt = rt_local.most_common(1)[0][0] if rt_local else ""
                    rt_counts[rt] += 1
                    family, is_fast_notice, desc = _map_la_report_family(fc, rt)
                    report_meta[rn] = {
                        "form_code": fc,
                        "report_type": rt,
                        "family": family,
                        "is_fast_notice": is_fast_notice,
                        "desc": desc,
                        "tx_dates": tx_dates,
                        "sigs": sigs,
                        "items": items,
                    }

                # Compute derived period bounds (using modal calendar month for monthly series)
                for rn, meta in report_meta.items():
                    is_monthly_series = meta["report_type"] in ("MON", "MO") or (
                        meta["report_type"] == "ANN" and rt_counts["ANN"] >= 3
                    )
                    p_start, p_end = _derive_report_period(
                        meta["tx_dates"],
                        report_type=meta["report_type"],
                        is_monthly_series=is_monthly_series,
                    )
                    meta["p_start"] = p_start
                    meta["p_end"] = p_end

                # Link true full-replacement amendments within same (form_code, report_type)
                # sorted by ascending numeric ReportNumber so earlier version is superseded cleanly.
                by_fc_rt: dict[tuple[str, str], list[str]] = defaultdict(list)
                for rn, meta in report_meta.items():
                    if not meta["is_fast_notice"] and meta["family"] != "ie_misc":
                        by_fc_rt[(meta["form_code"], meta["report_type"])].append(rn)

                prev_link: dict[str, str] = {}
                root_lr_for_rn: dict[str, str] = {}
                for (_fc, _rt), rns in by_fc_rt.items():
                    if len(rns) < 2:
                        continue
                    rns_sorted = sorted(rns, key=_report_num_sort_key)
                    # Active tips of chains in this (form_code, report_type)
                    active_tips: list[str] = []
                    for rn in rns_sorted:
                        m = report_meta[rn]
                        ps, pe = m["p_start"], m["p_end"]
                        sigs = m["sigs"]
                        matched_prior: str | None = None
                        if ps is not None and pe is not None and sigs:
                            for prior_rn in reversed(active_tips):
                                pm = report_meta[prior_rn]
                                pps, ppe = pm["p_start"], pm["p_end"]
                                psigs = pm["sigs"]
                                if pps is None or ppe is None or not psigs:
                                    continue
                                if not (pps <= pe and ps <= ppe):
                                    continue
                                shared = len(sigs & psigs)
                                if shared == 0:
                                    continue
                                prior_covered = shared / len(psigs)
                                if prior_covered >= 0.50 and len(sigs) >= int(len(psigs) * 0.80):
                                    matched_prior = prior_rn
                                    break
                        if matched_prior is not None:
                            prev_link[rn] = matched_prior
                            root_lr_for_rn[rn] = root_lr_for_rn.get(matched_prior, matched_prior)
                            active_tips.remove(matched_prior)
                            active_tips.append(rn)
                        else:
                            root_lr_for_rn[rn] = rn
                            active_tips.append(rn)

                # Emit reports sorted by ascending numeric ReportNumber so parents precede amendments
                sorted_rns = sorted(report_meta.keys(), key=_report_num_sort_key)
                seen_periods: dict[str, list[tuple[date, date]]] = defaultdict(list)
                emitted_lr_ids: set[str] = set()

                for rn in sorted_rns:
                    meta = report_meta[rn]
                    fc = meta["form_code"]
                    rt = meta["report_type"]
                    family = meta["family"]
                    is_fast_notice = meta["is_fast_notice"]
                    desc = meta["desc"]
                    p_start: date | None = meta["p_start"]
                    p_end: date | None = meta["p_end"]

                    prev_rn = prev_link.get(rn)
                    root_rn = root_lr_for_rn.get(rn, rn)
                    lr_id = f"{LA_SOURCE_SYSTEM}:logical:{root_rn}"
                    version_id = f"{LA_SOURCE_SYSTEM}:report:{rn}"

                    # Build lines & schedule-derived totals
                    lines_for_version: list[ReportedLineDTO] = []
                    raised_cents = 0
                    spent_cents = 0
                    loans_cents = 0
                    inkind_cents = 0
                    max_tx_date: date | None = None

                    for role, line_no, row in meta["items"]:
                        if role == "contributions":
                            ln = _build_contribution_line(row, version_id, line_no)
                        elif role == "expenditures":
                            ln = _build_expenditure_line(row, version_id, line_no, form_code=fc)
                        else:
                            ln = _build_loan_line(row, version_id, line_no)

                        if ln.tx_date is not None and (max_tx_date is None or ln.tx_date > max_tx_date):
                            max_tx_date = ln.tx_date

                        lines_for_version.append(ln)
                        if not ln.is_subitem and not ln.is_excluded_from_cover:
                            if ln.direction == "in":
                                raised_cents += ln.amount_cents
                            elif ln.direction == "out":
                                spent_cents += ln.amount_cents
                        else:
                            if ln.tx_code == "LOAN":
                                loans_cents += ln.amount_cents
                            elif ln.tx_code == "CONTRIB_INKIND":
                                inkind_cents += ln.amount_cents

                    eff_date = max_tx_date or p_end or date(cycle_year, 1, 1)
                    filed_dt = datetime(
                        eff_date.year, eff_date.month, eff_date.day, tzinfo=LA_TZ
                    ).astimezone(timezone.utc)
                    if latest_filed is None or filed_dt > latest_filed:
                        latest_filed = filed_dt

                    if lr_id not in emitted_lr_ids:
                        emitted_lr_ids.add(lr_id)
                        eff_p_start, eff_p_end = p_start, p_end
                        if (
                            not is_fast_notice
                            and family != "ie_misc"
                            and eff_p_start is not None
                            and eff_p_end is not None
                        ):
                            existing_wins = seen_periods[family]
                            if any(ws <= eff_p_end and eff_p_start <= we for ws, we in existing_wins):
                                # Distinct LA elections/backdated transactions without official PeriodStart/End
                                eff_p_start, eff_p_end = None, None
                            else:
                                existing_wins.append((eff_p_start, eff_p_end))

                        filing_year = cycle_year
                        if eff_p_end is not None and eff_p_end.year == cycle_year:
                            filing_year = eff_p_end.year
                        elif max_tx_date is not None and max_tx_date.year == cycle_year:
                            filing_year = max_tx_date.year

                        chunk_lrs.append(
                            LogicalReportDTO(
                                logical_report_id=lr_id,
                                source_system=LA_SOURCE_SYSTEM,
                                committee_ns_id=comm_ns_id,
                                report_family=family,
                                agency_report_type_id=f"{fc}:{rt}" if (fc and rt) else (rt or fc or "LA"),
                                agency_report_type_desc=desc,
                                is_fast_notice=is_fast_notice,
                                filing_year=filing_year,
                                period_start=eff_p_start,
                                period_end=eff_p_end,
                            )
                        )

                    rv = ReportVersionDTO(
                        version_id=version_id,
                        logical_report_id=lr_id,
                        source_system=LA_SOURCE_SYSTEM,
                        agency_filing_id=rn,
                        agency_amendment_id="",
                        previous_agency_filing_id=prev_rn,
                        version_status="full_replacement" if prev_rn else "original",
                        amendment_reason=(
                            f"Amended LA Ethics report (supersedes {prev_rn})"
                            if prev_rn
                            else None
                        ),
                        agency_filed_at=filed_dt,
                        tier="verified",
                        is_verified=True,
                        beginning_balance_cents=None,
                        raised_cents=raised_cents,
                        spent_cents=spent_cents,
                        cash_on_hand_cents=None,
                        loans_cents=loans_cents,
                        debts_cents=0,
                        inkind_cents=inkind_cents,
                        unitemized_raised_cents=0,
                        unitemized_spent_cents=0,
                        official_url=official_filing_url(rn),
                        dataset_name="contributions",
                        row_locator=f"la_ethics:{rn}",
                        excluded_schedules=[],
                    )

                    chunk_versions.append(rv)
                    chunk_lines.extend(lines_for_version)

                    if len(chunk_versions) >= chunk_size:
                        emitted_any = True
                        yield ParsedBatch(
                            source_system=LA_SOURCE_SYSTEM,
                            batch_id=batch_id,
                            parser_version=parser_version,
                            mapping_version=mapping_version,
                            source_data_through_at=latest_filed or datetime.now(timezone.utc),
                            committees=chunk_committees,
                            logical_reports=chunk_lrs,
                            versions=chunk_versions,
                            lines=chunk_lines,
                            quarantined_filings=quarantined_filings if not sent_quarantines else {},
                        )
                        sent_quarantines = True
                        chunk_committees = []
                        chunk_lrs = []
                        chunk_versions = []
                        chunk_lines = []

        if chunk_versions or chunk_committees or (quarantined_filings and not sent_quarantines) or not emitted_any:
            yield ParsedBatch(
                source_system=LA_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=latest_filed or datetime.now(timezone.utc),
                committees=chunk_committees,
                logical_reports=chunk_lrs,
                versions=chunk_versions,
                lines=chunk_lines,
                quarantined_filings=quarantined_filings if not sent_quarantines else {},
            )


def parse_la_ethics_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Louisiana Ethics bulk CSV files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_ts: datetime | None = None

    for chunk in iter_la_ethics_parsed_batches(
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
        quarantined.update(chunk.quarantined_filings)
        if chunk.source_data_through_at and (
            latest_ts is None or chunk.source_data_through_at > latest_ts
        ):
            latest_ts = chunk.source_data_through_at

    return ParsedBatch(
        source_system=LA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined,
    )

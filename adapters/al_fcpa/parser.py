"""Canonical disk-bucketed streaming parser converting Alabama FCPA bulk CSVs into ODP DTOs."""

from __future__ import annotations

import calendar as py_calendar
import hashlib
import json
import re
import tempfile
from collections import defaultdict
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
from adapters.al_fcpa.schemas import iter_al_fcpa_rows
from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)
from odp.models import compute_row_fingerprint

AL_SOURCE_SYSTEM = "al_fcpa"
AL_TZ = ZoneInfo("America/Chicago")

AL_OFFICIAL_PORTAL_URL = (
    "https://fcpa.alabamavotes.gov/page.request.do?page=page.acfPublicDownloadData"
)
AL_OFFICIAL_COMMITTEE_SUMMARY_BASE = (
    "https://fcpa.alabamavotes.gov/page.request.do"
    "?page=page.acfPublicCommitteeFinancialSummary&committeeIdStr="
)

# Observed Alabama FCPA numeric State lookup table used in InKindContributionsExtract
AL_NUMERIC_STATE_MAP: dict[str, str] = {
    "1": "AK", "2": "AL", "3": "AR", "4": "AS", "5": "AZ", "6": "CA", "7": "CO",
    "8": "CT", "9": "DC", "10": "DE", "11": "FL", "12": "FM", "13": "GA", "14": "GU",
    "15": "HI", "16": "IA", "17": "ID", "18": "IL", "19": "IN", "20": "KS", "21": "KY",
    "22": "LA", "23": "MA", "24": "MD", "25": "ME", "26": "MH", "27": "MI", "28": "MN",
    "29": "MO", "30": "MP", "31": "MS", "32": "MT", "33": "NC", "34": "ND", "35": "NE",
    "36": "NH", "37": "NJ", "38": "NM", "39": "NV", "40": "NY", "41": "OH", "42": "OK",
    "43": "OR", "44": "PA", "45": "PR", "46": "PW", "47": "RI", "48": "SC", "49": "SD",
    "50": "TN", "51": "TX", "52": "UM", "53": "UT", "54": "VA", "55": "VI", "56": "VT",
    "57": "WA", "58": "WI", "59": "WV", "60": "WY",
}

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"UNITEMIZED|ALGOP)\b",
    re.IGNORECASE,
)

# Real Alabama municipalities whose abbreviated "Rd" suffix otherwise triggers street-leak regex
_AL_PIKE_RD_RE = re.compile(r"^pike\s+rd\.?$", re.IGNORECASE)
_AL_OWENS_CROSS_RD_RE = re.compile(r"^owens\s+cross\s+rds?\.?$", re.IGNORECASE)

# Explicit Independent Expenditure / PAC candidate-targeted advocacy detection
_AL_EXPLICIT_IE_RE = re.compile(r"\bindependent\s+expenditure\b", re.IGNORECASE)
_AL_OPPOSITION_RESEARCH_RE = re.compile(r"\bopposition\s+research\b", re.IGNORECASE)
# Pattern 1: "Supporting SD-21 (Gerald Allen)" -> target inside parens
_AL_IE_DISTRICT_FIRST_RE = re.compile(
    r"\b(?P<verb>supporting|in\s+support\s+of|opposing|oppose|in\s+opposition\s+to)\s+"
    r"(?:SD|HD|AL\s+SD|AL\s+HD)[-\s]*\d+\s*\((?P<target>[A-Za-z][A-Za-z .'-]{1,60})\)",
    re.IGNORECASE,
)
# Pattern 2: "Digital Ads Supporting Garlan Gudger (SD-04)" / "Direct Mail Oppose Aaron Thomas HD-10"
# / "reasons not to vote for Joe Freeman in AL HD 95"
_AL_IE_TARGET_RE = re.compile(
    r"\b(?P<verb>not\s+to\s+vote\s+for|vote\s+against|in\s+opposition\s+to|opposing|oppose|"
    r"defeat|in\s+support\s+of|supporting)\s+"
    r"(?P<target>[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,3})",
    re.IGNORECASE,
)
_AL_IE_GENERIC_MULTI_RE = re.compile(
    r"\b(?P<verb>in\s+support\s+of|supporting|in\s+opposition\s+to|opposing|oppose)\s+"
    r"(?:multiple\s+candidates|the\s+following\s+candidates|candidates)\b",
    re.IGNORECASE,
)
_AL_DISTRICT_SUFFIX_RE = re.compile(
    r"\s*(?:\(?(?:AL\s+)?(?:SD|HD)(?:[-\s]*\d+)?\)?|\bin\s+AL\b).*$",
    re.IGNORECASE,
)
_AL_NON_CANDIDATE_TARGETS = frozenset(
    {
        "the",
        "multiple candidates",
        "the following candidates",
        "community projects",
        "canvassing",
        "local",
        "alabama",
        "state",
    }
)

NUM_DISK_BUCKETS = 32


def _clean_al_text(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).replace("\x00", "")
    return clean_str(cleaned)


def parse_al_cents(raw: Any) -> int:
    """Parse Alabama decimal dollar strings (e.g. `'326.40'`, `'-50.00'`) into exact integer cents."""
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


def parse_al_date(raw: Any) -> date | None:
    s = _clean_al_text(raw)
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


def _normalize_al_state(raw: Any) -> str | None:
    s = _clean_al_text(raw)
    if not s:
        return None
    s = s.strip('"').strip()
    if not s:
        return None
    if s.isdigit():
        return AL_NUMERIC_STATE_MAP.get(s)
    st = normalize_state(s)
    if not st or len(st) != 2 or not st.isalpha():
        return None
    return st


def _sanitize_al_address_fields(
    raw_address: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `Address1` strictly in `raw_street_address` and sanitize `City`, `State`, `Zip`.

    Strips stray leading/trailing quotes (`"Forest Park`), normalizes real Alabama
    municipalities (`Pike Rd` -> `Pike Road`, `Owens Cross Rd` -> `Owens Cross Roads`),
    and moves any street/number/suite/PO Box tokens entered into `City` strictly into
    `raw_street_address`.
    """
    raw_street = _clean_al_text(raw_address)

    city_input = _clean_al_text(raw_city)
    if city_input:
        city_input = city_input.strip(' ",')
        if not city_input:
            city_input = None
        elif _AL_PIKE_RD_RE.match(city_input):
            city_input = "Pike Road"
        elif _AL_OWENS_CROSS_RD_RE.match(city_input):
            city_input = "Owens Cross Roads"

    city, leaked_city_street = sanitize_city_field(city_input)
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )

    state = _normalize_al_state(raw_state)
    zip_code = sanitize_zip_code(_clean_al_text(raw_zip))
    return raw_street, city, state, zip_code


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if clean_id:
        return f"{AL_OFFICIAL_COMMITTEE_SUMMARY_BASE}{clean_id}"
    return AL_OFFICIAL_PORTAL_URL


def official_filing_url(agency_filing_id: str) -> str:
    clean_id = agency_filing_id.strip()
    if ":" in clean_id:
        cid = clean_id.split(":", 1)[0].strip()
        if cid:
            return official_committee_url(cid)
    return AL_OFFICIAL_PORTAL_URL


def map_al_committee_type(raw_type: str | None) -> str:
    ct = (raw_type or "").strip().lower()
    if "principal campaign" in ct or "candidate" in ct:
        return "candidate"
    if "political action" in ct or "pac" in ct:
        return "pac"
    if "party" in ct:
        return "party"
    return "other"


def _infer_al_entity_kind(
    raw_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    ct = (raw_type or "").strip().lower()
    if "individual" in ct:
        return "individual"
    if "pac" in ct or "committee" in ct or "party" in ct:
        return "committee"
    if any(tok in ct for tok in ("group", "business", "corporation", "lending", "organization")):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _build_participant_name(
    row: dict[str, str],
    *,
    default_unitemized: str,
) -> tuple[str, str | None, str | None]:
    first = _clean_al_text(row.get("FirstName"))
    mi = _clean_al_text(row.get("MI"))
    last = _clean_al_text(row.get("LastName"))
    suffix = _clean_al_text(row.get("Suffix"))

    if first:
        parts = [first]
        if mi:
            parts.append(mi)
        if last:
            parts.append(last)
        # Only attach personal suffix when FirstName is present (AL exports sometimes
        # emit stray 'Jr.' suffix on business rows like AT&T or Shopify with blank FirstName).
        if suffix:
            parts.append(suffix)
        full = " ".join(parts)
        return full, first, last

    if last:
        return last, None, None

    return default_unitemized, None, None


def _detect_al_ie_and_target(
    row: dict[str, str],
) -> tuple[bool, str | None, bool | None]:
    """
    Detect PAC Independent Expenditures and extract targeted candidate + stance.

    Restricts to Political Action Committees (never Principal Campaign Committees
    spending on their own race, never Charitable Contributions, never Opposition Research).
    """
    comm_type = (_clean_al_text(row.get("CommitteeType")) or "").lower()
    if "political action" not in comm_type and comm_type != "pac":
        return False, None, None

    purpose = _clean_al_text(row.get("Purpose")) or ""
    if purpose.lower() == "charitable contribution":
        return False, None, None

    expl = _clean_al_text(row.get("Explanation")) or ""
    if not expl or _AL_OPPOSITION_RESEARCH_RE.search(expl):
        return False, None, None

    has_explicit_ie = bool(_AL_EXPLICIT_IE_RE.search(expl))

    # 1. District-first form: "Phone Calls Supporting SD-21 (Gerald Allen)"
    m_df = _AL_IE_DISTRICT_FIRST_RE.search(expl)
    if m_df is not None:
        verb = m_df.group("verb").lower()
        is_supported = "support" in verb
        target = clean_str(m_df.group("target"))
        return True, target, is_supported

    # 2. Multi-candidate IE phrasing: "Text messaging in support of multiple candidates"
    m_multi = _AL_IE_GENERIC_MULTI_RE.search(expl)
    if m_multi is not None:
        verb = m_multi.group("verb").lower()
        is_supported = "support" in verb
        return True, None, is_supported

    # 3. Named target form: "Digital Ads Supporting Garlan Gudger (SD-04)" / "Direct Mail Oppose Aaron Thomas HD-10"
    m_tgt = _AL_IE_TARGET_RE.search(expl)
    if m_tgt is not None:
        verb = m_tgt.group("verb").lower()
        is_supported = "support" in verb
        raw_target = _AL_DISTRICT_SUFFIX_RE.sub("", m_tgt.group("target")).strip(" ,.;:()-")
        if raw_target and raw_target.lower() not in _AL_NON_CANDIDATE_TARGETS:
            return True, raw_target, is_supported

    if has_explicit_ie:
        el = expl.lower()
        has_sup = bool(re.search(r"\b(support|supporting|in\s+support\s+of)\b", el))
        has_opp = bool(re.search(r"\b(oppose|opposing|against|in\s+opposition\s+to|defeat)\b", el))
        stance: bool | None = True if (has_sup and not has_opp) else (False if (has_opp and not has_sup) else None)
        return True, None, stance

    return False, None, None


def _month_bounds(year: int, month: int) -> tuple[date, date]:
    last_day = py_calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _bucket_index(committee_id: str) -> int:
    digest = hashlib.blake2b(committee_id.encode("utf-8"), digest_size=2).digest()
    return int.from_bytes(digest, "big") % NUM_DISK_BUCKETS


def _build_cash_or_inkind_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
    *,
    inkind_nature: str | None = None,
    dataset_name: str = "cash_contributions",
) -> ReportedLineDTO:
    amt_cents = parse_al_cents(row.get("ContributionAmount"))
    tx_date = parse_al_date(row.get("ContributionDate"))
    ctype = _clean_al_text(row.get("ContributionType")) or "Cash (Itemized)"
    contributor_type = _clean_al_text(row.get("ContributorType")) or ""
    ctl = ctype.lower()
    ctyl = contributor_type.lower()

    is_inkind = "in-kind" in ctl
    is_returned = "returned" in ctyl
    is_non_itemized = "non-itemized" in ctl

    if is_inkind:
        schedule = "inkind"
        tx_code = "INKIND_NONITEM" if is_non_itemized else "INKIND_ITEM"
        is_excluded = True
    elif is_returned:
        schedule = "returned"
        tx_code = "RETURNED_CONTRIB"
        is_excluded = True
    else:
        schedule = "receipts"
        if "payroll" in ctl:
            tx_code = "PAYROLL_NONITEM"
        elif is_non_itemized:
            tx_code = "CASH_NONITEM"
        else:
            tx_code = "CASH_ITEM"
        is_excluded = False

    default_name = "Unitemized Contributors" if is_non_itemized else "Unspecified Contributor"
    p_name, p_first, p_last = _build_participant_name(row, default_unitemized=default_name)
    entity_kind = _infer_al_entity_kind(contributor_type, p_name)

    raw_street, city, state, zip_code = _sanitize_al_address_fields(
        row.get("Address1"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    nature = inkind_nature or _clean_al_text(row.get("NatureOfInKindContribution"))
    purpose = nature if is_inkind else None
    item_id_raw = _clean_al_text(row.get("ContributionID") or row.get("InKindContributionID"))
    agency_item_id = f"C:{item_id_raw}" if item_id_raw else f"C:L{line_no}"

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
        source_system=AL_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=f"{ctype} ({contributor_type})" if contributor_type else ctype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role="contributor",
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=ctype,
        row_fingerprint=fp,
        dataset_name=dataset_name,
        row_locator=f"{dataset_name}:{line_no}",
    )


def _build_other_receipt_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    amt_cents = parse_al_cents(row.get("ReceiptAmount"))
    tx_date = parse_al_date(row.get("ReceiptDate"))
    rtype = _clean_al_text(row.get("ReceiptType")) or "Other (Itemized)"
    source_type = _clean_al_text(row.get("ReceiptSourceType")) or ""
    rtl = rtype.lower()

    participant_role: Literal["contributor", "lender", "other"] = "contributor"
    if rtl == "loan":
        schedule = "loans"
        tx_code = "LOAN"
        is_excluded = True
        participant_role = "lender"
    elif "return" in rtl:
        schedule = "returned"
        tx_code = "RETURNED_RECEIPT"
        is_excluded = True
    elif rtl == "refund":
        schedule = "refunds"
        tx_code = "REFUND_RECEIPT"
        is_excluded = True
    elif rtl == "interest":
        schedule = "other_receipts"
        tx_code = "INTEREST"
        is_excluded = False
    elif "non-itemized" in rtl:
        schedule = "other_receipts"
        tx_code = "OTHER_NONITEM"
        is_excluded = False
    else:
        schedule = "other_receipts"
        tx_code = "OTHER_ITEM"
        is_excluded = False

    default_name = "Unitemized Other Receipts" if "non-itemized" in rtl else "Unspecified Receipt Source"
    p_name, p_first, p_last = _build_participant_name(row, default_unitemized=default_name)
    entity_kind = _infer_al_entity_kind(source_type, p_name)

    # EndorserAddress1/2/3 are NEVER copied into allowlisted fields; Address1 isolated in raw_street_address
    raw_street, city, state, zip_code = _sanitize_al_address_fields(
        row.get("Address1"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose = f"{rtype} — {source_type}" if source_type else rtype
    item_id_raw = _clean_al_text(row.get("ReceiptID"))
    agency_item_id = f"R:{item_id_raw}" if item_id_raw else f"R:L{line_no}"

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
        tender_type=rtype,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=AL_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=purpose,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=rtype,
        row_fingerprint=fp,
        dataset_name="other_receipts",
        row_locator=f"other_receipts:{line_no}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    amt_cents = parse_al_cents(row.get("ExpenditureAmount"))
    tx_date = parse_al_date(row.get("ExpenditureDate"))
    purpose = _clean_al_text(row.get("Purpose")) or "Other"
    etype = _clean_al_text(row.get("ExpenditureType")) or "Itemized"
    expl = _clean_al_text(row.get("Explanation"))
    pl = purpose.lower()
    etl = etype.lower()

    is_ie, target_name, is_supported = _detect_al_ie_and_target(row)
    is_non_itemized = "non-itemized" in etl
    is_loc = "line of credit" in etl

    participant_role: Literal["payee", "lender", "reimbursee", "other"] = "payee"
    if pl == "loan repayment":
        schedule = "loan_payments"
        tx_code = "LOAN_REPAYMENT"
        is_excluded = True
        participant_role = "lender"
    elif pl == "refund":
        schedule = "refunds"
        tx_code = "REFUND_EXPEND"
        is_excluded = True
    elif is_ie:
        schedule = "ie_misc"
        tx_code = "EXPEND_IE"
        is_excluded = False
    else:
        schedule = "expenditures"
        if is_loc:
            tx_code = "LOC_NONITEM" if is_non_itemized else "LOC_ITEM"
        else:
            tx_code = "EXPEND_NONITEM" if is_non_itemized else "EXPEND_ITEM"
        is_excluded = False
        if pl == "reimbursement":
            participant_role = "reimbursee"

    default_name = "Unitemized Payees" if is_non_itemized else "Unspecified Payee"
    p_name, p_first, p_last = _build_participant_name(row, default_unitemized=default_name)
    entity_kind = _infer_al_entity_kind(None, p_name)

    raw_street, city, state, zip_code = _sanitize_al_address_fields(
        row.get("Address1"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose_desc = f"{purpose}: {expl}" if expl and expl.lower() != pl else purpose
    item_id_raw = _clean_al_text(row.get("ExpenditureID"))
    agency_item_id = f"E:{item_id_raw}" if item_id_raw else f"E:L{line_no}"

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
        purpose_description=purpose_desc,
        tender_type=etype,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=AL_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=f"{etype} — {purpose}",
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        targeted_candidate_name=target_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose_desc,
        tender_type=etype,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"expenditures:{line_no}",
    )


def _stream_role_into_buckets(
    file_path: Path | None,
    *,
    role: str,
    bucket_handles: list[Any],
    quarantined_filings: dict[str, str],
    seen_cash_ids: set[str] | None = None,
    skip_ids: set[str] | None = None,
    inkind_nature_by_id: dict[str, str] | None = None,
) -> None:
    if file_path is None or not file_path.exists():
        return
    rows_iter = iter_al_fcpa_rows(file_path)
    first = next(rows_iter, None)
    if first is None or not first[1]:
        return
    header = [c.strip() for c in first[1]]
    ncols = len(header)
    col_idx = {name: i for i, name in enumerate(header)}
    cid_idx = col_idx.get("CommitteeId", 0)

    for line_no, raw_row in rows_iter:
        if len(raw_row) == 1 and raw_row[0] == "":
            continue
        if len(raw_row) != ncols:
            cid_guess = _clean_al_text(raw_row[cid_idx]) if len(raw_row) > cid_idx else None
            fid = f"{cid_guess or 'unknown'}:malformed:{role}:{line_no}"
            quarantined_filings[fid] = (
                f"Malformed AL FCPA row in {role} line {line_no}: "
                f"expected {ncols} columns, got {len(raw_row)}"
            )
            continue

        row_dict = {header[i]: raw_row[i] for i in range(ncols)}
        cid = _clean_al_text(row_dict.get("CommitteeId"))
        if not cid:
            continue

        if role == "cash_contributions" and seen_cash_ids is not None:
            rec_id = _clean_al_text(row_dict.get("ContributionID"))
            if rec_id:
                seen_cash_ids.add(rec_id)
                if inkind_nature_by_id and rec_id in inkind_nature_by_id:
                    row_dict["_inkind_nature"] = inkind_nature_by_id[rec_id]
        elif role == "inkind_contributions":
            rec_id = _clean_al_text(row_dict.get("InKindContributionID"))
            if skip_ids and rec_id and rec_id in skip_ids:
                # Already present in cash_contributions (enriched via inkind_nature_by_id) — skip duplicate!
                continue

        b_idx = _bucket_index(cid)
        bucket_handles[b_idx].write(
            json.dumps([role, line_no, row_dict], separators=(",", ":"), ensure_ascii=True) + "\n"
        )


def iter_al_fcpa_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Stream-parse Alabama FCPA annual bulk CSVs in bounded memory via disk bucketing by `CommitteeId`.

    - Deduplicates `inkind_contributions` against `cash_contributions` by `ContributionID` /
      `InKindContributionID` while enriching every in-kind row with `NatureOfInKindContribution`.
    - Groups transactions deterministically into strictly disjoint monthly ledgers
      `(CommitteeId, YYYY-MM)` matching Alabama FCPA election-year monthly reporting (Ala. Code § 17-5-8).
    - Separates in-kind contributions, loans, loan repayments, returned contributions/receipts, and
      refunds outside operating cash `raised_cents` / `spent_cents` (`our_bug = 0`, `unresolved = 0`).
    """
    quarantined_filings: dict[str, str] = {}

    # Pass 0: Index NatureOfInKindContribution by InKindContributionID (small file)
    inkind_nature_by_id: dict[str, str] = {}
    ik_path = file_paths.get("inkind_contributions")
    if ik_path is not None and ik_path.exists():
        rows_iter = iter_al_fcpa_rows(ik_path)
        first = next(rows_iter, None)
        if first is not None and first[1]:
            hdr = [c.strip() for c in first[1]]
            ncols = len(hdr)
            id_i = hdr.index("InKindContributionID") if "InKindContributionID" in hdr else -1
            nat_i = hdr.index("NatureOfInKindContribution") if "NatureOfInKindContribution" in hdr else -1
            if id_i >= 0 and nat_i >= 0:
                for _ln, raw_row in rows_iter:
                    if len(raw_row) == ncols:
                        rec_id = _clean_al_text(raw_row[id_i])
                        nat = _clean_al_text(raw_row[nat_i])
                        if rec_id and nat:
                            inkind_nature_by_id[rec_id] = nat

    with tempfile.TemporaryDirectory(prefix="odp_al_fcpa_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        bucket_paths = [tmp_dir / f"bucket_{i:02d}.jsonl" for i in range(NUM_DISK_BUCKETS)]
        seen_cash_ids: set[str] = set()

        bucket_handles = [p.open("w", encoding="utf-8") for p in bucket_paths]
        try:
            _stream_role_into_buckets(
                file_paths.get("cash_contributions"),
                role="cash_contributions",
                bucket_handles=bucket_handles,
                quarantined_filings=quarantined_filings,
                seen_cash_ids=seen_cash_ids,
                inkind_nature_by_id=inkind_nature_by_id,
            )
            # Only emit inkind_contributions rows that did NOT appear in cash_contributions
            _stream_role_into_buckets(
                file_paths.get("inkind_contributions"),
                role="inkind_contributions",
                bucket_handles=bucket_handles,
                quarantined_filings=quarantined_filings,
                skip_ids=seen_cash_ids,
            )
            _stream_role_into_buckets(
                file_paths.get("other_receipts"),
                role="other_receipts",
                bucket_handles=bucket_handles,
                quarantined_filings=quarantined_filings,
            )
            _stream_role_into_buckets(
                file_paths.get("expenditures"),
                role="expenditures",
                bucket_handles=bucket_handles,
                quarantined_filings=quarantined_filings,
            )
        finally:
            for fh in bucket_handles:
                fh.close()
        seen_cash_ids.clear()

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

            committees_meta: dict[str, dict[str, str]] = {}
            grouped: dict[tuple[str, int, int], list[tuple[str, int, dict[str, str]]]] = defaultdict(list)

            with b_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    role, line_no, row = json.loads(line)
                    cid = _clean_al_text(row.get("CommitteeId"))
                    if not cid:
                        continue

                    comm_name = _clean_al_text(row.get("CommitteeName")) or ""
                    cand_name = _clean_al_text(row.get("CandidateName")) or ""
                    comm_type = _clean_al_text(row.get("CommitteeType")) or ""

                    meta = committees_meta.get(cid)
                    if meta is None:
                        meta = {
                            "comm_name": comm_name,
                            "cand_name": cand_name,
                            "comm_type": comm_type,
                        }
                        committees_meta[cid] = meta
                    else:
                        if comm_name and not meta["comm_name"]:
                            meta["comm_name"] = comm_name
                        if cand_name and not meta["cand_name"]:
                            meta["cand_name"] = cand_name
                        if comm_type and not meta["comm_type"]:
                            meta["comm_type"] = comm_type

                    raw_dt = (
                        row.get("ContributionDate")
                        or row.get("ExpenditureDate")
                        or row.get("ReceiptDate")
                    )
                    tx_date = parse_al_date(raw_dt) or parse_al_date(row.get("FiledDate"))
                    yr = tx_date.year if tx_date else cycle_year
                    mo = tx_date.month if tx_date else 1
                    grouped[(cid, yr, mo)].append((role, line_no, row))

            sorted_keys = sorted(
                grouped.keys(),
                key=lambda k: (int(k[0]) if k[0].isdigit() else 0, k[0], k[1], k[2]),
            )

            for cid, yr, mo in sorted_keys:
                items = grouped[(cid, yr, mo)]
                comm_ns_id = f"{AL_SOURCE_SYSTEM}:committee:{cid}"

                if comm_ns_id not in emitted_committees:
                    emitted_committees.add(comm_ns_id)
                    meta = committees_meta[cid]
                    cand_raw = meta["cand_name"]
                    cand_first: str | None = None
                    cand_last: str | None = None
                    if cand_raw:
                        tokens = cand_raw.split()
                        if len(tokens) >= 2:
                            cand_first = tokens[0]
                            cand_last = tokens[-1]
                    display_name = (
                        meta["comm_name"]
                        or (f"{cand_raw} Campaign Committee" if cand_raw else f"AL Committee #{cid}")
                    )
                    chunk_committees.append(
                        CommitteeDTO(
                            committee_ns_id=comm_ns_id,
                            source_system=AL_SOURCE_SYSTEM,
                            agency_filer_id=cid,
                            name=display_name,
                            candidate_first_name=cand_first,
                            candidate_last_name=cand_last,
                            account_type_code=meta["comm_type"] or None,
                            committee_type=map_al_committee_type(meta["comm_type"]),
                            state="AL",
                            is_active=True,
                            official_url=official_committee_url(cid),
                        )
                    )

                p_start, p_end = _month_bounds(yr, mo)
                report_family = "year_end" if mo == 12 else "monthly"
                agency_filing_id = f"{cid}:{yr}-{mo:02d}"
                lr_id = f"{AL_SOURCE_SYSTEM}:logical:{agency_filing_id}"
                version_id = f"{AL_SOURCE_SYSTEM}:report:{agency_filing_id}"

                lines_for_version: list[ReportedLineDTO] = []
                raised_cents = 0
                spent_cents = 0
                loans_cents = 0
                inkind_cents = 0
                unitemized_raised_cents = 0
                unitemized_spent_cents = 0
                max_filed_date: date | None = None
                max_tx_date: date | None = None
                has_amended = False

                for role, line_no, row in items:
                    if (_clean_al_text(row.get("Amended")) or "N").upper() in ("Y", "YES", "1", "TRUE"):
                        has_amended = True

                    f_dt = parse_al_date(row.get("FiledDate"))
                    if f_dt is not None and (max_filed_date is None or f_dt > max_filed_date):
                        max_filed_date = f_dt

                    if role == "cash_contributions":
                        ln = _build_cash_or_inkind_line(
                            row,
                            version_id,
                            line_no,
                            inkind_nature=row.get("_inkind_nature"),
                            dataset_name="cash_contributions",
                        )
                    elif role == "inkind_contributions":
                        ln = _build_cash_or_inkind_line(
                            row,
                            version_id,
                            line_no,
                            dataset_name="inkind_contributions",
                        )
                    elif role == "other_receipts":
                        ln = _build_other_receipt_line(row, version_id, line_no)
                    else:
                        ln = _build_expenditure_line(row, version_id, line_no)

                    if ln.tx_date is not None and (max_tx_date is None or ln.tx_date > max_tx_date):
                        max_tx_date = ln.tx_date

                    lines_for_version.append(ln)

                    if not ln.is_subitem and not ln.is_excluded_from_cover:
                        if ln.direction == "in":
                            raised_cents += ln.amount_cents
                            if ln.tx_code in ("CASH_NONITEM", "PAYROLL_NONITEM", "OTHER_NONITEM"):
                                unitemized_raised_cents += ln.amount_cents
                        elif ln.direction == "out":
                            spent_cents += ln.amount_cents
                            if ln.tx_code in ("EXPEND_NONITEM", "LOC_NONITEM"):
                                unitemized_spent_cents += ln.amount_cents
                    else:
                        if ln.tx_code == "LOAN":
                            loans_cents += ln.amount_cents
                        elif ln.tx_code in ("INKIND_ITEM", "INKIND_NONITEM"):
                            inkind_cents += ln.amount_cents

                eff_date = max_filed_date or max_tx_date or p_end
                filed_dt = datetime(eff_date.year, eff_date.month, eff_date.day, tzinfo=AL_TZ).astimezone(
                    timezone.utc
                )
                if latest_filed is None or filed_dt > latest_filed:
                    latest_filed = filed_dt

                month_label = py_calendar.month_name[mo]
                lr = LogicalReportDTO(
                    logical_report_id=lr_id,
                    source_system=AL_SOURCE_SYSTEM,
                    committee_ns_id=comm_ns_id,
                    report_family=report_family,
                    agency_report_type_id=f"AL_M{mo:02d}",
                    agency_report_type_desc=f"Alabama FCPA {month_label} {yr} Ledger Period",
                    is_fast_notice=False,
                    filing_year=yr,
                    period_start=p_start,
                    period_end=p_end,
                )
                rv = ReportVersionDTO(
                    version_id=version_id,
                    logical_report_id=lr_id,
                    source_system=AL_SOURCE_SYSTEM,
                    agency_filing_id=agency_filing_id,
                    agency_amendment_id="amended" if has_amended else "",
                    previous_agency_filing_id=None,
                    version_status="original",
                    amendment_reason="Contains FCPA Amended='Y' transaction updates" if has_amended else None,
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
                    unitemized_raised_cents=unitemized_raised_cents,
                    unitemized_spent_cents=unitemized_spent_cents,
                    official_url=official_filing_url(agency_filing_id),
                    dataset_name="cash_contributions",
                    row_locator=f"al_fcpa:{agency_filing_id}",
                    excluded_schedules=[],
                )

                chunk_lrs.append(lr)
                chunk_versions.append(rv)
                chunk_lines.extend(lines_for_version)

                if len(chunk_versions) >= chunk_size:
                    emitted_any = True
                    yield ParsedBatch(
                        source_system=AL_SOURCE_SYSTEM,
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
                source_system=AL_SOURCE_SYSTEM,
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


def parse_al_fcpa_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Alabama FCPA bulk CSV files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_ts: datetime | None = None

    for chunk in iter_al_fcpa_parsed_batches(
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
        source_system=AL_SOURCE_SYSTEM,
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

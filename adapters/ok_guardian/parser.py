"""Canonical parser converting Oklahoma Ethics Commission (The Guardian) bulk CSVs into ODP DTOs."""

from __future__ import annotations

import hashlib
import re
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
from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.ok_guardian.schemas import iter_ok_lenient_csv_rows
from odp.models import compute_row_fingerprint

OK_SOURCE_SYSTEM = "ok_guardian"
OK_TZ = ZoneInfo("America/Chicago")

OK_OFFICIAL_COMMITTEE_SEARCH_URL = (
    "https://guardian.ok.gov/PublicSite/SearchPages/Search.aspx"
    "?SearchTypeCodeHook=4E059E51-A3C3-45F5-A1BC-EA50C2AF9973"
)
OK_OFFICIAL_IE_SEARCH_URL = (
    "https://guardian.ok.gov/PublicSite/SearchPages/Search.aspx"
    "?SearchTypeCodeHook=3FF86095-94E1-4145-A34F-248A7C4B4540"
)
OK_OFFICIAL_FILING_URL = "https://guardian.ok.gov/PublicSite/Reports/Reports.aspx"

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"NON-ITEMIZED|UNITEMIZED|TRIBE|NATION|FOUNDATION|NETWORK|ALLIANCE|INSTITUTE|"
    r"FOR\s+OKLAHOMA|FOR\s+SENATE|FOR\s+HOUSE|FOR\s+GOVERNOR|FOR\s+OKC)\b",
    re.IGNORECASE,
)

_CITY_SAINT_COMMA_RE = re.compile(r"^(ST|FT|MT),([A-Za-z])", re.IGNORECASE)
_OFFSET_DESC_RE = re.compile(r"^\s*offset\s+due\s+to\s+(?:update|delet)", re.IGNORECASE)
_IE_TARGET_OPPOSE_RE = re.compile(
    r"\b(?:in\s+opposition\s+to|opposing|oppose)\s+(?:the\s+candidacy\s+of\s+)?"
    r"(?P<target>[A-Z][A-Za-z.'-]+(?:\s+(?!IN\b|FOR\b|ON\b|TO\b|OF\b|DISTRICT\b|STATE\b|HOUSE\b|SENATE\b)[A-Z][A-Za-z.'-]+){1,3}?)"
    r"(?=\s+(?:IN|FOR|ON|DISTRICT|STATE|HOUSE|SENATE|RUNOFF|PRIMARY|GENERAL)\b|[.,;]|$)",
    re.IGNORECASE,
)
_IE_TARGET_SUPPORT_RE = re.compile(
    r"\b(?:in\s+support\s+of|to\s+support|supporting)\s+(?:the\s+candidacy\s+of\s+)?"
    r"(?!HIS\b|HER\b|THEIR\b|OUR\b)"
    r"(?P<target>[A-Z][A-Za-z.'-]+(?:\s+(?!IN\b|FOR\b|ON\b|TO\b|OF\b|DISTRICT\b|STATE\b|HOUSE\b|SENATE\b)[A-Z][A-Za-z.'-]+){1,3}?)"
    r"(?=\s+(?:IN|FOR|ON|DISTRICT|STATE|HOUSE|SENATE|RUNOFF|PRIMARY|GENERAL)\b|[.,;]|$)",
    re.IGNORECASE,
)
_IE_GAVE_TO_SUPPORT_RE = re.compile(
    r"\bgave\s+to\s+(?P<target>[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,3})\s+to\s+support\b",
    re.IGNORECASE,
)
_SQ_NAME_RE = re.compile(r"\b(SQ\s*\d+|STATE\s+QUESTION\s*\d+)\b", re.IGNORECASE)


def parse_ok_cents(raw: Any) -> int:
    """Parse Oklahoma dollar strings (e.g. `'2500'`, `'-5452.16'`, `'($25.50)'`) into exact integer cents."""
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


def parse_ok_date(raw: Any) -> date | None:
    """Parse Oklahoma Guardian dates (`MM/DD/YYYY`, `YYYY-MM-DD`, `MM/DD/YY`)."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    token = s.split()[0]
    if len(token) >= 10 and token[4:5] == "-" and token[7:8] == "-":
        try:
            return date.fromisoformat(token[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return None


def parse_ok_datetime_utc(d: date | None, *, fallback_year: int = 2026) -> datetime:
    eff = d or date(fallback_year, 1, 1)
    return datetime(eff.year, eff.month, eff.day, tzinfo=OK_TZ).astimezone(timezone.utc)


def _normalize_ok_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    st = normalize_state(s)
    if not st or len(st) != 2 or not st.isalpha():
        return None
    return st


def _join_street(addr1: Any, addr2: Any) -> str | None:
    a1 = clean_str(addr1)
    a2 = clean_str(addr2)
    if a1 in (".", "-"):
        a1 = None
    if a2 in (".", "-"):
        a2 = None
    if a1 and a2:
        return f"{a1}, {a2}"
    return a1 or a2


def _sanitize_ok_address_fields(
    addr1: Any,
    addr2: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `Address 1` and `Address 2` strictly in `raw_street_address` and sanitize
    `City`, `State`, and `Zip` so residential street tokens NEVER enter allowlisted fields.
    """
    raw_street = _join_street(addr1, addr2)

    city_input = clean_str(raw_city)
    if city_input:
        city_input = city_input.strip(" ,")
        if not city_input or city_input in (".", "-"):
            city_input = None
        else:
            city_input = _CITY_SAINT_COMMA_RE.sub(r"\1. \2", city_input)

    city, leaked_city_street = sanitize_city_field(city_input)
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )

    state = _normalize_ok_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)
    if zip_code == "00000":
        zip_code = None
    return raw_street, city, state, zip_code


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if clean_id.startswith("ext:"):
        return OK_OFFICIAL_IE_SEARCH_URL
    if clean_id:
        return f"{OK_OFFICIAL_COMMITTEE_SEARCH_URL}&OrgID={clean_id}"
    return OK_OFFICIAL_COMMITTEE_SEARCH_URL


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    return OK_OFFICIAL_IE_SEARCH_URL if is_misc else OK_OFFICIAL_FILING_URL


def map_ok_committee_type(raw_type: str | None, *, is_external_ie: bool = False, name: str = "") -> str:
    ct = (raw_type or "").strip().lower()
    if "candidate" in ct:
        return "candidate"
    if "party" in ct:
        return "party"
    if "independent expenditure" in ct or is_external_ie:
        return "ie_pac"
    if "political action" in ct or "pac" in ct:
        return "pac"
    if "ballot" in ct or "state question" in ct:
        return "ballot_question"
    if "special function" in ct:
        return "other"
    if "pac" in name.lower():
        return "pac"
    return "other"


def _infer_entity_kind(
    source_type: str | None,
    name: str,
    *,
    has_person_parts: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    st = (source_type or "").strip().lower()
    if "individual" in st or "candidate (self)" in st or "candidate/spouse" in st:
        return "individual"
    if "committee" in st or "political action" in st or "party" in st:
        return "committee"
    if any(tok in st for tok in ("business", "indian tribe", "financial institution", "corp", "llc")):
        return "organization"
    if has_person_parts and not _NON_INDIVIDUAL_PATTERN.search(name):
        return "individual"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _person_or_entity_name(
    row: dict[str, str],
    fallback: str,
) -> tuple[str, str | None, str | None, bool]:
    first = clean_str(row.get("First Name"))
    mid = clean_str(row.get("Middle Name"))
    last = clean_str(row.get("Last Name"))
    suffix = clean_str(row.get("Suffix"))

    if last and last.upper() in ("NON-ITEMIZED CONTRIBUTOR", "NON-ITEMIZED RECIPIENT"):
        return last.title(), None, None, False

    # Guard against OK committee-transfer rows where Last Name already embeds the full label
    # (e.g. `CLINTON, AMANDA - AMANDA FOR OKLAHOMA 2026` alongside `First Name = AMANDA`).
    if last and (" - " in last or _NON_INDIVIDUAL_PATTERN.search(last)):
        return last, None, None, False

    if first or mid or suffix:
        parts = [p for p in (first, mid, last, suffix) if p]
        return " ".join(parts), first, last, True
    if last:
        return last, None, None, False
    return fallback, None, None, False


def _synthesize_external_filer_id(committee_name: str) -> str:
    digest = hashlib.sha256(committee_name.strip().upper().encode("utf-8")).hexdigest()[:12]
    return f"ext:{digest}"


def _extract_ok_ie_target(
    exp_type: str,
    description: str | None,
    committee_name: str | None,
) -> tuple[str | None, bool | None]:
    """Extract explicit targeted candidate/state-question and Support/Oppose flag from OK IE rows."""
    desc = description or ""
    if exp_type == "State Question Communication":
        m_sq = _SQ_NAME_RE.search(desc) or _SQ_NAME_RE.search(committee_name or "")
        target = clean_str(m_sq.group(1).upper()) if m_sq else None
        is_sup: bool | None = None
        blob = f"{committee_name or ''} {desc}".lower()
        has_yes = bool(re.search(r"\b(yes\s+on|support|supporting|in\s+support\s+of)\b", blob))
        has_no = bool(re.search(r"\b(no\s+on|oppose|opposing|in\s+opposition\s+to|against)\b", blob))
        if has_yes and not has_no:
            is_sup = True
        elif has_no and not has_yes:
            is_sup = False
        return target, is_sup

    if not desc:
        return None, None

    m_opp = _IE_TARGET_OPPOSE_RE.search(desc)
    if m_opp:
        return clean_str(m_opp.group("target")), False

    m_gave = _IE_GAVE_TO_SUPPORT_RE.search(desc)
    if m_gave:
        return clean_str(m_gave.group("target")), True

    m_sup = _IE_TARGET_SUPPORT_RE.search(desc)
    if m_sup:
        return clean_str(m_sup.group("target")), True

    dl = desc.lower()
    has_sup = bool(re.search(r"\b(support|supporting|in\s+support\s+of)\b", dl))
    has_opp = bool(re.search(r"\b(oppose|opposing|against|in\s+opposition\s+to)\b", dl))
    if has_sup and not has_opp:
        return None, True
    if has_opp and not has_sup:
        return None, False
    return None, None


def _read_ok_table(
    file_path: Path | None,
    *,
    file_role: str,
    quarantined_filings: dict[str, str],
) -> list[tuple[int, dict[str, str]]]:
    """
    Read an Oklahoma Guardian CSV via lenient quote-aware row parsing.
    Any row whose column count differs from the header is quarantined cleanly via
    `quarantined_filings` rather than crashing or misaligning columns.
    """
    if file_path is None or not file_path.exists():
        return []
    rows_iter = iter_ok_lenient_csv_rows(file_path)
    raw_header = next(rows_iter, None)
    if not raw_header:
        return []
    header = [col.strip() for col in raw_header]
    ncols = len(header)
    col_idx = {name: i for i, name in enumerate(header)}
    org_idx = col_idx.get("Org ID", 1)
    fd_idx = col_idx.get("Filed Date")

    records: list[tuple[int, dict[str, str]]] = []
    for line_no, raw_row in enumerate(rows_iter, start=2):
        if len(raw_row) == 1 and raw_row[0] == "":
            continue
        if len(raw_row) != ncols:
            org_id = clean_str(raw_row[org_idx]) if len(raw_row) > org_idx else None
            filed_raw = (
                clean_str(raw_row[fd_idx])
                if fd_idx is not None and len(raw_row) > fd_idx
                else None
            )
            filed_d = parse_ok_date(filed_raw)
            if org_id and filed_d is not None:
                fid = f"{org_id}:{filed_d.isoformat()}"
            else:
                fid = f"{org_id or 'unknown'}:malformed:{file_role}:{line_no}"
            quarantined_filings[fid] = (
                f"Malformed OK Guardian row in {file_role} line {line_no}: "
                f"expected {ncols} columns, got {len(raw_row)}"
            )
            continue
        records.append((line_no, {header[i]: raw_row[i] for i in range(ncols)}))
    return records


def _build_contribution_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    rec_id = clean_str(row.get("Receipt ID"))
    amt_cents = parse_ok_cents(row.get("Receipt Amount"))
    tx_date = parse_ok_date(row.get("Receipt Date"))
    rtype = clean_str(row.get("Receipt Type")) or "Monetary"
    source_type = clean_str(row.get("Receipt Source Type"))
    rtl = rtype.lower()

    name, first, last, has_person = _person_or_entity_name(row, "Unknown Contributor")
    is_non_itemized = name.lower() == "non-itemized contributor"

    schedule = "receipts"
    tx_code = "CONTRIB"
    direction: Literal["in", "out", "info"] = "in"
    is_excluded = False
    participant_role: Literal["contributor", "lender", "other"] = "contributor"

    if rtl == "loan":
        schedule = "loans"
        tx_code = "LOAN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "loan balance decrease" in rtl:
        schedule = "loans"
        tx_code = "LOAN_FORGIVEN_OFFSET"
        direction = "info"
        is_excluded = True
        participant_role = "lender"
    elif "loan forgiveness" in rtl:
        schedule = "loans"
        tx_code = "LOAN_FORGIVEN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif rtl == "in-kind":
        schedule = "inkind"
        tx_code = "CONTRIB_INKIND"
        direction = "in"
        is_excluded = True
    elif "transfer of assets" in rtl:
        schedule = "inkind"
        tx_code = "ASSET_TRANSFER_IN"
        direction = "in"
        is_excluded = True
    elif rtl == "refund":
        schedule = "receipts"
        tx_code = "CONTRIB_REFUND"
        direction = "in"
        is_excluded = False
    elif rtl.startswith("transfer-in"):
        schedule = "receipts"
        tx_code = "TRANSFER_IN"
        direction = "in"
        is_excluded = False
    elif "other funds" in rtl:
        schedule = "receipts"
        tx_code = "OTHER_RECEIPT"
        direction = "in"
        is_excluded = False
    elif is_non_itemized:
        schedule = "receipts"
        tx_code = "CONTRIB_UNITEM"
        direction = "in"
        is_excluded = False

    ekind: Literal["individual", "committee", "organization", "unknown"] = (
        "unknown"
        if is_non_itemized
        else _infer_entity_kind(source_type, name, has_person_parts=has_person)
    )

    raw_street, city, state, zip_code = _sanitize_ok_address_fields(
        row.get("Address 1"),
        row.get("Address 2"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose = clean_str(row.get("Description"))
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    item_key = f"ok:c:{rec_id}" if rec_id else f"ok:c:row-{line_no}"
    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        participant_name=name,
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
        source_system=OK_SOURCE_SYSTEM,
        agency_item_id=item_key,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=rtype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=ekind,
        participant_name=name,
        participant_first_name=first if has_person else None,
        participant_last_name=last if has_person else None,
        reported_employer=clean_str(row.get("Employer")),
        reported_occupation=clean_str(row.get("Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="contributions",
        row_locator=f"ok_guardian:contrib:{rec_id or line_no}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    exp_id = clean_str(row.get("Expenditure ID"))
    amt_cents = parse_ok_cents(row.get("Expenditure Amount"))
    tx_date = parse_ok_date(row.get("Expenditure Date"))
    etype = clean_str(row.get("Expenditure Type")) or "Expenditure"
    raw_purpose = clean_str(row.get("Purpose"))
    raw_desc = clean_str(row.get("Description"))
    comm_name = clean_str(row.get("Committee Name"))
    etl = etype.lower()
    pl = (raw_purpose or "").lower()

    name, first, last, has_person = _person_or_entity_name(row, "Unknown Payee")
    is_non_itemized = name.lower() == "non-itemized recipient"

    schedule = "expenditures"
    tx_code = "EXPEND"
    direction: Literal["in", "out", "info"] = "out"
    is_excluded = False
    participant_role: Literal[
        "payee", "lender", "reimbursee", "targeted_candidate", "ballot_question"
    ] = "payee"
    targeted_candidate_name: str | None = None
    is_supported: bool | None = None

    if etl == "loan payment" or pl == "loan payment":
        schedule = "loans"
        tx_code = "LOAN_PAYMENT"
        is_excluded = True
        participant_role = "lender"
    elif etl == "in-kind":
        schedule = "inkind"
        tx_code = "EXPEND_INKIND"
        is_excluded = True
    elif "transfer of assets" in etl:
        schedule = "inkind"
        tx_code = "ASSET_TRANSFER_OUT"
        is_excluded = True
    elif etl in (
        "independent expenditure",
        "electioneering communication",
        "state question communication",
    ):
        schedule = "ie_misc"
        if etl == "independent expenditure":
            tx_code = "EXPEND_IE"
        elif etl == "electioneering communication":
            tx_code = "EXPEND_EC"
        else:
            tx_code = "EXPEND_SQC"
        is_excluded = False
        targeted_candidate_name, is_supported = _extract_ok_ie_target(etype, raw_desc, comm_name)
        if etl == "state question communication":
            participant_role = "ballot_question"
        elif targeted_candidate_name:
            participant_role = "targeted_candidate"
        else:
            participant_role = "payee"
    elif etl == "refunded expenditure" or pl == "refunded expenditure":
        schedule = "expenditures"
        tx_code = "EXPEND_REFUND"
    elif etl.startswith("transfer-out"):
        schedule = "expenditures"
        tx_code = "TRANSFER_OUT"
    elif etl.startswith("contribution to"):
        schedule = "expenditures"
        tx_code = "CONTRIB_MADE"
    elif etl == "candidate reimbursement":
        schedule = "expenditures"
        tx_code = "REIMBURSEMENT"
        participant_role = "reimbursee"
    elif etl == "officeholder expense":
        schedule = "expenditures"
        tx_code = "OFFICEHOLDER"
    elif etl == "surplus funds":
        schedule = "expenditures"
        tx_code = "SURPLUS_FUNDS"
    elif is_non_itemized:
        schedule = "expenditures"
        tx_code = "EXPEND_UNITEM"

    ekind: Literal["individual", "committee", "organization", "unknown"] = (
        "unknown"
        if is_non_itemized
        else _infer_entity_kind(None, name, has_person_parts=has_person)
    )

    raw_street, city, state, zip_code = _sanitize_ok_address_fields(
        row.get("Address 1"),
        row.get("Address 2"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose = raw_desc
    if raw_purpose and raw_purpose.lower() not in ("unknown",):
        if purpose and raw_purpose.lower() not in purpose.lower():
            purpose = f"{raw_purpose} — {purpose}"
        elif not purpose:
            purpose = raw_purpose
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    item_key = f"ok:e:{exp_id}" if exp_id else f"ok:e:row-{line_no}"
    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        participant_name=name,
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
        source_system=OK_SOURCE_SYSTEM,
        agency_item_id=item_key,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=etype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=ekind,
        participant_name=name,
        participant_first_name=first if has_person else None,
        participant_last_name=last if has_person else None,
        reported_employer=clean_str(row.get("Employer")),
        reported_occupation=clean_str(row.get("Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=is_supported,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"ok_guardian:expend:{exp_id or line_no}",
    )


def iter_ok_guardian_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse Oklahoma Ethics Commission (The Guardian) contributions and expenditures into
    chunked `ParsedBatch` DTOs grouped deterministically by `(filer_id, filed_day)`.

    Rows with blank `Org ID` (unregistered outside Independent Expenditure / Electioneering /
    State Question spenders and non-Oklahoma PACs) receive a deterministic `ext:<hash>` filer ID
    derived from their official `Committee Name` so no IE spending is dropped.
    """
    quarantined_filings: dict[str, str] = {}

    contrib_rows = _read_ok_table(
        file_paths.get("contributions"),
        file_role="contributions",
        quarantined_filings=quarantined_filings,
    )
    expend_rows = _read_ok_table(
        file_paths.get("expenditures"),
        file_role="expenditures",
        quarantined_filings=quarantined_filings,
    )

    grouped: dict[tuple[str, str], list[tuple[str, int, dict[str, str]]]] = defaultdict(list)
    committees_meta: dict[str, dict[str, Any]] = {}

    def _collect(rows: list[tuple[int, dict[str, str]]], kind: str) -> None:
        for line_no, r in rows:
            org_id = clean_str(r.get("Org ID"))
            comm_name = clean_str(r.get("Committee Name"))
            cand_name = clean_str(r.get("Candidate Name"))
            comm_type = clean_str(r.get("Committee Type")) or ""

            if org_id:
                filer_id = org_id
            elif comm_name or cand_name:
                filer_id = _synthesize_external_filer_id(comm_name or cand_name or "")
            else:
                continue

            filed_d = parse_ok_date(r.get("Filed Date"))
            filed_day = filed_d.isoformat() if filed_d else f"{cycle_year}-01-01"
            grouped[(filer_id, filed_day)].append((kind, line_no, r))

            is_ext_ie = (
                not org_id
                and kind == "expend"
                and (clean_str(r.get("Expenditure Type")) or "").lower()
                in (
                    "independent expenditure",
                    "electioneering communication",
                    "state question communication",
                )
            )
            meta = committees_meta.get(filer_id)
            if meta is None:
                display_name = (
                    comm_name
                    or (f"{cand_name} Candidate Committee" if cand_name else f"OK Committee {filer_id}")
                )
                committees_meta[filer_id] = {
                    "name": display_name,
                    "has_comm_name": bool(comm_name),
                    "comm_type": comm_type,
                    "cand_name": cand_name or "",
                    "is_ext_ie": is_ext_ie,
                }
            else:
                if comm_name and not meta["has_comm_name"]:
                    meta["name"] = comm_name
                    meta["has_comm_name"] = True
                if not meta["comm_type"] and comm_type:
                    meta["comm_type"] = comm_type
                if not meta["cand_name"] and cand_name:
                    meta["cand_name"] = cand_name
                if is_ext_ie:
                    meta["is_ext_ie"] = True

    _collect(contrib_rows, "contrib")
    _collect(expend_rows, "expend")

    # Emit stub entries for any malformed-row quarantine targeting an otherwise empty (Org ID, FiledDate)
    for q_fid in list(quarantined_filings.keys()):
        parts = q_fid.split(":", 1)
        if len(parts) == 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[1]):
            key = (parts[0], parts[1])
            grouped.setdefault(key, [])
            committees_meta.setdefault(
                parts[0],
                {
                    "name": f"OK Committee {parts[0]}",
                    "has_comm_name": False,
                    "comm_type": "",
                    "cand_name": "",
                    "is_ext_ie": False,
                },
            )

    sorted_keys = sorted(grouped.keys())
    if not sorted_keys and not quarantined_filings:
        return

    emitted_committees: set[str] = set()
    chunk_committees: list[CommitteeDTO] = []
    chunk_lrs: list[LogicalReportDTO] = []
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None
    sent_quarantines = False

    for filer_id, filed_day in sorted_keys:
        items = grouped[(filer_id, filed_day)]
        comm_ns_id = f"{OK_SOURCE_SYSTEM}:committee:{filer_id}"
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            meta = committees_meta[filer_id]
            cand_raw: str = meta["cand_name"]
            cand_first = None
            cand_last = None
            if cand_raw:
                tokens = cand_raw.split()
                if len(tokens) >= 2:
                    cand_first = tokens[0]
                    cand_last = tokens[-1]
            chunk_committees.append(
                CommitteeDTO(
                    committee_ns_id=comm_ns_id,
                    source_system=OK_SOURCE_SYSTEM,
                    agency_filer_id=filer_id,
                    name=meta["name"],
                    candidate_first_name=cand_first,
                    candidate_last_name=cand_last,
                    account_type_code=meta["comm_type"] or ("Outside IE Filer" if meta["is_ext_ie"] else None),
                    committee_type=map_ok_committee_type(
                        meta["comm_type"],
                        is_external_ie=bool(meta["is_ext_ie"]),
                        name=meta["name"],
                    ),
                    state="OK",
                    is_active=True,
                    official_url=official_committee_url(filer_id),
                )
            )

        agency_filing_id = f"{filer_id}:{filed_day}"
        lr_id = f"{OK_SOURCE_SYSTEM}:logical:{agency_filing_id}"
        version_id = f"{OK_SOURCE_SYSTEM}:report:{agency_filing_id}"
        filed_d = parse_ok_date(filed_day)
        filed_dt = parse_ok_datetime_utc(filed_d, fallback_year=cycle_year)
        if latest_filed is None or filed_dt > latest_filed:
            latest_filed = filed_dt

        try:
            f_year = int(filed_day[:4])
        except ValueError:
            f_year = cycle_year

        lines_for_version: list[ReportedLineDTO] = []
        seen_item_ids: set[str] = set()
        raised_cents = 0
        spent_cents = 0
        loans_cents = 0
        inkind_cents = 0
        unitemized_raised_cents = 0
        unitemized_spent_cents = 0
        has_amended = False
        all_offset_rows = bool(items)
        all_ie_rows = bool(items)

        for idx, (kind, line_no, row) in enumerate(items):
            amended_flag = (clean_str(row.get("Amended")) or "N").upper() == "Y"
            desc_str = clean_str(row.get("Description")) or ""
            is_offset = bool(_OFFSET_DESC_RE.match(desc_str))
            if amended_flag or is_offset:
                has_amended = True
            if not is_offset:
                all_offset_rows = False

            if kind == "contrib":
                ln = _build_contribution_line(row, version_id, line_no)
            else:
                ln = _build_expenditure_line(row, version_id, line_no)

            if ln.schedule != "ie_misc":
                all_ie_rows = False

            if ln.agency_item_id in seen_item_ids:
                ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
            seen_item_ids.add(ln.agency_item_id)
            lines_for_version.append(ln)

            if not ln.is_subitem and not ln.is_excluded_from_cover:
                if ln.direction == "in":
                    raised_cents += ln.amount_cents
                    if ln.tx_code == "CONTRIB_UNITEM":
                        unitemized_raised_cents += ln.amount_cents
                elif ln.direction == "out":
                    spent_cents += ln.amount_cents
                    if ln.tx_code == "EXPEND_UNITEM":
                        unitemized_spent_cents += ln.amount_cents
            else:
                if ln.tx_code == "LOAN":
                    loans_cents += ln.amount_cents
                elif ln.tx_code == "CONTRIB_INKIND":
                    inkind_cents += ln.amount_cents

        # Do NOT set previous_agency_filing_id across partial FiledDate batches
        v_status: Literal["original", "delta_amendment"] = (
            "delta_amendment" if all_offset_rows else "original"
        )
        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=OK_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family="periodic",
            agency_report_type_id="GUARDIAN_IE" if all_ie_rows else "GUARDIAN",
            agency_report_type_desc=(
                f"OK Guardian IE / Communication Batch ({filed_day})"
                if all_ie_rows
                else f"OK Guardian Filing Batch ({filed_day})"
            ),
            is_fast_notice=False,
            filing_year=f_year,
            period_start=None,
            period_end=None,
        )
        rv = ReportVersionDTO(
            version_id=version_id,
            logical_report_id=lr_id,
            source_system=OK_SOURCE_SYSTEM,
            agency_filing_id=agency_filing_id,
            agency_amendment_id="amended" if has_amended else "",
            previous_agency_filing_id=None,
            version_status=v_status,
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
            official_url=official_filing_url(agency_filing_id, is_misc=all_ie_rows),
            dataset_name="expenditures" if all_ie_rows else "contributions",
            row_locator=f"ok_guardian:{agency_filing_id}",
            excluded_schedules=[],
        )

        chunk_lrs.append(lr)
        chunk_versions.append(rv)
        chunk_lines.extend(lines_for_version)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=OK_SOURCE_SYSTEM,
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

    if chunk_versions or chunk_committees or (quarantined_filings and not sent_quarantines):
        yield ParsedBatch(
            source_system=OK_SOURCE_SYSTEM,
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


def parse_ok_guardian_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Oklahoma Guardian bulk CSV files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_ts: datetime | None = None

    for chunk in iter_ok_guardian_parsed_batches(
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
        source_system=OK_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts or datetime.now(timezone.utc),
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined,
    )

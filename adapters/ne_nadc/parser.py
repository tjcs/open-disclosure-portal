"""Canonical parser converting Nebraska NADC (FirstTuesday) bulk CSVs into ODP DTOs."""

from __future__ import annotations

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
from adapters.ne_nadc.schemas import iter_ne_lenient_csv_rows
from odp.models import compute_row_fingerprint

NE_SOURCE_SYSTEM = "ne_nadc"
NE_TZ = ZoneInfo("America/Chicago")

NE_OFFICIAL_COMMITTEE_BASE = (
    "https://nadc-e.nebraska.gov/PublicSite/SearchPages/OrganizationDetail.aspx"
)
NE_OFFICIAL_FILING_URL = "https://nadc-e.nebraska.gov/PublicSite/Reports/Reports.aspx"

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"UNITEMIZED|FOUNDATION|NETWORK|ALLIANCE|INSTITUTE|FOR\s+NEBRASKA|FOR\s+LEGISLATURE|"
    r"FOR\s+GOVERNOR|FOR\s+REGENT|FOR\s+SENATE)\b",
    re.IGNORECASE,
)

_OFFSET_DESC_RE = re.compile(r"^\s*offset\s+due\s+to\s+(?:update|delet)", re.IGNORECASE)
_UNITEM_NAME_RE = re.compile(r"(\$250\s+OR\s+LESS|<\s*250\.01)", re.IGNORECASE)
_BALLOT_DESC_RE = re.compile(
    r"\b(INITIATIVE|REFERENDUM|CONSTITUTION|BALLOT|AMEND\s+NEBRASKA|BOND|LEVY|PROPOSITION|MEASURE|CHARTER)\b",
    re.IGNORECASE,
)
_CITY_SAINT_COMMA_RE = re.compile(r"^(ST|FT|MT),([A-Za-z])", re.IGNORECASE)


def parse_ne_cents(raw: Any) -> int:
    """Parse Nebraska dollar strings (e.g. `'5000'`, `'-785.39'`, `'($25.50)'`) into exact integer cents."""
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


def parse_ne_date(raw: Any) -> date | None:
    """Parse Nebraska NADC dates (`MM/DD/YYYY`, `YYYY-MM-DD`, `MM/DD/YY`)."""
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


def parse_ne_datetime_utc(d: date | None, *, fallback_year: int = 2026) -> datetime:
    eff = d or date(fallback_year, 1, 1)
    return datetime(eff.year, eff.month, eff.day, tzinfo=NE_TZ).astimezone(timezone.utc)


def _normalize_ne_state(raw: Any) -> str | None:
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


def _sanitize_ne_address_fields(
    addr1: Any,
    addr2: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `Address 1` and `Address 2` strictly in `raw_street_address` and sanitize
    `City`, `State`, and `Zip`. `Principal Place of Business` is deliberately ignored
    and never emitted into allowlisted fields.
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

    state = _normalize_ne_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)
    if zip_code == "00000":
        zip_code = None
    return raw_street, city, state, zip_code


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return (
        f"{NE_OFFICIAL_COMMITTEE_BASE}?OrgID={clean_id}"
        if clean_id
        else NE_OFFICIAL_COMMITTEE_BASE
    )


def official_filing_url(agency_filing_id: str) -> str:
    return NE_OFFICIAL_FILING_URL


def map_ne_committee_type(raw_type: str | None) -> str:
    ct = (raw_type or "").strip().lower()
    if "candidate" in ct:
        return "candidate"
    if "party" in ct:
        return "party"
    if "ballot question" in ct:
        return "ballot_question"
    if "pac-independent" in ct or "independent expenditure" in ct:
        return "ie_pac"
    if "pac" in ct or "separate segregated" in ct:
        return "pac"
    return "other"


def _infer_entity_kind(
    source_type: str | None,
    name: str,
    *,
    has_person_parts: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    st = (source_type or "").strip().lower()
    if "individual" in st or "self (candidate)" in st:
        return "individual"
    if "committee" in st or "pac" in st or "party" in st:
        return "committee"
    if any(tok in st for tok in ("business", "state or federal", "corp", "llc")):
        return "organization"
    if has_person_parts and not _NON_INDIVIDUAL_PATTERN.search(name):
        return "individual"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _ne_participant_name(
    *,
    last_or_entity: str | None,
    first: str | None,
    mid: str | None,
    suffix: str | None,
    fallback: str,
    is_expenditure: bool,
) -> tuple[str, str | None, str | None, bool, bool]:
    """
    Build participant display name and detect Nebraska FirstTuesday `$250 OR LESS` unitemized rows.

    Returns `(display_name, first_name, last_name, has_person_parts, is_unitemized)`.
    """
    combined_check = f"{first or ''} {last_or_entity or ''}"
    if _UNITEM_NAME_RE.search(combined_check):
        if is_expenditure:
            return "Unitemized Payees ($250 or Less)", None, None, False, True
        if "NON-INDIVIDUAL" in combined_check.upper():
            return "Unitemized Non-Individual Contributions ($250 or Less)", None, None, False, True
        return "Unitemized Individual Contributions ($250 or Less)", None, None, False, True

    if last_or_entity and _NON_INDIVIDUAL_PATTERN.search(last_or_entity) and not first:
        return last_or_entity, None, None, False, False

    if first or mid or suffix:
        parts = [p for p in (first, mid, last_or_entity, suffix) if p]
        return " ".join(parts), first, last_or_entity, True, False
    if last_or_entity:
        return last_or_entity, None, None, False, False
    return fallback, None, None, False, False


def _read_ne_table(
    file_path: Path | None,
    *,
    file_role: str,
    quarantined_filings: dict[str, str],
) -> list[tuple[int, dict[str, str]]]:
    """
    Read a Nebraska NADC CSV via lenient quote-aware row parsing.
    Any row whose column count differs from the header is quarantined cleanly via
    `quarantined_filings` rather than crashing or misaligning columns.
    """
    if file_path is None or not file_path.exists():
        return []
    rows_iter = iter_ne_lenient_csv_rows(file_path)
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
            filed_d = parse_ne_date(filed_raw)
            if org_id and filed_d is not None:
                fid = f"{org_id}:{filed_d.isoformat()}"
            else:
                fid = f"{org_id or 'unknown'}:malformed:{file_role}:{line_no}"
            quarantined_filings[fid] = (
                f"Malformed NE NADC row in {file_role} line {line_no}: "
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
    amt_cents = parse_ne_cents(row.get("Receipt Amount"))
    tx_date = parse_ne_date(row.get("Receipt Date"))
    rtype = clean_str(row.get("Receipt Transaction/Contribution Type")) or "Monetary"
    other_type = clean_str(row.get("Other Funds Type"))
    source_type = clean_str(row.get("Contributor or Transaction Source Type"))
    rtl = rtype.lower()
    otl = (other_type or "").lower()

    name, first, last, has_person, is_unitem = _ne_participant_name(
        last_or_entity=clean_str(row.get("Contributor or Source Name (Individual Last Name)")),
        first=clean_str(row.get("First Name")),
        mid=clean_str(row.get("Middle Name")),
        suffix=clean_str(row.get("Suffix")),
        fallback=other_type or f"NE {rtype}",
        is_expenditure=False,
    )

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
    elif "loan forgiveness" in rtl:
        schedule = "loans"
        tx_code = "LOAN_FORGIVEN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "payment received for loan" in rtl:
        schedule = "loans"
        tx_code = "LOAN_REPAYMENT_RCVD"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "debt forgiveness" in rtl:
        schedule = "debts"
        tx_code = "DEBT_FORGIVEN"
        direction = "info"
        is_excluded = True
        participant_role = "lender"
    elif rtl == "pledge":
        schedule = "pledges"
        tx_code = "PLEDGE"
        direction = "info"
        is_excluded = True
    elif "in-kind" in rtl:
        schedule = "inkind"
        tx_code = "CONTRIB_INKIND"
        direction = "in"
        is_excluded = True
    elif "other funds" in rtl:
        if "adjustment to cash" in otl:
            schedule = "adjustments"
            tx_code = "CASH_ADJ_IN"
            direction = "in"
            is_excluded = True
            participant_role = "other"
        elif "investment" in otl:
            schedule = "investments"
            tx_code = "INVESTMENT_IN"
            direction = "in"
            is_excluded = True
            participant_role = "other"
        else:
            schedule = "receipts"
            tx_code = "OTHER_RECEIPT"
            direction = "in"
            is_excluded = False
    elif is_unitem:
        schedule = "receipts"
        tx_code = "CONTRIB_UNITEM"
        direction = "in"
        is_excluded = False
    elif "pledge payment" in rtl:
        schedule = "receipts"
        tx_code = "PLEDGE_PAYMENT"
        direction = "in"
        is_excluded = False

    ekind: Literal["individual", "committee", "organization", "unknown"] = (
        "unknown"
        if is_unitem
        else _infer_entity_kind(source_type, name, has_person_parts=has_person)
    )

    raw_street, city, state, zip_code = _sanitize_ne_address_fields(
        row.get("Address 1"),
        row.get("Address 2"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose_parts = [p for p in (other_type, clean_str(row.get("Description"))) if p]
    purpose = " — ".join(dict.fromkeys(purpose_parts)) if purpose_parts else None
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    item_key = f"ne:c:{rec_id}" if rec_id else f"ne:c:row-{line_no}"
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
        source_system=NE_SOURCE_SYSTEM,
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
        row_locator=f"ne_nadc:contrib:{rec_id or line_no}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    exp_id = clean_str(row.get("Expenditure ID"))
    amt_cents = parse_ne_cents(row.get("Expenditure Amount"))
    tx_date = parse_ne_date(row.get("Expenditure Date"))
    etype = clean_str(row.get("Expenditure Transaction Type")) or "Campaign Expense"
    sub_type = clean_str(row.get("Expenditure Sub Type"))
    payee_type = clean_str(row.get("Payee or Recipient or In-Kind Contributor Type"))
    sup_opp_raw = (clean_str(row.get("Support Or Oppose")) or "").upper()
    target_cand = clean_str(row.get("Candidate Name or Ballot Issue"))
    target_juris = clean_str(row.get("Jurisdiction - Office - District or Ballot Description"))
    etl = etype.lower()
    stl = (sub_type or "").lower()

    name, first, last, has_person, is_unitem = _ne_participant_name(
        last_or_entity=clean_str(row.get("Payee or Recipient or In-Kind Contributor Name")),
        first=clean_str(row.get("First Name")),
        mid=clean_str(row.get("Middle Name")),
        suffix=clean_str(row.get("Suffix")),
        fallback=sub_type if (sub_type and stl not in ("unknown", "other")) else f"NE {etype}",
        is_expenditure=True,
    )

    schedule = "expenditures"
    tx_code = "EXPEND"
    direction: Literal["in", "out", "info"] = "out"
    is_subitem = False
    is_excluded = False
    participant_role: Literal[
        "contributor", "payee", "lender", "targeted_candidate", "ballot_question", "other"
    ] = "payee"
    out_target_name: str | None = None
    out_is_supported: bool | None = None

    has_explicit_ie_target = bool(sup_opp_raw in ("SUPPORT", "OPPOSE") or target_cand)

    if etl == "third party expenditure" or stl == "third party expenditure":
        schedule = "subvendor"
        tx_code = "SUBVENDOR"
        direction = "out"
        is_subitem = True
        is_excluded = True
    elif "ind. expend. contributor source" in etl:
        schedule = "ie_funding"
        tx_code = "IE_SOURCE"
        direction = "info"
        is_subitem = True
        is_excluded = True
        participant_role = "contributor"
    elif etl == "loan payment" or stl == "loan payment":
        schedule = "loans"
        tx_code = "LOAN_PAYMENT"
        direction = "out"
        is_excluded = True
        participant_role = "lender"
    elif etl == "loan made":
        schedule = "loans"
        tx_code = "LOAN_MADE"
        direction = "out"
        is_excluded = True
        participant_role = "lender"
    elif etl == "debt payment" or stl == "debt payment":
        schedule = "debts"
        tx_code = "DEBT_PAYMENT"
        direction = "out"
        is_excluded = True
        participant_role = "lender"
    elif etl == "pledge made":
        schedule = "pledges"
        tx_code = "PLEDGE_MADE"
        direction = "info"
        is_excluded = True
    elif etl == "pledge forgiveness granted":
        schedule = "pledges"
        tx_code = "PLEDGE_FORGIVEN"
        direction = "info"
        is_excluded = True
    elif "in-kind" in etl:
        schedule = "inkind"
        tx_code = "EXPEND_INKIND"
        direction = "out"
        is_excluded = True
    elif etl == "miscellaneous expenses" and "adjustment to cash" in stl:
        schedule = "adjustments"
        tx_code = "CASH_ADJ_OUT"
        direction = "out"
        is_excluded = True
        participant_role = "other"
    elif etl == "miscellaneous expenses" and "investment" in stl:
        schedule = "investments"
        tx_code = "INVESTMENT_OUT"
        direction = "out"
        is_excluded = True
        participant_role = "other"
    elif has_explicit_ie_target:
        schedule = "ie_misc"
        tx_code = "EXPEND_IE"
        direction = "out"
        is_excluded = False
        out_target_name = target_cand
        if sup_opp_raw == "SUPPORT":
            out_is_supported = True
        elif sup_opp_raw == "OPPOSE":
            out_is_supported = False
        is_ballot = bool(
            _BALLOT_DESC_RE.search(f"{target_cand or ''} {target_juris or ''}")
        )
        participant_role = "ballot_question" if is_ballot else "targeted_candidate"
    elif is_unitem:
        schedule = "expenditures"
        tx_code = "EXPEND_UNITEM"
    elif etl in (
        "direct contribution",
        "pledge payment made",
        "disbursement to federal/out of state candidates",
    ):
        schedule = "expenditures"
        tx_code = "CONTRIB_MADE"
    elif etl == "agent expenditure":
        schedule = "expenditures"
        tx_code = "EXPEND_AGENT"
    elif etl == "miscellaneous expenses":
        schedule = "expenditures"
        tx_code = "EXPEND_MISC"

    ekind: Literal["individual", "committee", "organization", "unknown"] = (
        "unknown"
        if is_unitem
        else _infer_entity_kind(payee_type, name, has_person_parts=has_person)
    )

    raw_street, city, state, zip_code = _sanitize_ne_address_fields(
        row.get("Address 1"),
        row.get("Address 2"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    raw_desc = clean_str(row.get("Description"))
    purpose_parts: list[str] = []
    if raw_desc:
        purpose_parts.append(raw_desc)
    elif sub_type and stl not in ("unknown", "other"):
        purpose_parts.append(sub_type)
    if schedule == "ie_misc" and target_juris:
        purpose_parts.append(target_juris)
    purpose = " — ".join(dict.fromkeys(purpose_parts)) if purpose_parts else None
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    item_key = f"ne:e:{exp_id}" if exp_id else f"ne:e:row-{line_no}"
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
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
    )
    return ReportedLineDTO(
        version_id=version_id,
        source_system=NE_SOURCE_SYSTEM,
        agency_item_id=item_key,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=etype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=is_subitem,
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
        targeted_candidate_name=out_target_name,
        is_supported=out_is_supported,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"ne_nadc:expend:{exp_id or line_no}",
    )


def iter_ne_nadc_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse Nebraska NADC (FirstTuesday) contributions and expenditures into chunked
    `ParsedBatch` DTOs grouped deterministically by `(Org ID, filed_day)`.
    """
    quarantined_filings: dict[str, str] = {}

    contrib_rows = _read_ne_table(
        file_paths.get("contributions"),
        file_role="contributions",
        quarantined_filings=quarantined_filings,
    )
    expend_rows = _read_ne_table(
        file_paths.get("expenditures"),
        file_role="expenditures",
        quarantined_filings=quarantined_filings,
    )

    grouped: dict[tuple[str, str], list[tuple[str, int, dict[str, str]]]] = defaultdict(list)
    committees_meta: dict[str, dict[str, str]] = {}

    def _collect(rows: list[tuple[int, dict[str, str]]], kind: str) -> None:
        for line_no, r in rows:
            org_id = clean_str(r.get("Org ID"))
            if not org_id:
                continue
            filed_d = parse_ne_date(r.get("Filed Date"))
            filed_day = filed_d.isoformat() if filed_d else f"{cycle_year}-01-01"
            grouped[(org_id, filed_day)].append((kind, line_no, r))

            meta = committees_meta.get(org_id)
            if meta is None:
                committees_meta[org_id] = {
                    "name": clean_str(r.get("Filer Name")) or f"NE Committee {org_id}",
                    "filer_type": clean_str(r.get("Filer Type")) or "",
                    "cand_name": clean_str(r.get("Candidate Name")) or "",
                }
            else:
                if not meta["filer_type"] and clean_str(r.get("Filer Type")):
                    meta["filer_type"] = clean_str(r.get("Filer Type")) or ""
                if not meta["cand_name"] and clean_str(r.get("Candidate Name")):
                    meta["cand_name"] = clean_str(r.get("Candidate Name")) or ""

    _collect(contrib_rows, "contrib")
    _collect(expend_rows, "expend")

    for q_fid in list(quarantined_filings.keys()):
        parts = q_fid.split(":", 1)
        if len(parts) == 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", parts[1]):
            key = (parts[0], parts[1])
            grouped.setdefault(key, [])
            committees_meta.setdefault(
                parts[0],
                {
                    "name": f"NE Committee {parts[0]}",
                    "filer_type": "",
                    "cand_name": "",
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

    for org_id, filed_day in sorted_keys:
        items = grouped[(org_id, filed_day)]
        comm_ns_id = f"{NE_SOURCE_SYSTEM}:committee:{org_id}"
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            meta = committees_meta[org_id]
            cand_raw = meta["cand_name"]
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
                    source_system=NE_SOURCE_SYSTEM,
                    agency_filer_id=org_id,
                    name=meta["name"],
                    candidate_first_name=cand_first,
                    candidate_last_name=cand_last,
                    account_type_code=meta["filer_type"] or None,
                    committee_type=map_ne_committee_type(meta["filer_type"]),
                    state="NE",
                    is_active=True,
                    official_url=official_committee_url(org_id),
                )
            )

        agency_filing_id = f"{org_id}:{filed_day}"
        lr_id = f"{NE_SOURCE_SYSTEM}:logical:{agency_filing_id}"
        version_id = f"{NE_SOURCE_SYSTEM}:report:{agency_filing_id}"
        filed_d = parse_ne_date(filed_day)
        filed_dt = parse_ne_datetime_utc(filed_d, fallback_year=cycle_year)
        if latest_filed is None or filed_dt > latest_filed:
            latest_filed = filed_dt

        try:
            f_year = int(filed_day[:4])
        except ValueError:
            f_year = cycle_year

        lines_for_version: list[ReportedLineDTO] = []
        seen_item_counts: dict[str, int] = defaultdict(int)
        raised_cents = 0
        spent_cents = 0
        loans_cents = 0
        inkind_cents = 0
        unitemized_raised_cents = 0
        unitemized_spent_cents = 0
        has_amended = False
        all_offset_rows = bool(items)

        for kind, line_no, row in items:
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

            # Multi-candidate IE splits share the same Expenditure ID; assign deterministic suffixes
            base_id = ln.agency_item_id
            seen_item_counts[base_id] += 1
            if seen_item_counts[base_id] > 1:
                ln = ln.model_copy(
                    update={"agency_item_id": f"{base_id}:{seen_item_counts[base_id]}"}
                )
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
            source_system=NE_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family="periodic",
            agency_report_type_id="NADC",
            agency_report_type_desc=f"NE NADC Filing Batch ({filed_day})",
            is_fast_notice=False,
            filing_year=f_year,
            period_start=None,
            period_end=None,
        )
        rv = ReportVersionDTO(
            version_id=version_id,
            logical_report_id=lr_id,
            source_system=NE_SOURCE_SYSTEM,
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
            official_url=official_filing_url(agency_filing_id),
            dataset_name="contributions",
            row_locator=f"ne_nadc:{agency_filing_id}",
            excluded_schedules=[],
        )

        chunk_lrs.append(lr)
        chunk_versions.append(rv)
        chunk_lines.extend(lines_for_version)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=NE_SOURCE_SYSTEM,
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
            source_system=NE_SOURCE_SYSTEM,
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


def parse_ne_nadc_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Nebraska NADC bulk CSV files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_ts: datetime | None = None

    for chunk in iter_ne_nadc_parsed_batches(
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
        source_system=NE_SOURCE_SYSTEM,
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

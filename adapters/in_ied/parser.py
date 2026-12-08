"""Canonical parser converting Indiana Election Division bulk CSVs into ODP DTOs."""

from __future__ import annotations

import calendar as py_calendar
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
from adapters.in_ied.schemas import iter_in_lenient_csv_rows
from odp.models import compute_row_fingerprint

IN_SOURCE_SYSTEM = "in_ied"
IN_TZ = ZoneInfo("America/Indiana/Indianapolis")

IN_OFFICIAL_COMMITTEE_BASE = (
    "https://campaignfinance.in.gov/PublicSite/SearchPages/CommitteeDetail.aspx"
)
IN_OFFICIAL_FILING_URL = (
    "https://campaignfinance.in.gov/PublicSite/Reports/Reports.aspx"
)

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)

# Explicit Independent Expenditure / Electioneering language in Indiana expenditure fields
_EXPLICIT_IE_RE = re.compile(
    r"\b(independent\s+expenditure|electioneering)\b",
    re.IGNORECASE,
)
# Explicit candidate-targeted oppose/support advocacy by non-candidate committees
# (excludes internal "Opposition Research")
_OPPOSE_SUPPORT_TARGET_RE = re.compile(
    r"\b(?P<verb>in\s+opposition\s+to|opposing|oppose|in\s+support\s+of)\s+"
    r"(?P<target>[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){0,3})",
    re.IGNORECASE,
)
_OPPOSITION_RESEARCH_RE = re.compile(r"\bopposition\s+research\b", re.IGNORECASE)
_OMITTED_PLACEHOLDER_RE = re.compile(r"^\*.*omitted.*\*$", re.IGNORECASE)


def parse_in_cents(raw: Any) -> int:
    """Parse Indiana dollar strings (e.g. `'5000.0000'`, `'-1498.0000'`, `'($25.50)'`) into exact integer cents."""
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


def parse_in_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def _normalize_in_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    if s.upper() in ("D.", "D.C.", "D.C"):
        return "DC"
    st = normalize_state(s)
    if not st or len(st) != 2 or not st.isalpha():
        return None
    return st


def _sanitize_in_address_fields(
    raw_address: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `Address` strictly in `raw_street_address` and sanitize `City`, `State`, `Zip`.

    Any street/PO Box/Suite inadvertently entered into `City` is moved into `raw_street_address`
    so residential street tokens NEVER enter `city`, `v_allowlisted_lines`, or `search_tsv`.
    """
    raw_street = clean_str(raw_address)
    if raw_street and _OMITTED_PLACEHOLDER_RE.match(raw_street):
        raw_street = None

    city_input = clean_str(raw_city)
    if city_input:
        if _OMITTED_PLACEHOLDER_RE.match(city_input):
            city_input = None
        else:
            # Strip accidental leading/trailing comma (e.g. `, San Francisco`) before sanitization
            city_input = city_input.strip(" ,")
            if not city_input:
                city_input = None

    city, leaked_city_street = sanitize_city_field(city_input)
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )

    state = _normalize_in_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)
    return raw_street, city, state, zip_code


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return (
        f"{IN_OFFICIAL_COMMITTEE_BASE}?OrgID={clean_id}"
        if clean_id
        else IN_OFFICIAL_COMMITTEE_BASE
    )


def official_filing_url(agency_filing_id: str) -> str:
    return IN_OFFICIAL_FILING_URL


def map_in_committee_type(raw_type: str | None) -> str:
    ct = (raw_type or "").strip().lower()
    if "independent expenditure" in ct:
        return "ie_pac"
    if "regular party" in ct or "party" in ct or "caucus" in ct:
        return "party"
    if "ballot" in ct or "issue" in ct:
        return "ballot_question"
    if "candidate" in ct:
        return "candidate"
    if "political action" in ct or "pac" in ct:
        return "pac"
    return "other"


def _infer_entity_kind(
    raw_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    ct = (raw_type or "").strip().lower()
    if "individual" in ct or "candidate" in ct:
        return "individual"
    if "political action" in ct or "committee" in ct or "party" in ct or "pac" in ct:
        return "committee"
    if any(tok in ct for tok in ("corporation", "labor", "organization", "business", "corp", "llc")):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    last_day = py_calendar.monthrange(year, end_month)[1]
    return date(year, start_month, 1), date(year, end_month, last_day)


def _detect_in_ie_and_target(
    row: dict[str, str],
) -> tuple[bool, str | None, bool | None]:
    """
    Detect explicit Independent Expenditure / Electioneering rows in Indiana expenditures.

    Returns `(is_ie, targeted_candidate_name, is_supported)`.
    """
    comm_type = clean_str(row.get("CommitteeType")) or ""
    ecode = clean_str(row.get("ExpenditureCode")) or ""
    etype = clean_str(row.get("ExpenditureType")) or ""
    desc = clean_str(row.get("Description")) or ""
    purpose = clean_str(row.get("Purpose")) or ""
    cand_name = clean_str(row.get("CandidateName"))

    blob = " ".join(p for p in (ecode, etype, desc, purpose) if p)
    has_explicit_ie = bool(_EXPLICIT_IE_RE.search(blob) or "independent expenditure" in comm_type.lower())

    m_target = None
    if comm_type.lower() != "candidate" and not _OPPOSITION_RESEARCH_RE.search(blob):
        m_target = _OPPOSE_SUPPORT_TARGET_RE.search(purpose) or _OPPOSE_SUPPORT_TARGET_RE.search(desc)

    if not has_explicit_ie and m_target is None:
        return False, None, None

    is_supported: bool | None = None
    extracted_target: str | None = None
    if m_target is not None:
        verb = m_target.group("verb").lower()
        is_supported = "support" in verb
        extracted_target = clean_str(m_target.group("target"))
    else:
        bl = blob.lower()
        has_sup = bool(re.search(r"\b(support|supporting|in\s+support\s+of)\b", bl))
        has_opp = bool(re.search(r"\b(oppose|opposing|against|in\s+opposition\s+to)\b", bl))
        if has_sup and not has_opp:
            is_supported = True
        elif has_opp and not has_sup:
            is_supported = False

    target = extracted_target or (cand_name if comm_type.lower() != "candidate" else None)
    return True, target, is_supported


def _read_in_table(
    file_path: Path | None,
    *,
    file_role: str,
    quarantined_filings: dict[str, str],
) -> list[tuple[int, dict[str, str]]]:
    """
    Read an Indiana IED CSV via lenient quote-aware row parsing.
    Any row whose column count still differs from the header is quarantined cleanly
    via `quarantined_filings` rather than crashing or misaligning columns.
    """
    if file_path is None or not file_path.exists():
        return []
    rows_iter = iter_in_lenient_csv_rows(file_path)
    raw_header = next(rows_iter, None)
    if not raw_header:
        return []
    header = [col.strip() for col in raw_header]
    ncols = len(header)
    col_idx = {name: i for i, name in enumerate(header)}
    fn_idx = col_idx.get("FileNumber", 0)

    records: list[tuple[int, dict[str, str]]] = []
    for line_no, raw_row in enumerate(rows_iter, start=2):
        if len(raw_row) == 1 and raw_row[0] == "":
            continue
        if len(raw_row) != ncols:
            fnum = clean_str(raw_row[fn_idx]) if len(raw_row) > fn_idx else None
            fid = f"{fnum or 'unknown'}:malformed:{file_role}:{line_no}"
            quarantined_filings[fid] = (
                f"Malformed IN IED row in {file_role} line {line_no}: "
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
    amt_cents = parse_in_cents(row.get("Amount"))
    tx_date = parse_in_date(row.get("ContributionDate"))
    ctype = clean_str(row.get("Type")) or "Direct"
    contrib_type = clean_str(row.get("ContributorType"))
    ctl = ctype.lower()

    schedule = "receipts"
    tx_code = "CONTRIB"
    direction: Literal["in", "out", "info"] = "in"
    is_excluded = False
    participant_role: Literal["contributor", "lender", "other"] = "contributor"

    if ctl == "loan" or "loan" in ctl:
        schedule = "loans"
        tx_code = "LOAN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "debt" in ctl:
        schedule = "debts"
        direction = "info"
        is_excluded = True
        if "owed to" in ctl:
            tx_code = "DEBT_RECEIVABLE"
            participant_role = "other"
        else:
            tx_code = "DEBT_OWED"
            participant_role = "lender"
    elif "in-kind" in ctl:
        schedule = "inkind"
        tx_code = "CONTRIB_INKIND"
        direction = "in"
        is_excluded = True
    elif "unitemized" in ctl:
        schedule = "receipts"
        tx_code = "CONTRIB_UNITEM"
        direction = "in"
        is_excluded = False
    elif "interest" in ctl:
        schedule = "receipts"
        tx_code = "INTEREST"
        direction = "in"
        is_excluded = False
    elif "misc" in ctl:
        schedule = "receipts"
        tx_code = "MISC_RECEIPT"
        direction = "in"
        is_excluded = False

    raw_name = clean_str(row.get("Name"))
    if "unitemized" in ctl and not raw_name:
        participant_name = "Unitemized Contributions"
        ekind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    else:
        participant_name = raw_name or f"IN {ctype}"
        ekind = _infer_entity_kind(contrib_type, participant_name)

    raw_street, city, state, zip_code = _sanitize_in_address_fields(
        row.get("Address"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose = clean_str(row.get("Description"))
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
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
        source_system=IN_SOURCE_SYSTEM,
        agency_item_id=f"in:c:{line_no}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=ctype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=ekind,
        participant_name=participant_name,
        reported_occupation=clean_str(row.get("Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="contributions",
        row_locator=f"in_ied:contrib:{line_no}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    line_no: int,
) -> ReportedLineDTO:
    amt_cents = parse_in_cents(row.get("Amount"))
    tx_date = parse_in_date(row.get("Expenditure_Date"))
    ecode = clean_str(row.get("ExpenditureCode")) or ""
    etype = clean_str(row.get("ExpenditureType")) or ecode or "Expenditure"
    etl = etype.lower()
    ecl = ecode.lower()

    is_ie, target_cand, is_supported = _detect_in_ie_and_target(row)

    schedule = "expenditures"
    tx_code = "EXPEND"
    direction: Literal["in", "out", "info"] = "out"
    is_excluded = False
    participant_role: Literal["payee", "targeted_candidate"] = "payee"
    targeted_candidate_name: str | None = None
    out_is_supported: bool | None = None

    if "loan payment" in etl or ecl == "loan payment":
        schedule = "loans"
        tx_code = "LOAN_PAYMENT"
        is_excluded = True
    elif "payment of debt" in etl:
        schedule = "debts"
        tx_code = "DEBT_PAYMENT"
        is_excluded = True
    elif "returned contribution" in etl:
        schedule = "expenditures"
        tx_code = "RETURNED_CONTRIB"
        is_excluded = True
    elif "in-kind" in etl:
        schedule = "inkind"
        tx_code = "EXPEND_INKIND"
        is_excluded = True
    elif is_ie:
        schedule = "ie_misc"
        tx_code = "EXPEND_IE"
        is_excluded = False
        targeted_candidate_name = target_cand
        out_is_supported = is_supported
        participant_role = "targeted_candidate" if target_cand else "payee"
    elif "unitemized" in etl or ecl == "unitemized":
        schedule = "expenditures"
        tx_code = "EXPEND_UNITEM"
        is_excluded = False
    elif etl.startswith("other"):
        schedule = "expenditures"
        tx_code = "EXPEND_OTHER"
        is_excluded = False

    raw_name = clean_str(row.get("Name"))
    if ("unitemized" in etl or ecl == "unitemized") and not raw_name:
        participant_name = "Unitemized Expenditures"
        ekind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    else:
        participant_name = raw_name or f"IN {etype}"
        ekind = _infer_entity_kind(None, participant_name)

    raw_street, city, state, zip_code = _sanitize_in_address_fields(
        row.get("Address"),
        row.get("City"),
        row.get("State"),
        row.get("Zip"),
    )

    purpose_parts = [
        p
        for p in (
            clean_str(row.get("Purpose")),
            clean_str(row.get("Description")),
        )
        if p
    ]
    purpose = " — ".join(dict.fromkeys(purpose_parts)) if purpose_parts else None
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amt_cents,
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
        source_system=IN_SOURCE_SYSTEM,
        agency_item_id=f"in:e:{line_no}",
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
        participant_name=participant_name,
        reported_occupation=clean_str(row.get("Occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=out_is_supported,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"in_ied:expend:{line_no}",
    )


def iter_in_ied_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse Indiana Election Division contributions/expenditures into chunked `ParsedBatch` DTOs.

    Rows are grouped deterministically by `(FileNumber, year, quarter)`. Because Indiana's
    ledger-style bulk exports retain both original (`Amended='0'`) rows and reversing-offset /
    amended (`Amended='1'`) adjustments in the same period without a parent RecordID column,
    keeping all rows inside their `(FileNumber, year, Q)` report ensures reversing entries net
    out cleanly with exact schedule-derived operating totals (`our_bug = 0`).
    """
    quarantined_filings: dict[str, str] = {}

    contrib_rows = _read_in_table(
        file_paths.get("contributions"),
        file_role="contributions",
        quarantined_filings=quarantined_filings,
    )
    expend_rows = _read_in_table(
        file_paths.get("expenditures"),
        file_role="expenditures",
        quarantined_filings=quarantined_filings,
    )

    grouped: dict[tuple[str, int, int], list[tuple[str, int, dict[str, str]]]] = defaultdict(list)
    committees_meta: dict[str, dict[str, str]] = {}

    def _collect(
        rows: list[tuple[int, dict[str, str]]],
        kind: str,
        date_col: str,
    ) -> None:
        for line_no, r in rows:
            fnum = clean_str(r.get("FileNumber"))
            if not fnum:
                continue
            tx_d = parse_in_date(r.get(date_col))
            yr = tx_d.year if tx_d else cycle_year
            q = ((tx_d.month - 1) // 3 + 1) if tx_d else 1
            grouped[(fnum, yr, q)].append((kind, line_no, r))

            meta = committees_meta.get(fnum)
            if meta is None:
                committees_meta[fnum] = {
                    "name": clean_str(r.get("Committee")) or f"IN Committee {fnum}",
                    "comm_type": clean_str(r.get("CommitteeType")) or "",
                    "cand_name": clean_str(r.get("CandidateName")) or "",
                    "office": clean_str(r.get("OfficeSought")) or "",
                }
            else:
                if not meta["cand_name"] and clean_str(r.get("CandidateName")):
                    meta["cand_name"] = clean_str(r.get("CandidateName")) or ""
                if (
                    not meta["office"]
                    and (meta["comm_type"].lower() == "candidate")
                    and clean_str(r.get("OfficeSought"))
                ):
                    meta["office"] = clean_str(r.get("OfficeSought")) or ""

    _collect(contrib_rows, "contrib", "ContributionDate")
    _collect(expend_rows, "expend", "Expenditure_Date")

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

    for fnum, yr, q in sorted_keys:
        items = grouped[(fnum, yr, q)]
        comm_ns_id = f"{IN_SOURCE_SYSTEM}:committee:{fnum}"
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            meta = committees_meta[fnum]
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
                    source_system=IN_SOURCE_SYSTEM,
                    agency_filer_id=fnum,
                    name=meta["name"],
                    candidate_first_name=cand_first,
                    candidate_last_name=cand_last,
                    account_type_code=meta["comm_type"] or None,
                    committee_type=map_in_committee_type(meta["comm_type"]),
                    office_sought=meta["office"] or None,
                    state="IN",
                    is_active=True,
                    official_url=official_committee_url(fnum),
                )
            )

        p_start, p_end = _quarter_bounds(yr, q)
        report_family = "year_end" if q == 4 else "quarterly"
        agency_filing_id = f"{fnum}:{yr}-Q{q}"
        lr_id = f"{IN_SOURCE_SYSTEM}:logical:{agency_filing_id}"
        version_id = f"{IN_SOURCE_SYSTEM}:report:{agency_filing_id}"

        lines_for_version: list[ReportedLineDTO] = []
        raised_cents = 0
        spent_cents = 0
        loans_cents = 0
        debts_cents = 0
        inkind_cents = 0
        unitemized_raised_cents = 0
        unitemized_spent_cents = 0
        max_tx_date: date | None = None
        has_amended = False

        for kind, line_no, row in items:
            if (clean_str(row.get("Amended")) or "0") in ("1", "Y", "YES", "TRUE"):
                has_amended = True

            if kind == "contrib":
                ln = _build_contribution_line(row, version_id, line_no)
            else:
                ln = _build_expenditure_line(row, version_id, line_no)

            if ln.tx_date is not None and (max_tx_date is None or ln.tx_date > max_tx_date):
                max_tx_date = ln.tx_date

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
                elif ln.tx_code == "DEBT_OWED":
                    debts_cents += ln.amount_cents
                elif ln.tx_code == "CONTRIB_INKIND":
                    inkind_cents += ln.amount_cents

        eff_date = max_tx_date or p_end
        filed_dt = datetime(eff_date.year, eff_date.month, eff_date.day, tzinfo=IN_TZ).astimezone(
            timezone.utc
        )
        if latest_filed is None or filed_dt > latest_filed:
            latest_filed = filed_dt

        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=IN_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family=report_family,
            agency_report_type_id=f"IN_Q{q}",
            agency_report_type_desc=f"Indiana {yr} Q{q} Ledger Period",
            is_fast_notice=False,
            filing_year=yr,
            period_start=p_start,
            period_end=p_end,
        )
        rv = ReportVersionDTO(
            version_id=version_id,
            logical_report_id=lr_id,
            source_system=IN_SOURCE_SYSTEM,
            agency_filing_id=agency_filing_id,
            agency_amendment_id="amended" if has_amended else "",
            previous_agency_filing_id=None,
            version_status="original",
            agency_filed_at=filed_dt,
            tier="verified",
            is_verified=True,
            beginning_balance_cents=None,
            raised_cents=raised_cents,
            spent_cents=spent_cents,
            cash_on_hand_cents=None,
            loans_cents=loans_cents,
            debts_cents=debts_cents,
            inkind_cents=inkind_cents,
            unitemized_raised_cents=unitemized_raised_cents,
            unitemized_spent_cents=unitemized_spent_cents,
            official_url=official_filing_url(agency_filing_id),
            dataset_name="contributions",
            row_locator=f"in_ied:{agency_filing_id}",
            excluded_schedules=[],
        )

        chunk_lrs.append(lr)
        chunk_versions.append(rv)
        chunk_lines.extend(lines_for_version)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=IN_SOURCE_SYSTEM,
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
            source_system=IN_SOURCE_SYSTEM,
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


def parse_in_ied_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Indiana Election Division bulk CSV files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_ts: datetime | None = None

    for chunk in iter_in_ied_parsed_batches(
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
        source_system=IN_SOURCE_SYSTEM,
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

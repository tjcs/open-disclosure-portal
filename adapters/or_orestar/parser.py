"""Canonical parser converting Oregon SOS ORESTAR OOXML (.xlsx) exports into ODP DTOs."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.or_orestar.schemas import iter_xlsx_dicts, list_xlsx_files

OR_SOURCE_SYSTEM = "or_orestar"

OR_ACCOUNT_SUMMARY_BASE = "https://secure.sos.state.or.us/orestar/publicAccountSummary.do"
OR_SEARCH_RESULTS_BASE = (
    "https://secure.sos.state.or.us/orestar/gotoPublicTransactionSearchResults.do"
)

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"MISCELLANEOUS|UNITEMIZED|OREGON|LLP|LTD)\b",
    re.IGNORECASE,
)

# Sub Types classified as operating receipts (included in raised_cents)
_OR_CASH_RECEIPT_SUBTYPES = frozenset(
    {
        "cash contribution",
        "interest/investment income",
        "items sold at fair market value",
        "miscellaneous other receipt",
        "refunds and rebates",
        "lost or returned check",
    }
)
_OR_INKIND_RECEIPT_SUBTYPES = frozenset(
    {
        "in-kind contribution",
        "in-kind/forgiven account payable",
        "in-kind/forgiven personal expenditures",
    }
)
# Sub Types classified as operating expenditures (included in spent_cents)
_OR_OPERATING_EXPEND_SUBTYPES = frozenset(
    {
        "cash expenditure",
        "personal expenditure for reimbursement",
        "miscellaneous other disbursement",
        "return or refund of contribution",
        "nonpartisan activity",
    }
)
_OR_SUBVENDOR_SUBTYPES = frozenset(
    {
        "expenditure made by an agent",
    }
)
_OR_LOAN_IN_SUBTYPES = frozenset(
    {
        "loan received (non-exempt)",
        "loan received (exempt)",
    }
)
_OR_LOAN_OUT_SUBTYPES = frozenset(
    {
        "loan payment (non-exempt)",
        "loan payment (exempt)",
        "loan forgiven (non-exempt)",
        "loan forgiven (exempt)",
    }
)
_OR_DEBT_SUBTYPES = frozenset(
    {
        "account payable",
        "account payable rescinded",
    }
)


def parse_or_cents(raw: Any) -> int:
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


def parse_or_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_or_datetime_utc(raw: Any) -> datetime | None:
    d = parse_or_date(raw)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def clean_str(raw: Any) -> str | None:
    if raw is None:
        return None
    s = " ".join(str(raw).split()).strip()
    return s if s else None


def normalize_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    u = s.upper()
    return u[:2] if len(u) >= 2 else u


def join_street_address(addr1: Any, addr2: Any) -> str | None:
    """Combine street lines strictly for isolated raw_street_address storage."""
    a1 = clean_str(addr1)
    a2 = clean_str(addr2)
    if a1 and a2:
        return f"{a1}, {a2}"
    return a1 or a2


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if not clean_id:
        return OR_SEARCH_RESULTS_BASE
    return f"{OR_ACCOUNT_SUMMARY_BASE}?source=R&filerId={clean_id}"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    if ":" in agency_filing_id:
        filer_id, filed_day = agency_filing_id.split(":", 1)
        d = parse_or_date(filed_day)
        if filer_id.strip() and d is not None:
            mmddyyyy = d.strftime("%m/%d/%Y")
            return (
                f"{OR_SEARCH_RESULTS_BASE}?cneSearchButtonName=search"
                f"&cneSearchFilerCommitteeId={filer_id.strip()}"
                f"&cneSearchTranFiledStartDate={mmddyyyy}"
                f"&cneSearchTranFiledEndDate={mmddyyyy}"
            )
    return OR_SEARCH_RESULTS_BASE


def _infer_or_committee_type(name: str, *, has_ie: bool = False) -> str:
    upper = name.upper()
    if has_ie and ("PAC" in upper or "ACTION" in upper or "ALLIANCE" in upper or "ALL" in upper):
        return "ie_pac"
    if any(
        tok in upper
        for tok in (
            "DEMOCRATIC CENTRAL",
            "REPUBLICAN CENTRAL",
            "DEMOCRATIC PARTY",
            "REPUBLICAN PARTY",
            "LIBERTARIAN PARTY",
            "INDEPENDENT PARTY OF OREGON",
        )
    ):
        return "party"
    if any(tok in upper for tok in ("YES ON", "NO ON", "MEASURE ", "INITIATIVE", "RECALL")):
        return "ballot_question"
    if any(
        tok in upper
        for tok in (
            " PAC",
            "PAC ",
            "POLITICAL ACTION",
            "FUND",
            "COALITION",
            "LOCAL #",
            "LOCAL ",
            "ASSOCIATION",
            "COUNCIL",
            "FEDERATION",
        )
    ) or upper.endswith("PAC"):
        return "ie_pac" if has_ie else "pac"
    if any(
        tok in upper
        for tok in (
            "FRIENDS OF",
            "FOR OREGON",
            "FOR GOVERNOR",
            "FOR SENATE",
            "FOR HOUSE",
            "FOR MAYOR",
            "FOR CITY COUNCIL",
            "FOR COUNTY",
            "FOR SHERIFF",
            "FOR COMMISSIONER",
            "FOR CONGRESS",
            "ELECT ",
            "REELECT ",
            "RE-ELECT ",
            "VOTE FOR",
            "VOTE4",
            "COMMITTEE TO ELECT",
            "TEAM ",
        )
    ):
        return "candidate"
    return "ie_pac" if has_ie else "pac"


def _infer_entity_kind(
    book_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    bt = (book_type or "").strip().lower()
    if "individual" in bt or "candidate" in bt:
        return "individual"
    if "committee" in bt or "party" in bt:
        return "committee"
    if any(tok in bt for tok in ("business", "labor", "organization")):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "PARTY", "FUND")):
            return "committee"
        return "organization"
    return "unknown"


def _infer_support_oppose(purp_desc: str | None, purpose_codes: str | None) -> bool | None:
    text = f"{purpose_codes or ''} {purp_desc or ''}".lower()
    has_sup = bool(re.search(r"\b(support|supporting|in\s+support\s+of|yes\s+on)\b", text))
    has_opp = bool(re.search(r"\b(oppose|opposing|against|in\s+opposition\s+to|no\s+on)\b", text))
    if has_sup and not has_opp:
        return True
    if has_opp and not has_sup:
        return False
    return None


def _extract_ie_target(purp_desc: str | None) -> str | None:
    """Extract an explicit candidate/measure target when mentioned in Purp Desc."""
    desc = clean_str(purp_desc)
    if not desc:
        return None
    m = re.search(
        r"\b(?:in\s+support\s+of|supporting|support|in\s+opposition\s+to|opposing|oppose|against)\s+([A-Z][A-Za-z0-9.\-' ]{2,60})",
        desc,
    )
    if m:
        target = m.group(1).strip(" .,:;-")
        if target and len(target) >= 3:
            return target
    return None


def _tran_id_sort_key(row: dict[str, str]) -> tuple[int, str, str]:
    tid = clean_str(row.get("Tran Id")) or ""
    filed = parse_or_date(row.get("Filed Date"))
    filed_iso = filed.isoformat() if filed else ""
    num = int(tid) if tid.isdigit() else 0
    return (num, filed_iso, tid)


def resolve_or_amendment_lineage(
    rows: list[dict[str, str]],
) -> tuple[list[dict[str, str]], set[str]]:
    """
    Deduplicate ORESTAR rows by `Tran Id` and resolve transaction-level amendment lineage
    via `Tran Id`, `Original Id`, and `Tran Status`.

    - Duplicate `Tran Id` entries across chunks collapse to a single canonical row.
    - Any row with `Tran Status` in (`Deleted`, `Expired`) is marked superseded (`AMENDED_SUPERSEDED`).
    - Whenever multiple active rows share the same `Original Id` (e.g., an Original transaction
      in an earlier cached chunk and its Amended replacement in a newer chunk), the highest
      `(Tran Id, Filed Date)` row remains active and all earlier rows are marked superseded.
    """
    by_tran_id: dict[str, dict[str, str]] = {}
    for row in rows:
        tid = clean_str(row.get("Tran Id"))
        if not tid:
            continue
        existing = by_tran_id.get(tid)
        if existing is None or _tran_id_sort_key(row) >= _tran_id_sort_key(existing):
            by_tran_id[tid] = row

    deduped = list(by_tran_id.values())
    superseded_tids: set[str] = set()
    by_orig_id: dict[str, list[dict[str, str]]] = defaultdict(list)

    for row in deduped:
        tid = clean_str(row.get("Tran Id")) or ""
        status_lc = (clean_str(row.get("Tran Status")) or "Original").lower()
        if status_lc in ("deleted", "expired", "void", "voided"):
            superseded_tids.add(tid)
            continue
        orig_id = clean_str(row.get("Original Id")) or tid
        by_orig_id[orig_id].append(row)

    for _orig_id, chain in by_orig_id.items():
        if len(chain) <= 1:
            continue
        winner = max(chain, key=_tran_id_sort_key)
        winner_tid = clean_str(winner.get("Tran Id")) or ""
        for item in chain:
            itid = clean_str(item.get("Tran Id")) or ""
            if itid != winner_tid:
                superseded_tids.add(itid)

    return deduped, superseded_tids


def _build_or_line(
    row: dict[str, str],
    version_id: str,
    *,
    is_superseded: bool,
    ie_tran_ids: set[str],
) -> ReportedLineDTO:
    tid = clean_str(row.get("Tran Id")) or "0"
    orig_id = clean_str(row.get("Original Id")) or tid
    amt_cents = parse_or_cents(row.get("Amount"))
    tx_date = parse_or_date(row.get("Tran Date"))
    sub_type = clean_str(row.get("Sub Type")) or "Transaction"
    sub_lc = sub_type.lower()
    purp_desc = clean_str(row.get("Purp Desc"))
    purpose_codes = clean_str(row.get("Purpose Codes"))
    book_type = clean_str(row.get("Book Type"))

    name = clean_str(row.get("Contributor/Payee")) or "Unknown Participant"
    ekind = _infer_entity_kind(book_type, name)
    other_comm_id = clean_str(row.get("Contributor/Payee Committee ID"))
    participant_ns_comm = (
        f"{OR_SOURCE_SYSTEM}:committee:{other_comm_id}" if other_comm_id else None
    )

    # CRITICAL PRIVACY: isolate Addr Line1 & Addr Line2 strictly in raw_street_address!
    raw_street = join_street_address(row.get("Addr Line1"), row.get("Addr Line2"))
    city = clean_str(row.get("City"))
    state = normalize_state(row.get("State"))
    zip_raw = clean_str(row.get("Zip"))
    zip_code = zip_raw[:10] if zip_raw else None

    if purpose_codes and purp_desc and purpose_codes.lower() not in purp_desc.lower():
        purpose: str | None = f"{purpose_codes} — {purp_desc}"
    else:
        purpose = purp_desc or purpose_codes
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    # Authoritative IE check: Tran Id/Original Id in ORESTAR cneSearchIndependentInd=I export,
    # OR explicit "independent expenditure" marker in Sub Type / Purpose Codes.
    is_ie = (
        not is_superseded
        and (
            tid in ie_tran_ids
            or orig_id in ie_tran_ids
            or "independent expenditure" in sub_lc
            or "independent expenditure" in (purpose_codes or "").lower()
        )
    )

    is_subitem = False
    is_excluded = False
    targeted_name: str | None = None
    is_supported: bool | None = None
    direction: Literal["in", "out", "info"] = "info"
    p_role: Literal[
        "contributor",
        "payee",
        "lender",
        "reimbursee",
        "intermediary",
        "targeted_candidate",
        "ballot_question",
        "filer_bank",
        "other",
    ] = "other"

    if is_superseded:
        is_excluded = True
        tx_code = "AMENDED_SUPERSEDED"
        if sub_lc in _OR_CASH_RECEIPT_SUBTYPES or sub_lc in _OR_INKIND_RECEIPT_SUBTYPES:
            schedule = "receipts"
            direction = "in"
            p_role = "contributor"
        elif sub_lc in _OR_OPERATING_EXPEND_SUBTYPES or sub_lc in _OR_SUBVENDOR_SUBTYPES:
            schedule = "expenditures"
            direction = "out"
            p_role = "payee"
        elif sub_lc in _OR_LOAN_IN_SUBTYPES:
            schedule = "loans"
            direction = "in"
            p_role = "lender"
        elif sub_lc in _OR_LOAN_OUT_SUBTYPES:
            schedule = "loan_payments"
            direction = "out"
            p_role = "lender"
        else:
            schedule = "adjustments"
            direction = "info"
            p_role = "other"
    elif sub_lc in _OR_SUBVENDOR_SUBTYPES:
        schedule = "subvendor"
        tx_code = "SUBVENDOR"
        direction = "out"
        is_subitem = True
        is_excluded = True
        p_role = "payee"
    elif sub_lc in _OR_LOAN_IN_SUBTYPES:
        schedule = "loans"
        tx_code = "LOAN"
        direction = "in"
        is_excluded = True
        p_role = "lender"
    elif sub_lc in _OR_LOAN_OUT_SUBTYPES:
        schedule = "loan_payments"
        tx_code = "LOAN_PAYMENT"
        direction = "out"
        is_excluded = True
        p_role = "lender"
    elif sub_lc in _OR_DEBT_SUBTYPES:
        if sub_lc == "account payable" and is_ie:
            # Unpaid IE Account Payable: surface in v_targeted_ies, track in debts_cents, exclude from cash spent
            schedule = "ie_misc"
            tx_code = "EXPEND_IE_AP"
            direction = "out"
            is_excluded = True
            targeted_name = _extract_ie_target(purp_desc)
            is_supported = _infer_support_oppose(purp_desc, purpose_codes)
            p_role = "targeted_candidate" if targeted_name else "payee"
        elif sub_lc == "account payable":
            schedule = "debts"
            tx_code = "DEBT_AP"
            direction = "out"
            is_excluded = True
            p_role = "payee"
        else:
            schedule = "debts"
            tx_code = "DEBT_RESCINDED"
            direction = "info"
            is_excluded = True
            p_role = "payee"
    elif sub_lc in _OR_INKIND_RECEIPT_SUBTYPES:
        schedule = "inkind"
        tx_code = "CONTRIB_NONMON"
        direction = "in"
        p_role = "contributor"
    elif sub_lc in _OR_CASH_RECEIPT_SUBTYPES:
        schedule = "receipts"
        direction = "in"
        p_role = "contributor"
        if sub_lc == "cash contribution":
            tx_code = (
                "CONTRIB_UNITEM"
                if name.lower().startswith("miscellaneous cash contributions")
                else "CONTRIB"
            )
        else:
            tx_code = "OTHER_RECEIPT"
    elif sub_lc in _OR_OPERATING_EXPEND_SUBTYPES or is_ie:
        direction = "out"
        if is_ie:
            schedule = "ie_misc"
            tx_code = "EXPEND_IE"
            targeted_name = _extract_ie_target(purp_desc)
            is_supported = _infer_support_oppose(purp_desc, purpose_codes)
            p_role = "targeted_candidate" if targeted_name else "payee"
        else:
            schedule = "expenditures"
            p_role = "reimbursee" if "reimbursement" in sub_lc else "payee"
            if "return or refund" in sub_lc:
                tx_code = "EXPEND_REFUND"
            elif name.lower().startswith("miscellaneous cash expenditures"):
                tx_code = "EXPEND_UNITEM"
            else:
                tx_code = "EXPEND"
    else:
        # Pledges, Balance Adjustments, Accounts Receivable, Unexpended Agent Balance, etc.
        schedule = "adjustments"
        tx_code = "BALANCE_ADJ"
        direction = "info"
        is_excluded = True
        p_role = "other"

    return ReportedLineDTO(
        version_id=version_id,
        source_system=OR_SOURCE_SYSTEM,
        agency_item_id=f"or:t:{tid}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=sub_type,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
        participant_role=p_role,
        entity_kind=ekind,
        participant_name=name,
        participant_ns_committee_id=participant_ns_comm,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        reported_employer=clean_str(row.get("Emp Name")),
        reported_occupation=clean_str(row.get("Occptn Txt")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        dataset_name="transactions",
        row_locator=f"or_orestar:tran:{tid}",
    )


def _load_ie_tran_ids(ie_path: Path | None) -> set[str]:
    if ie_path is None or not ie_path.exists():
        return set()
    ids: set[str] = set()
    for xf in list_xlsx_files(ie_path):
        for row in iter_xlsx_dicts(xf):
            tid = clean_str(row.get("Tran Id"))
            if tid:
                ids.add(tid)
            oid = clean_str(row.get("Original Id"))
            if oid:
                ids.add(oid)
    return ids


def _effective_filed_day(row: dict[str, str], cycle_year: int) -> str:
    fd = parse_or_date(row.get("Filed Date"))
    if fd is not None:
        return fd.isoformat()
    td = parse_or_date(row.get("Tran Date"))
    if td is not None:
        return td.isoformat()
    return f"{cycle_year}-01-01"


def build_or_report_bundle(
    filer_id: str,
    filed_day: str,
    rows: list[dict[str, str]],
    *,
    ie_tran_ids: set[str] | None = None,
    superseded_tids: set[str] | None = None,
    cycle_year: int = 2026,
    tier: Literal["fast", "verified"] = "verified",
) -> ParsedReportBundle:
    """Build a single canonical ParsedReportBundle for one Oregon (Filer Id, Filed Date) batch."""
    ie_set = ie_tran_ids or set()
    if superseded_tids is None:
        deduped_rows, sup_set = resolve_or_amendment_lineage(rows)
    else:
        deduped_rows, sup_set = rows, superseded_tids

    filer_name = None
    has_ie = False
    for r in deduped_rows:
        if not filer_name:
            filer_name = clean_str(r.get("Filer"))
        tid = clean_str(r.get("Tran Id")) or ""
        oid = clean_str(r.get("Original Id")) or ""
        if tid in ie_set or oid in ie_set:
            has_ie = True

    display_name = filer_name or f"OR Committee {filer_id}"
    comm_ns_id = f"{OR_SOURCE_SYSTEM}:committee:{filer_id}"
    committee = CommitteeDTO(
        committee_ns_id=comm_ns_id,
        source_system=OR_SOURCE_SYSTEM,
        agency_filer_id=filer_id,
        name=display_name,
        committee_type=_infer_or_committee_type(display_name, has_ie=has_ie),
        state="OR",
        is_active=True,
        official_url=official_committee_url(filer_id),
    )

    agency_filing_id = f"{filer_id}:{filed_day}"
    lr_id = f"{OR_SOURCE_SYSTEM}:logical:{agency_filing_id}"
    version_id = f"{OR_SOURCE_SYSTEM}:report:{agency_filing_id}"
    filed_dt = parse_or_datetime_utc(filed_day) or datetime(cycle_year, 1, 1, tzinfo=timezone.utc)
    try:
        f_year = int(filed_day[:4])
    except ValueError:
        f_year = cycle_year

    lines: list[ReportedLineDTO] = []
    seen_item_ids: set[str] = set()
    raised_cents = 0
    spent_cents = 0
    loans_cents = 0
    debts_cents = 0
    inkind_cents = 0
    unitemized_raised_cents = 0
    unitemized_spent_cents = 0
    all_amended = bool(deduped_rows)

    for idx, row in enumerate(deduped_rows):
        tid = clean_str(row.get("Tran Id")) or str(idx)
        status_lc = (clean_str(row.get("Tran Status")) or "Original").lower()
        if status_lc != "amended":
            all_amended = False
        is_sup = tid in sup_set
        ln = _build_or_line(row, version_id, is_superseded=is_sup, ie_tran_ids=ie_set)
        if ln.agency_item_id in seen_item_ids:
            ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
        seen_item_ids.add(ln.agency_item_id)
        lines.append(ln)

        if not ln.is_subitem and not ln.is_excluded_from_cover:
            if ln.direction == "in":
                raised_cents += ln.amount_cents
                if ln.schedule == "inkind":
                    inkind_cents += ln.amount_cents
                if ln.tx_code == "CONTRIB_UNITEM":
                    unitemized_raised_cents += ln.amount_cents
            elif ln.direction == "out":
                spent_cents += ln.amount_cents
                if ln.tx_code == "EXPEND_UNITEM":
                    unitemized_spent_cents += ln.amount_cents
        elif ln.tx_code == "LOAN":
            loans_cents += ln.amount_cents
        elif ln.tx_code in ("DEBT_AP", "EXPEND_IE_AP"):
            debts_cents += ln.amount_cents

    v_status: Literal["original", "delta_amendment"] = (
        "delta_amendment" if all_amended else "original"
    )
    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=OR_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family="periodic",
        agency_report_type_id="ORESTAR",
        agency_report_type_desc=f"ORESTAR Filing Batch ({filed_day})",
        is_fast_notice=False,
        filing_year=f_year,
        period_start=None,
        period_end=None,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=OR_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id="",
        previous_agency_filing_id=None,
        version_status=v_status,
        agency_filed_at=filed_dt,
        tier=tier,
        is_verified=(tier == "verified"),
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
        dataset_name="transactions",
        row_locator=f"or_orestar:{agency_filing_id}",
        excluded_schedules=[],
    )
    return ParsedReportBundle(
        committee=committee,
        logical_report=lr,
        version=rv,
        lines=lines,
    )


def parse_or_recent_stubs(
    rows: list[dict[str, str]],
    *,
    cycle_year: int = 2026,
) -> tuple[list[RecentFilingStub], dict[str, list[dict[str, str]]]]:
    """Group recent ORESTAR rows by (Filer Id, Filed Date) into Fast Tier stubs + cached row map."""
    deduped, sup_set = resolve_or_amendment_lineage(rows)
    grouped: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    for row in deduped:
        filer_id = clean_str(row.get("Filer Id"))
        if not filer_id:
            continue
        filed_day = _effective_filed_day(row, cycle_year)
        grouped[(filer_id, filed_day)].append(row)

    stubs: list[RecentFilingStub] = []
    rows_by_fid: dict[str, list[dict[str, str]]] = {}

    # Sort newest filed_day first
    for filer_id, filed_day in sorted(grouped.keys(), key=lambda k: (k[1], k[0]), reverse=True):
        group_rows = grouped[(filer_id, filed_day)]
        bundle = build_or_report_bundle(
            filer_id,
            filed_day,
            group_rows,
            superseded_tids=sup_set,
            cycle_year=cycle_year,
            tier="fast",
        )
        fid = bundle.version.agency_filing_id
        rows_by_fid[fid] = group_rows
        stubs.append(
            RecentFilingStub(
                source_system=OR_SOURCE_SYSTEM,
                agency_filing_id=fid,
                agency_amendment_id="",
                agency_filer_id=filer_id,
                committee_ns_id=bundle.committee.committee_ns_id,
                committee_name=bundle.committee.name,
                agency_report_type_id="ORESTAR",
                agency_report_type_desc=bundle.logical_report.agency_report_type_desc,
                report_family="periodic",
                is_fast_notice=False,
                filing_year=bundle.logical_report.filing_year,
                period_start=None,
                period_end=None,
                agency_filed_at=bundle.version.agency_filed_at,
                is_amendment=(bundle.version.version_status == "delta_amendment"),
                previous_agency_filing_id=None,
                raised_cents=bundle.version.raised_cents,
                spent_cents=bundle.version.spent_cents,
                official_url=bundle.version.official_url,
                raw_payload={"filer_id": filer_id, "filed_day": filed_day},
            )
        )
    return stubs, rows_by_fid


def iter_or_orestar_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse all ORESTAR `.xlsx` chunks into chunked ParsedBatch DTOs with global `Tran Id`
    deduplication, `Original Id` amendment lineage, and official IE attribution.
    """
    tx_path = file_paths.get("transactions")
    if tx_path is None or not tx_path.exists():
        return

    ie_tran_ids = _load_ie_tran_ids(file_paths.get("ie_transactions"))

    raw_rows: list[dict[str, str]] = []
    for xf in list_xlsx_files(tx_path):
        for row in iter_xlsx_dicts(xf):
            if clean_str(row.get("Tran Id")):
                raw_rows.append(row)

    if not raw_rows:
        return

    deduped_rows, superseded_tids = resolve_or_amendment_lineage(raw_rows)

    grouped: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    comm_names: dict[str, str] = {}
    comm_has_ie: set[str] = set()

    for row in deduped_rows:
        filer_id = clean_str(row.get("Filer Id"))
        if not filer_id:
            continue
        filed_day = _effective_filed_day(row, cycle_year)
        grouped[(filer_id, filed_day)].append(row)
        if filer_id not in comm_names:
            comm_names[filer_id] = clean_str(row.get("Filer")) or f"OR Committee {filer_id}"
        tid = clean_str(row.get("Tran Id")) or ""
        oid = clean_str(row.get("Original Id")) or ""
        if tid in ie_tran_ids or oid in ie_tran_ids:
            comm_has_ie.add(filer_id)

    sorted_keys = sorted(grouped.keys())
    emitted_committees: set[str] = set()
    chunk_committees: list[CommitteeDTO] = []
    chunk_lrs: list[LogicalReportDTO] = []
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None

    for filer_id, filed_day in sorted_keys:
        bundle = build_or_report_bundle(
            filer_id,
            filed_day,
            grouped[(filer_id, filed_day)],
            ie_tran_ids=ie_tran_ids,
            superseded_tids=superseded_tids,
            cycle_year=cycle_year,
            tier="verified",
        )
        comm_ns_id = bundle.committee.committee_ns_id
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            cname = comm_names[filer_id]
            chunk_committees.append(
                CommitteeDTO(
                    committee_ns_id=comm_ns_id,
                    source_system=OR_SOURCE_SYSTEM,
                    agency_filer_id=filer_id,
                    name=cname,
                    committee_type=_infer_or_committee_type(
                        cname, has_ie=(filer_id in comm_has_ie)
                    ),
                    state="OR",
                    is_active=True,
                    official_url=official_committee_url(filer_id),
                )
            )

        if bundle.version.agency_filed_at and (
            latest_filed is None or bundle.version.agency_filed_at > latest_filed
        ):
            latest_filed = bundle.version.agency_filed_at

        chunk_lrs.append(bundle.logical_report)
        chunk_versions.append(bundle.version)
        chunk_lines.extend(bundle.lines)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=OR_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=latest_filed or datetime.now(timezone.utc),
                committees=chunk_committees,
                logical_reports=chunk_lrs,
                versions=chunk_versions,
                lines=chunk_lines,
            )
            chunk_committees = []
            chunk_lrs = []
            chunk_versions = []
            chunk_lines = []

    if chunk_versions or chunk_committees:
        yield ParsedBatch(
            source_system=OR_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_filed or datetime.now(timezone.utc),
            committees=chunk_committees,
            logical_reports=chunk_lrs,
            versions=chunk_versions,
            lines=chunk_lines,
        )


def parse_or_orestar_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all chunked Oregon ORESTAR batches into a single ParsedBatch."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_or_orestar_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=1000,
    ):
        committees.extend(chunk.committees)
        lrs.extend(chunk.logical_reports)
        versions.extend(chunk.versions)
        lines.extend(chunk.lines)
        if chunk.source_data_through_at and (
            latest_ts is None or chunk.source_data_through_at > latest_ts
        ):
            latest_ts = chunk.source_data_through_at

    return ParsedBatch(
        source_system=OR_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts or datetime.now(timezone.utc),
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

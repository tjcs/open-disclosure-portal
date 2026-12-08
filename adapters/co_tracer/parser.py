"""Canonical parser converting Colorado SOS TRACER bulk CSVs into ODP DTOs."""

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
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.co_tracer.schemas import iter_lenient_csv_rows

CO_SOURCE_SYSTEM = "co_tracer"

CO_OFFICIAL_COMMITTEE_BASE = (
    "https://tracer.sos.colorado.gov/PublicSite/SearchPages/CommitteeDetail.aspx"
)
CO_OFFICIAL_FILING_URL = (
    "https://tracer.sos.colorado.gov/PublicSite/SearchPages/FilingSearch.aspx"
)

_TRUTHY = frozenset({"Y", "YES", "TRUE", "1"})
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)


def parse_co_cents(raw: Any) -> int:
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


def parse_co_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_co_datetime_utc(raw: Any) -> datetime | None:
    d = parse_co_date(raw)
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
    a1 = clean_str(addr1)
    a2 = clean_str(addr2)
    if a1 and a2:
        return f"{a1}, {a2}"
    return a1 or a2


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{CO_OFFICIAL_COMMITTEE_BASE}?OrgID={clean_id}" if clean_id else CO_OFFICIAL_COMMITTEE_BASE


def official_filing_url(agency_filing_id: str) -> str:
    return CO_OFFICIAL_FILING_URL


def map_co_committee_type(raw_type: str | None) -> str:
    ct = (raw_type or "").strip().lower()
    if "independent expenditure" in ct:
        return "ie_pac"
    if "party" in ct:
        return "party"
    if "issue" in ct:
        return "ballot_question"
    if "candidate" in ct:
        return "candidate"
    if "small donor" in ct or "political committee" in ct or "527" in ct or "pac" in ct:
        return "pac"
    return "other"


def _infer_entity_kind(
    contributor_type: str | None,
    name: str,
    *,
    has_person_parts: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    ct = (contributor_type or "").strip().lower()
    if "individual" in ct or "candidate" in ct:
        return "individual"
    if "committee" in ct or "party" in ct or "pac" in ct:
        return "committee"
    if any(tok in ct for tok in ("business", "corp", "llc", "union", "organization", "other")):
        if "other" in ct and has_person_parts and not _NON_INDIVIDUAL_PATTERN.search(name):
            return "individual"
        return "organization"
    if has_person_parts and not _NON_INDIVIDUAL_PATTERN.search(name):
        return "individual"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _person_or_entity_name(row: dict[str, str], fallback: str) -> tuple[str, str | None, str | None, bool]:
    first = clean_str(row.get("FirstName"))
    mi = clean_str(row.get("MI"))
    last = clean_str(row.get("LastName"))
    suffix = clean_str(row.get("Suffix"))
    if first or mi or suffix:
        parts = [p for p in (first, mi, last, suffix) if p]
        return " ".join(parts), first, last, True
    if last:
        return last, None, None, False
    return fallback, None, None, False


def _infer_support_oppose(explanation: str | None, exp_type: str | None) -> bool | None:
    text = f"{exp_type or ''} {explanation or ''}".lower()
    has_sup = bool(re.search(r"\b(support|supporting|in\s+support\s+of)\b", text))
    has_opp = bool(re.search(r"\b(oppose|opposing|against|in\s+opposition\s+to)\b", text))
    if has_sup and not has_opp:
        return True
    if has_opp and not has_sup:
        return False
    return None


def _read_co_table(
    file_path: Path | None,
    *,
    file_role: str,
    quarantined_filings: dict[str, str],
) -> list[dict[str, str]]:
    """
    Read a TRACER CSV via lenient quote-aware row parsing.
    Any row whose column count still differs from the header is quarantined cleanly
    via `quarantined_filings` rather than crashing or misaligning columns.
    """
    if file_path is None or not file_path.exists():
        return []
    rows_iter = iter_lenient_csv_rows(file_path)
    raw_header = next(rows_iter, None)
    if not raw_header:
        return []
    header = [col.strip() for col in raw_header]
    ncols = len(header)
    col_idx = {name: i for i, name in enumerate(header)}
    co_idx = col_idx.get("CO_ID", 0)
    fd_idx = col_idx.get("FiledDate")

    records: list[dict[str, str]] = []
    for line_no, raw_row in enumerate(rows_iter, start=2):
        # Skip trailing blank newline
        if len(raw_row) == 1 and raw_row[0] == "":
            continue
        if len(raw_row) != ncols:
            co_id = clean_str(raw_row[co_idx]) if len(raw_row) > co_idx else None
            filed_raw = (
                clean_str(raw_row[fd_idx])
                if fd_idx is not None and len(raw_row) > fd_idx
                else None
            )
            if co_id and filed_raw and _DATE_RE.match(filed_raw):
                fid = f"{co_id}:{filed_raw[:10]}"
            else:
                fid = f"{co_id or 'unknown'}:malformed:{file_role}:{line_no}"
            quarantined_filings[fid] = (
                f"Malformed CO TRACER row in {file_role} line {line_no}: "
                f"expected {ncols} columns, got {len(raw_row)}"
            )
            continue
        records.append({header[i]: raw_row[i] for i in range(ncols)})
    return records


def _find_superseded_record_ids(
    rows: list[dict[str, str]],
    *,
    amount_fn: Any,
) -> set[str]:
    """
    Identify superseded CO TRACER rows + exact-cancellation reversal pairs without double-counting.

    In live TRACER exports, an amended transaction P (`Amended='Y'`, amount +X) is paired with
    a reversing offset child C (`AmendedRecordID=P.RecordID`, amount -X) and a replacement row
    C2 (`AmendedRecordID=P.RecordID`, amount +Y). Excluding BOTH P and C as `AMENDED_SUPERSEDED`
    preserves exact zero-drift totals while retaining C2.
    For delta adjustments (`P=+450, C=-50`) where no `-P` cancellation exists and no positive
    replacement row exists, both P and C remain active (`+400` net).
    For synthetic full-replacement fixtures (`P=+500, Amended='Y'` and `C=+600, AmendedRecordID=P`
    with no negative reversal), P is marked `AMENDED_SUPERSEDED` and C remains active.
    """
    by_id: dict[str, dict[str, str]] = {}
    by_amended_rec: dict[str, list[dict[str, str]]] = defaultdict(list)

    for r in rows:
        rid = clean_str(r.get("RecordID"))
        if rid:
            by_id[rid] = r
        ar = clean_str(r.get("AmendedRecordID"))
        if ar and ar != "0":
            by_amended_rec[ar].append(r)

    superseded: set[str] = set()
    for ar, children in by_amended_rec.items():
        if ar not in by_id or ar in superseded:
            continue
        parent = by_id[ar]
        if (clean_str(parent.get("Amended")) or "").upper() != "Y":
            continue
        p_amt = amount_fn(parent)

        matched_reversal: str | None = None
        for c in children:
            cid = clean_str(c.get("RecordID"))
            if not cid or cid in superseded:
                continue
            if amount_fn(c) == -p_amt:
                matched_reversal = cid
                break

        if matched_reversal is not None:
            superseded.add(ar)
            superseded.add(matched_reversal)
        elif any(amount_fn(c) > 0 for c in children):
            # Direct replacement without negative reversing offset
            superseded.add(ar)

    return superseded


def _build_contribution_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    is_superseded: bool,
) -> ReportedLineDTO:
    rec_id = clean_str(row.get("RecordID")) or str(idx)
    amt_cents = parse_co_cents(row.get("ContributionAmount"))
    tx_date = parse_co_date(row.get("ContributionDate"))
    ctype = clean_str(row.get("ContributionType")) or "Monetary (Itemized)"
    rtype = clean_str(row.get("ReceiptType"))
    contrib_type = clean_str(row.get("ContributorType"))

    name, first, last, has_person = _person_or_entity_name(row, "Unknown Contributor")
    ekind = _infer_entity_kind(contrib_type, name, has_person_parts=has_person)
    raw_street = join_street_address(row.get("Address1"), row.get("Address2"))
    city = clean_str(row.get("City"))
    state = normalize_state(row.get("State"))
    zip_code = (clean_str(row.get("Zip")) or "")[:10] or None

    ctype_lc = ctype.lower()
    is_inkind = "non-monetary" in ctype_lc or (rtype or "").lower() == "in-kind"
    schedule = "inkind" if is_inkind else "receipts"
    if is_superseded:
        tx_code = "AMENDED_SUPERSEDED"
        is_excluded = True
    elif "returned" in ctype_lc:
        tx_code = "CONTRIB_RETURNED"
        is_excluded = False
    elif "non-itemized" in ctype_lc:
        tx_code = "CONTRIB_NONMON_UNITEM" if is_inkind else "CONTRIB_UNITEM"
        is_excluded = False
    elif is_inkind:
        tx_code = "CONTRIB_NONMON"
        is_excluded = False
    else:
        tx_code = "CONTRIB"
        is_excluded = False

    purpose = clean_str(row.get("Explanation"))
    if "llc contribution" in ctype_lc and not purpose:
        purpose = ctype

    return ReportedLineDTO(
        version_id=version_id,
        source_system=CO_SOURCE_SYSTEM,
        agency_item_id=f"co:c:{rec_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=ctype,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role="contributor",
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
        tender_type=rtype,
        dataset_name="contributions",
        row_locator=f"co_tracer:contrib:{rec_id}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    is_superseded: bool,
) -> ReportedLineDTO:
    rec_id = clean_str(row.get("RecordID")) or str(idx)
    amt_cents = parse_co_cents(row.get("ExpenditureAmount"))
    tx_date = parse_co_date(row.get("ExpenditureDate"))
    exp_type = clean_str(row.get("ExpenditureType")) or "Expenditure"
    disb_type = clean_str(row.get("DisbursementType")) or exp_type
    ptype = clean_str(row.get("PaymentType"))
    comm_type = clean_str(row.get("CommitteeType")) or ""
    el_flag = (clean_str(row.get("Electioneering")) or "").upper() in _TRUTHY

    name, first, last, has_person = _person_or_entity_name(row, "Unknown Payee")
    ekind = _infer_entity_kind(None, name, has_person_parts=has_person)
    raw_street = join_street_address(row.get("Address1"), row.get("Address2"))
    city = clean_str(row.get("City"))
    state = normalize_state(row.get("State"))
    zip_code = (clean_str(row.get("Zip")) or "")[:10] or None

    is_ie = (
        el_flag
        or "independent expenditure" in comm_type.lower()
        or "independent expenditure" in exp_type.lower()
    )
    explanation = clean_str(row.get("Explanation"))
    cand_name = clean_str(row.get("CandidateName"))

    if is_superseded:
        schedule = "expenditures"
        tx_code = "AMENDED_SUPERSEDED"
        is_excluded = True
        targeted_name = None
        is_supported = None
        role: Literal["payee", "targeted_candidate"] = "payee"
    elif is_ie:
        schedule = "ie_misc"
        tx_code = "EXPEND_IE"
        is_excluded = False
        targeted_name = cand_name
        is_supported = _infer_support_oppose(explanation, exp_type)
        role = "targeted_candidate" if cand_name else "payee"
    else:
        schedule = "expenditures"
        if "returned" in disb_type.lower():
            tx_code = "EXPEND_RETURNED"
        elif "non-monetary" in disb_type.lower():
            tx_code = "EXPEND_NONMON"
        else:
            tx_code = "EXPEND"
        is_excluded = False
        targeted_name = None
        is_supported = None
        role = "payee"

    purpose = explanation
    if exp_type and exp_type.lower() not in ("other", "miscellaneous"):
        purpose = f"{exp_type} — {explanation}" if explanation else exp_type
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]

    return ReportedLineDTO(
        version_id=version_id,
        source_system=CO_SOURCE_SYSTEM,
        agency_item_id=f"co:e:{rec_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=disb_type,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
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
        tender_type=ptype,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        dataset_name="expenditures",
        row_locator=f"co_tracer:expend:{rec_id}",
    )


def _build_loan_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    is_superseded: bool,
) -> ReportedLineDTO:
    rec_id = clean_str(row.get("RecordID")) or str(idx)
    loan_type = (clean_str(row.get("Type")) or "O").upper()
    is_payment = loan_type == "P"

    if is_payment:
        amt_cents = parse_co_cents(row.get("PaymentAmount"))
        tx_date = parse_co_date(row.get("PaymentDate")) or parse_co_date(row.get("LoanDate"))
        schedule = "loan_payments"
        tx_code = "AMENDED_SUPERSEDED" if is_superseded else "LOAN_PAYMENT"
        tx_desc = "Loan Payment"
        direction: Literal["in", "out"] = "out"
    else:
        amt_cents = parse_co_cents(row.get("LoanAmount"))
        tx_date = parse_co_date(row.get("LoanDate")) or parse_co_date(row.get("PaymentDate"))
        schedule = "loans"
        tx_code = "AMENDED_SUPERSEDED" if is_superseded else "LOAN"
        tx_desc = "Loan Received"
        direction = "in"

    name = clean_str(row.get("Name")) or "Unknown Lender"
    ekind = _infer_entity_kind(clean_str(row.get("LoanSourceType")), name)
    raw_street = join_street_address(row.get("Address1"), row.get("Address2"))
    city = clean_str(row.get("City"))
    state = normalize_state(row.get("State"))
    zip_code = (clean_str(row.get("Zip")) or "")[:10] or None

    return ReportedLineDTO(
        version_id=version_id,
        source_system=CO_SOURCE_SYSTEM,
        agency_item_id=f"co:l:{rec_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=True,
        participant_role="lender",
        entity_kind=ekind,
        participant_name=name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("Description")),
        dataset_name="loans",
        row_locator=f"co_tracer:loan:{rec_id}",
    )


def iter_co_tracer_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse Colorado TRACER contributions/expenditures/loans into chunked ParsedBatch DTOs.
    """
    quarantined_filings: dict[str, str] = {}

    contrib_rows = _read_co_table(
        file_paths.get("contributions"),
        file_role="contributions",
        quarantined_filings=quarantined_filings,
    )
    expend_rows = _read_co_table(
        file_paths.get("expenditures"),
        file_role="expenditures",
        quarantined_filings=quarantined_filings,
    )
    loan_rows = _read_co_table(
        file_paths.get("loans"),
        file_role="loans",
        quarantined_filings=quarantined_filings,
    )

    sup_contrib = _find_superseded_record_ids(
        contrib_rows, amount_fn=lambda r: parse_co_cents(r.get("ContributionAmount"))
    )
    sup_expend = _find_superseded_record_ids(
        expend_rows, amount_fn=lambda r: parse_co_cents(r.get("ExpenditureAmount"))
    )
    sup_loan = _find_superseded_record_ids(
        loan_rows,
        amount_fn=lambda r: (
            parse_co_cents(r.get("PaymentAmount"))
            if (clean_str(r.get("Type")) or "O").upper() == "P"
            else parse_co_cents(r.get("LoanAmount"))
        ),
    )

    # Group all rows deterministically by (CO_ID, FiledDate[:10])
    # Each entry stores (kind, row_dict, is_superseded)
    grouped: dict[tuple[str, str], list[tuple[str, dict[str, str], bool]]] = defaultdict(list)
    committees_meta: dict[str, dict[str, str]] = {}

    def _collect(
        rows: list[dict[str, str]],
        kind: str,
        sup_set: set[str],
    ) -> None:
        for r in rows:
            co_id = clean_str(r.get("CO_ID"))
            filed_raw = clean_str(r.get("FiledDate"))
            if not co_id:
                continue
            filed_day = (
                filed_raw[:10]
                if filed_raw and _DATE_RE.match(filed_raw)
                else f"{cycle_year}-01-01"
            )
            rid = clean_str(r.get("RecordID")) or ""
            is_sup = rid in sup_set
            grouped[(co_id, filed_day)].append((kind, r, is_sup))

            meta = committees_meta.get(co_id)
            if meta is None:
                committees_meta[co_id] = {
                    "name": clean_str(r.get("CommitteeName")) or f"CO Committee {co_id}",
                    "comm_type": clean_str(r.get("CommitteeType")) or "",
                    "cand_name": clean_str(r.get("CandidateName")) or "",
                    "jurisdiction": clean_str(r.get("Jurisdiction")) or "",
                }
            else:
                if not meta["cand_name"] and clean_str(r.get("CandidateName")):
                    meta["cand_name"] = clean_str(r.get("CandidateName")) or ""
                if not meta["jurisdiction"] and clean_str(r.get("Jurisdiction")):
                    meta["jurisdiction"] = clean_str(r.get("Jurisdiction")) or ""

    _collect(contrib_rows, "contrib", sup_contrib)
    _collect(expend_rows, "expend", sup_expend)
    _collect(loan_rows, "loan", sup_loan)

    # If a malformed row quarantined a (CO_ID, FiledDate[:10]) that has no valid rows, emit a stub version
    # so quarantine_filing() records it cleanly against report_versions & quarantined_items.
    for q_fid in list(quarantined_filings.keys()):
        parts = q_fid.split(":", 1)
        if len(parts) == 2 and _DATE_RE.match(parts[1]):
            key = (parts[0], parts[1][:10])
            grouped.setdefault(key, [])
            committees_meta.setdefault(
                parts[0],
                {
                    "name": f"CO Committee {parts[0]}",
                    "comm_type": "",
                    "cand_name": "",
                    "jurisdiction": "",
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

    for co_id, filed_day in sorted_keys:
        items = grouped[(co_id, filed_day)]
        comm_ns_id = f"{CO_SOURCE_SYSTEM}:committee:{co_id}"
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            meta = committees_meta[co_id]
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
                    source_system=CO_SOURCE_SYSTEM,
                    agency_filer_id=co_id,
                    name=meta["name"],
                    candidate_first_name=cand_first,
                    candidate_last_name=cand_last,
                    account_type_code=meta["comm_type"] or None,
                    committee_type=map_co_committee_type(meta["comm_type"]),
                    district_name=meta["jurisdiction"] or None,
                    state="CO",
                    is_active=True,
                    official_url=official_committee_url(co_id),
                )
            )

        agency_filing_id = f"{co_id}:{filed_day}"
        lr_id = f"{CO_SOURCE_SYSTEM}:logical:{agency_filing_id}"
        version_id = f"{CO_SOURCE_SYSTEM}:report:{agency_filing_id}"
        filed_dt = parse_co_datetime_utc(filed_day) or datetime(
            cycle_year, 1, 1, tzinfo=timezone.utc
        )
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
        all_amendment_y = bool(items)

        for idx, (kind, row, is_sup) in enumerate(items):
            if (clean_str(row.get("Amendment")) or "N").upper() != "Y":
                all_amendment_y = False

            if kind == "contrib":
                ln = _build_contribution_line(row, version_id, idx, is_superseded=is_sup)
            elif kind == "expend":
                ln = _build_expenditure_line(row, version_id, idx, is_superseded=is_sup)
            else:
                ln = _build_loan_line(row, version_id, idx, is_superseded=is_sup)

            if ln.agency_item_id in seen_item_ids:
                ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
            seen_item_ids.add(ln.agency_item_id)
            lines_for_version.append(ln)

            if not ln.is_subitem and not ln.is_excluded_from_cover:
                if ln.direction == "in":
                    raised_cents += ln.amount_cents
                    if ln.schedule == "inkind":
                        inkind_cents += ln.amount_cents
                    if ln.tx_code in ("CONTRIB_UNITEM", "CONTRIB_NONMON_UNITEM"):
                        unitemized_raised_cents += ln.amount_cents
                elif ln.direction == "out":
                    spent_cents += ln.amount_cents
                    if "non-itemized" in (ln.tx_code_desc or "").lower():
                        unitemized_spent_cents += ln.amount_cents
            elif ln.schedule == "loans" and ln.tx_code == "LOAN":
                loans_cents += ln.amount_cents

        # Do NOT set previous_agency_filing_id across partial FiledDate batches
        v_status: Literal["original", "delta_amendment"] = (
            "delta_amendment" if all_amendment_y else "original"
        )
        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=CO_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family="periodic",
            agency_report_type_id="TRACER",
            agency_report_type_desc=f"TRACER Filing Batch ({filed_day})",
            is_fast_notice=False,
            filing_year=f_year,
            period_start=None,
            period_end=None,
        )
        rv = ReportVersionDTO(
            version_id=version_id,
            logical_report_id=lr_id,
            source_system=CO_SOURCE_SYSTEM,
            agency_filing_id=agency_filing_id,
            agency_amendment_id="",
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
            row_locator=f"co_tracer:{agency_filing_id}",
            excluded_schedules=[],
        )

        chunk_lrs.append(lr)
        chunk_versions.append(rv)
        chunk_lines.extend(lines_for_version)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=CO_SOURCE_SYSTEM,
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
            source_system=CO_SOURCE_SYSTEM,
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


def parse_co_tracer_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all chunks into a single ParsedBatch."""
    committees: dict[str, CommitteeDTO] = {}
    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined_filings: dict[str, str] = {}
    latest_dt = datetime.now(timezone.utc)

    for chunk in iter_co_tracer_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=10000,
    ):
        for c in chunk.committees:
            committees[c.committee_ns_id] = c
        for lr in chunk.logical_reports:
            logical_reports[lr.logical_report_id] = lr
        versions.extend(chunk.versions)
        lines.extend(chunk.lines)
        quarantined_filings.update(chunk.quarantined_filings)
        if chunk.source_data_through_at:
            latest_dt = chunk.source_data_through_at

    return ParsedBatch(
        source_system=CO_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined_filings,
    )

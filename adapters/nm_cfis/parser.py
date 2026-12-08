"""Canonical streaming parser converting NM SOS CFIS CSVs into ODP DTOs."""

from __future__ import annotations

import csv
import hashlib
import re
import tempfile
from collections import defaultdict, deque
from collections.abc import Iterator
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)

NM_SOURCE_SYSTEM = "nm_cfis"
NM_PORTAL_URL = "https://login.cfis.sos.state.nm.us/"
NM_TZ = ZoneInfo("America/Denver")
_NM_BUCKET_THRESHOLD_BYTES = 12 * 1024 * 1024

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"CONSULTING|STRATEGIES|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"ANONYMOUS|UNITEMIZED|NEW MEXICO)\b",
    re.IGNORECASE,
)


def clean_str(raw: Any) -> str | None:
    if raw is None:
        return None
    s = " ".join(str(raw).replace("\x00", "").split()).strip()
    return s if s else None


def normalize_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    u = s.upper()
    return u[:2] if len(u) >= 2 else u


def parse_nm_cents(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    s = str(raw).strip().replace(",", "").replace("$", "").strip()
    if not s:
        return 0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    if not s:
        return 0
    try:
        val = int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return -val if neg else val
    except InvalidOperation:
        return 0


def parse_nm_date(raw: Any) -> date | None:
    s = clean_str(raw)
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y",
        "%b %d %Y %I:%M%p",
        "%b %d %Y %I:%M %p",
        "%b %d %Y",
        "%Y-%m-%d",
    ):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_nm_datetime_utc(raw: Any) -> datetime | None:
    s = clean_str(raw)
    if not s:
        return None
    for fmt in (
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%m/%d/%Y",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=NM_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def official_committee_url(agency_filer_id: str) -> str:
    return NM_PORTAL_URL


def official_filing_url(agency_filing_id: str) -> str:
    return NM_PORTAL_URL


def parse_lenient_csv_line(line: str, expected_cols: int) -> list[str]:
    """
    Parse one physical CSV line, falling back to a lenient quote-aware state machine when an
    agency export contains an unclosed or unescaped interior double quote (observed in EXP_2026.csv).
    """
    row = next(csv.reader([line]), [])
    if len(row) == expected_cols:
        return row

    fields: list[str] = []
    n = len(line)
    i = 0
    while i <= n:
        if i == n:
            fields.append("")
            break
        if line[i] == '"':
            j = i + 1
            buf: list[str] = []
            closed = False
            saw_interior_quote = False
            while j < n:
                ch = line[j]
                if ch == '"':
                    if j + 1 < n and line[j + 1] == '"':
                        if saw_interior_quote and (j + 2 == n or line[j + 2] == ","):
                            buf.append('"')
                            closed = True
                            j += 2
                            break
                        buf.append('"')
                        j += 2
                        continue
                    if j + 1 == n or line[j + 1] == ",":
                        closed = True
                        j += 1
                        break
                    saw_interior_quote = True
                    buf.append(ch)
                    j += 1
                else:
                    buf.append(ch)
                    j += 1
            if closed:
                fields.append("".join(buf))
                if j == n:
                    break
                i = j + 1
                continue
        j = line.find(",", i)
        if j == -1:
            fields.append(line[i:])
            break
        fields.append(line[i:j])
        i = j + 1
    return fields


def _ends_in_open_quote(text: str) -> bool:
    """Return True if `text` ends inside an unclosed quoted CSV field."""
    in_quotes = False
    at_field_start = True
    saw_interior_quote = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if at_field_start:
            if ch == '"':
                in_quotes = True
                at_field_start = False
                saw_interior_quote = False
            elif ch == ",":
                at_field_start = True
            else:
                in_quotes = False
                at_field_start = False
            i += 1
        elif in_quotes:
            if ch == '"':
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt == '"':
                    nxt2 = text[i + 2] if i + 2 < n else ""
                    if saw_interior_quote and nxt2 in (",", "\r", "\n"):
                        in_quotes = False
                        i += 2
                    else:
                        i += 2
                elif nxt in (",", "\r", "\n", ""):
                    in_quotes = False
                    i += 1
                else:
                    saw_interior_quote = True
                    i += 1
            else:
                i += 1
        else:
            if ch == ",":
                at_field_start = True
            i += 1
    return in_quotes


def _iter_lenient_csv_records(
    fh: Any,
    expected_cols: int,
) -> Iterator[tuple[int, list[str]]]:
    """
    Stream `(start_lineno, parsed_fields)` for each logical CSV record in `fh`.

    Joins physical lines when a quoted field contains embedded newlines before running
    lenient quote parsing (matching `co_tracer`), while immediately accepting single-line
    unclosed-quote exports that already yield `expected_cols` fields and pushing back
    lines if a truncated unclosed-quote record collides with subsequent rows.
    """
    raw_iter = enumerate(fh, start=2)
    pending: deque[tuple[int, str]] = deque()

    def _next_physical() -> tuple[int, str] | None:
        if pending:
            return pending.popleft()
        for lno, raw in raw_iter:
            return (lno, raw.rstrip("\r\n"))
        return None

    while True:
        item = _next_physical()
        if item is None:
            break
        start_lineno, line = item
        if not line.strip():
            continue

        row = parse_lenient_csv_line(line, expected_cols)
        if len(row) == expected_cols:
            yield start_lineno, row
            continue

        if len(row) < expected_cols and _ends_in_open_quote(line):
            buf_items: list[tuple[int, str]] = [(start_lineno, line)]
            joined = line
            resolved_row: list[str] | None = None
            max_cont = 50
            while len(buf_items) < max_cont:
                nxt = _next_physical()
                if nxt is None:
                    break
                buf_items.append(nxt)
                joined = f"{joined}\n{nxt[1]}"
                cand = parse_lenient_csv_line(joined, expected_cols)
                if len(cand) == expected_cols:
                    resolved_row = cand
                    break
                if len(cand) > expected_cols or not _ends_in_open_quote(joined):
                    for push_item in reversed(buf_items[1:]):
                        pending.appendleft(push_item)
                    break

            if resolved_row is not None:
                yield start_lineno, resolved_row
                continue

            if len(buf_items) > 1 and not pending:
                for push_item in reversed(buf_items[1:]):
                    pending.appendleft(push_item)

        yield start_lineno, row


def _make_nm_lkey(
    org_id: str,
    display_rname: str,
    p_start: date | None,
    p_end: date | None,
    elec_fb: str,
) -> str:
    rslug = re.sub(r"[^a-z0-9]+", "_", display_rname.lower()).strip("_")[:48] or "report"
    p_s_tag = p_start.isoformat() if p_start else "none"
    p_e_tag = p_end.isoformat() if p_end else "none"
    lkey = f"{org_id}:{rslug}:{p_s_tag}:{p_e_tag}"
    if elec_fb:
        lkey = f"{lkey}:{re.sub(r'[^a-z0-9]+', '_', elec_fb).strip('_')[:16]}"
    return lkey


def _extract_malformed_filing_info(
    header: list[str],
    row: list[str],
    *,
    role: str,
    lineno: int,
) -> tuple[str, dict[str, Any]]:
    """
    Derive the canonical `agency_filing_id` when partial report fields are intact in a malformed
    row, or a deterministic synthetic quarantined filing key when unrecoverable.
    """
    col_idx = {name: i for i, name in enumerate(header)}
    org_idx = col_idx.get("orgid")
    rname_idx = col_idx.get("report name")
    start_idx = col_idx.get("start of period")
    end_idx = col_idx.get("end of period")
    elec_idx = col_idx.get("election")
    comm_idx = col_idx.get("committee name")
    etype_idx = col_idx.get("report entity type")
    filed_idx = col_idx.get("filed date")

    org_id = clean_str(row[org_idx]) if (org_idx is not None and len(row) > org_idx) else None
    raw_rname = clean_str(row[rname_idx]) if (rname_idx is not None and len(row) > rname_idx) else None
    raw_start = clean_str(row[start_idx]) if (start_idx is not None and len(row) > start_idx) else None
    raw_end = clean_str(row[end_idx]) if (end_idx is not None and len(row) > end_idx) else None
    p_start = parse_nm_date(raw_start)
    p_end = parse_nm_date(raw_end)
    raw_elec = clean_str(row[elec_idx]) if (elec_idx is not None and len(row) > elec_idx) else None

    period_cols_ok = (
        rname_idx is not None
        and start_idx is not None
        and end_idx is not None
        and len(row) > max(rname_idx, start_idx, end_idx)
        and raw_rname is not None
        and (raw_start is None or p_start is not None)
        and (raw_end is None or p_end is not None)
        and ((p_start is not None and p_end is not None) or bool(raw_elec))
    )

    if org_id and period_cols_ok:
        display_rname = _normalize_report_name(raw_rname)
        elec_raw = _normalize_election(raw_elec)
        elec_fb = elec_raw.lower() if (p_start is None or p_end is None) else ""
        agency_filing_id = _make_nm_lkey(org_id, display_rname, p_start, p_end, elec_fb)
        comm_name = clean_str(row[comm_idx]) if (comm_idx is not None and len(row) > comm_idx) else None
        entity_type = clean_str(row[etype_idx]) if (etype_idx is not None and len(row) > etype_idx) else None
        filed_at = parse_nm_datetime_utc(row[filed_idx]) if (filed_idx is not None and len(row) > filed_idx) else None
        return agency_filing_id, {
            "agency_filing_id": agency_filing_id,
            "org_id": org_id,
            "display_rname": display_rname,
            "p_start": p_start,
            "p_end": p_end,
            "elec_raw": elec_raw,
            "comm_name": comm_name,
            "entity_type": entity_type,
            "filed_at": filed_at,
            "role": role,
            "lineno": lineno,
        }

    eff_org = org_id or "unknown"
    agency_filing_id = f"{eff_org}:malformed:{role}:{lineno}"
    # Avoid reading shifted trailing columns when row has excess columns
    unshifted = len(row) <= len(header)
    comm_name = (
        clean_str(row[comm_idx])
        if (unshifted and comm_idx is not None and len(row) > comm_idx)
        else None
    )
    entity_type = (
        clean_str(row[etype_idx])
        if (unshifted and etype_idx is not None and len(row) > etype_idx)
        else None
    )
    filed_at = (
        parse_nm_datetime_utc(row[filed_idx])
        if (unshifted and filed_idx is not None and len(row) > filed_idx)
        else None
    )
    return agency_filing_id, {
        "agency_filing_id": agency_filing_id,
        "org_id": eff_org,
        "display_rname": f"Malformed {role} row (line {lineno})",
        "p_start": None,
        "p_end": None,
        "elec_raw": "",
        "comm_name": comm_name,
        "entity_type": entity_type,
        "filed_at": filed_at,
        "role": role,
        "lineno": lineno,
    }


def _iter_lenient_csv_dicts(
    file_path: Path,
    *,
    role: str,
    quarantined_out: dict[str, str] | None = None,
    quarantined_stubs_out: dict[str, dict[str, Any]] | None = None,
) -> Iterator[dict[str, str]]:
    with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        header_raw = fh.readline()
        if not header_raw:
            return
        header = [c.strip().lower() for c in next(csv.reader([header_raw.rstrip("\r\n")]), [])]
        expected_cols = len(header)
        if expected_cols == 0:
            return
        for lineno, row in _iter_lenient_csv_records(fh, expected_cols):
            if len(row) != expected_cols:
                fid, stub_meta = _extract_malformed_filing_info(
                    header, row, role=role, lineno=lineno
                )
                if quarantined_out is not None:
                    quarantined_out.setdefault(
                        fid,
                        f"NM CFIS {role} row {lineno} has {len(row)} columns (expected {expected_cols})",
                    )
                if quarantined_stubs_out is not None:
                    quarantined_stubs_out.setdefault(fid, stub_meta)
                continue
            record = dict(zip(header, row))
            if not clean_str(record.get("orgid")):
                if not any(clean_str(v) for v in record.values()):
                    continue
                fid, stub_meta = _extract_malformed_filing_info(
                    header, row, role=role, lineno=lineno
                )
                if quarantined_out is not None:
                    quarantined_out.setdefault(
                        fid,
                        f"NM CFIS {role} row {lineno} missing OrgID",
                    )
                if quarantined_stubs_out is not None:
                    quarantined_stubs_out.setdefault(fid, stub_meta)
                continue
            yield record


def _map_nm_committee_type(entity_type: str | None) -> str:
    et = (entity_type or "").strip().lower()
    if "independent expenditure" in et:
        return "ie_pac"
    if "party" in et or "central committee" in et:
        return "party"
    if "candidate" in et:
        return "candidate"
    if "pac" in et or "caucus" in et or "committee" in et:
        return "pac"
    return "other"


def _map_nm_report_family_and_notice(report_name: str, election: str) -> tuple[str, bool]:
    rn = report_name.lower()
    el = election.lower()
    if "supplemental" in rn:
        return "supplemental_notice", True
    if "bi-annual" in rn or "biannual" in rn:
        return "semiannual", False
    if "special" in rn or "special" in el or "school" in rn:
        return "special_election", False
    if "primary" in rn:
        return "pre_primary", False
    if "general" in rn:
        return "pre_election", False
    if "primary" in el:
        return "pre_primary", False
    if "general" in el:
        return "pre_election", False
    return "periodic", False


def _map_nm_report_family(report_name: str, election: str) -> str:
    family, _ = _map_nm_report_family_and_notice(report_name, election)
    return family


def _normalize_report_name(raw: str | None) -> str:
    s = clean_str(raw) or "Campaign Finance Report"
    s = re.sub(r"^\d{4}\s+", "", s).strip()
    return s or "Campaign Finance Report"


def _normalize_election(raw: str | None) -> str:
    s = clean_str(raw) or ""
    s = re.sub(r"^\d{4}\s+", "", s).strip()
    return s


def _join_person(
    first: str | None,
    middle: str | None,
    last: str | None,
    prefix: str | None = None,
    suffix: str | None = None,
) -> str | None:
    parts = [p for p in (clean_str(prefix), clean_str(first), clean_str(middle), clean_str(last), clean_str(suffix)) if p]
    return " ".join(parts) if parts else None


def _join_street(line1: Any, line2: Any) -> str | None:
    parts = [p for p in (clean_str(line1), clean_str(line2)) if p]
    return ", ".join(parts) if parts else None


def _infer_entity_kind(
    contrib_code: str | None,
    name: str,
    *,
    has_person_first_name: bool,
) -> Literal["individual", "committee", "organization", "unknown"]:
    cc = (contrib_code or "").strip().lower()
    if "individual" in cc or cc == "candidate" or "officeholder" in cc:
        return "individual"
    if "committee" in cc or "pac" in cc:
        return "committee"
    if "business" in cc or "lobbying" in cc or "other" in cc:
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if has_person_first_name:
        return "individual"
    return "unknown"


def _report_group_key(row: dict[str, str]) -> tuple[str, str, date | None, date | None, str] | None:
    org_id = clean_str(row.get("orgid"))
    if not org_id:
        return None
    norm_rname = _normalize_report_name(row.get("report name"))
    p_start = parse_nm_date(row.get("start of period"))
    p_end = parse_nm_date(row.get("end of period"))
    # Include normalized election only if period window is absent (otherwise CON/EXP 'Primary' vs '2026 Primary' or blank Election merge cleanly)
    elec_fallback = _normalize_election(row.get("election")).lower() if (p_start is None or p_end is None) else ""
    return (org_id, norm_rname.lower(), p_start, p_end, elec_fallback)


def _build_con_line(row: dict[str, str], version_id: str, idx: int) -> ReportedLineDTO:
    tx_id = clean_str(row.get("transaction id")) or str(idx)
    amt_cents = parse_nm_cents(row.get("transaction amount"))
    tx_date = parse_nm_date(row.get("transaction date"))
    contrib_type = clean_str(row.get("contribution type")) or "Contributions - Monetary"
    contrib_type_low = contrib_type.lower()

    first = clean_str(row.get("first name"))
    last = clean_str(row.get("last name"))
    middle = clean_str(row.get("middle name"))
    prefix = clean_str(row.get("prefix"))
    suffix = clean_str(row.get("suffix"))
    if first:
        participant_name = _join_person(first, middle, last, prefix, suffix) or "Unknown Contributor"
    else:
        participant_name = last or "Anonymous / Unspecified Contributor"

    # CRITICAL PRIVACY: Contributor Address Line 1/2 -> raw_street_address ONLY!
    raw_street = _join_street(
        row.get("contributor address line 1"),
        row.get("contributor address line 2"),
    )
    city = clean_str(row.get("contributor city"))
    state = normalize_state(row.get("contributor state"))
    zip_code = (clean_str(row.get("contributor zip code")) or "")[:10] or None

    employer = clean_str(row.get("contributor employer"))
    occupation = clean_str(row.get("contributor occupation"))
    purpose = clean_str(row.get("description"))
    if clean_str(row.get("check number")):
        tender = f"Check #{clean_str(row.get('check number'))}"
    else:
        tender = None

    entity_kind = _infer_entity_kind(
        clean_str(row.get("contributor code")),
        participant_name,
        has_person_first_name=bool(first),
    )

    if "loan" in contrib_type_low:
        schedule = "loans"
        tx_code = "LOAN"
        is_excluded = True
        role: Literal["contributor", "payee", "lender", "other"] = "lender"
    elif "in-kind" in contrib_type_low or "inkind" in contrib_type_low:
        schedule = "inkind"
        tx_code = "CON_INKIND"
        is_excluded = False
        role = "contributor"
    elif "return" in contrib_type_low:
        schedule = "receipts"
        tx_code = "CON_RET"
        is_excluded = False
        role = "contributor"
    else:
        schedule = "receipts"
        tx_code = "CON_MON"
        is_excluded = False
        role = "contributor"

    return ReportedLineDTO(
        version_id=version_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_item_id=f"con:{tx_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=contrib_type,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=first,
        participant_last_name=last,
        reported_employer=employer,
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=tender,
        dataset_name="contributions",
        row_locator=f"CON:{tx_id}",
    )


def _build_exp_line(row: dict[str, str], version_id: str, idx: int) -> ReportedLineDTO:
    exp_id = clean_str(row.get("expenditure id")) or str(idx)
    amt_cents = parse_nm_cents(row.get("expenditure amount"))
    tx_date = parse_nm_date(row.get("expenditure date"))
    exp_type = clean_str(row.get("expenditure type")) or "Monetary Expenditures"
    exp_type_low = exp_type.lower()
    stance = clean_str(row.get("stance"))
    stance_low = (stance or "").lower()
    reason = clean_str(row.get("reason"))
    purpose = clean_str(row.get("purpose"))
    desc = clean_str(row.get("description"))
    full_purpose = (
        f"{purpose} — {desc}"[:240]
        if (purpose and desc and purpose != desc)
        else (purpose or desc)
    )

    first = clean_str(row.get("payee first name"))
    last = clean_str(row.get("payee last name"))
    middle = clean_str(row.get("payee middle name"))
    prefix = clean_str(row.get("payee prefix"))
    suffix = clean_str(row.get("payee suffix"))
    if first:
        participant_name = _join_person(first, middle, last, prefix, suffix) or "Unknown Payee"
    else:
        participant_name = last or "Unspecified Payee"

    # CRITICAL PRIVACY: Payee Address 1/2 -> raw_street_address ONLY!
    raw_street = _join_street(row.get("payee address 1"), row.get("payee address 2"))
    city = clean_str(row.get("payee city"))
    state = normalize_state(row.get("payee state"))
    zip_code = (clean_str(row.get("payee zip code")) or "")[:10] or None

    entity_kind = _infer_entity_kind(
        None,
        participant_name,
        has_person_first_name=bool(first),
    )

    is_ie = stance_low in ("support", "oppose") or "independent expenditure" in exp_type_low
    is_supported: bool | None = None
    targeted_name: str | None = None
    if is_ie:
        schedule = "ie_misc"
        tx_code = "EXP_IE"
        if stance_low == "support":
            is_supported = True
        elif stance_low == "oppose":
            is_supported = False
        cand_full = _join_person(
            row.get("candidate first name"),
            row.get("candidate middle name"),
            row.get("candidate last name"),
        )
        targeted_name = reason or cand_full or participant_name
    else:
        schedule = "expenditures"
        tx_code = "EXP"

    return ReportedLineDTO(
        version_id=version_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_item_id=f"exp:{exp_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=exp_type,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=first,
        participant_last_name=last,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=full_purpose,
        dataset_name="expenditures",
        row_locator=f"EXP:{exp_id}",
    )


def _build_nm_report(
    key: tuple[str, str, date | None, date | None, str],
    con_rows: list[dict[str, str]],
    exp_rows: list[dict[str, str]],
    *,
    cycle_year: int,
) -> tuple[CommitteeDTO, LogicalReportDTO, ReportVersionDTO, list[ReportedLineDTO]] | None:
    all_rows = con_rows + exp_rows
    if not all_rows:
        return None
    org_id, _norm_rname_low, p_start, p_end, _elec_fb = key
    sample = con_rows[0] if con_rows else exp_rows[0]

    comm_ns_id = f"{NM_SOURCE_SYSTEM}:committee:{org_id}"
    comm_name = clean_str(sample.get("committee name")) or f"NM Committee {org_id}"
    entity_type = clean_str(sample.get("report entity type"))
    cand_first = clean_str(sample.get("candidate first name"))
    cand_last = clean_str(sample.get("candidate last name"))
    committee = CommitteeDTO(
        committee_ns_id=comm_ns_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_filer_id=org_id,
        name=comm_name,
        candidate_first_name=cand_first,
        candidate_last_name=cand_last,
        account_type_code=entity_type,
        committee_type=_map_nm_committee_type(entity_type),
        state="NM",
        is_active=True,
        official_url=official_committee_url(org_id),
    )

    display_rname = _normalize_report_name(sample.get("report name"))
    election_raw = _normalize_election(sample.get("election"))
    family, is_fast_notice = _map_nm_report_family_and_notice(display_rname, election_raw)
    filing_year = (p_end.year if p_end else (p_start.year if p_start else cycle_year))

    rslug = re.sub(r"[^a-z0-9]+", "_", display_rname.lower()).strip("_")[:48] or "report"
    lkey = _make_nm_lkey(org_id, display_rname, p_start, p_end, _elec_fb)
    lr_id = f"{NM_SOURCE_SYSTEM}:logical:{lkey}"
    agency_filing_id = lkey
    version_id = f"{NM_SOURCE_SYSTEM}:report:{agency_filing_id}"

    any_amended_y = any((clean_str(r.get("amended")) or "N").upper() == "Y" for r in all_rows)
    filed_dates = [
        dt for dt in (parse_nm_datetime_utc(r.get("filed date")) for r in all_rows) if dt is not None
    ]
    latest_filed_at = max(filed_dates) if filed_dates else None

    lines: list[ReportedLineDTO] = []
    seen_ids: set[tuple[str, str]] = set()
    raised_cents = 0
    spent_cents = 0
    loans_cents = 0
    inkind_cents = 0

    for idx, row in enumerate(con_rows):
        ln = _build_con_line(row, version_id, idx)
        if (ln.agency_item_id, ln.schedule) in seen_ids:
            ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
        seen_ids.add((ln.agency_item_id, ln.schedule))
        lines.append(ln)
        if ln.is_excluded_from_cover:
            if ln.schedule == "loans":
                loans_cents += ln.amount_cents
        else:
            raised_cents += ln.amount_cents
            if ln.schedule == "inkind":
                inkind_cents += ln.amount_cents

    for idx, row in enumerate(exp_rows):
        ln = _build_exp_line(row, version_id, idx)
        if (ln.agency_item_id, ln.schedule) in seen_ids:
            ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
        seen_ids.add((ln.agency_item_id, ln.schedule))
        lines.append(ln)
        if not ln.is_excluded_from_cover:
            spent_cents += ln.amount_cents

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=NM_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family=family,
        agency_report_type_id=rslug[:32],
        agency_report_type_desc=display_rname,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=p_start,
        period_end=p_end,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id="",
        previous_agency_filing_id=None,
        version_status="full_replacement" if any_amended_y else "original",
        amendment_reason="Includes amended transaction rows (Amended='Y')" if any_amended_y else None,
        agency_filed_at=latest_filed_at,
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
        official_url=official_filing_url(agency_filing_id),
        dataset_name="contributions" if con_rows else "expenditures",
        row_locator=f"nm_cfis:{lkey}",
        excluded_schedules=[],
    )
    return committee, lr, rv, lines


def _build_nm_quarantined_stub(
    stub_meta: dict[str, Any],
    *,
    cycle_year: int,
) -> tuple[CommitteeDTO, LogicalReportDTO, ReportVersionDTO]:
    """
    Build a placeholder CommitteeDTO, LogicalReportDTO, and verified ReportVersionDTO for a
    quarantined malformed row whose filing has no valid rows, so `ingest_parsed_batches_stream()`
    persists it into `report_versions` (`reconciliation_status='quarantined'`) and `quarantined_items`.
    """
    org_id = str(stub_meta.get("org_id") or "unknown")
    comm_ns_id = f"{NM_SOURCE_SYSTEM}:committee:{org_id}"
    comm_name = stub_meta.get("comm_name") or (
        f"NM Committee {org_id}" if org_id != "unknown" else "NM Unknown Committee (Malformed Row)"
    )
    entity_type = stub_meta.get("entity_type")
    committee = CommitteeDTO(
        committee_ns_id=comm_ns_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_filer_id=org_id,
        name=comm_name,
        account_type_code=entity_type,
        committee_type=_map_nm_committee_type(entity_type),
        state="NM",
        is_active=True,
        official_url=official_committee_url(org_id),
    )

    agency_filing_id = str(stub_meta["agency_filing_id"])
    lr_id = f"{NM_SOURCE_SYSTEM}:logical:{agency_filing_id}"
    version_id = f"{NM_SOURCE_SYSTEM}:report:{agency_filing_id}"
    p_start: date | None = stub_meta.get("p_start")
    p_end: date | None = stub_meta.get("p_end")
    display_rname = str(stub_meta.get("display_rname") or "Malformed NM CFIS Row")
    elec_raw = str(stub_meta.get("elec_raw") or "")
    family, is_fast_notice = _map_nm_report_family_and_notice(display_rname, elec_raw)
    filing_year = p_end.year if p_end else (p_start.year if p_start else cycle_year)
    rslug = re.sub(r"[^a-z0-9]+", "_", display_rname.lower()).strip("_")[:32] or "malformed"

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=NM_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family=family,
        agency_report_type_id=rslug,
        agency_report_type_desc=display_rname,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=p_start,
        period_end=p_end,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=NM_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id="",
        previous_agency_filing_id=None,
        version_status="original",
        amendment_reason=None,
        agency_filed_at=stub_meta.get("filed_at"),
        tier="verified",
        is_verified=True,
        beginning_balance_cents=None,
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=None,
        loans_cents=0,
        debts_cents=0,
        inkind_cents=0,
        unitemized_raised_cents=0,
        unitemized_spent_cents=0,
        official_url=official_filing_url(agency_filing_id),
        dataset_name=str(stub_meta.get("role") or "contributions"),
        row_locator=f"nm_cfis:{agency_filing_id}",
        excluded_schedules=[],
    )
    return committee, lr, rv


def _yield_quarantined_stub_batches(
    quarantined: dict[str, str],
    quarantined_stubs: dict[str, dict[str, Any]],
    *,
    batch_id: str,
    parser_version: str,
    mapping_version: str,
    cycle_year: int,
    chunk_size: int,
    emitted_committees: set[str],
    emitted_filing_ids: set[str],
    q_sent_flag: list[bool],
) -> Iterator[ParsedBatch]:
    missing_fids = sorted(fid for fid in quarantined if fid not in emitted_filing_ids)
    if not missing_fids:
        return

    chunk_committees: dict[str, CommitteeDTO] = {}
    chunk_lrs: dict[str, LogicalReportDTO] = {}
    chunk_versions: list[ReportVersionDTO] = []

    for fid in missing_fids:
        stub_meta = quarantined_stubs.get(fid) or {
            "agency_filing_id": fid,
            "org_id": fid.split(":", 1)[0] or "unknown",
            "display_rname": "Malformed NM CFIS Row",
            "p_start": None,
            "p_end": None,
            "elec_raw": "",
            "comm_name": None,
            "entity_type": None,
            "filed_at": None,
            "role": "contributions",
        }
        comm, lr, rv = _build_nm_quarantined_stub(stub_meta, cycle_year=cycle_year)
        if comm.committee_ns_id not in emitted_committees:
            chunk_committees[comm.committee_ns_id] = comm
            emitted_committees.add(comm.committee_ns_id)
        chunk_lrs[lr.logical_report_id] = lr
        chunk_versions.append(rv)
        emitted_filing_ids.add(rv.agency_filing_id)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=NM_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=datetime.now(timezone.utc),
                committees=list(chunk_committees.values()),
                logical_reports=list(chunk_lrs.values()),
                versions=chunk_versions,
                lines=[],
                quarantined_filings=quarantined if not q_sent_flag[0] else {},
            )
            q_sent_flag[0] = True
            chunk_committees = {}
            chunk_lrs = {}
            chunk_versions = []

    if chunk_versions or chunk_committees or (quarantined and not q_sent_flag[0]):
        yield ParsedBatch(
            source_system=NM_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=datetime.now(timezone.utc),
            committees=list(chunk_committees.values()),
            logical_reports=list(chunk_lrs.values()),
            versions=chunk_versions,
            lines=[],
            quarantined_filings=quarantined if not q_sent_flag[0] else {},
        )
        q_sent_flag[0] = True


def _yield_bucket_batches(
    con_groups: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]],
    exp_groups: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]],
    *,
    batch_id: str,
    parser_version: str,
    mapping_version: str,
    cycle_year: int,
    chunk_size: int,
    emitted_committees: set[str],
    emitted_filing_ids: set[str] | None = None,
    quarantined_filings: dict[str, str] | None = None,
    q_sent_flag: list[bool] | None = None,
) -> Iterator[ParsedBatch]:
    all_keys = sorted(
        set(con_groups.keys()) | set(exp_groups.keys()),
        key=lambda k: (k[0], k[2] or date.min, k[3] or date.min, k[1], k[4]),
    )
    keys_by_org: dict[str, list[tuple[str, str, date | None, date | None, str]]] = defaultdict(list)
    for k in all_keys:
        keys_by_org[k[0]].append(k)

    chunk_committees: dict[str, CommitteeDTO] = {}
    chunk_lrs: dict[str, LogicalReportDTO] = {}
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None
    sent_flag = q_sent_flag if q_sent_flag is not None else [False]
    min_utc = datetime.min.replace(tzinfo=timezone.utc)

    for org_id in sorted(keys_by_org.keys()):
        built_items: list[tuple[CommitteeDTO, LogicalReportDTO, ReportVersionDTO, list[ReportedLineDTO]]] = []
        for key in keys_by_org[org_id]:
            con_rows_k = con_groups.pop(key, [])
            exp_rows_k = exp_groups.pop(key, [])
            built = _build_nm_report(
                key,
                con_rows_k,
                exp_rows_k,
                cycle_year=cycle_year,
            )
            if built is not None:
                built_items.append(built)

        built_items.sort(
            key=lambda item: (
                item[1].report_family,
                item[1].period_start or date.min,
                item[1].period_end or date.min,
                item[2].agency_filed_at or min_utc,
                "corrected" in item[1].agency_report_type_desc.lower()
                or "amended" in item[1].agency_report_type_desc.lower()
                or item[2].version_status != "original",
                item[2].agency_filing_id,
            )
        )

        chain_by_exact_period: dict[tuple[str, date, date], tuple[str, str]] = {}
        seen_periods: dict[str, list[tuple[date, date]]] = defaultdict(list)

        for comm, lr, rv, lines in built_items:
            if (
                not lr.is_fast_notice
                and lr.report_family != "ie_misc"
                and lr.period_start is not None
                and lr.period_end is not None
            ):
                pkey = (lr.report_family, lr.period_start, lr.period_end)
                if pkey in chain_by_exact_period:
                    first_lr_id, prev_fid = chain_by_exact_period[pkey]
                    lr = lr.model_copy(update={"logical_report_id": first_lr_id})
                    rv = rv.model_copy(
                        update={
                            "logical_report_id": first_lr_id,
                            "previous_agency_filing_id": prev_fid,
                            "version_status": "full_replacement",
                            "amendment_reason": rv.amendment_reason
                            or f"Supersedes overlapping NM CFIS report ({prev_fid})",
                        }
                    )
                    chain_by_exact_period[pkey] = (first_lr_id, rv.agency_filing_id)
                else:
                    existing_wins = seen_periods[lr.report_family]
                    if any(ws <= lr.period_end and lr.period_start <= we for ws, we in existing_wins):
                        lr = lr.model_copy(update={"period_start": None, "period_end": None})
                    else:
                        existing_wins.append((lr.period_start, lr.period_end))
                        chain_by_exact_period[pkey] = (lr.logical_report_id, rv.agency_filing_id)

            if comm.committee_ns_id not in emitted_committees:
                chunk_committees[comm.committee_ns_id] = comm
                emitted_committees.add(comm.committee_ns_id)
            chunk_lrs.setdefault(lr.logical_report_id, lr)
            chunk_versions.append(rv)
            if emitted_filing_ids is not None:
                emitted_filing_ids.add(rv.agency_filing_id)
            chunk_lines.extend(lines)
            if rv.agency_filed_at and (latest_filed is None or rv.agency_filed_at > latest_filed):
                latest_filed = rv.agency_filed_at

            if len(chunk_versions) >= chunk_size or len(chunk_lines) >= 25000:
                yield ParsedBatch(
                    source_system=NM_SOURCE_SYSTEM,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    source_data_through_at=latest_filed or datetime.now(timezone.utc),
                    committees=list(chunk_committees.values()),
                    logical_reports=list(chunk_lrs.values()),
                    versions=chunk_versions,
                    lines=chunk_lines,
                    quarantined_filings=(quarantined_filings or {}) if not sent_flag[0] else {},
                )
                sent_flag[0] = True
                chunk_committees = {}
                chunk_lrs = {}
                chunk_versions = []
                chunk_lines = []

    if chunk_versions or chunk_committees or (quarantined_filings and not sent_flag[0]):
        yield ParsedBatch(
            source_system=NM_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_filed or datetime.now(timezone.utc),
            committees=list(chunk_committees.values()),
            logical_reports=list(chunk_lrs.values()),
            versions=chunk_versions,
            lines=chunk_lines,
            quarantined_filings=(quarantined_filings or {}) if not sent_flag[0] else {},
        )
        sent_flag[0] = True


def _partition_csv_by_report_key(
    src_path: Path,
    bucket_paths: list[Path],
    *,
    role: str,
    quarantined_out: dict[str, str],
    quarantined_stubs_out: dict[str, dict[str, Any]] | None = None,
) -> None:
    if not src_path.exists():
        return
    num_buckets = len(bucket_paths)
    with src_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as src_fh:
        header_raw = src_fh.readline()
        if not header_raw:
            return
        header = [c.strip().lower() for c in next(csv.reader([header_raw.rstrip("\r\n")]), [])]
        expected_cols = len(header)
        try:
            org_idx = header.index("orgid")
            rname_idx = header.index("report name")
            start_idx = header.index("start of period")
            end_idx = header.index("end of period")
            elec_idx = header.index("election")
        except ValueError:
            return

        handles = [bp.open("w", encoding="utf-8", newline="") for bp in bucket_paths]
        writers = [csv.writer(h) for h in handles]
        try:
            for w in writers:
                w.writerow(header)
            for lineno, row in _iter_lenient_csv_records(src_fh, expected_cols):
                if len(row) != expected_cols:
                    fid, stub_meta = _extract_malformed_filing_info(
                        header, row, role=role, lineno=lineno
                    )
                    quarantined_out.setdefault(
                        fid,
                        f"NM CFIS {role} row {lineno} has {len(row)} columns (expected {expected_cols})",
                    )
                    if quarantined_stubs_out is not None:
                        quarantined_stubs_out.setdefault(fid, stub_meta)
                    continue
                org_id = clean_str(row[org_idx])
                if not org_id:
                    if not any(clean_str(cell) for cell in row):
                        continue
                    fid, stub_meta = _extract_malformed_filing_info(
                        header, row, role=role, lineno=lineno
                    )
                    quarantined_out.setdefault(
                        fid,
                        f"NM CFIS {role} row {lineno} missing OrgID",
                    )
                    if quarantined_stubs_out is not None:
                        quarantined_stubs_out.setdefault(fid, stub_meta)
                    continue
                b_idx = int(hashlib.md5(org_id.encode("utf-8")).hexdigest()[:8], 16) % num_buckets
                writers[b_idx].writerow(row)
        finally:
            for h in handles:
                h.close()


def iter_nm_cfis_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
    num_buckets: int = 32,
) -> Iterator[ParsedBatch]:
    """
    Stream NM CFIS CON + EXP CSVs using hash-bucket partitioning by OrgID when total size > 12 MB
    so peak RAM stays bounded while merging each committee's contributions and expenditures.
    """
    con_path = file_paths.get("contributions")
    exp_path = file_paths.get("expenditures")
    total_bytes = sum(
        p.stat().st_size for p in (con_path, exp_path) if p is not None and p.exists()
    )
    emitted_committees: set[str] = set()
    emitted_filing_ids: set[str] = set()
    quarantined: dict[str, str] = {}
    quarantined_stubs: dict[str, dict[str, Any]] = {}
    q_sent_flag = [False]

    if total_bytes <= _NM_BUCKET_THRESHOLD_BYTES:
        con_groups: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]] = defaultdict(list)
        exp_groups: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]] = defaultdict(list)
        if con_path and con_path.exists():
            for row in _iter_lenient_csv_dicts(
                con_path,
                role="contributions",
                quarantined_out=quarantined,
                quarantined_stubs_out=quarantined_stubs,
            ):
                k = _report_group_key(row)
                if k is not None:
                    con_groups[k].append(row)
        if exp_path and exp_path.exists():
            for row in _iter_lenient_csv_dicts(
                exp_path,
                role="expenditures",
                quarantined_out=quarantined,
                quarantined_stubs_out=quarantined_stubs,
            ):
                k = _report_group_key(row)
                if k is not None:
                    exp_groups[k].append(row)
        yield from _yield_bucket_batches(
            con_groups,
            exp_groups,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            cycle_year=cycle_year,
            chunk_size=chunk_size,
            emitted_committees=emitted_committees,
            emitted_filing_ids=emitted_filing_ids,
            quarantined_filings=quarantined,
            q_sent_flag=q_sent_flag,
        )
        yield from _yield_quarantined_stub_batches(
            quarantined,
            quarantined_stubs,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            cycle_year=cycle_year,
            chunk_size=chunk_size,
            emitted_committees=emitted_committees,
            emitted_filing_ids=emitted_filing_ids,
            q_sent_flag=q_sent_flag,
        )
        return

    with tempfile.TemporaryDirectory(prefix="odp_nm_buckets_") as tmpdir:
        tmp = Path(tmpdir)
        con_buckets = [tmp / f"con_{i:02d}.csv" for i in range(num_buckets)]
        exp_buckets = [tmp / f"exp_{i:02d}.csv" for i in range(num_buckets)]
        if con_path and con_path.exists():
            _partition_csv_by_report_key(
                con_path,
                con_buckets,
                role="contributions",
                quarantined_out=quarantined,
                quarantined_stubs_out=quarantined_stubs,
            )
        if exp_path and exp_path.exists():
            _partition_csv_by_report_key(
                exp_path,
                exp_buckets,
                role="expenditures",
                quarantined_out=quarantined,
                quarantined_stubs_out=quarantined_stubs,
            )

        for i in range(num_buckets):
            con_groups_b: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]] = defaultdict(list)
            exp_groups_b: dict[tuple[str, str, date | None, date | None, str], list[dict[str, str]]] = defaultdict(list)
            if con_buckets[i].exists():
                with con_buckets[i].open("r", encoding="utf-8", newline="") as fh:
                    for row in csv.DictReader(fh):
                        k = _report_group_key(row)
                        if k is not None:
                            con_groups_b[k].append(row)
                con_buckets[i].unlink(missing_ok=True)
            if exp_buckets[i].exists():
                with exp_buckets[i].open("r", encoding="utf-8", newline="") as fh:
                    for row in csv.DictReader(fh):
                        k = _report_group_key(row)
                        if k is not None:
                            exp_groups_b[k].append(row)
                exp_buckets[i].unlink(missing_ok=True)

            if con_groups_b or exp_groups_b or (quarantined and not q_sent_flag[0]):
                yield from _yield_bucket_batches(
                    con_groups_b,
                    exp_groups_b,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    cycle_year=cycle_year,
                    chunk_size=chunk_size,
                    emitted_committees=emitted_committees,
                    emitted_filing_ids=emitted_filing_ids,
                    quarantined_filings=quarantined if not q_sent_flag[0] else None,
                    q_sent_flag=q_sent_flag,
                )

        yield from _yield_quarantined_stub_batches(
            quarantined,
            quarantined_stubs,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            cycle_year=cycle_year,
            chunk_size=chunk_size,
            emitted_committees=emitted_committees,
            emitted_filing_ids=emitted_filing_ids,
            q_sent_flag=q_sent_flag,
        )


def parse_nm_cfis_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all streamed chunks into a single ParsedBatch (for unit tests / bounded fixtures)."""
    committees: dict[str, CommitteeDTO] = {}
    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined: dict[str, str] = {}
    latest_dt = datetime.now(timezone.utc)

    for chunk in iter_nm_cfis_parsed_batches(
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
        quarantined.update(chunk.quarantined_filings)
        if chunk.source_data_through_at:
            latest_dt = chunk.source_data_through_at

    return ParsedBatch(
        source_system=NM_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined,
    )

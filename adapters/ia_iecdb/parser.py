"""Canonical parser converting Iowa Data Hub IECDB bulk CSVs into ODP DTOs."""

from __future__ import annotations

import calendar as py_calendar
import csv
import hashlib
import io
import json
import re
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from adapters._ethics_portal.address import (
    VALID_STATE_CODES,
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

IA_SOURCE_SYSTEM = "ia_iecdb"
IA_TZ = ZoneInfo("America/Chicago")

IA_OFFICIAL_PORTAL_URL = "https://webapp.iecdb.iowa.gov/PublicView/"
IA_OFFICIAL_IE_CATALOG_URL = "https://data.iowa.gov/catalog/dataset/966"
IA_OFFICIAL_CONTRIB_CATALOG_URL = "https://data.iowa.gov/catalog/dataset/917"

# Target parsing for dataset 966 (`#SWGA51468 - Mandy Newton Rosenow for Iowa`)
_IE_TARGET_CODE_RE = re.compile(r"^#([A-Za-z0-9_-]+)\s*-\s*(.+)$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED|"
    r"COMPANY|CO\.|LP|LLP|PLLC|FOUNDATION|ACTION|NETWORK|PROJECT|FOR\s+IOWA)\b",
    re.IGNORECASE,
)

# Threshold above which iter_ia_iecdb_parsed_batches uses temporary disk shards for bounded RAM
_DISK_SHARD_THRESHOLD_BYTES = 15 * 1024 * 1024
_NUM_SHARDS = 16


def official_committee_url(agency_filer_id: str) -> str:
    fid = (agency_filer_id or "").strip()
    if fid.startswith("IE-"):
        return IA_OFFICIAL_IE_CATALOG_URL
    return IA_OFFICIAL_PORTAL_URL


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    if is_misc or ":IE:" in (agency_filing_id or ""):
        return IA_OFFICIAL_IE_CATALOG_URL
    return IA_OFFICIAL_PORTAL_URL


def parse_ia_cents(raw: Any) -> int:
    """Parse Iowa dollar strings (e.g. `'792.5'`, `'-125.00'`, `'($25.50)'`) into exact integer cents."""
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


def parse_ia_date(raw: Any) -> date | None:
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


def _normalize_ia_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    u = s.upper().rstrip(".")
    if u in ("NA", "N/A", "NONE", "XX", "ZZ", "UN", "UNK"):
        return None
    if u in ("D.", "D.C.", "D.C"):
        return "DC"
    st = normalize_state(u)
    if not st or st not in VALID_STATE_CODES:
        return None
    return st


def _scrub_contact_pii(val: str | None) -> str | None:
    """Remove any email or phone tokens from allowlisted public string fields."""
    if not val:
        return None
    cleaned = _EMAIL_RE.sub("", val)
    cleaned = _PHONE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ,;-")
    return cleaned if cleaned else None


def _sanitize_ia_address_fields(
    raw_addr1: Any,
    raw_addr2: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Isolate `address_line_1` and `address_line_2` strictly in `raw_street_address` ONLY,
    move any street tokens mistakenly entered in `city` to `raw_street_address`, and strip
    any email/phone tokens completely from allowlisted fields.
    """
    street_parts: list[str] = []
    for raw_a in (raw_addr1, raw_addr2):
        cleaned = clean_str(raw_a)
        if cleaned:
            street_parts.append(cleaned)
    raw_street = ", ".join(street_parts) if street_parts else None

    city_input = clean_str(raw_city)
    if city_input:
        city_input = _scrub_contact_pii(city_input)
        if city_input:
            city_input = city_input.strip(" ,") or None

    city, leaked_city_street = sanitize_city_field(city_input)
    if leaked_city_street:
        raw_street = (
            f"{raw_street}; {leaked_city_street}"
            if raw_street and leaked_city_street not in raw_street
            else (raw_street or leaked_city_street)
        )

    state = _normalize_ia_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)
    return raw_street, city, state, zip_code


def map_ia_committee_type(raw_type: str | None) -> tuple[str, str | None]:
    """Map Iowa IECDB `committee_type` into canonical `(committee_type, office_sought)`."""
    t = clean_str(raw_type) or ""
    low = t.lower()
    if not t:
        return "candidate", None
    if "ballot" in low:
        return "ballot_question", None
    if "central committee" in low or "party" in low:
        return "party", None
    if "pac" in low:
        return "pac", None
    return "candidate", t


def _ie_org_filer_id(org_name: str) -> str:
    norm = " ".join(org_name.strip().lower().split())
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:10].upper()
    return f"IE-{digest}"


def _quarter_of_date(d: date) -> int:
    return (d.month - 1) // 3 + 1


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    last_day = py_calendar.monthrange(year, end_month)[1]
    return date(year, start_month, 1), date(year, end_month, last_day)


def _iter_csv_or_zip_rows(file_path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    """Stream DictReader rows from a CSV file or multi-part ZIP archive with 1-based row numbers."""
    row_num = 0
    if zipfile.is_zipfile(file_path):
        with zipfile.ZipFile(file_path) as zf:
            for member in sorted(m for m in zf.namelist() if m.lower().endswith(".csv")):
                with zf.open(member) as raw_fh:
                    text_fh = io.TextIOWrapper(
                        raw_fh, encoding="utf-8-sig", errors="replace", newline=""
                    )
                    reader = csv.DictReader(text_fh)
                    for row in reader:
                        row_num += 1
                        yield row_num, row
        return

    with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            row_num += 1
            yield row_num, row


def _resolve_participant(
    *,
    org_name: str | None,
    first_name: str | None,
    last_name: str | None,
    linked_comm_cd: str | None,
    default_unitemized: str,
) -> tuple[
    str,
    str | None,
    str | None,
    Literal["individual", "committee", "organization", "unknown"],
    str | None,
]:
    org = _scrub_contact_pii(clean_str(org_name))
    first = _scrub_contact_pii(clean_str(first_name))
    last = _scrub_contact_pii(clean_str(last_name))
    linked_cd = clean_str(linked_comm_cd)
    linked_ns = f"{IA_SOURCE_SYSTEM}:committee:{linked_cd}" if linked_cd else None

    if org:
        if linked_ns:
            return org, None, None, "committee", linked_ns
        kind: Literal["individual", "committee", "organization", "unknown"] = (
            "committee" if "committee" in org.lower() or "pac" in org.lower() else "organization"
        )
        return org, None, None, kind, None

    if first or last:
        full = " ".join(p for p in (first, last) if p)
        if linked_ns:
            return full, first, last, "committee", linked_ns
        if _NON_INDIVIDUAL_PATTERN.search(full):
            return full, None, None, "organization", None
        return full, first, last, "individual", None

    if linked_ns:
        return f"Iowa Committee {linked_cd}", None, None, "committee", linked_ns

    return default_unitemized, None, None, "unknown", None


def _build_contribution_line(
    row: dict[str, Any], version_id: str, row_num: int
) -> ReportedLineDTO:
    tx_date = parse_ia_date(row.get("contribution_received_date"))
    amount_cents = parse_ia_cents(row.get("amount"))
    raw_tx_type = (clean_str(row.get("transaction_type")) or "CON").upper()

    raw_street, city, state, zip_code = _sanitize_ia_address_fields(
        row.get("address_line_1"),
        row.get("address_line_2"),
        row.get("city"),
        row.get("state"),
        row.get("zip_code"),
    )

    p_name, p_first, p_last, entity_kind, linked_ns = _resolve_participant(
        org_name=row.get("organization_nm"),
        first_name=row.get("first_nm"),
        last_name=row.get("last_nm"),
        linked_comm_cd=row.get("contr_committee_cd"),
        default_unitemized="Unitemized Contributions",
    )

    check_no = clean_str(row.get("check_number"))
    tender = f"Check #{check_no}" if check_no else None

    if raw_tx_type == "LOANREC":
        schedule = "loans"
        tx_code = "LOANREC"
        tx_desc = "Loan Received (Schedule F)"
        role: Literal[
            "contributor",
            "payee",
            "lender",
            "reimbursee",
            "intermediary",
            "targeted_candidate",
            "ballot_question",
            "filer_bank",
            "other",
        ] = "lender"
        is_excluded = True
    elif raw_tx_type == "INK":
        schedule = "inkind"
        tx_code = "INK"
        tx_desc = "In-Kind Contribution (Schedule E)"
        role = "contributor"
        is_excluded = True
    else:
        schedule = "contributions"
        if p_name == "Unitemized Contributions":
            tx_code = "CON_UNITEMIZED"
            tx_desc = "Unitemized Contributions (<= $25)"
        else:
            tx_code = "CON"
            tx_desc = "Monetary Contribution (Schedule A)"
        role = "contributor"
        is_excluded = False

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="in",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        tender_type=tender,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=IA_SOURCE_SYSTEM,
        agency_item_id=f"CON:{row_num}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        participant_ns_committee_id=linked_ns,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        tender_type=tender,
        row_fingerprint=fp,
        dataset_name="contributions",
        row_locator=f"ia_iecdb:917:{row_num}",
    )


def _build_expenditure_line(
    row: dict[str, Any], version_id: str, row_num: int
) -> ReportedLineDTO:
    tx_date = parse_ia_date(row.get("calendar_date"))
    amount_cents = parse_ia_cents(row.get("amount"))
    raw_tx_type = (clean_str(row.get("transaction_type")) or "EXP").upper()

    raw_street, city, state, zip_code = _sanitize_ia_address_fields(
        row.get("address_line_1"),
        row.get("address_line_2"),
        row.get("city"),
        row.get("state_cd"),
        row.get("zip_code"),
    )

    p_name, p_first, p_last, entity_kind, linked_ns = _resolve_participant(
        org_name=row.get("organization_nm"),
        first_name=row.get("first_nm"),
        last_name=row.get("last_nm"),
        linked_comm_cd=row.get("rec_committee_cd"),
        default_unitemized="Unitemized Expenditures",
    )

    check_no = clean_str(row.get("check_number"))
    tender = f"Check #{check_no}" if check_no else None

    if raw_tx_type == "LOANREP":
        schedule = "loan_payments"
        tx_code = "LOANREP"
        tx_desc = "Loan Repayment (Schedule F)"
        role: Literal[
            "contributor",
            "payee",
            "lender",
            "reimbursee",
            "intermediary",
            "targeted_candidate",
            "ballot_question",
            "filer_bank",
            "other",
        ] = "lender"
        is_excluded = True
    else:
        schedule = "expenditures"
        tx_code = "EXP"
        tx_desc = "Campaign Expenditure (Schedule B)"
        role = "payee"
        is_excluded = False

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        tender_type=tender,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=IA_SOURCE_SYSTEM,
        agency_item_id=f"EXP:{row_num}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        participant_ns_committee_id=linked_ns,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        tender_type=tender,
        row_fingerprint=fp,
        dataset_name="expenditures",
        row_locator=f"ia_iecdb:918:{row_num}",
    )


def _parse_ie_target(
    row: dict[str, Any],
) -> tuple[str | None, str | None, bool | None, bool]:
    """
    Extract `(targeted_candidate_ns_id, targeted_candidate_name, is_supported, is_ballot)`
    from Iowa dataset 966 target columns (`for_candidate`, `against_candidate`, `for_ballot`,
    `against_ballot`, `position`).
    """
    for_cand = clean_str(row.get("for_candidate"))
    against_cand = clean_str(row.get("against_candidate"))
    for_bal = clean_str(row.get("for_ballot"))
    against_bal = clean_str(row.get("against_ballot"))

    raw_target: str | None = None
    is_supported: bool | None = None
    is_ballot = False

    if for_cand:
        raw_target = for_cand
        is_supported = True
    elif against_cand:
        raw_target = against_cand
        is_supported = False
    elif for_bal:
        raw_target = for_bal
        is_supported = True
        is_ballot = True
    elif against_bal:
        raw_target = against_bal
        is_supported = False
        is_ballot = True

    if is_supported is None:
        pos = (clean_str(row.get("position")) or "").lower()
        if "support" in pos or "for" in pos:
            is_supported = True
        elif "oppose" in pos or "against" in pos:
            is_supported = False

    if not raw_target:
        return None, None, is_supported, is_ballot

    match = _IE_TARGET_CODE_RE.match(raw_target)
    if match:
        code = match.group(1).strip()
        name = _scrub_contact_pii(clean_str(match.group(2))) or match.group(2).strip()
        return f"{IA_SOURCE_SYSTEM}:committee:{code}", name, is_supported, is_ballot

    return None, _scrub_contact_pii(raw_target) or raw_target, is_supported, is_ballot


def _build_ie_line(row: dict[str, Any], version_id: str, row_num: int) -> ReportedLineDTO:
    tx_date = parse_ia_date(row.get("expenditure_date"))
    amount_cents = parse_ia_cents(row.get("amount"))
    target_ns_id, target_name, is_supported, is_ballot = _parse_ie_target(row)

    vendor = _scrub_contact_pii(clean_str(row.get("vendor")))
    p_name = vendor or target_name or "Independent Expenditure Vendor"
    entity_kind: Literal["individual", "committee", "organization", "unknown"] = (
        "organization" if vendor else "unknown"
    )

    # Privacy isolation: NEVER expose organization_email or contact_email anywhere!
    # Organization city/state/zip sanitized strictly via _sanitize_ia_address_fields
    _, city, state, zip_code = _sanitize_ia_address_fields(
        None,
        None,
        row.get("organization_city"),
        row.get("organization_state"),
        row.get("organization_zip"),
    )

    comm_type = _scrub_contact_pii(clean_str(row.get("type_of_communication")))
    comm_desc = _scrub_contact_pii(clean_str(row.get("description_of_communication")))
    purpose_parts = [p for p in (comm_type, comm_desc) if p]
    purpose = " — ".join(purpose_parts) if purpose_parts else None

    tx_code = "IE_BALLOT" if is_ballot else "IE_CAND"
    tx_desc = (
        "Independent Expenditure — Ballot Issue (Form Ind-Exp)"
        if is_ballot
        else "Independent Expenditure — State/Local Candidate (Form Ind-Exp)"
    )

    fp = compute_row_fingerprint(
        schedule="ie_direct",
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        is_subitem=False,
        is_excluded_from_cover=False,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=IA_SOURCE_SYSTEM,
        agency_item_id=f"IE:{row_num}",
        schedule="ie_direct",
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="payee" if vendor else ("ballot_question" if is_ballot else "targeted_candidate"),
        entity_kind=entity_kind,
        participant_name=p_name,
        targeted_candidate_ns_id=target_ns_id,
        targeted_candidate_name=target_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=None,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="independent_expenditures",
        row_locator=f"ia_iecdb:966:{row_num}",
    )


def _emit_committee_period_group(
    *,
    comm_cd: str,
    yr: int,
    q: int,
    items: list[tuple[str, int, dict[str, Any]]],
    comm_meta: dict[str, str],
    emitted_committees: set[str],
) -> tuple[CommitteeDTO | None, LogicalReportDTO, ReportVersionDTO, list[ReportedLineDTO], datetime]:
    comm_ns_id = f"{IA_SOURCE_SYSTEM}:committee:{comm_cd}"
    comm_dto: CommitteeDTO | None = None
    if comm_ns_id not in emitted_committees:
        emitted_committees.add(comm_ns_id)
        mapped_type, office_sought = map_ia_committee_type(comm_meta.get("committee_type"))
        comm_dto = CommitteeDTO(
            committee_ns_id=comm_ns_id,
            source_system=IA_SOURCE_SYSTEM,
            agency_filer_id=comm_cd,
            name=comm_meta.get("name") or f"Iowa Committee {comm_cd}",
            account_type_code=comm_meta.get("committee_type") or None,
            committee_type=mapped_type,
            office_sought=office_sought,
            state="IA",
            is_active=True,
            official_url=official_committee_url(comm_cd),
        )

    p_start, p_end = _quarter_bounds(yr, q)
    report_family = "year_end" if q == 4 else "quarterly"
    agency_filing_id = f"{comm_cd}:{yr}-Q{q}"
    lr_id = f"{IA_SOURCE_SYSTEM}:logical:{agency_filing_id}"
    version_id = f"{IA_SOURCE_SYSTEM}:report:{agency_filing_id}"

    lines_for_version: list[ReportedLineDTO] = []
    raised_cents = 0
    spent_cents = 0
    loans_cents = 0
    inkind_cents = 0
    unitemized_raised_cents = 0
    max_tx_date: date | None = None

    for kind, row_num, row in items:
        if kind == "contrib":
            ln = _build_contribution_line(row, version_id, row_num)
        else:
            ln = _build_expenditure_line(row, version_id, row_num)
        if ln.tx_date is not None and (max_tx_date is None or ln.tx_date > max_tx_date):
            max_tx_date = ln.tx_date
        lines_for_version.append(ln)

        if not ln.is_subitem and not ln.is_excluded_from_cover:
            if ln.direction == "in":
                raised_cents += ln.amount_cents
                if ln.tx_code == "CON_UNITEMIZED":
                    unitemized_raised_cents += ln.amount_cents
            elif ln.direction == "out":
                spent_cents += ln.amount_cents
        else:
            if ln.tx_code == "LOANREC":
                loans_cents += ln.amount_cents
            elif ln.tx_code == "INK":
                inkind_cents += ln.amount_cents

    eff_date = max_tx_date or p_end
    filed_dt = datetime(eff_date.year, eff_date.month, eff_date.day, tzinfo=IA_TZ).astimezone(
        timezone.utc
    )

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=IA_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family=report_family,
        agency_report_type_id=f"IA_Q{q}",
        agency_report_type_desc=f"Iowa IECDB {yr} Q{q} Ledger Period",
        is_fast_notice=False,
        filing_year=yr,
        period_start=p_start,
        period_end=p_end,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=IA_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id="",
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
        debts_cents=0,
        inkind_cents=inkind_cents,
        unitemized_raised_cents=unitemized_raised_cents,
        unitemized_spent_cents=0,
        official_url=official_filing_url(agency_filing_id),
        dataset_name="contributions",
        row_locator=f"ia_iecdb:{agency_filing_id}",
        excluded_schedules=[],
    )
    return comm_dto, lr, rv, lines_for_version, filed_dt


def iter_ia_iecdb_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 250,
    max_lines_per_chunk: int = 25_000,
) -> Iterator[ParsedBatch]:
    """
    Stream-parse Iowa Data Hub CSVs (`contributions`, `expenditures`, `independent_expenditures`)
    into chunked `ParsedBatch` DTOs with bounded RAM (via disk-bucketed sharding on large files).
    """
    contrib_path = file_paths.get("contributions")
    expend_path = file_paths.get("expenditures")
    ie_path = file_paths.get("independent_expenditures")

    total_bytes = sum(
        p.stat().st_size for p in (contrib_path, expend_path) if p is not None and p.exists()
    )
    use_disk_shards = total_bytes >= _DISK_SHARD_THRESHOLD_BYTES

    committees_meta: dict[str, dict[str, str]] = {}
    emitted_committees: set[str] = set()
    latest_filed: datetime | None = None

    chunk_committees: list[CommitteeDTO] = []
    chunk_lrs: list[LogicalReportDTO] = []
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []

    def _flush_if_needed(force: bool = False) -> ParsedBatch | None:
        nonlocal chunk_committees, chunk_lrs, chunk_versions, chunk_lines
        if not force and len(chunk_versions) < chunk_size and len(chunk_lines) < max_lines_per_chunk:
            return None
        if not (chunk_versions or chunk_committees or chunk_lines):
            return None
        out = ParsedBatch(
            source_system=IA_SOURCE_SYSTEM,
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
        return out

    def _record_comm_meta(row: dict[str, str]) -> str | None:
        comm_cd = clean_str(row.get("committee_cd"))
        if not comm_cd:
            return None
        name = _scrub_contact_pii(clean_str(row.get("committee_nm")))
        ctype = clean_str(row.get("committee_type"))
        meta = committees_meta.get(comm_cd)
        if meta is None:
            committees_meta[comm_cd] = {
                "name": name or f"Iowa Committee {comm_cd}",
                "committee_type": ctype or "",
            }
        else:
            if name and (not meta["name"] or meta["name"].startswith("Iowa Committee ")):
                meta["name"] = name
            if ctype and not meta["committee_type"]:
                meta["committee_type"] = ctype
        return comm_cd

    # 1. Contributions (917) + Expenditures (918) grouped by (committee_cd, year, quarter)
    if use_disk_shards:
        with tempfile.TemporaryDirectory(prefix="ia_iecdb_shards_") as tmpdir:
            shard_paths = [Path(tmpdir) / f"shard_{i:02d}.jsonl" for i in range(_NUM_SHARDS)]
            shard_handles = [p.open("w", encoding="utf-8") for p in shard_paths]
            try:
                for kind, fpath, dcol in (
                    ("contrib", contrib_path, "contribution_received_date"),
                    ("expend", expend_path, "calendar_date"),
                ):
                    if fpath is None or not fpath.exists():
                        continue
                    for row_num, row in _iter_csv_or_zip_rows(fpath):
                        tx_date = parse_ia_date(row.get(dcol))
                        if tx_date is None or tx_date.year != cycle_year:
                            continue
                        comm_cd = _record_comm_meta(row)
                        if not comm_cd:
                            continue
                        q = _quarter_of_date(tx_date)
                        shard_idx = int(hashlib.md5(comm_cd.encode("utf-8")).hexdigest(), 16) % _NUM_SHARDS
                        # Strip None extra key if malformed CSV row
                        clean_row = {k: v for k, v in row.items() if k is not None}
                        shard_handles[shard_idx].write(
                            json.dumps(
                                [comm_cd, tx_date.year, q, kind, row_num, clean_row],
                                separators=(",", ":"),
                            )
                            + "\n"
                        )
            finally:
                for fh in shard_handles:
                    fh.close()

            for spath in shard_paths:
                grouped: dict[tuple[str, int, int], list[tuple[str, int, dict[str, Any]]]] = defaultdict(list)
                with spath.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        comm_cd, yr, q, kind, row_num, row_obj = json.loads(line)
                        grouped[(comm_cd, yr, q)].append((kind, row_num, row_obj))

                for comm_cd, yr, q in sorted(grouped.keys()):
                    comm_dto, lr, rv, vlines, filed_dt = _emit_committee_period_group(
                        comm_cd=comm_cd,
                        yr=yr,
                        q=q,
                        items=grouped[(comm_cd, yr, q)],
                        comm_meta=committees_meta[comm_cd],
                        emitted_committees=emitted_committees,
                    )
                    if latest_filed is None or filed_dt > latest_filed:
                        latest_filed = filed_dt
                    if comm_dto is not None:
                        chunk_committees.append(comm_dto)
                    chunk_lrs.append(lr)
                    chunk_versions.append(rv)
                    chunk_lines.extend(vlines)
                    flushed = _flush_if_needed()
                    if flushed is not None:
                        yield flushed
    else:
        grouped_mem: dict[tuple[str, int, int], list[tuple[str, int, dict[str, Any]]]] = defaultdict(list)
        for kind, fpath, dcol in (
            ("contrib", contrib_path, "contribution_received_date"),
            ("expend", expend_path, "calendar_date"),
        ):
            if fpath is None or not fpath.exists():
                continue
            for row_num, row in _iter_csv_or_zip_rows(fpath):
                tx_date = parse_ia_date(row.get(dcol))
                if tx_date is None or tx_date.year != cycle_year:
                    continue
                comm_cd = _record_comm_meta(row)
                if not comm_cd:
                    continue
                q = _quarter_of_date(tx_date)
                grouped_mem[(comm_cd, tx_date.year, q)].append((kind, row_num, row))

        for comm_cd, yr, q in sorted(grouped_mem.keys()):
            comm_dto, lr, rv, vlines, filed_dt = _emit_committee_period_group(
                comm_cd=comm_cd,
                yr=yr,
                q=q,
                items=grouped_mem[(comm_cd, yr, q)],
                comm_meta=committees_meta[comm_cd],
                emitted_committees=emitted_committees,
            )
            if latest_filed is None or filed_dt > latest_filed:
                latest_filed = filed_dt
            if comm_dto is not None:
                chunk_committees.append(comm_dto)
            chunk_lrs.append(lr)
            chunk_versions.append(rv)
            chunk_lines.extend(vlines)
            flushed = _flush_if_needed()
            if flushed is not None:
                yield flushed

    # 2. Independent Expenditures (966) grouped by (ie_filer_id, expenditure_date)
    if ie_path is not None and ie_path.exists():
        ie_groups: dict[tuple[str, date], list[tuple[int, dict[str, str]]]] = defaultdict(list)
        ie_org_meta: dict[str, dict[str, str | None]] = {}
        for row_num, row in _iter_csv_or_zip_rows(ie_path):
            exp_date = parse_ia_date(row.get("expenditure_date"))
            if exp_date is None or exp_date.year != cycle_year:
                continue
            org_name = _scrub_contact_pii(clean_str(row.get("organization_name")))
            if not org_name:
                continue
            filer_id = _ie_org_filer_id(org_name)
            if filer_id not in ie_org_meta:
                _, org_city, org_state, org_zip = _sanitize_ia_address_fields(
                    None,
                    None,
                    row.get("organization_city"),
                    row.get("organization_state"),
                    row.get("organization_zip"),
                )
                ie_org_meta[filer_id] = {
                    "name": org_name,
                    "city": org_city,
                    "state": org_state,
                    "zip": org_zip,
                }
            ie_groups[(filer_id, exp_date)].append((row_num, row))

        for filer_id, exp_date in sorted(ie_groups.keys()):
            comm_ns_id = f"{IA_SOURCE_SYSTEM}:committee:{filer_id}"
            if comm_ns_id not in emitted_committees:
                emitted_committees.add(comm_ns_id)
                om = ie_org_meta[filer_id]
                chunk_committees.append(
                    CommitteeDTO(
                        committee_ns_id=comm_ns_id,
                        source_system=IA_SOURCE_SYSTEM,
                        agency_filer_id=filer_id,
                        name=om["name"] or filer_id,
                        account_type_code="IE",
                        committee_type="ie_pac",
                        city=om["city"],
                        state=om["state"],
                        zip_code=om["zip"],
                        raw_street_address=None,
                        is_active=True,
                        official_url=official_committee_url(filer_id),
                    )
                )

            agency_filing_id = f"{filer_id}:IE:{exp_date.isoformat()}"
            lr_id = f"{IA_SOURCE_SYSTEM}:logical:{agency_filing_id}"
            version_id = f"{IA_SOURCE_SYSTEM}:report:{agency_filing_id}"

            ie_lines: list[ReportedLineDTO] = []
            spent_cents = 0
            latest_signed: date | None = None

            for row_num, row in ie_groups[(filer_id, exp_date)]:
                ln = _build_ie_line(row, version_id, row_num)
                ie_lines.append(ln)
                spent_cents += ln.amount_cents
                sd = parse_ia_date(row.get("signed_date"))
                if sd is not None and (latest_signed is None or sd > latest_signed):
                    latest_signed = sd

            filed_d = latest_signed or exp_date
            filed_dt = datetime(filed_d.year, filed_d.month, filed_d.day, tzinfo=IA_TZ).astimezone(
                timezone.utc
            )
            if latest_filed is None or filed_dt > latest_filed:
                latest_filed = filed_dt

            lr = LogicalReportDTO(
                logical_report_id=lr_id,
                source_system=IA_SOURCE_SYSTEM,
                committee_ns_id=comm_ns_id,
                report_family="ie_misc",
                agency_report_type_id="IA_IE",
                agency_report_type_desc="Iowa Independent Expenditure Statement (Form Ind-Exp)",
                is_fast_notice=True,
                filing_year=exp_date.year,
                period_start=exp_date,
                period_end=exp_date,
            )
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=IA_SOURCE_SYSTEM,
                agency_filing_id=agency_filing_id,
                agency_amendment_id="",
                previous_agency_filing_id=None,
                version_status="original",
                agency_filed_at=filed_dt,
                tier="verified",
                is_verified=True,
                beginning_balance_cents=None,
                raised_cents=0,
                spent_cents=spent_cents,
                cash_on_hand_cents=None,
                loans_cents=0,
                debts_cents=0,
                inkind_cents=0,
                unitemized_raised_cents=0,
                unitemized_spent_cents=0,
                official_url=official_filing_url(agency_filing_id, is_misc=True),
                dataset_name="independent_expenditures",
                row_locator=f"ia_iecdb:{agency_filing_id}",
                excluded_schedules=[],
            )
            chunk_lrs.append(lr)
            chunk_versions.append(rv)
            chunk_lines.extend(ie_lines)
            flushed = _flush_if_needed()
            if flushed is not None:
                yield flushed

    final_batch = _flush_if_needed(force=True)
    if final_batch is not None:
        yield final_batch


def parse_ia_iecdb_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Iowa Data Hub IECDB bulk CSVs into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_ia_iecdb_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=100_000,
        max_lines_per_chunk=1_000_000,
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
        source_system=IA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

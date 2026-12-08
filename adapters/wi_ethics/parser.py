"""Canonical parser converting Wisconsin Ethics Commission CFIS CSVs & tRPC JSON into ODP DTOs."""

from __future__ import annotations

import calendar as py_calendar
import csv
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
    VALID_STATE_CODES,
    clean_str,
    normalize_state,
    parse_comma_address,
    sanitize_city_field,
    sanitize_zip_code,
)
from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
)
from odp.models import compute_row_fingerprint

WI_SOURCE_SYSTEM = "wi_ethics"
WI_TZ = ZoneInfo("America/Chicago")

# Strictly robots.txt-allowed URLs (NEVER use disallowed `/browse-data/report/`!)
WI_OFFICIAL_REGISTRANTS_URL = "https://campaignfinance.wi.gov/browse-data/registrants"
WI_OFFICIAL_REPORTS_URL = "https://campaignfinance.wi.gov/browse-data/reports"

_REPORT_ID_RE = re.compile(r"\(ID:\s*(\d+)\)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}\b")
_TRAILING_COUNTRY_RE = re.compile(r",?\s*\b(?:United\s+States|USA|US)\s*$", re.IGNORECASE)

# Threshold above which iter_wi_ethics_parsed_batches shards to temp files for bounded RAM
_DISK_SHARD_THRESHOLD_BYTES = 15 * 1024 * 1024
_NUM_SHARDS = 16


def official_committee_url(agency_filer_id: str) -> str:
    return WI_OFFICIAL_REGISTRANTS_URL


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    return WI_OFFICIAL_REPORTS_URL


def parse_wi_cents(raw: Any) -> int:
    """Parse Wisconsin CFIS dollar strings into exact integer cents."""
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


def parse_wi_date(raw: Any) -> date | None:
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


def parse_wi_iso_datetime(raw: Any) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=WI_TZ).astimezone(timezone.utc)
    except ValueError:
        d = parse_wi_date(s)
        if d:
            return datetime(d.year, d.month, d.day, tzinfo=WI_TZ).astimezone(timezone.utc)
        return None


def _scrub_contact_pii(val: str | None) -> str | None:
    """Strip any email addresses or phone numbers from public allowlisted fields."""
    if not val:
        return None
    cleaned = _EMAIL_RE.sub("", val)
    cleaned = _PHONE_RE.sub("", cleaned)
    cleaned = " ".join(cleaned.split()).strip(" ,;-")
    return cleaned if cleaned else None


def _normalize_wi_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    u = s.upper().rstrip(".")
    if u in ("NA", "N/A", "NONE", "XX", "ZZ", "UN", "UNK", "-"):
        return None
    if u in ("D.", "D.C.", "D.C"):
        return "DC"
    st = normalize_state(u)
    if not st or st not in VALID_STATE_CODES:
        return None
    return st


def _normalize_wi_zip(raw: Any) -> str | None:
    z = sanitize_zip_code(raw)
    if not z:
        return None
    digits = re.sub(r"[^0-9]", "", z)
    if len(digits) == 9:
        return f"{digits[:5]}-{digits[5:]}"
    return z[:10]


def parse_wi_multiline_address(
    raw_addr: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Parse Wisconsin CFIS multiline `Registrant Address` into:
        (raw_street_address, city, state, zip_code)

    All street lines are isolated strictly in `raw_street_address` ONLY and NEVER leak
    into `city`, `state`, or `zip_code`. Any email/phone tokens are stripped completely.
    """
    if not raw_addr:
        return None, None, None, None
    raw_lines = [ln.strip() for ln in str(raw_addr).splitlines() if ln.strip()]
    if not raw_lines:
        return None, None, None, None

    street_lines: list[str] = []
    if len(raw_lines) >= 2:
        street_lines.extend(raw_lines[:-1])
        tail = _TRAILING_COUNTRY_RE.sub("", raw_lines[-1]).strip().rstrip(",").strip()
    else:
        tail = _TRAILING_COUNTRY_RE.sub("", raw_lines[0]).strip().rstrip(",").strip()

    extra_street, raw_city, raw_state, raw_zip = parse_comma_address(tail)
    if extra_street:
        street_lines.append(extra_street)

    city_clean = _scrub_contact_pii(raw_city)
    city, leaked_city_street = sanitize_city_field(city_clean)
    if leaked_city_street:
        street_lines.append(leaked_city_street)

    state = _normalize_wi_state(raw_state)
    zip_code = _normalize_wi_zip(raw_zip)
    raw_street = ", ".join(s for s in street_lines if s) or None
    return raw_street, city, state, zip_code


def _sanitize_wi_tx_address(
    addr1: Any,
    addr2: Any,
    raw_city: Any,
    raw_state: Any,
    raw_zip: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    street_parts = [s for s in (clean_str(addr1), clean_str(addr2)) if s]
    raw_street = ", ".join(street_parts) if street_parts else None

    city_input = _scrub_contact_pii(clean_str(raw_city))
    if city_input:
        city_input = city_input.strip(" ,") or None
    city, leaked_street = sanitize_city_field(city_input)
    if leaked_street:
        raw_street = (
            f"{raw_street}; {leaked_street}"
            if raw_street and leaked_street not in raw_street
            else (raw_street or leaked_street)
        )

    state = _normalize_wi_state(raw_state)
    zip_code = _normalize_wi_zip(raw_zip)
    return raw_street, city, state, zip_code


def map_wi_committee_type(raw_type: str | None) -> str:
    low = (clean_str(raw_type) or "").lower()
    if "independent expenditure" in low or "express advocacy" in low:
        return "ie_pac"
    if "party" in low or "legislative campaign" in low:
        return "party"
    if "referendum" in low or "recall" in low:
        return "ballot_question"
    if "pac" in low or "conduit" in low:
        return "pac"
    return "candidate"


def map_wi_report_family(report_name: str | None) -> tuple[str, bool]:
    """Map a Wisconsin CFIS report name into `(report_family, is_fast_notice)`."""
    low = (clean_str(report_name) or "").lower()
    if "72-hour" in low or "72 hour" in low:
        if "independent expenditure" in low or "express advocacy" in low:
            return "ie_misc", True
        return "late_notice", True
    if "termination" in low:
        return "dissolution", False
    if "special" in low:
        return "special_election", False
    if "pre-primary" in low or "pre primary" in low:
        return "pre_primary", False
    if "pre-election" in low or "pre election" in low:
        return "pre_election", False
    if "september" in low:
        return "quarterly", False
    if "continuing" in low:
        return "semiannual", False
    return "periodic", False


def _normalize_party(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s or s in ("-", "'-", "None", "N/A", "Unknown"):
        return None
    return s


def _parse_ballot_office_district(raw: Any) -> tuple[str | None, str | None]:
    s = clean_str(raw)
    if not s:
        return None, None
    # Format: "2027 Spring General (Date: ..., Type: Election) - Circuit Court / Oconto County / Branch 01"
    if " - " in s:
        tail = s.split(" - ", 1)[1].strip()
    else:
        tail = s
    parts = [p.strip() for p in tail.split("/") if p.strip()]
    office = _scrub_contact_pii(parts[0]) if parts else None
    district = _scrub_contact_pii(" / ".join(parts[1:])) if len(parts) > 1 else None
    return office, district


def _split_candidate_name(raw: Any) -> tuple[str | None, str | None]:
    s = _scrub_contact_pii(clean_str(raw))
    if not s:
        return None, None
    if "," in s:
        last, rest = [p.strip() for p in s.split(",", 1)]
        first = rest.split()[0] if rest.split() else None
        return first, last or None
    tokens = s.split()
    if len(tokens) == 1:
        return None, tokens[0]
    return tokens[0], tokens[-1]


def _map_entity_kind(raw_type: str | None) -> Literal["individual", "committee", "organization", "unknown"]:
    low = (clean_str(raw_type) or "").lower()
    if not low:
        return "unknown"
    if "individual" in low or "candidate" in low or "self" in low:
        return "individual"
    if "registrant" in low or "committee" in low or "pac" in low or "party" in low or "conduit" in low:
        return "committee"
    return "organization"


def _classify_wi_transaction(
    row: dict[str, Any],
) -> tuple[
    Literal["in", "out", "info"],
    str,
    str,
    str,
    bool,
    Literal[
        "contributor",
        "payee",
        "lender",
        "reimbursee",
        "intermediary",
        "targeted_candidate",
        "ballot_question",
        "filer_bank",
        "other",
    ],
]:
    """
    Classify a Wisconsin CFIS transaction into:
      `(direction, schedule, tx_code, tx_code_desc, is_excluded_from_cover, participant_role)`
    """
    tx_type_id = (clean_str(row.get("Transaction Type ID")) or "").strip()
    tx_type = (clean_str(row.get("Transaction Type")) or "").lower()
    tx_cat = clean_str(row.get("Transaction Category")) or ""
    cat_low = tx_cat.lower()
    stance = (clean_str(row.get("Support Stance")) or "").upper()

    is_contrib = tx_type_id == "1" or "contribution" in tx_type

    if is_contrib:
        if "in-kind" in cat_low or "in kind" in cat_low or "non-monetary" in cat_low:
            return "in", "inkind", "WI_CON_INKIND", f"In-Kind Contribution ({tx_cat})", True, "contributor"
        if "loan forgiven" in cat_low:
            return "in", "loans", "WI_LOAN_FORGIVEN", f"Loan Forgiven ({tx_cat})", True, "lender"
        if "loan" in cat_low:
            return "in", "loans", "WI_LOAN", f"Loan Received ({tx_cat})", True, "lender"
        if "returned" in cat_low:
            return "in", "adjustments", "WI_RETURNED_CON", f"Returned Contribution ({tx_cat})", True, "contributor"
        if "conduit" in cat_low:
            return "in", "contributions", "WI_CON_CONDUIT", "Conduit Contribution", False, "contributor"
        if "unitemized" in cat_low:
            return "in", "contributions", "WI_CON_UNITEM", "Unitemized Contributions", False, "contributor"
        if "monetary" in cat_low:
            return "in", "contributions", "WI_CON_MON", "Monetary Contribution", False, "contributor"
        desc = tx_cat or "Other Receipt"
        return "in", "contributions", "WI_OTHER_REC", desc, False, "contributor"

    # Disbursement (Transaction Type ID == 2)
    if "incurred independent expenditure paid" in cat_low:
        return "out", "debts", "WI_IE_INCURRED_PAID", "Incurred Independent Expenditure Paid", True, "payee"
    if "incurred independent expenditure" in cat_low:
        return "out", "ie_direct", "WI_IE_INCURRED", "Incurred Independent Expenditure", True, "payee"
    if "independent expenditure" in cat_low or stance in ("FOR", "AGAINST"):
        desc = tx_cat or "Independent Expenditure"
        return "out", "ie_direct", "WI_IE", desc, False, "payee"
    if "incurred obligation paid" in cat_low:
        return "out", "debts", "WI_DEBT_PAID", "Incurred Obligation Paid", True, "payee"
    if "incurred obligation" in cat_low:
        return "out", "debts", "WI_DEBT", "Incurred Obligation", True, "payee"
    if "loan payment" in cat_low or "loan repay" in cat_low:
        return "out", "loan_payments", "WI_LOAN_PAY", f"Loan Repayment ({tx_cat})", True, "lender"
    if "in-kind" in cat_low or "in kind" in cat_low or "non-monetary" in cat_low:
        return "out", "inkind", "WI_EXP_INKIND", f"In-Kind Disbursement ({tx_cat})", True, "payee"
    if "returned" in cat_low:
        return "out", "adjustments", "WI_RETURNED_EXP", f"Returned Contribution ({tx_cat})", True, "payee"
    if "unitemized" in cat_low:
        return "out", "expenditures", "WI_EXP_UNITEM", "Unitemized Disbursements", False, "payee"
    if "contribution to committee" in cat_low:
        return "out", "expenditures", "WI_EXP_COMM", f"Contribution to Committee ({tx_cat})", False, "payee"
    desc = tx_cat or "Monetary Disbursement"
    return "out", "expenditures", "WI_EXP_MON", desc, False, "payee"


def _build_wi_line(
    row: dict[str, Any],
    *,
    version_id: str,
    tx_id: str,
    comm_name_to_ns: dict[str, str],
) -> ReportedLineDTO:
    direction, schedule, tx_code, tx_desc, is_excluded, role = _classify_wi_transaction(row)
    tx_date = parse_wi_date(row.get("Date"))
    amount_cents = parse_wi_cents(row.get("Amount"))

    if direction == "in":
        p_name = _scrub_contact_pii(
            clean_str(row.get("Contributor Name (-> Related Payer Name if applicable)"))
        ) or ("Unitemized Contributors" if tx_code == "WI_CON_UNITEM" else "Unknown Contributor")
        p_type = row.get("Contributor Entity Type")
        raw_street, city, state, zip_code = _sanitize_wi_tx_address(
            row.get("Contributor Address 1"),
            row.get("Contributor Address 2"),
            row.get("Contributor City"),
            row.get("Contributor State"),
            row.get("Contributor Zip"),
        )
        occupation = _scrub_contact_pii(clean_str(row.get("Contributor Occupation")))
    else:
        p_name = _scrub_contact_pii(clean_str(row.get("Payee Name"))) or (
            "Unitemized Payees" if tx_code == "WI_EXP_UNITEM" else "Unknown Payee"
        )
        p_type = row.get("Payee Entity Type")
        raw_street, city, state, zip_code = _sanitize_wi_tx_address(
            row.get("Payee Address 1"),
            row.get("Payee Address 2"),
            row.get("Payee City"),
            row.get("Payee State"),
            row.get("Payee Zip"),
        )
        occupation = None

    entity_kind = _map_entity_kind(p_type)
    p_first: str | None = None
    p_last: str | None = None
    if entity_kind == "individual":
        p_first, p_last = _split_candidate_name(p_name)

    # Link committee-to-committee transactions if participant matches a registered WI committee
    participant_ns_comm = comm_name_to_ns.get(p_name.lower()) if entity_kind == "committee" else None

    # Targeted Independent Expenditure attribution (`Support Stance` + `Related Entity`)
    targeted_name: str | None = None
    targeted_ns_id: str | None = None
    is_supported: bool | None = None
    if schedule == "ie_direct":
        stance = (clean_str(row.get("Support Stance")) or "").upper()
        if stance == "FOR":
            is_supported = True
        elif stance == "AGAINST":
            is_supported = False

        rel_entity = _scrub_contact_pii(clean_str(row.get("Related Entity")))
        ballot_name = _scrub_contact_pii(clean_str(row.get("Related Ballot Event Name")))
        rel_office = _scrub_contact_pii(clean_str(row.get("Related Office")))
        if rel_entity:
            targeted_name = rel_entity
            targeted_ns_id = comm_name_to_ns.get(rel_entity.lower())
        elif ballot_name:
            targeted_name = ballot_name
        elif rel_office:
            targeted_name = rel_office

    purpose_parts = [
        _scrub_contact_pii(clean_str(row.get("Transaction Purpose"))),
        _scrub_contact_pii(clean_str(row.get("Comment"))),
    ]
    purpose = " — ".join(p for p in purpose_parts if p) or None

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        participant_name=p_name,
        city=city,
        state=state,
        zip_code=zip_code,
        purpose_description=purpose,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
    )

    return ReportedLineDTO(
        version_id=version_id,
        source_system=WI_SOURCE_SYSTEM,
        agency_item_id=tx_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=p_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        participant_ns_committee_id=participant_ns_comm,
        targeted_candidate_ns_id=targeted_ns_id,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="transactions",
        row_locator=f"wi_ethics:tx:{tx_id}",
    )


def _iter_tx_csv_files(tx_path: Path) -> list[Path]:
    if tx_path.is_dir():
        return sorted(p for p in tx_path.glob("*.csv") if p.is_file())
    return [tx_path] if tx_path.is_file() else []


def _parse_committees_csv(
    committees_path: Path | None,
) -> tuple[dict[str, CommitteeDTO], dict[str, bool], dict[str, str]]:
    """
    Parse `committees.csv` into:
      - `committees_by_id`: Registrant ID -> CommitteeDTO (with Email/Phone completely dropped!)
      - `has_segregated_by_id`: Registrant ID -> bool (`Has a segregated fund == 'Yes'`)
      - `comm_name_to_ns`: lowercase committee name -> `committee_ns_id`
    """
    committees_by_id: dict[str, CommitteeDTO] = {}
    has_segregated_by_id: dict[str, bool] = {}
    comm_name_to_ns: dict[str, str] = {}

    if committees_path is None or not committees_path.is_file():
        return committees_by_id, has_segregated_by_id, comm_name_to_ns

    with committees_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        for row in csv.DictReader(fh):
            rid = clean_str(row.get("Registrant ID"))
            if not rid:
                continue
            name = _scrub_contact_pii(clean_str(row.get("Registrant Name"))) or f"WI Registrant {rid}"
            # NEVER read Registrant Email or Registrant Phone!
            raw_street, city, state, zip_code = parse_wi_multiline_address(
                row.get("Registrant Address")
            )
            raw_type = clean_str(row.get("Registrant Type"))
            ctype = map_wi_committee_type(raw_type)
            cand_first, cand_last = (
                _split_candidate_name(row.get("Candidate Name"))
                if ctype == "candidate"
                else (None, None)
            )
            office, district = _parse_ballot_office_district(row.get("Ballot events"))
            party = _normalize_party(row.get("Registrant Party"))
            reg_date = parse_wi_date(row.get("Registrant Registration date"))
            status = (clean_str(row.get("Registrant Status")) or "").lower()
            is_active = status not in ("terminated", "inactive", "closed", "dissolved")
            has_seg = (clean_str(row.get("Has a segregated fund")) or "").lower() == "yes"

            ns_id = f"{WI_SOURCE_SYSTEM}:committee:{rid}"
            committees_by_id[rid] = CommitteeDTO(
                committee_ns_id=ns_id,
                source_system=WI_SOURCE_SYSTEM,
                agency_filer_id=rid,
                name=name,
                candidate_first_name=cand_first,
                candidate_last_name=cand_last,
                account_type_code=raw_type,
                committee_type=ctype,
                office_sought=office,
                district_name=district,
                party=party,
                city=city,
                state=state or "WI",
                zip_code=zip_code,
                raw_street_address=raw_street,
                organization_date=reg_date,
                is_active=is_active,
                official_url=official_committee_url(rid),
            )
            has_segregated_by_id[rid] = has_seg
            comm_name_to_ns[name.lower()] = ns_id

    return committees_by_id, has_segregated_by_id, comm_name_to_ns


def _fallback_committee_from_row(rid: str, row: dict[str, Any]) -> CommitteeDTO:
    name = _scrub_contact_pii(clean_str(row.get("Registrant Name"))) or f"WI Registrant {rid}"
    raw_street, city, state, zip_code = parse_wi_multiline_address(row.get("Registrant Address"))
    raw_type = clean_str(row.get("Registrant Type"))
    return CommitteeDTO(
        committee_ns_id=f"{WI_SOURCE_SYSTEM}:committee:{rid}",
        source_system=WI_SOURCE_SYSTEM,
        agency_filer_id=rid,
        name=name,
        account_type_code=raw_type,
        committee_type=map_wi_committee_type(raw_type),
        party=_normalize_party(row.get("Registrant Party")),
        city=city,
        state=state or "WI",
        zip_code=zip_code,
        raw_street_address=raw_street,
        is_active=True,
        official_url=official_committee_url(rid),
    )


def _clamp_period_date(d: date | None) -> date | None:
    """Reject WI sentinel dates (`01/01/2000`, `12/31/2099`) on Termination Reports."""
    if d is None or d.year < 2005 or d.year > 2050:
        return None
    return d


def _quarter_bounds(year: int, quarter: int) -> tuple[date, date]:
    start_month = (quarter - 1) * 3 + 1
    end_month = start_month + 2
    last_day = py_calendar.monthrange(year, end_month)[1]
    return date(year, start_month, 1), date(year, end_month, last_day)


def parse_wi_recent_stubs(
    trpc_results: list[dict[str, Any]],
    *,
    cycle_year: int = 2026,
) -> list[RecentFilingStub]:
    """Convert `publicFrontendApi.getReports` JSON items into Fast Tier `RecentFilingStub` DTOs."""
    stubs: list[RecentFilingStub] = []
    for item in trpc_results:
        if not isinstance(item, dict):
            continue
        rid = str(item.get("id") or "").strip()
        if not rid:
            continue
        report_name = _scrub_contact_pii(clean_str(item.get("name"))) or f"Wisconsin Report {rid}"
        comm = item.get("committee") or {}
        filer_id = clean_str(comm.get("assignedCommitteeId"))
        if not filer_id:
            continue
        entity = comm.get("entity") or {}
        comm_name = _scrub_contact_pii(clean_str(entity.get("name"))) or f"WI Registrant {filer_id}"

        filed_at = parse_wi_iso_datetime(item.get("latestSubmissionAt"))
        submissions = item.get("reportSubmissions") or []
        latest_sub = submissions[0] if isinstance(submissions, list) and submissions else {}
        report_type_obj = latest_sub.get("reportType") if isinstance(latest_sub, dict) else {}
        report_type_code = clean_str((report_type_obj or {}).get("code")) or "WI_CF"
        is_seg = bool((report_type_obj or {}).get("isSegregatedFund"))
        is_amendment = isinstance(submissions, list) and len(submissions) > 1

        family, is_fast_notice = map_wi_report_family(report_name)
        if is_seg and not is_fast_notice:
            family = "segregated_fund"

        # Infer filing_year from report_name or latestSubmissionAt
        yr_match = re.search(r"\b(20\d{2})\b", report_name)
        filing_year = int(yr_match.group(1)) if yr_match else (filed_at.year if filed_at else cycle_year)
        if filing_year < cycle_year:
            continue

        stubs.append(
            RecentFilingStub(
                source_system=WI_SOURCE_SYSTEM,
                agency_filing_id=rid,
                agency_amendment_id="",
                agency_filer_id=filer_id,
                committee_ns_id=f"{WI_SOURCE_SYSTEM}:committee:{filer_id}",
                committee_name=comm_name,
                agency_report_type_id=report_type_code,
                agency_report_type_desc=report_name,
                report_family=family,
                is_fast_notice=is_fast_notice,
                filing_year=filing_year,
                period_start=None,
                period_end=None,
                agency_filed_at=filed_at,
                is_amendment=is_amendment,
                previous_agency_filing_id=None,
                raised_cents=0,
                spent_cents=0,
                official_url=official_filing_url(rid, is_misc=(family == "ie_misc")),
                raw_payload={"report_id": rid, "is_segregated_fund": is_seg},
            )
        )
    return stubs


def iter_wi_ethics_parsed_batches(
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
    Stream-parse Wisconsin Ethics Commission CFIS exports (`committees`, `reports`, `transactions`)
    into chunked `ParsedBatch` DTOs with bounded RAM (disk-sharded by Registrant ID on large files)
    and mathematically guaranteed zero overlapping unlinked periods (`unresolved == 0`).
    """
    committees_by_id, has_segregated_by_id, comm_name_to_ns = _parse_committees_csv(
        file_paths.get("committees")
    )

    # Load report metadata index from reports.csv
    reports_all: dict[str, dict[str, Any]] = {}
    cycle_report_ids: set[str] = set()
    reports_path = file_paths.get("reports")
    if reports_path is not None and reports_path.is_file():
        with reports_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                rid = clean_str(row.get("ID"))
                reg_id = clean_str(row.get("Registrant ID"))
                if not rid or not reg_id:
                    continue
                p_start = _clamp_period_date(parse_wi_date(row.get("Period start")))
                p_end = _clamp_period_date(parse_wi_date(row.get("Period end")))
                updated_d = parse_wi_date(row.get("Updated at"))
                rname = _scrub_contact_pii(clean_str(row.get("Report name"))) or f"Wisconsin Report {rid}"
                reports_all[rid] = {
                    "id": rid,
                    "registrant_id": reg_id,
                    "report_name": rname,
                    "period_start": p_start,
                    "period_end": p_end,
                    "updated_date": updated_d,
                    "amended": (clean_str(row.get("Amended")) or "").lower() == "yes",
                    "submissions": int(row["Number of submissions"])
                    if (row.get("Number of submissions") or "").strip().isdigit()
                    else 1,
                }
                if reg_id not in committees_by_id:
                    c_dto = _fallback_committee_from_row(reg_id, row)
                    committees_by_id[reg_id] = c_dto
                    comm_name_to_ns.setdefault(c_dto.name.lower(), c_dto.committee_ns_id)

                # Include all reports whose activity period ends in cycle_year (captures Spring/July/Fall/72h)
                # plus Termination Reports filed in cycle_year (whose raw period is sentinel 2000..2099)
                if p_end is not None and p_end.year == cycle_year:
                    cycle_report_ids.add(rid)
                elif "termination" in rname.lower() and updated_d is not None and updated_d.year == cycle_year:
                    cycle_report_ids.add(rid)

    tx_path = file_paths.get("transactions")
    tx_files = _iter_tx_csv_files(tx_path) if tx_path is not None else []
    total_tx_bytes = sum(p.stat().st_size for p in tx_files)
    use_disk_shards = total_tx_bytes >= _DISK_SHARD_THRESHOLD_BYTES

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
            source_system=WI_SOURCE_SYSTEM,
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

    def _process_committee_group(
        reg_id: str,
        report_ids_for_comm: set[str],
        tx_by_report_id: dict[str, list[tuple[str, dict[str, Any]]]],
        synth_tx_by_quarter: dict[int, list[tuple[str, dict[str, Any]]]],
    ) -> Iterator[ParsedBatch]:
        nonlocal latest_filed
        comm_dto = committees_by_id.get(reg_id)
        if comm_dto is None:
            comm_dto = CommitteeDTO(
                committee_ns_id=f"{WI_SOURCE_SYSTEM}:committee:{reg_id}",
                source_system=WI_SOURCE_SYSTEM,
                agency_filer_id=reg_id,
                name=f"WI Registrant {reg_id}",
                committee_type="candidate",
                state="WI",
                is_active=True,
                official_url=official_committee_url(reg_id),
            )
        comm_ns_id = comm_dto.committee_ns_id
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            chunk_committees.append(comm_dto)

        has_seg = has_segregated_by_id.get(reg_id, False)

        # Build candidate report specs sorted chronologically by (updated_date, numeric_id)
        def _sort_key(rid_str: str) -> tuple[date, int, str]:
            rm = reports_all.get(rid_str)
            ud = rm["updated_date"] if rm and rm.get("updated_date") else date(cycle_year, 1, 1)
            nid = int(rid_str) if rid_str.isdigit() else 0
            return (ud, nid, rid_str)

        sorted_rids = sorted(report_ids_for_comm, key=_sort_key)

        # Resolve any overlapping same-family non-notice periods deterministically (0 unresolved!):
        # - For committees with `Has a segregated fund == Yes`, route the 2nd account report to
        #   `report_family='segregated_fund'`
        # - Otherwise chain `previous_agency_filing_id` to the prior overlapping report ID!
        active_by_family: dict[str, list[tuple[date, date, str, str]]] = defaultdict(list)

        for rid_str in sorted_rids:
            rm = reports_all.get(rid_str)
            raw_rows = tx_by_report_id.get(rid_str, [])
            if rm is not None:
                rname = rm["report_name"]
                p_start = rm["period_start"]
                p_end = rm["period_end"]
                updated_d = rm["updated_date"]
                is_amended = rm["amended"]
                subs = rm["submissions"]
            else:
                rname = f"Wisconsin Report {rid_str}"
                p_start = None
                p_end = None
                updated_d = None
                is_amended = False
                subs = 1

            family, is_fast_notice = map_wi_report_family(rname)

            # Determine tx date range for sentinel/missing periods
            tx_dates = [
                d
                for _, r in raw_rows
                if (d := parse_wi_date(r.get("Date"))) is not None
            ]
            if p_start is None:
                p_start = min(tx_dates) if tx_dates else (updated_d or date(cycle_year, 1, 1))
            if p_end is None:
                p_end = max(tx_dates) if tx_dates else (updated_d or p_start)
            if p_end < p_start:
                p_end = p_start

            prev_filing_id: str | None = None
            lr_id = f"{WI_SOURCE_SYSTEM}:logical:{rid_str}"
            version_status: Literal["original", "full_replacement", "delta_amendment", "withdrawal", "unresolved"] = "original"

            if not is_fast_notice and family not in ("ie_misc",):
                overlapping = [
                    entry
                    for entry in active_by_family[family]
                    if entry[0] <= p_end and p_start <= entry[1]
                ]
                if overlapping:
                    seg_overlapping = [
                        entry
                        for entry in active_by_family["segregated_fund"]
                        if entry[0] <= p_end and p_start <= entry[1]
                    ]
                    if has_seg and not seg_overlapping:
                        family = "segregated_fund"
                        active_by_family[family].append((p_start, p_end, rid_str, lr_id))
                    else:
                        # Chain onto the most recent overlapping report of the same family
                        prior_start, prior_end, prior_rid, prior_lr_id = overlapping[-1]
                        prev_filing_id = prior_rid
                        lr_id = prior_lr_id
                        version_status = "full_replacement"
                        # Replace prior entry in active_by_family with this superseding report
                        active_by_family[family] = [
                            e for e in active_by_family[family] if e[2] != prior_rid
                        ]
                        active_by_family[family].append((p_start, p_end, rid_str, lr_id))
                else:
                    active_by_family[family].append((p_start, p_end, rid_str, lr_id))

            version_id = f"{WI_SOURCE_SYSTEM}:report:{rid_str}"
            lines_for_version: list[ReportedLineDTO] = []
            raised_cents = 0
            spent_cents = 0
            loans_cents = 0
            debts_cents = 0
            inkind_cents = 0
            unitemized_raised_cents = 0
            unitemized_spent_cents = 0
            seen_item_sched: set[tuple[str, str]] = set()

            for tx_id, tx_row in raw_rows:
                ln = _build_wi_line(
                    tx_row,
                    version_id=version_id,
                    tx_id=tx_id,
                    comm_name_to_ns=comm_name_to_ns,
                )
                key = (ln.schedule, ln.agency_item_id)
                if key in seen_item_sched:
                    continue
                seen_item_sched.add(key)
                lines_for_version.append(ln)

                if not ln.is_subitem and not ln.is_excluded_from_cover:
                    if ln.direction == "in":
                        raised_cents += ln.amount_cents
                        if ln.tx_code == "WI_CON_UNITEM":
                            unitemized_raised_cents += ln.amount_cents
                    elif ln.direction == "out":
                        spent_cents += ln.amount_cents
                        if ln.tx_code == "WI_EXP_UNITEM":
                            unitemized_spent_cents += ln.amount_cents
                else:
                    if ln.tx_code in ("WI_LOAN", "WI_LOAN_FORGIVEN"):
                        loans_cents += ln.amount_cents
                    elif ln.tx_code in ("WI_DEBT", "WI_IE_INCURRED"):
                        debts_cents += ln.amount_cents
                    elif ln.tx_code == "WI_CON_INKIND":
                        inkind_cents += ln.amount_cents

            eff_d = updated_d or (max(tx_dates) if tx_dates else p_end)
            filed_dt = datetime(eff_d.year, eff_d.month, eff_d.day, tzinfo=WI_TZ).astimezone(
                timezone.utc
            )
            if latest_filed is None or filed_dt > latest_filed:
                latest_filed = filed_dt

            filing_yr = p_end.year if p_end else cycle_year
            if filing_yr < 2005 or filing_yr > 2050:
                filing_yr = cycle_year

            lr = LogicalReportDTO(
                logical_report_id=lr_id,
                source_system=WI_SOURCE_SYSTEM,
                committee_ns_id=comm_ns_id,
                report_family=family,
                agency_report_type_id=family.upper(),
                agency_report_type_desc=rname,
                is_fast_notice=is_fast_notice,
                filing_year=filing_yr,
                period_start=p_start,
                period_end=p_end,
            )
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=WI_SOURCE_SYSTEM,
                agency_filing_id=rid_str,
                agency_amendment_id="",
                previous_agency_filing_id=prev_filing_id,
                version_status=version_status,
                amendment_reason=f"Amended ({subs} submissions)" if is_amended and subs > 1 else None,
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
                official_url=official_filing_url(rid_str, is_misc=(family == "ie_misc")),
                dataset_name="reports",
                row_locator=f"wi_ethics:report:{rid_str}",
                excluded_schedules=[],
            )
            chunk_lrs.append(lr)
            chunk_versions.append(rv)
            chunk_lines.extend(lines_for_version)
            flushed = _flush_if_needed()
            if flushed is not None:
                yield flushed

        # Emit synthetic quarterly fallback ledgers for any 2026 transactions without a Report ID
        for q in sorted(synth_tx_by_quarter.keys()):
            raw_rows = synth_tx_by_quarter[q]
            p_start, p_end = _quarter_bounds(cycle_year, q)
            agency_fid = f"{reg_id}:{cycle_year}-Q{q}:UNASSIGNED"
            lr_id = f"{WI_SOURCE_SYSTEM}:logical:{agency_fid}"
            version_id = f"{WI_SOURCE_SYSTEM}:report:{agency_fid}"

            lines_for_version = []
            raised_cents = 0
            spent_cents = 0
            loans_cents = 0
            debts_cents = 0
            inkind_cents = 0
            max_d: date | None = None
            for tx_id, tx_row in raw_rows:
                ln = _build_wi_line(
                    tx_row,
                    version_id=version_id,
                    tx_id=tx_id,
                    comm_name_to_ns=comm_name_to_ns,
                )
                lines_for_version.append(ln)
                if ln.tx_date and (max_d is None or ln.tx_date > max_d):
                    max_d = ln.tx_date
                if not ln.is_subitem and not ln.is_excluded_from_cover:
                    if ln.direction == "in":
                        raised_cents += ln.amount_cents
                    elif ln.direction == "out":
                        spent_cents += ln.amount_cents
                else:
                    if ln.tx_code in ("WI_LOAN", "WI_LOAN_FORGIVEN"):
                        loans_cents += ln.amount_cents
                    elif ln.tx_code in ("WI_DEBT", "WI_IE_INCURRED"):
                        debts_cents += ln.amount_cents
                    elif ln.tx_code == "WI_CON_INKIND":
                        inkind_cents += ln.amount_cents

            eff_d = max_d or p_end
            filed_dt = datetime(eff_d.year, eff_d.month, eff_d.day, tzinfo=WI_TZ).astimezone(
                timezone.utc
            )
            lr = LogicalReportDTO(
                logical_report_id=lr_id,
                source_system=WI_SOURCE_SYSTEM,
                committee_ns_id=comm_ns_id,
                report_family="unassigned_ledger",
                agency_report_type_id=f"WI_Q{q}",
                agency_report_type_desc=f"Wisconsin {cycle_year} Q{q} Unassigned Transactions",
                is_fast_notice=False,
                filing_year=cycle_year,
                period_start=p_start,
                period_end=p_end,
            )
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=WI_SOURCE_SYSTEM,
                agency_filing_id=agency_fid,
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
                debts_cents=debts_cents,
                inkind_cents=inkind_cents,
                official_url=official_filing_url(agency_fid),
                dataset_name="transactions",
                row_locator=f"wi_ethics:report:{agency_fid}",
            )
            chunk_lrs.append(lr)
            chunk_versions.append(rv)
            chunk_lines.extend(lines_for_version)
            flushed = _flush_if_needed()
            if flushed is not None:
                yield flushed

    # Map cycle_report_ids by Registrant ID so 0-transaction 2026 reports are also emitted cleanly!
    reports_by_reg: dict[str, set[str]] = defaultdict(set)
    for rid in cycle_report_ids:
        reg_id = reports_all[rid]["registrant_id"]
        reports_by_reg[reg_id].add(rid)

    def _shard_index(reg_id: str) -> int:
        return int(hashlib.md5(reg_id.encode("utf-8")).hexdigest(), 16) % _NUM_SHARDS

    if use_disk_shards:
        with tempfile.TemporaryDirectory(prefix="wi_ethics_shards_") as tmpdir:
            shard_paths = [Path(tmpdir) / f"shard_{i:02d}.jsonl" for i in range(_NUM_SHARDS)]
            shard_handles = [p.open("w", encoding="utf-8") for p in shard_paths]
            seen_tx_ids: set[str] = set()
            reg_ids_with_tx: set[str] = set()
            try:
                for tx_file in tx_files:
                    with tx_file.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                        for row in csv.DictReader(fh):
                            tx_id = clean_str(row.get("ID"))
                            if not tx_id or tx_id in seen_tx_ids:
                                continue
                            tx_date = parse_wi_date(row.get("Date"))
                            if tx_date is None or tx_date.year != cycle_year:
                                continue
                            reg_id = clean_str(row.get("Registrant ID"))
                            if not reg_id:
                                continue
                            seen_tx_ids.add(tx_id)
                            reg_ids_with_tx.add(reg_id)
                            if reg_id not in committees_by_id:
                                c_dto = _fallback_committee_from_row(reg_id, row)
                                committees_by_id[reg_id] = c_dto
                                comm_name_to_ns.setdefault(c_dto.name.lower(), c_dto.committee_ns_id)

                            rids = _REPORT_ID_RE.findall(row.get("Reports") or "")
                            for r_id in rids:
                                reports_by_reg[reg_id].add(r_id)

                            # Strip None extra key if malformed CSV row
                            clean_row = {k: v for k, v in row.items() if k is not None}
                            sidx = _shard_index(reg_id)
                            shard_handles[sidx].write(
                                json.dumps([reg_id, tx_id, rids, clean_row], separators=(",", ":"))
                                + "\n"
                            )
            finally:
                for fh in shard_handles:
                    fh.close()

            # Group all Registrant IDs by shard so every committee (with or without txns) is processed once
            regs_per_shard: dict[int, set[str]] = defaultdict(set)
            for reg_id in set(reports_by_reg.keys()) | reg_ids_with_tx:
                regs_per_shard[_shard_index(reg_id)].add(reg_id)

            for sidx, spath in enumerate(shard_paths):
                tx_by_reg_rep: dict[str, dict[str, list[tuple[str, dict[str, Any]]]]] = defaultdict(
                    lambda: defaultdict(list)
                )
                synth_by_reg_q: dict[str, dict[int, list[tuple[str, dict[str, Any]]]]] = defaultdict(
                    lambda: defaultdict(list)
                )
                with spath.open("r", encoding="utf-8") as fh:
                    for line in fh:
                        reg_id, tx_id, rids, row_obj = json.loads(line)
                        if rids:
                            for r_id in rids:
                                tx_by_reg_rep[reg_id][r_id].append((tx_id, row_obj))
                        else:
                            d = parse_wi_date(row_obj.get("Date"))
                            q = ((d.month - 1) // 3 + 1) if d else 1
                            synth_by_reg_q[reg_id][q].append((tx_id, row_obj))

                for reg_id in sorted(regs_per_shard.get(sidx, set())):
                    yield from _process_committee_group(
                        reg_id,
                        reports_by_reg.get(reg_id, set()),
                        tx_by_reg_rep.get(reg_id, {}),
                        synth_by_reg_q.get(reg_id, {}),
                    )
    else:
        seen_tx_ids_mem: set[str] = set()
        tx_by_reg_rep_mem: dict[str, dict[str, list[tuple[str, dict[str, Any]]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        synth_by_reg_q_mem: dict[str, dict[int, list[tuple[str, dict[str, Any]]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        all_regs: set[str] = set(reports_by_reg.keys())

        for tx_file in tx_files:
            with tx_file.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                for row in csv.DictReader(fh):
                    tx_id = clean_str(row.get("ID"))
                    if not tx_id or tx_id in seen_tx_ids_mem:
                        continue
                    tx_date = parse_wi_date(row.get("Date"))
                    if tx_date is None or tx_date.year != cycle_year:
                        continue
                    reg_id = clean_str(row.get("Registrant ID"))
                    if not reg_id:
                        continue
                    seen_tx_ids_mem.add(tx_id)
                    all_regs.add(reg_id)
                    if reg_id not in committees_by_id:
                        c_dto = _fallback_committee_from_row(reg_id, row)
                        committees_by_id[reg_id] = c_dto
                        comm_name_to_ns.setdefault(c_dto.name.lower(), c_dto.committee_ns_id)

                    rids = _REPORT_ID_RE.findall(row.get("Reports") or "")
                    if rids:
                        for r_id in rids:
                            reports_by_reg[reg_id].add(r_id)
                            tx_by_reg_rep_mem[reg_id][r_id].append((tx_id, row))
                    else:
                        q = (tx_date.month - 1) // 3 + 1
                        synth_by_reg_q_mem[reg_id][q].append((tx_id, row))

        for reg_id in sorted(all_regs):
            yield from _process_committee_group(
                reg_id,
                reports_by_reg.get(reg_id, set()),
                tx_by_reg_rep_mem.get(reg_id, {}),
                synth_by_reg_q_mem.get(reg_id, {}),
            )

    final_batch = _flush_if_needed(force=True)
    if final_batch is not None:
        yield final_batch


def parse_wi_ethics_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse Wisconsin Ethics Commission CFIS CSVs into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_wi_ethics_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=100_000,
        max_lines_per_chunk=2_000_000,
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
        source_system=WI_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

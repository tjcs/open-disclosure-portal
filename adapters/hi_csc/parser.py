"""Canonical streaming parser converting Hawaii CSC Socrata exports into ODP DTOs."""

from __future__ import annotations

import csv
import hashlib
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

HI_SOURCE_SYSTEM = "hi_csc"

HI_PORTAL_HOME_URL = "https://hicscdata.hawaii.gov"
HI_CAND_DATASET_URL = "https://hicscdata.hawaii.gov/d/jexd-xbcg"
HI_NC_DATASET_URL = "https://hicscdata.hawaii.gov/d/rajm-32md"
HI_NC_EXPEND_DATASET_URL = "https://hicscdata.hawaii.gov/d/riiu-7d4b"

_TRUTHY = frozenset({"Y", "YES", "TRUE", "1"})

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"UNITEMIZED|HAWAII|LLP|LTD)\b",
    re.IGNORECASE,
)


def parse_hi_cents(raw: Any) -> int:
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


def parse_hi_date(raw: Any) -> date | None:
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


def parse_hi_datetime_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Socrata ISO timestamps e.g. '2026-10-31T02:12:21.405Z' or '2026-07-22T21:19:06.000'
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    d = parse_hi_date(s)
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
    """Combine street-level address lines strictly for isolated raw_street_address storage."""
    a1 = clean_str(addr1)
    a2 = clean_str(addr2)
    if a1 and a2:
        return f"{a1}, {a2}"
    return a1 or a2


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if not clean_id:
        return HI_PORTAL_HOME_URL
    base = HI_NC_DATASET_URL if clean_id.upper().startswith("NC") else HI_CAND_DATASET_URL
    return f"{base}?reg_no={clean_id}"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    reg_no = agency_filing_id.split(":", 1)[0].strip() if agency_filing_id else ""
    if is_misc:
        return f"{HI_NC_EXPEND_DATASET_URL}?reg_no={reg_no}" if reg_no else HI_NC_EXPEND_DATASET_URL
    return official_committee_url(reg_no)


def _split_last_first(name: str | None) -> tuple[str | None, str | None]:
    if not name or "," not in name:
        return None, None
    last_part, first_part = name.split(",", 1)
    last = clean_str(last_part)
    first = clean_str(first_part)
    if first and last:
        return first, last
    return None, None


def _infer_entity_kind(
    raw_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    rt = (raw_type or "").strip().lower()
    if "individual" in rt or "candidate" in rt or "immediate family" in rt:
        return "individual"
    if "committee" in rt or "party" in rt or "pac" in rt:
        return "committee"
    if any(
        tok in rt
        for tok in (
            "other entity",
            "vendor",
            "business",
            "corp",
            "llc",
            "union",
            "organization",
            "financial institution",
            "loan",
        )
    ):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if "," in name and not _NON_INDIVIDUAL_PATTERN.search(name):
        return "individual"
    return "unknown"


def _infer_hi_committee_type(
    reg_no: str,
    name: str,
    *,
    has_ie: bool = False,
) -> str:
    if reg_no.upper().startswith("CC"):
        return "candidate"
    upper = name.upper()
    if has_ie or "INDEPENDENT" in upper or "SUPER PAC" in upper:
        return "ie_pac"
    if "PARTY" in upper or "DEMOCRATIC PARTY" in upper or "REPUBLICAN PARTY" in upper:
        return "party"
    if "BALLOT" in upper or "INITIATIVE" in upper or "CHARTER" in upper:
        return "ballot_question"
    if reg_no.upper().startswith("NC"):
        return "pac"
    return "other"


def _parse_support_oppose(raw: Any) -> bool | None:
    s = (clean_str(raw) or "").lower()
    if not s:
        return None
    if s.startswith("sup") or s in ("s", "for"):
        return True
    if s.startswith("opp") or s in ("o", "against"):
        return False
    return None


def _clean_candidate_target(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    # Hawaii CSC appends '*' footnote markers to some candidate names (e.g. 'Anderson, Ikaika*')
    cleaned = s.rstrip("*").strip()
    return cleaned or None


def _row_item_hash(prefix: str, key_parts: list[str], occ: int) -> str:
    digest = hashlib.sha256("|".join(key_parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}:{occ}" if occ > 0 else f"{prefix}:{digest}"


def _read_csv_rows(file_path: Path | None) -> list[dict[str, str]]:
    if file_path is None or not file_path.exists():
        return []
    rows: list[dict[str, str]] = []
    with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not row:
                continue
            normalized = {
                (k.strip().lower() if k else ""): (v or "")
                for k, v in row.items()
                if k is not None
            }
            rows.append(normalized)
    return rows


def _build_line_for_role(
    role: str,
    row: dict[str, Any],
    version_id: str,
    occ_counter: dict[str, int],
) -> ReportedLineDTO:
    amt_cents = parse_hi_cents(row.get("amount"))
    tx_date = parse_hi_date(row.get("date"))
    date_raw = clean_str(row.get("date")) or ""
    city = clean_str(row.get("city"))
    state = normalize_state(row.get("state"))
    zip_code = (clean_str(row.get("zip_code")) or "")[:10] or None

    if role in ("cand_contributions", "nc_contributions"):
        name = clean_str(row.get("contributor_name")) or "Unknown Contributor"
        ctype = clean_str(row.get("contributor_type"))
        ekind = _infer_entity_kind(ctype, name)
        first, last = _split_last_first(name) if ekind == "individual" else (None, None)
        is_nonmon = (clean_str(row.get("non_monetary_yes_or_no")) or "").upper() in _TRUTHY
        schedule = "inkind" if is_nonmon else "receipts"
        tx_code = "CONTRIB_NONMON" if is_nonmon else "CONTRIB"
        tx_desc = (
            clean_str(row.get("non_monetary_category")) or "Non-Monetary Contribution"
            if is_nonmon
            else (ctype or "Monetary Contribution")
        )
        purpose = clean_str(row.get("non_monetary_description")) if is_nonmon else None
        # CRITICAL PRIVACY: isolate street_address_1/2 (jexd-xbcg) and address_1/2 (rajm-32md);
        # NEVER copy mapping_address or location_1 into any public column!
        if role == "cand_contributions":
            raw_street = join_street_address(
                row.get("street_address_1"), row.get("street_address_2")
            )
            prefix = "hi:cc"
        else:
            raw_street = join_street_address(row.get("address_1"), row.get("address_2"))
            prefix = "hi:nc"

        base_key = [prefix, date_raw, str(amt_cents), name, city or "", state or "", tx_code]
        sig = "|".join(base_key)
        occ = occ_counter[sig]
        occ_counter[sig] = occ + 1
        item_id = _row_item_hash(prefix, base_key, occ)

        return ReportedLineDTO(
            version_id=version_id,
            source_system=HI_SOURCE_SYSTEM,
            agency_item_id=item_id,
            schedule=schedule,
            tx_code=tx_code,
            tx_code_desc=tx_desc,
            tx_date=tx_date,
            amount_cents=amt_cents,
            direction="in",
            is_subitem=False,
            is_excluded_from_cover=False,
            participant_role="contributor",
            entity_kind=ekind,
            participant_name=name,
            participant_first_name=first,
            participant_last_name=last,
            reported_employer=clean_str(row.get("employer")),
            reported_occupation=clean_str(row.get("occupation")),
            city=city,
            state=state,
            zip_code=zip_code,
            raw_street_address=raw_street,
            purpose_description=purpose,
            tender_type="In-Kind" if is_nonmon else "Monetary",
            dataset_name=role,
            row_locator=item_id,
        )

    if role == "cand_other_receipts":
        name = clean_str(row.get("source_name")) or "Unknown Source"
        stype = clean_str(row.get("source_type"))
        cat = clean_str(row.get("other_receipt_category")) or "Other Receipt"
        desc = clean_str(row.get("other_receipt_description"))
        purpose = f"{cat} — {desc}" if desc and cat.lower() not in desc.lower() else (desc or cat)
        if purpose and len(purpose) > 240:
            purpose = purpose[:240]
        ekind = _infer_entity_kind(stype, name)
        first, last = _split_last_first(name) if ekind == "individual" else (None, None)
        raw_street = join_street_address(row.get("address_1"), row.get("address_2"))
        base_key = ["hi:co", date_raw, str(amt_cents), name, cat, city or ""]
        sig = "|".join(base_key)
        occ = occ_counter[sig]
        occ_counter[sig] = occ + 1
        item_id = _row_item_hash("hi:co", base_key, occ)

        return ReportedLineDTO(
            version_id=version_id,
            source_system=HI_SOURCE_SYSTEM,
            agency_item_id=item_id,
            schedule="receipts",
            tx_code="OTHER_RECEIPT",
            tx_code_desc=cat,
            tx_date=tx_date,
            amount_cents=amt_cents,
            direction="in",
            is_subitem=False,
            is_excluded_from_cover=False,
            participant_role="contributor",
            entity_kind=ekind,
            participant_name=name,
            participant_first_name=first,
            participant_last_name=last,
            city=city,
            state=state,
            zip_code=zip_code,
            raw_street_address=raw_street,
            purpose_description=purpose,
            dataset_name=role,
            row_locator=item_id,
        )

    if role == "cand_loans":
        name = clean_str(row.get("lender_name")) or "Unknown Lender"
        ltype = clean_str(row.get("lender_type")) or clean_str(row.get("loan_source"))
        loan_id = clean_str(row.get("loan_id"))
        repay_cents = parse_hi_cents(row.get("repay_amount"))
        is_repayment = amt_cents == 0 and repay_cents != 0
        ekind = _infer_entity_kind(ltype, name)
        first, last = _split_last_first(name) if ekind == "individual" else (None, None)
        raw_street = join_street_address(row.get("address_1"), row.get("address_2"))
        purpose = clean_str(row.get("purpose_of_loan"))
        forgiven = (clean_str(row.get("forgiven")) or "").upper() in _TRUTHY
        if forgiven:
            purpose = f"{purpose} (Forgiven)" if purpose else "Loan Forgiven"

        if is_repayment:
            eff_cents = repay_cents
            schedule = "loan_payments"
            tx_code = "LOAN_PAYMENT"
            tx_desc = "Loan Repayment"
            direction: Literal["in", "out"] = "out"
            prefix = "hi:lp"
        else:
            eff_cents = amt_cents
            schedule = "loans"
            tx_code = "LOAN"
            tx_desc = clean_str(row.get("loan_source")) or "Loan Received"
            direction = "in"
            prefix = "hi:cl"

        base_key = [prefix, loan_id or "", date_raw, str(amt_cents), str(repay_cents), name]
        sig = "|".join(base_key)
        occ = occ_counter[sig]
        occ_counter[sig] = occ + 1
        item_id = _row_item_hash(prefix, base_key, occ)

        return ReportedLineDTO(
            version_id=version_id,
            source_system=HI_SOURCE_SYSTEM,
            agency_item_id=item_id,
            schedule=schedule,
            tx_code=tx_code,
            tx_code_desc=tx_desc,
            tx_date=tx_date,
            amount_cents=eff_cents,
            direction=direction,
            is_subitem=False,
            is_excluded_from_cover=True,
            participant_role="lender",
            entity_kind=ekind,
            participant_name=name,
            participant_first_name=first,
            participant_last_name=last,
            city=city,
            state=state,
            zip_code=zip_code,
            raw_street_address=raw_street,
            purpose_description=purpose,
            dataset_name=role,
            row_locator=item_id,
        )

    # Expenditures: cand_expenditures (3maa-4fgr) or nc_expenditures (riiu-7d4b)
    name = clean_str(row.get("vendor_name")) or "Unknown Vendor"
    vtype = clean_str(row.get("vendor_type"))
    cat = clean_str(row.get("expenditure_category")) or "Expenditure"
    purp = clean_str(row.get("purpose_of_expenditure"))
    purpose = f"{cat} — {purp}" if (purp and cat.lower() not in purp.lower()) else (purp or cat)
    if purpose and len(purpose) > 240:
        purpose = purpose[:240]
    ekind = _infer_entity_kind(vtype, name)
    first, last = _split_last_first(name) if ekind == "individual" else (None, None)
    raw_street = join_street_address(row.get("address_1"), row.get("address_2"))

    is_ie = (
        role == "nc_expenditures"
        and (clean_str(row.get("independent_expenditure")) or "").upper() in _TRUTHY
    )
    if is_ie:
        schedule = "ie_direct"
        tx_code = "EXPEND_IE"
        targeted_name = _clean_candidate_target(row.get("candidate_name_s"))
        is_supported = _parse_support_oppose(row.get("support_oppose"))
        p_role: Literal["payee", "targeted_candidate"] = (
            "targeted_candidate" if targeted_name else "payee"
        )
    else:
        schedule = "expenditures"
        tx_code = "EXPEND"
        targeted_name = None
        is_supported = None
        p_role = "payee"

    prefix = "hi:ne" if role == "nc_expenditures" else "hi:ce"
    base_key = [
        prefix,
        date_raw,
        str(amt_cents),
        name,
        cat,
        targeted_name or "",
        "1" if is_ie else "0",
    ]
    sig = "|".join(base_key)
    occ = occ_counter[sig]
    occ_counter[sig] = occ + 1
    item_id = _row_item_hash(prefix, base_key, occ)

    return ReportedLineDTO(
        version_id=version_id,
        source_system=HI_SOURCE_SYSTEM,
        agency_item_id=item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=cat,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role=p_role,
        entity_kind=ekind,
        participant_name=name,
        participant_first_name=first,
        participant_last_name=last,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        dataset_name=role,
        row_locator=item_id,
    )


def _extract_committee_meta(
    reg_no: str,
    role_rows: list[tuple[str, dict[str, Any]]],
) -> CommitteeDTO:
    name: str | None = None
    office: str | None = None
    district: str | None = None
    county: str | None = None
    party: str | None = None
    has_ie = False

    for role, row in role_rows:
        if not name:
            name = clean_str(row.get("candidate_name")) or clean_str(
                row.get("noncandidate_committee_name")
            )
        if not office:
            office = clean_str(row.get("office"))
        if not district:
            district = clean_str(row.get("district"))
        if not county:
            county = clean_str(row.get("county"))
        if not party:
            party = clean_str(row.get("party"))
        if (
            role == "nc_expenditures"
            and (clean_str(row.get("independent_expenditure")) or "").upper() in _TRUTHY
        ):
            has_ie = True

    display_name = name or f"HI Committee {reg_no}"
    comm_type = _infer_hi_committee_type(reg_no, display_name, has_ie=has_ie)
    cand_first, cand_last = (
        _split_last_first(display_name) if comm_type == "candidate" else (None, None)
    )
    eff_district = district or county
    return CommitteeDTO(
        committee_ns_id=f"{HI_SOURCE_SYSTEM}:committee:{reg_no}",
        source_system=HI_SOURCE_SYSTEM,
        agency_filer_id=reg_no,
        name=display_name,
        candidate_first_name=cand_first,
        candidate_last_name=cand_last,
        account_type_code="CC" if reg_no.upper().startswith("CC") else "NC",
        committee_type=comm_type,
        office_sought=office,
        district_name=eff_district,
        party=party,
        state="HI",
        is_active=True,
        official_url=official_committee_url(reg_no),
    )


def build_hi_report_bundle(
    reg_no: str,
    election_period: str,
    rows_by_role: dict[str, list[dict[str, Any]]],
    *,
    cycle_year: int = 2026,
    tier: Literal["fast", "verified"] = "verified",
) -> ParsedReportBundle:
    """Build a single canonical ParsedReportBundle for one (reg_no, election_period, cycle_year)."""
    flat_items: list[tuple[str, dict[str, Any]]] = []
    for role in (
        "cand_contributions",
        "cand_other_receipts",
        "cand_expenditures",
        "cand_loans",
        "nc_contributions",
        "nc_expenditures",
    ):
        for r in rows_by_role.get(role, []):
            flat_items.append((role, r))

    committee = _extract_committee_meta(reg_no, flat_items)
    agency_filing_id = f"{reg_no}:{election_period}:{cycle_year}"
    lr_id = f"{HI_SOURCE_SYSTEM}:logical:{agency_filing_id}"
    version_id = f"{HI_SOURCE_SYSTEM}:report:{agency_filing_id}"

    occ_counter: dict[str, int] = defaultdict(int)
    lines: list[ReportedLineDTO] = []
    raised_cents = 0
    spent_cents = 0
    loans_cents = 0
    inkind_cents = 0
    latest_dt: datetime | None = None

    for role, row in flat_items:
        dt = parse_hi_datetime_utc(row.get("date"))
        if dt is not None and (latest_dt is None or dt > latest_dt):
            latest_dt = dt
        ln = _build_line_for_role(role, row, version_id, occ_counter)
        lines.append(ln)

        if not ln.is_subitem and not ln.is_excluded_from_cover:
            if ln.direction == "in":
                raised_cents += ln.amount_cents
                if ln.schedule == "inkind":
                    inkind_cents += ln.amount_cents
            elif ln.direction == "out":
                spent_cents += ln.amount_cents
        elif ln.schedule == "loans" and ln.tx_code == "LOAN":
            loans_cents += ln.amount_cents

    filed_dt = latest_dt or datetime(cycle_year, 1, 1, tzinfo=timezone.utc)
    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=HI_SOURCE_SYSTEM,
        committee_ns_id=committee.committee_ns_id,
        report_family="periodic",
        agency_report_type_id=election_period,
        agency_report_type_desc=f"HI CSC {election_period} Election Period ({cycle_year})",
        is_fast_notice=False,
        filing_year=cycle_year,
        period_start=None,
        period_end=None,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=HI_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id="",
        previous_agency_filing_id=None,
        version_status="original",
        agency_filed_at=filed_dt,
        tier=tier,
        is_verified=(tier == "verified"),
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
        dataset_name="nc_expenditures" if reg_no.upper().startswith("NC") else "cand_contributions",
        row_locator=f"hi_csc:{agency_filing_id}",
        excluded_schedules=[],
    )
    return ParsedReportBundle(
        committee=committee,
        logical_report=lr,
        version=rv,
        lines=lines,
    )


def parse_hi_recent_stubs(
    rows_by_role: dict[str, list[dict[str, Any]]],
    *,
    cycle_year: int = 2026,
) -> list[RecentFilingStub]:
    """Aggregate recent :updated_at Socrata transactions into deduplicated Fast Tier stubs."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for role, rows in rows_by_role.items():
        is_in = role in ("cand_contributions", "nc_contributions", "cand_other_receipts")
        is_out = role in ("cand_expenditures", "nc_expenditures")
        for r in rows:
            reg_no = clean_str(r.get("reg_no"))
            ep = clean_str(r.get("election_period"))
            if not reg_no or not ep:
                continue
            key = (reg_no, ep)
            rec = grouped.get(key)
            if rec is None:
                cname = (
                    clean_str(r.get("candidate_name"))
                    or clean_str(r.get("noncandidate_committee_name"))
                    or f"HI Committee {reg_no}"
                )
                rec = {
                    "reg_no": reg_no,
                    "election_period": ep,
                    "committee_name": cname,
                    "raised_cents": 0,
                    "spent_cents": 0,
                    "latest_updated": None,
                    "latest_tx_dt": None,
                    "has_ie": False,
                }
                grouped[key] = rec
            amt = parse_hi_cents(r.get("amount"))
            if is_in:
                rec["raised_cents"] += amt
            elif is_out:
                rec["spent_cents"] += amt
                if (clean_str(r.get("independent_expenditure")) or "").upper() in _TRUTHY:
                    rec["has_ie"] = True
            upd = parse_hi_datetime_utc(r.get(":updated_at"))
            tx_dt = parse_hi_datetime_utc(r.get("date"))
            if upd and (rec["latest_updated"] is None or upd > rec["latest_updated"]):
                rec["latest_updated"] = upd
            if tx_dt and (rec["latest_tx_dt"] is None or tx_dt > rec["latest_tx_dt"]):
                rec["latest_tx_dt"] = tx_dt

    items = sorted(
        grouped.values(),
        key=lambda x: (
            x["latest_updated"] or x["latest_tx_dt"] or datetime(cycle_year, 1, 1, tzinfo=timezone.utc),
            x["reg_no"],
        ),
        reverse=True,
    )

    stubs: list[RecentFilingStub] = []
    for item in items:
        reg_no = item["reg_no"]
        ep = item["election_period"]
        agency_filing_id = f"{reg_no}:{ep}:{cycle_year}"
        stubs.append(
            RecentFilingStub(
                source_system=HI_SOURCE_SYSTEM,
                agency_filing_id=agency_filing_id,
                agency_amendment_id="",
                agency_filer_id=reg_no,
                committee_ns_id=f"{HI_SOURCE_SYSTEM}:committee:{reg_no}",
                committee_name=item["committee_name"],
                agency_report_type_id=ep,
                agency_report_type_desc=f"HI CSC {ep} Election Period ({cycle_year})",
                report_family="periodic",
                is_fast_notice=False,
                filing_year=cycle_year,
                period_start=None,
                period_end=None,
                agency_filed_at=item["latest_updated"] or item["latest_tx_dt"],
                is_amendment=False,
                previous_agency_filing_id=None,
                raised_cents=item["raised_cents"],
                spent_cents=item["spent_cents"],
                official_url=official_filing_url(agency_filing_id, is_misc=item["has_ie"]),
                raw_payload={
                    "reg_no": reg_no,
                    "election_period": ep,
                    "cycle_year": cycle_year,
                },
            )
        )
    return stubs


def iter_hi_csc_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """
    Parse all 6 Hawaii CSC CSV files into chunked ParsedBatch DTOs grouped by
    (reg_no, election_period) with exact zero-drift schedule-derived reconciliation.
    """
    grouped: dict[tuple[str, str], dict[str, list[dict[str, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    all_comm_rows: dict[str, list[tuple[str, dict[str, str]]]] = defaultdict(list)

    for role in (
        "cand_contributions",
        "cand_other_receipts",
        "cand_expenditures",
        "cand_loans",
        "nc_contributions",
        "nc_expenditures",
    ):
        for row in _read_csv_rows(file_paths.get(role)):
            reg_no = clean_str(row.get("reg_no"))
            ep = clean_str(row.get("election_period")) or f"{cycle_year - 2}-{cycle_year}"
            if not reg_no:
                continue
            grouped[(reg_no, ep)][role].append(row)
            all_comm_rows[reg_no].append((role, row))

    sorted_keys = sorted(grouped.keys())
    if not sorted_keys:
        return

    emitted_committees: set[str] = set()
    chunk_committees: list[CommitteeDTO] = []
    chunk_lrs: list[LogicalReportDTO] = []
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None

    for reg_no, ep in sorted_keys:
        bundle = build_hi_report_bundle(
            reg_no,
            ep,
            grouped[(reg_no, ep)],
            cycle_year=cycle_year,
            tier="verified",
        )
        comm_ns_id = bundle.committee.committee_ns_id
        if comm_ns_id not in emitted_committees:
            emitted_committees.add(comm_ns_id)
            # Merge metadata across all election_periods for this reg_no so office/party/has_ie is complete
            chunk_committees.append(_extract_committee_meta(reg_no, all_comm_rows[reg_no]))

        if bundle.version.agency_filed_at and (
            latest_filed is None or bundle.version.agency_filed_at > latest_filed
        ):
            latest_filed = bundle.version.agency_filed_at

        chunk_lrs.append(bundle.logical_report)
        chunk_versions.append(bundle.version)
        chunk_lines.extend(bundle.lines)

        if len(chunk_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=HI_SOURCE_SYSTEM,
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
            source_system=HI_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_filed or datetime.now(timezone.utc),
            committees=chunk_committees,
            logical_reports=chunk_lrs,
            versions=chunk_versions,
            lines=chunk_lines,
        )


def parse_hi_csc_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all chunked Hawaii CSC batches into a single ParsedBatch."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_hi_csc_parsed_batches(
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
        source_system=HI_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts or datetime.now(timezone.utc),
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

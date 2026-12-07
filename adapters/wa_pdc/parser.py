"""Canonical parser converting Washington PDC Socrata datasets into ODP DTOs."""

from __future__ import annotations

import json
import re
from collections import defaultdict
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

WA_SOURCE_SYSTEM = "wa_pdc"

# Schedule L/C loan-repayment & correction offset rows exported in kv7h-kjye/tijg-9zyp
# that sit outside C4 Line 2/3/11/12 period totals (handled separately on Line 8/14/15/16)
WA_EXCLUDED_LINE_ORIGINS = frozenset({"L.2", "C.1", "C.2", "C.3"})

_US_STATE_MAP: dict[str, str] = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR",
    "CALIFORNIA": "CA", "COLORADO": "CO", "CONNECTICUT": "CT", "DELAWARE": "DE",
    "DISTRICT OF COLUMBIA": "DC", "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI",
    "IDAHO": "ID", "ILLINOIS": "IL", "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS",
    "KENTUCKY": "KY", "LOUISIANA": "LA", "MAINE": "ME", "MARYLAND": "MD",
    "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN", "MISSISSIPPI": "MS",
    "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ", "NEW MEXICO": "NM", "NEW YORK": "NY",
    "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK",
    "OREGON": "OR", "PENNSYLVANIA": "PA", "RHODE ISLAND": "RI", "SOUTH CAROLINA": "SC",
    "SOUTH DAKOTA": "SD", "TENNESSEE": "TN", "TEXAS": "TX", "UTAH": "UT",
    "VERMONT": "VT", "VIRGINIA": "VA", "WASHINGTON": "WA", "WEST VIRGINIA": "WV",
    "WISCONSIN": "WI", "WYOMING": "WY",
}

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"EXPENSES\s+OF|SMALL\s+CONTRIBUTIONS|ANONYMOUS|MISCELLANEOUS)\b",
    re.IGNORECASE,
)


def parse_wa_cents(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    s = str(raw).strip().replace(",", "").replace("$", "")
    if not s:
        return 0
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return 0


def parse_wa_date(raw: Any) -> date | None:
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


def parse_wa_datetime(raw: Any) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        d = parse_wa_date(s)
        if d:
            return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
        return None


def normalize_state(raw: Any) -> str | None:
    if not raw:
        return None
    s = str(raw).strip().upper()
    if not s:
        return None
    if len(s) == 2 and s.isalpha():
        return s
    return _US_STATE_MAP.get(s, s[:2] if len(s) >= 2 else s)


def clean_str(raw: Any) -> str | None:
    if raw is None:
        return None
    s = " ".join(str(raw).split()).strip()
    return s if s else None


def extract_soda_url(raw: Any) -> str | None:
    if isinstance(raw, dict):
        return clean_str(raw.get("url"))
    return clean_str(raw)


def official_filing_url(agency_filing_id: str, origin: str = "C4") -> str:
    clean_id = agency_filing_id.strip()
    if origin.upper() == "C6" or clean_id.upper().startswith("C6-"):
        bare = clean_id[3:] if clean_id.upper().startswith("C6-") else clean_id
        return f"https://my.pdc.wa.gov/c6/public/-/#/public/report/{bare}"
    return f"https://my.pdc.wa.gov/public/registrations/campaign-finance-report/{clean_id}"


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return (
        "https://www.pdc.wa.gov/political-disclosure-reporting-data/"
        f"browse-search-data/committees?committee_id={clean_id}"
    )


def map_wa_committee_type(filer_type: str | None, committee_category: str | None = None) -> str:
    ft = (filer_type or "").strip().upper()
    cat = (committee_category or "").strip().lower()
    if ft in ("CA", "CANDIDATE") or "candidate" in cat:
        return "candidate"
    if "party" in cat or ft == "PA":
        return "party"
    if "ballot" in cat or ft == "BA":
        return "ballot_question"
    if "independent" in cat:
        return "ie_pac"
    if ft in ("CO", "COMMITTEE", "PAC", "SPONSOR"):
        return "pac"
    return "other"


def classify_wa_c4_family(period_start: date | None, period_end: date | None) -> str:
    """Classify a WA C4 periodic report into a canonical PERIODIC_COVERING_FAMILIES value."""
    if period_start and period_end:
        span_days = (period_end - period_start).days
        # Pre-election / post-election windows in WA are typically 10-21 days in Jul/Aug/Oct/Nov
        if period_end.month in (7, 8) and span_days <= 25:
            return "pre_primary"
        if period_end.month == 10 and span_days <= 25:
            return "pre_election"
        if period_end.month == 11 and period_start.day >= 20:
            return "post_election"
    return "monthly"


def _infer_entity_kind(
    raw_code: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    code = (raw_code or "").strip().upper()
    if code in ("IND", "INDIVIDUAL", "SELF", "CANDIDATE"):
        return "individual"
    if code in ("PAC", "PARTY", "COMMITTEE", "CAUCUS", "POLITICAL COMMITTEE"):
        return "committee"
    if code in ("BUS", "BUSINESS", "UNION", "ORG", "ORGANIZATION", "OTHER", "TRIBE"):
        return "organization"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if "," in name or len(name.split()) in (2, 3):
        return "individual"
    return "unknown"


def _parse_metadata_sums(raw_meta: Any) -> dict[str, Any]:
    if not raw_meta:
        return {}
    if isinstance(raw_meta, dict):
        return raw_meta.get("sums") if isinstance(raw_meta.get("sums"), dict) else {}
    if isinstance(raw_meta, str):
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict) and isinstance(parsed.get("sums"), dict):
                return parsed["sums"]
        except ValueError:
            return {}
    return {}


def _committee_ns_from_report(row: dict[str, Any]) -> tuple[str, str]:
    """Return (committee_ns_id, agency_filer_id) consistently across reports and committees."""
    cid = clean_str(row.get("committee_id"))
    if cid:
        return f"{WA_SOURCE_SYSTEM}:committee:{cid}", cid
    fid = clean_str(row.get("filer_id")) or clean_str(row.get("sponsor_id")) or "unknown"
    return f"{WA_SOURCE_SYSTEM}:filer:{fid}", fid


def parse_wa_committee_row(row: dict[str, Any]) -> CommitteeDTO | None:
    cid = clean_str(row.get("committee_id"))
    fid = clean_str(row.get("filer_id"))
    key_id = cid or fid
    if not key_id:
        return None
    ns_id = f"{WA_SOURCE_SYSTEM}:committee:{cid}" if cid else f"{WA_SOURCE_SYSTEM}:filer:{fid}"
    name = clean_str(row.get("filer_name")) or f"WA Committee {key_id}"
    reg_url = extract_soda_url(row.get("url")) or official_committee_url(key_id)

    office = clean_str(row.get("office"))
    district = clean_str(row.get("jurisdiction")) or clean_str(row.get("jurisdiction_county"))
    org_date = parse_wa_date(row.get("receipt_date")) or parse_wa_date(row.get("registered"))
    reporting_opt = (clean_str(row.get("reporting_option")) or "").lower()
    filer_type_code = clean_str(row.get("filer_type"))
    acct_code = (
        f"{filer_type_code or 'WA'}:{reporting_opt}" if reporting_opt in ("full", "mini") else filer_type_code
    )

    # CRITICAL PRIVACY: isolate street address to raw_street_address only!
    return CommitteeDTO(
        committee_ns_id=ns_id,
        source_system=WA_SOURCE_SYSTEM,
        agency_filer_id=key_id,
        name=name,
        account_type_code=acct_code,
        committee_type=map_wa_committee_type(
            filer_type_code,
            clean_str(row.get("committee_category")) or clean_str(row.get("pac_type")),
        ),
        office_sought=office,
        district_name=district,
        party=clean_str(row.get("party")),
        city=clean_str(row.get("committee_city")),
        state=normalize_state(row.get("committee_state")),
        zip_code=(clean_str(row.get("committee_zip")) or "")[:10] or None,
        raw_street_address=clean_str(row.get("committee_address")),
        organization_date=org_date,
        is_active=True,
        official_url=reg_url,
    )


def parse_wa_recent_stub(row: dict[str, Any]) -> RecentFilingStub | None:
    """Convert one 7qr9-q2c9 Socrata row into a Fast Tier RecentFilingStub."""
    rno = clean_str(row.get("report_number"))
    origin = (clean_str(row.get("origin")) or "").upper()
    if not rno or origin not in ("C3", "C4", "C6"):
        return None

    comm_ns_id, agency_filer_id = _committee_ns_from_report(row)
    period_start = parse_wa_date(row.get("report_from"))
    period_end = parse_wa_date(row.get("report_through"))
    filed_at = parse_wa_datetime(row.get("receipt_date"))
    try:
        filing_year = int(str(row.get("election_year") or (filed_at.year if filed_at else 2026))[:4])
    except ValueError:
        filing_year = filed_at.year if filed_at else 2026

    sums = _parse_metadata_sums(row.get("metadata"))
    raised_cents = 0
    spent_cents = 0
    if origin == "C4":
        raised_cents = parse_wa_cents(sums.get("receipts", {}).get("total_receipts", {}).get("amount"))
        spent_cents = parse_wa_cents(
            sums.get("expenditures", {}).get("total_expenditures", {}).get("amount")
        )
        family = classify_wa_c4_family(period_start, period_end)
        desc = "Form C-4 Summary Report (Receipts & Expenditures)"
        is_fast_notice = False
    elif origin == "C3":
        raised_cents = sum(
            parse_wa_cents(sums.get(k, {}).get("amount"))
            for k in ("itemized_contributions", "small", "personal", "anonymous", "loans", "misc_auction")
        )
        family = "deposit_notice"
        desc = "Form C-3 Cash Receipts & Monetary Contributions Notice"
        is_fast_notice = True
    else:
        family = "ie_misc"
        desc = "Form C-6 Independent Expenditure Report"
        is_fast_notice = True

    prev_id = clean_str(row.get("amends_report"))
    url = extract_soda_url(row.get("url")) or official_filing_url(rno, origin=origin)

    return RecentFilingStub(
        source_system=WA_SOURCE_SYSTEM,
        agency_filing_id=rno,
        agency_amendment_id="",
        agency_filer_id=agency_filer_id,
        committee_ns_id=comm_ns_id,
        committee_name=clean_str(row.get("filer_name")) or f"WA Committee {agency_filer_id}",
        agency_report_type_id=origin,
        agency_report_type_desc=desc,
        report_family=family,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
        agency_filed_at=filed_at,
        is_amendment=bool(prev_id),
        previous_agency_filing_id=prev_id,
        raised_cents=raised_cents,
        spent_cents=spent_cents,
        official_url=url,
        raw_payload=row,
    )


def _build_contrib_line(row: dict[str, Any], version_id: str) -> ReportedLineDTO:
    item_id = clean_str(row.get("id")) or f"c-{row.get('report_number')}-{row.get('amount')}"
    origin = (clean_str(row.get("origin")) or "C3").upper()
    is_excl = origin in WA_EXCLUDED_LINE_ORIGINS
    is_inkind = origin == "B.1" or (clean_str(row.get("cash_or_in_kind")) or "").lower().startswith("in-kind")
    schedule = "inkind" if is_inkind else "receipts"
    name = clean_str(row.get("contributor_name")) or "Unitemized / Small Contributions"
    entity_kind = _infer_entity_kind(clean_str(row.get("code")), name)

    role: Literal["contributor", "lender", "other"] = "contributor"
    if origin.startswith("L"):
        role = "lender"

    # CRITICAL PRIVACY: contributor_address -> raw_street_address ONLY!
    return ReportedLineDTO(
        version_id=version_id,
        source_system=WA_SOURCE_SYSTEM,
        agency_item_id=f"c:{item_id}",
        schedule=schedule,
        tx_code=origin,
        tx_code_desc=clean_str(row.get("cash_or_in_kind")) or origin,
        tx_date=parse_wa_date(row.get("receipt_date")),
        amount_cents=parse_wa_cents(row.get("amount")),
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excl,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=name,
        reported_employer=clean_str(row.get("contributor_employer_name")),
        reported_occupation=clean_str(row.get("contributor_occupation")),
        city=clean_str(row.get("contributor_city")),
        state=normalize_state(row.get("contributor_state")),
        zip_code=(clean_str(row.get("contributor_zip")) or "")[:10] or None,
        raw_street_address=clean_str(row.get("contributor_address")),
        purpose_description=clean_str(row.get("description")),
        tender_type=clean_str(row.get("cash_or_in_kind")),
        dataset_name="contribs",
        row_locator=f"kv7h-kjye:{item_id}",
    )


def _build_expend_line(row: dict[str, Any], version_id: str) -> ReportedLineDTO:
    item_id = clean_str(row.get("id")) or f"e-{row.get('report_number')}-{row.get('amount')}"
    origin = (clean_str(row.get("origin")) or "A/GT50").upper()
    is_excl = origin in WA_EXCLUDED_LINE_ORIGINS
    is_inkind = origin == "B.1"
    schedule = "inkind" if is_inkind else "expenditures"
    name = clean_str(row.get("recipient_name")) or "Expenses $200 or Less"
    entity_kind = _infer_entity_kind(None, name)

    # CRITICAL PRIVACY: recipient_address -> raw_street_address ONLY!
    return ReportedLineDTO(
        version_id=version_id,
        source_system=WA_SOURCE_SYSTEM,
        agency_item_id=f"e:{item_id}",
        schedule=schedule,
        tx_code=origin,
        tx_code_desc=clean_str(row.get("code")) or origin,
        tx_date=parse_wa_date(row.get("expenditure_date")),
        amount_cents=parse_wa_cents(row.get("amount")),
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=is_excl,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=name,
        city=clean_str(row.get("recipient_city")),
        state=normalize_state(row.get("recipient_state")),
        zip_code=(clean_str(row.get("recipient_zip")) or "")[:10] or None,
        raw_street_address=clean_str(row.get("recipient_address")),
        purpose_description=clean_str(row.get("description")) or clean_str(row.get("code")),
        dataset_name="expend",
        row_locator=f"tijg-9zyp:{item_id}",
    )


def _build_loan_line(row: dict[str, Any], version_id: str) -> ReportedLineDTO | None:
    """Parse one WA PDC d2ig-r3q4 cash loan received (Schedule L.1) for a Form C-3 deposit notice."""
    tt = (clean_str(row.get("transaction_type")) or "").lower()
    coi = (clean_str(row.get("cash_or_in_kind")) or "").lower()
    cf = (clean_str(row.get("carry_forward_loan")) or "").lower()
    if tt != "received" or coi != "cash" or cf == "yes":
        return None
    item_id = clean_str(row.get("id")) or f"l-{row.get('report_number')}-{row.get('amount')}"
    name = clean_str(row.get("lenders_name")) or clean_str(row.get("filer_name")) or "Unknown Lender"
    # CRITICAL PRIVACY: lenders_address -> raw_street_address ONLY!
    return ReportedLineDTO(
        version_id=version_id,
        source_system=WA_SOURCE_SYSTEM,
        agency_item_id=f"l:{item_id}",
        schedule="receipts",
        tx_code="L.1",
        tx_code_desc="Cash Loan Received",
        tx_date=parse_wa_date(row.get("receipt_date")),
        amount_cents=parse_wa_cents(row.get("amount")),
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="lender",
        entity_kind=_infer_entity_kind(None, name),
        participant_name=name,
        reported_employer=clean_str(row.get("lenders_employer")),
        reported_occupation=clean_str(row.get("lenders_occupation")),
        city=clean_str(row.get("lenders_city")),
        state=normalize_state(row.get("lenders_state")),
        zip_code=(clean_str(row.get("lenders_zip")) or "")[:10] or None,
        raw_street_address=clean_str(row.get("lenders_address")),
        purpose_description=clean_str(row.get("description")) or clean_str(row.get("repayment_schedule")),
        tender_type="Loan",
        dataset_name="loans",
        row_locator=f"d2ig-r3q4:{item_id}",
    )


def _build_c6_ie_lines(
    ie_rows: list[dict[str, Any]],
    version_id: str,
) -> tuple[list[ReportedLineDTO], int]:
    """
    Parse WA Form C-6 rows from 67cp-h962 into:
      - C6.2 Itemized Expenditures -> schedule='ie_misc', direction='out' (matches cover spent_cents)
      - C6.3 Identified Entities -> schedule='ie_direct', is_subitem=True, is_excluded_from_cover=True
        with targeted_candidate_name + is_supported (For/Against) so v_targeted_ies picks them up!
      - C6.5 Funding Sources -> schedule='receipts', direction='info', is_excluded_from_cover=True
    """
    lines: list[ReportedLineDTO] = []
    c62_sum = 0
    total_this_report: int | None = None

    for row in ie_rows:
        item_id = clean_str(row.get("id")) or f"ie-{len(lines)}"
        origin = clean_str(row.get("origin")) or ""
        if total_this_report is None and row.get("total_this_report") is not None:
            total_this_report = parse_wa_cents(row.get("total_this_report"))

        if origin.startswith("C6.2"):
            amt = parse_wa_cents(row.get("expenditure_amount"))
            c62_sum += amt
            vendor = clean_str(row.get("vendor_name")) or "Unknown IE Vendor"
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ie2:{item_id}",
                    schedule="expenditures",
                    tx_code="C6.2",
                    tx_code_desc="Form C-6 Itemized Independent Expenditure",
                    tx_date=(
                        parse_wa_date(row.get("date_expense_obligated"))
                        or parse_wa_date(row.get("date_advertising_presented"))
                        or parse_wa_date(row.get("report_date"))
                    ),
                    amount_cents=amt,
                    direction="out",
                    is_subitem=False,
                    is_excluded_from_cover=False,
                    participant_role="payee",
                    entity_kind=_infer_entity_kind("ORG", vendor),
                    participant_name=vendor,
                    city=clean_str(row.get("vendor_city")),
                    state=normalize_state(row.get("vendor_state")),
                    zip_code=(clean_str(row.get("vendor_zipcode")) or "")[:10] or None,
                    raw_street_address=clean_str(row.get("vendor_address")),
                    purpose_description=clean_str(row.get("expenditure_description")),
                    dataset_name="ies",
                    row_locator=f"67cp-h962:{item_id}",
                )
            )
        elif origin.startswith("C6.3"):
            amt = parse_wa_cents(row.get("portion_of_amount") or row.get("total_this_report"))
            cand_name = (
                clean_str(row.get("candidate_name"))
                or clean_str(row.get("ballot_name"))
                or "Targeted Candidate / Measure"
            )
            cand_cid = clean_str(row.get("candidate_committee_id"))
            target_ns = f"{WA_SOURCE_SYSTEM}:committee:{cand_cid}" if cand_cid else None
            stance = (clean_str(row.get("for_or_against")) or "").strip().lower()
            is_supported: bool | None = None
            if stance == "for":
                is_supported = True
            elif stance == "against":
                is_supported = False
            is_ballot = not cand_cid and bool(clean_str(row.get("ballot_number")))
            role: Literal["targeted_candidate", "ballot_question"] = (
                "ballot_question" if is_ballot else "targeted_candidate"
            )
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ie3:{item_id}",
                    schedule="ie_direct",
                    tx_code="C6.3",
                    tx_code_desc=f"Form C-6 Targeted IE ({clean_str(row.get('for_or_against')) or 'Unspecified'})",
                    tx_date=parse_wa_date(row.get("report_date")),
                    amount_cents=amt,
                    direction="out",
                    is_subitem=True,
                    is_excluded_from_cover=True,
                    participant_role=role,
                    entity_kind="committee" if cand_cid else "individual",
                    participant_name=cand_name,
                    targeted_candidate_ns_id=target_ns,
                    targeted_candidate_name=cand_name,
                    is_supported=is_supported,
                    purpose_description=(
                        f"{clean_str(row.get('report_type')) or 'Independent Expenditure'} — "
                        f"{clean_str(row.get('candidate_office')) or clean_str(row.get('candidate_jurisdiction')) or ''}"
                    ).strip(" —"),
                    dataset_name="ies",
                    row_locator=f"67cp-h962:{item_id}",
                )
            )
        elif origin.startswith("C6.5"):
            amt = parse_wa_cents(row.get("contribution_amount") or row.get("amount"))
            contrib_name = (
                clean_str(row.get("contributor_name"))
                or clean_str(row.get("sponsor_name"))
                or "C-6 Funding Source"
            )
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ie5:{item_id}",
                    schedule="receipts",
                    tx_code="C6.5",
                    tx_code_desc="Form C-6 Funding Source",
                    tx_date=parse_wa_date(row.get("report_date")),
                    amount_cents=amt,
                    direction="info",
                    is_subitem=True,
                    is_excluded_from_cover=True,
                    participant_role="contributor",
                    entity_kind=_infer_entity_kind(None, contrib_name),
                    participant_name=contrib_name,
                    city=clean_str(row.get("contributor_city") or row.get("sponsor_city")),
                    state=normalize_state(row.get("contributor_state") or row.get("sponsor_state")),
                    zip_code=(clean_str(row.get("contributor_zip") or row.get("sponsor_zip")) or "")[:10] or None,
                    raw_street_address=clean_str(row.get("contributor_address") or row.get("sponsor_address")),
                    dataset_name="ies",
                    row_locator=f"67cp-h962:{item_id}",
                )
            )

    # C6 cover total: prefer total_this_report if C6.2 matches or no C6.2 rows exist;
    # note C6.2 rows are the exact expenditure detail for this C6 report.
    cover_spent = total_this_report if total_this_report is not None else c62_sum
    return lines, cover_spent


def _contact_fields(
    contacts_by_key: dict[str, dict[str, Any]],
    contact_key: Any,
    fallback_name: str,
) -> dict[str, Any]:
    """Resolve allowlisted participant metadata + isolated raw_street_address from userdata contacts."""
    c = contacts_by_key.get(str(contact_key)) if contact_key is not None else None
    if not isinstance(c, dict):
        return {
            "name": fallback_name,
            "first": None,
            "last": None,
            "city": None,
            "state": None,
            "zip": None,
            "raw_street": None,
            "employer": None,
            "occupation": None,
            "ctype": None,
        }
    name = clean_str(c.get("name"))
    first = clean_str(c.get("first"))
    last = clean_str(c.get("last"))
    if not name:
        name = " ".join(p for p in (first, last) if p) or fallback_name
    emp_obj = c.get("employer") if isinstance(c.get("employer"), dict) else {}
    return {
        "name": name,
        "first": first,
        "last": last,
        "city": clean_str(c.get("city")),
        "state": normalize_state(c.get("state")),
        "zip": (clean_str(c.get("postcode")) or "")[:10] or None,
        "raw_street": clean_str(c.get("address")),  # ISOLATED — never exposed!
        "employer": clean_str(emp_obj.get("name")),
        "occupation": clean_str(emp_obj.get("occupation")),
        "ctype": clean_str(c.get("contributor_type")),
    }


def parse_wa_userdata_lines(
    userdata_payload: dict[str, Any],
    *,
    version_id: str,
    origin: str,
) -> list[ReportedLineDTO]:
    """
    Build canonical ReportedLineDTOs from a WA PDC `/public/service/reports/{id}/userdata` JSON payload.

    Preserves complete line items for superseded C4 and C3 reports after kv7h-kjye / tijg-9zyp drop them.
    """
    ud = userdata_payload.get("user_data")
    if not isinstance(ud, dict):
        return []

    contacts_by_key: dict[str, dict[str, Any]] = {}
    for c in ud.get("contacts") or []:
        if isinstance(c, dict) and c.get("contact_key") is not None:
            contacts_by_key[str(c["contact_key"])] = c

    lines: list[ReportedLineDTO] = []
    origin_u = origin.upper()
    ud_sums = ud.get("sums") if isinstance(ud.get("sums"), dict) else {}

    if origin_u == "C4":
        # 1. Itemized expenditures (cash + D-PYMT debt payments + credit expenditures)
        for idx, exp in enumerate(ud.get("expenses") or []):
            if not isinstance(exp, dict):
                continue
            cf = _contact_fields(contacts_by_key, exp.get("contact_key"), "Unknown Payee")
            pay_cat = (clean_str(exp.get("payment_category")) or "").lower()
            is_credit = pay_cat == "credit" or (exp.get("creditor_key") is not None)
            cat = clean_str(exp.get("category")) or ("A/CREDIT" if is_credit else "A/GT50")
            desc = clean_str(exp.get("description")) or clean_str(exp.get("category_description"))
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ud:exp:{idx}",
                    schedule="expenditures",
                    tx_code="A/CREDIT" if is_credit else cat,
                    tx_code_desc=clean_str(exp.get("category_description")) or cat,
                    tx_date=parse_wa_date(exp.get("date")),
                    amount_cents=parse_wa_cents(exp.get("amount")),
                    direction="out",
                    is_subitem=False,
                    is_excluded_from_cover=is_credit,
                    participant_role="payee",
                    entity_kind=_infer_entity_kind(cf["ctype"], cf["name"]),
                    participant_name=cf["name"],
                    participant_first_name=cf["first"],
                    participant_last_name=cf["last"],
                    city=cf["city"],
                    state=cf["state"],
                    zip_code=cf["zip"],
                    raw_street_address=cf["raw_street"],
                    purpose_description=desc,
                    dataset_name="userdata",
                    row_locator=f"userdata:expenses[{idx}]",
                )
            )

        # 2. Non-itemized cash expenses (<= $200 aggregate, A/LE50)
        non_item = ud_sums.get("non_itemized_cash_expenses") or ud_sums.get("expenses_under_50")
        if isinstance(non_item, dict):
            ni_cents = parse_wa_cents(non_item.get("amount"))
            if ni_cents != 0:
                lines.append(
                    ReportedLineDTO(
                        version_id=version_id,
                        source_system=WA_SOURCE_SYSTEM,
                        agency_item_id="ud:non_itemized_cash_expenses",
                        schedule="expenditures",
                        tx_code="A/LE50",
                        tx_code_desc="Non-Itemized Cash Expenses",
                        tx_date=parse_wa_date(non_item.get("date")) or parse_wa_date(ud.get("period_end")),
                        amount_cents=ni_cents,
                        direction="out",
                        is_subitem=False,
                        is_excluded_from_cover=False,
                        participant_role="payee",
                        entity_kind="organization",
                        participant_name="EXPENSES OF $200.00 OR LESS",
                        purpose_description="Non-itemized cash expenses (user_data.sums)",
                        dataset_name="userdata",
                        row_locator="userdata:sums.non_itemized_cash_expenses",
                    )
                )

        # 3. Schedule B.1 In-Kind Contributions (counted on both Line 3 Receipts & Line 12 Expenditures in WA)
        for idx, ik in enumerate(ud.get("contributions_inkind") or []):
            if not isinstance(ik, dict):
                continue
            cf = _contact_fields(contacts_by_key, ik.get("contact_key"), "Unknown In-Kind Contributor")
            amt = parse_wa_cents(ik.get("amount"))
            tx_d = parse_wa_date(ik.get("date"))
            desc = clean_str(ik.get("description"))
            for dir_val, role_val, tag in (("in", "contributor", "ik_in"), ("out", "payee", "ik_out")):
                lines.append(
                    ReportedLineDTO(
                        version_id=version_id,
                        source_system=WA_SOURCE_SYSTEM,
                        agency_item_id=f"ud:{tag}:{idx}",
                        schedule="inkind",
                        tx_code="B.1",
                        tx_code_desc="In-kind",
                        tx_date=tx_d,
                        amount_cents=amt,
                        direction=dir_val,
                        is_subitem=False,
                        is_excluded_from_cover=False,
                        participant_role=role_val,
                        entity_kind=_infer_entity_kind(cf["ctype"], cf["name"]),
                        participant_name=cf["name"],
                        participant_first_name=cf["first"],
                        participant_last_name=cf["last"],
                        reported_employer=cf["employer"],
                        reported_occupation=cf["occupation"],
                        city=cf["city"],
                        state=cf["state"],
                        zip_code=cf["zip"],
                        raw_street_address=cf["raw_street"],
                        purpose_description=desc,
                        tender_type="In-kind",
                        dataset_name="userdata",
                        row_locator=f"userdata:contributions_inkind[{idx}]",
                    )
                )

        # 4. Schedule A C-3 Deposit / Miscellaneous Receipt summaries (e.g. 110404965's $0.10 receipt!)
        #    Marked is_subitem=True & is_excluded_from_cover=True so cash deposit summaries appear in
        #    amendment diffs without double-counting itemized C3 reports or breaking B.1 reconciliation.
        for idx, mr in enumerate(ud.get("misc_receipts") or []):
            if not isinstance(mr, dict):
                continue
            amt = parse_wa_cents(mr.get("amount"))
            if amt == 0:
                continue
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ud:misc_rcpt:{idx}",
                    schedule="receipts",
                    tx_code="C3-DEP",
                    tx_code_desc="C-3 Cash Deposit / Miscellaneous Receipt Summary",
                    tx_date=parse_wa_date(mr.get("date")),
                    amount_cents=amt,
                    direction="in",
                    is_subitem=True,
                    is_excluded_from_cover=True,
                    participant_role="contributor",
                    entity_kind="unknown",
                    participant_name=clean_str(mr.get("description")) or "Cash Deposit / Miscellaneous Receipt (C-3)",
                    purpose_description="Deposit/misc receipt entry on Form C-4 Schedule A (user_data.misc_receipts)",
                    tender_type="Cash",
                    dataset_name="userdata",
                    row_locator=f"userdata:misc_receipts[{idx}]",
                )
            )

    elif origin_u == "C3":
        # 1. Itemized contributions
        for idx, ct in enumerate(ud.get("contributions") or []):
            if not isinstance(ct, dict):
                continue
            cf = _contact_fields(contacts_by_key, ct.get("contact_key"), "Unknown Contributor")
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ud:c3_contrib:{idx}",
                    schedule="receipts",
                    tx_code="C3",
                    tx_code_desc="Cash",
                    tx_date=parse_wa_date(ct.get("date")) or parse_wa_date(ud.get("period_start")),
                    amount_cents=parse_wa_cents(ct.get("amount")),
                    direction="in",
                    is_subitem=False,
                    is_excluded_from_cover=False,
                    participant_role="contributor",
                    entity_kind=_infer_entity_kind(cf["ctype"], cf["name"]),
                    participant_name=cf["name"],
                    participant_first_name=cf["first"],
                    participant_last_name=cf["last"],
                    reported_employer=cf["employer"],
                    reported_occupation=cf["occupation"],
                    city=cf["city"],
                    state=cf["state"],
                    zip_code=cf["zip"],
                    raw_street_address=cf["raw_street"],
                    purpose_description=clean_str(ct.get("description")),
                    tender_type="Cash",
                    dataset_name="userdata",
                    row_locator=f"userdata:contributions[{idx}]",
                )
            )

        # 2. Miscellaneous receipts (bank interest, refunds, itemized personal funds, etc.)
        misc_personal_cents = 0
        for idx, ms in enumerate(ud.get("misc") or []):
            if not isinstance(ms, dict):
                continue
            cf = _contact_fields(contacts_by_key, ms.get("contact_key"), "Miscellaneous Receipt")
            ms_amt = parse_wa_cents(ms.get("amount"))
            is_pers = bool(ms.get("personal_funds"))
            if is_pers:
                misc_personal_cents += ms_amt
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ud:c3_misc:{idx}",
                    schedule="receipts",
                    tx_code="PERSONAL" if is_pers else "MISC",
                    tx_code_desc="Candidate Personal Funds" if is_pers else "Miscellaneous Receipt",
                    tx_date=parse_wa_date(ms.get("date")) or parse_wa_date(ud.get("period_start")),
                    amount_cents=ms_amt,
                    direction="in",
                    is_subitem=False,
                    is_excluded_from_cover=False,
                    participant_role="contributor",
                    entity_kind=_infer_entity_kind(cf["ctype"], cf["name"]),
                    participant_name=cf["name"],
                    city=cf["city"],
                    state=cf["state"],
                    zip_code=cf["zip"],
                    raw_street_address=cf["raw_street"],
                    purpose_description=clean_str(ms.get("description")),
                    tender_type="Cash",
                    dataset_name="userdata",
                    row_locator=f"userdata:misc[{idx}]",
                )
            )

        # 3. Cash loans received
        for idx, ln in enumerate(ud.get("loans") or []):
            if not isinstance(ln, dict):
                continue
            cf = _contact_fields(contacts_by_key, ln.get("contact_key"), "Unknown Lender")
            lines.append(
                ReportedLineDTO(
                    version_id=version_id,
                    source_system=WA_SOURCE_SYSTEM,
                    agency_item_id=f"ud:c3_loan:{idx}",
                    schedule="receipts",
                    tx_code="L.1",
                    tx_code_desc="Loan Received",
                    tx_date=parse_wa_date(ln.get("date")) or parse_wa_date(ud.get("period_start")),
                    amount_cents=parse_wa_cents(ln.get("amount")),
                    direction="in",
                    is_subitem=False,
                    is_excluded_from_cover=False,
                    participant_role="lender",
                    entity_kind=_infer_entity_kind(cf["ctype"], cf["name"]),
                    participant_name=cf["name"],
                    city=cf["city"],
                    state=cf["state"],
                    zip_code=cf["zip"],
                    raw_street_address=cf["raw_street"],
                    purpose_description=clean_str(ln.get("description")),
                    tender_type="Loan",
                    dataset_name="userdata",
                    row_locator=f"userdata:loans[{idx}]",
                )
            )

        # 4. Auctions
        for idx, auc in enumerate(ud.get("auctions") or []):
            if not isinstance(auc, dict):
                continue
            for i_idx, item in enumerate(auc.get("items") or []):
                if not isinstance(item, dict):
                    continue
                amt = parse_wa_cents(item.get("sale_amount") or item.get("amount"))
                if amt == 0:
                    continue
                lines.append(
                    ReportedLineDTO(
                        version_id=version_id,
                        source_system=WA_SOURCE_SYSTEM,
                        agency_item_id=f"ud:c3_auc:{idx}:{i_idx}",
                        schedule="receipts",
                        tx_code="AUCTION",
                        tx_code_desc="Auction Receipt",
                        tx_date=parse_wa_date(auc.get("date")) or parse_wa_date(ud.get("period_start")),
                        amount_cents=amt,
                        direction="in",
                        is_subitem=False,
                        is_excluded_from_cover=False,
                        participant_role="contributor",
                        entity_kind="unknown",
                        participant_name=clean_str(item.get("description")) or "Auction Receipt",
                        tender_type="Cash",
                        dataset_name="userdata",
                        row_locator=f"userdata:auctions[{idx}].items[{i_idx}]",
                    )
                )

        # 5. Aggregate C3 sums: small, personal (deduped against personal_funds misc rows), anonymous
        for skey, label, tx_cd in (
            ("small", "SMALL CONTRIBUTIONS", "SMALL"),
            ("personal", "CANDIDATE PERSONAL FUNDS", "PERSONAL"),
            ("anonymous", "ANONYMOUS CONTRIBUTIONS", "ANON"),
        ):
            sobj = ud_sums.get(skey)
            if isinstance(sobj, dict):
                amt = parse_wa_cents(sobj.get("amount"))
                if skey == "personal" and misc_personal_cents > 0:
                    amt = max(0, amt - misc_personal_cents)
                if amt != 0:
                    lines.append(
                        ReportedLineDTO(
                            version_id=version_id,
                            source_system=WA_SOURCE_SYSTEM,
                            agency_item_id=f"ud:c3_sum:{skey}",
                            schedule="receipts",
                            tx_code=tx_cd,
                            tx_code_desc=label.title(),
                            tx_date=parse_wa_date(sobj.get("date")) or parse_wa_date(ud.get("period_start")),
                            amount_cents=amt,
                            direction="in",
                            is_subitem=False,
                            is_excluded_from_cover=False,
                            participant_role="contributor",
                            entity_kind="unknown",
                            participant_name=label,
                            tender_type="Cash",
                            dataset_name="userdata",
                            row_locator=f"userdata:sums.{skey}",
                        )
                    )

    return lines


def build_wa_report_bundle_from_row(
    row: dict[str, Any],
    *,
    contrib_rows: list[dict[str, Any]] | None = None,
    expend_rows: list[dict[str, Any]] | None = None,
    ie_rows: list[dict[str, Any]] | None = None,
    loan_rows: list[dict[str, Any]] | None = None,
    userdata_payload: dict[str, Any] | None = None,
    root_report_number: str | None = None,
    committee_lookup: dict[str, CommitteeDTO] | None = None,
    tier: Literal["fast", "verified"] = "verified",
) -> tuple[ParsedReportBundle | None, str | None]:
    """
    Parse one WA PDC 7qr9-q2c9 report row (C4, C3, or C6) + its associated lines.
    Returns (bundle, quarantine_reason). If quarantine_reason is set, caller quarantines this filing.
    """
    rno = clean_str(row.get("report_number"))
    origin = (clean_str(row.get("origin")) or "").upper()
    if not rno or origin not in ("C3", "C4", "C6"):
        return None, None

    comm_ns_id, agency_filer_id = _committee_ns_from_report(row)
    existing_comm = committee_lookup.get(comm_ns_id) if committee_lookup else None
    if existing_comm is None:
        existing_comm = CommitteeDTO(
            committee_ns_id=comm_ns_id,
            source_system=WA_SOURCE_SYSTEM,
            agency_filer_id=agency_filer_id,
            name=clean_str(row.get("filer_name")) or f"WA Committee {agency_filer_id}",
            account_type_code=clean_str(row.get("type")),
            committee_type=map_wa_committee_type(clean_str(row.get("type"))),
            office_sought=clean_str(row.get("office")),
            district_name=clean_str(row.get("jurisdiction")) or clean_str(row.get("jurisdiction_county")),
            party=clean_str(row.get("party")),
            is_active=True,
            official_url=official_committee_url(agency_filer_id),
        )

    period_start = parse_wa_date(row.get("report_from"))
    period_end = parse_wa_date(row.get("report_through"))
    filed_at = parse_wa_datetime(row.get("receipt_date"))
    try:
        filing_year = int(str(row.get("election_year") or (filed_at.year if filed_at else 2026))[:4])
    except ValueError:
        filing_year = filed_at.year if filed_at else 2026

    prev_id = clean_str(row.get("amends_report"))
    amended_by = clean_str(row.get("amended_by_report"))
    logical_root = root_report_number or rno
    lr_id = f"{WA_SOURCE_SYSTEM}:logical:{logical_root}"
    version_id = f"{WA_SOURCE_SYSTEM}:report:{rno}"
    url = extract_soda_url(row.get("url")) or official_filing_url(rno, origin=origin)

    c_rows = contrib_rows or []
    e_rows = expend_rows or []
    i_rows = ie_rows or []
    l_rows = loan_rows or []
    lines: list[ReportedLineDTO] = []
    excluded_schedules: list[str] = []
    quarantine_reason: str | None = None

    raised_cents = 0
    spent_cents = 0
    cash_on_hand_cents: int | None = None
    loans_cents = 0
    debts_cents = 0
    inkind_cents = 0

    if origin == "C4":
        family = classify_wa_c4_family(period_start, period_end)
        desc = "Form C-4 Summary Report (Receipts & Expenditures)"
        is_fast_notice = False
        sums = _parse_metadata_sums(row.get("metadata"))
        if not sums and isinstance(userdata_payload, dict):
            sums = _parse_metadata_sums(userdata_payload.get("metadata"))
        if not sums and tier == "verified":
            quarantine_reason = f"WA C-4 report {rno} has missing/empty metadata.sums JSON"
        else:
            rcp_s = sums.get("receipts", {}) if isinstance(sums.get("receipts"), dict) else {}
            exp_s = sums.get("expenditures", {}) if isinstance(sums.get("expenditures"), dict) else {}
            csh_s = sums.get("cash_summary", {}) if isinstance(sums.get("cash_summary"), dict) else {}

            cash_receipts = parse_wa_cents(rcp_s.get("cash_receipts", {}).get("amount"))
            inkind_cents = parse_wa_cents(rcp_s.get("inkind_receipts", {}).get("amount"))
            raised_cents = parse_wa_cents(rcp_s.get("total_receipts", {}).get("amount"))
            if raised_cents == 0 and (cash_receipts != 0 or inkind_cents != 0):
                raised_cents = cash_receipts + inkind_cents

            spent_cents = parse_wa_cents(exp_s.get("total_expenditures", {}).get("amount"))
            credit_exp = parse_wa_cents(exp_s.get("credit_expenditures", {}).get("amount"))
            cash_exp_cnt = int(exp_s.get("cash_expenditures", {}).get("count") or 0)
            credit_exp_cnt = int(exp_s.get("credit_expenditures", {}).get("count") or 0)

            if csh_s.get("cash_on_hand", {}).get("amount") is not None:
                cash_on_hand_cents = parse_wa_cents(csh_s.get("cash_on_hand", {}).get("amount"))
            debts_cents = parse_wa_cents(csh_s.get("liabilities", {}).get("amount"))

            used_userdata = isinstance(userdata_payload, dict) and isinstance(
                userdata_payload.get("user_data"), dict
            )
            socrata_c_lines = [_build_contrib_line(cr, version_id) for cr in c_rows]
            socrata_e_lines = [_build_expend_line(er, version_id) for er in e_rows]
            socrata_out = sum(
                ln.amount_cents for ln in socrata_e_lines if not ln.is_excluded_from_cover
            )
            socrata_in = sum(
                ln.amount_cents for ln in socrata_c_lines if not ln.is_excluded_from_cover
            )
            socrata_needs_userdata = (
                bool(amended_by)
                or (not socrata_c_lines and not socrata_e_lines)
                or (socrata_out != spent_cents)
                or (socrata_in != inkind_cents)
            )
            if used_userdata and socrata_needs_userdata:
                lines.extend(
                    parse_wa_userdata_lines(userdata_payload, version_id=version_id, origin="C4")
                )
            else:
                lines.extend(socrata_c_lines)
                lines.extend(socrata_e_lines)
                # If we ALSO fetched userdata on an active replacement C4, attach its misc_receipts
                # summary rows (is_subitem=True) so C4->C4 diffs surface added deposit/misc lines!
                if used_userdata:
                    ud_misc = [
                        ln
                        for ln in parse_wa_userdata_lines(userdata_payload, version_id=version_id, origin="C4")
                        if ln.tx_code == "C3-DEP"
                    ]
                    lines.extend(ud_misc)

            if tier == "verified":
                if amended_by and not c_rows and not e_rows and not used_userdata:
                    # Fallback ONLY when userdata endpoint unavailable and Socrata omitted superseded lines
                    excluded_schedules.append("wa_superseded_lines_omitted_by_socrata")
                else:
                    # Guard 1 (Raised): C4 cash receipts (Line 2) are itemized on separate C3 reports.
                    # ONLY tag wa_c3_cash_deposits if C4's own in-kind receipts (B.1) match exact to the penny!
                    parsed_in = sum(
                        ln.amount_cents
                        for ln in lines
                        if ln.direction == "in" and not ln.is_excluded_from_cover and not ln.is_subitem
                    )
                    if cash_receipts != 0 and parsed_in == inkind_cents:
                        excluded_schedules.append("wa_c3_cash_deposits")

                    # Guard 2 (Spent): Check exact credit_expenditures offset & omitted D-PYMT debt payments.
                    parsed_out = sum(
                        ln.amount_cents
                        for ln in lines
                        if ln.direction == "out" and not ln.is_excluded_from_cover and not ln.is_subitem
                    )
                    gt50_cnt = sum(
                        1
                        for ln in lines
                        if ln.direction == "out"
                        and not ln.is_excluded_from_cover
                        and ln.tx_code == "A/GT50"
                    )
                    spent_diff = spent_cents - parsed_out
                    if spent_diff != 0:
                        if credit_exp != 0 and spent_diff == -credit_exp:
                            excluded_schedules.append("wa_credit_expenditures")
                        elif (
                            not used_userdata
                            and (spent_diff > 0 or (spent_diff + credit_exp) > 0)
                            and gt50_cnt < (cash_exp_cnt + credit_exp_cnt)
                        ):
                            excluded_schedules.append("wa_debt_payments_omitted_by_socrata")

    elif origin == "C3":
        family = "deposit_notice"
        desc = "Form C-3 Cash Receipts & Monetary Contributions Notice"
        is_fast_notice = True
        sums = _parse_metadata_sums(row.get("metadata"))
        if not sums and isinstance(userdata_payload, dict):
            sums = _parse_metadata_sums(userdata_payload.get("metadata"))
        if not sums and tier == "verified":
            quarantine_reason = f"WA C-3 report {rno} has missing/empty metadata.sums JSON"
        else:
            raised_cents = sum(
                parse_wa_cents(sums.get(k, {}).get("amount"))
                for k in (
                    "itemized_contributions",
                    "small",
                    "personal",
                    "anonymous",
                    "loans",
                    "misc_auction",
                )
            )
            loans_cents = parse_wa_cents(sums.get("loans", {}).get("amount"))
            used_userdata = isinstance(userdata_payload, dict) and isinstance(
                userdata_payload.get("user_data"), dict
            )
            socrata_c_lines = [_build_contrib_line(cr, version_id) for cr in c_rows]
            socrata_l_lines = [
                ln for lr_row in l_rows if (ln := _build_loan_line(lr_row, version_id)) is not None
            ]
            socrata_c3_sum = sum(
                ln.amount_cents
                for ln in (socrata_c_lines + socrata_l_lines)
                if not ln.is_excluded_from_cover
            )
            if used_userdata and (
                amended_by
                or (not socrata_c_lines and not socrata_l_lines)
                or socrata_c3_sum != raised_cents
            ):
                lines.extend(
                    parse_wa_userdata_lines(userdata_payload, version_id=version_id, origin="C3")
                )
            else:
                lines.extend(socrata_c_lines)
                lines.extend(socrata_l_lines)
            if tier == "verified" and amended_by and not c_rows and not socrata_l_lines and not used_userdata:
                excluded_schedules.append("wa_superseded_lines_omitted_by_socrata")

    else:  # C6 Independent Expenditure
        family = "ie_misc"
        desc = "Form C-6 Independent Expenditure Report"
        is_fast_notice = True
        lines, spent_cents = _build_c6_ie_lines(i_rows, version_id)
        if not i_rows and tier == "verified":
            excluded_schedules.append("wa_c6_no_itemized_export")
        else:
            c62_sum = sum(
                ln.amount_cents
                for ln in lines
                if ln.direction == "out" and not ln.is_subitem and not ln.is_excluded_from_cover
            )
            if spent_cents != c62_sum:
                # Some C6 amendments report cumulative/adjusted total_this_report across multiple C6.2 lines
                excluded_schedules.append("wa_c6_multi_period_summary")

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=WA_SOURCE_SYSTEM,
        committee_ns_id=existing_comm.committee_ns_id,
        report_family=family,
        agency_report_type_id=origin,
        agency_report_type_desc=desc,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=WA_SOURCE_SYSTEM,
        agency_filing_id=rno,
        agency_amendment_id="",
        previous_agency_filing_id=prev_id,
        version_status="full_replacement" if prev_id else "original",
        agency_filed_at=filed_at,
        tier=tier,
        is_verified=(tier == "verified"),
        beginning_balance_cents=None,
        raised_cents=raised_cents,
        spent_cents=spent_cents,
        cash_on_hand_cents=cash_on_hand_cents,
        loans_cents=loans_cents,
        debts_cents=debts_cents,
        inkind_cents=inkind_cents,
        official_url=url,
        dataset_name="reports",
        row_locator=f"7qr9-q2c9:{rno}",
        excluded_schedules=sorted(set(excluded_schedules)),
    )

    return (
        ParsedReportBundle(
            committee=existing_comm,
            logical_report=lr,
            version=rv,
            lines=lines,
        ),
        quarantine_reason,
    )


def parse_wa_pdc_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "3.0.0",
    mapping_version: str = "3.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse validated WA PDC Socrata JSON snapshots into a canonical ParsedBatch."""
    committees_by_id: dict[str, CommitteeDTO] = {}
    if "committees" in file_paths and file_paths["committees"].exists():
        raw_comms = json.loads(file_paths["committees"].read_text(encoding="utf-8"))
        for row in raw_comms:
            dto = parse_wa_committee_row(row)
            if dto is not None:
                committees_by_id[dto.committee_ns_id] = dto

    raw_reports: list[dict[str, Any]] = []
    if "reports" in file_paths and file_paths["reports"].exists():
        raw_reports = json.loads(file_paths["reports"].read_text(encoding="utf-8"))

    contribs_by_rno: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "contribs" in file_paths and file_paths["contribs"].exists():
        for row in json.loads(file_paths["contribs"].read_text(encoding="utf-8")):
            rno = clean_str(row.get("report_number"))
            if rno:
                contribs_by_rno[rno].append(row)

    expend_by_rno: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "expend" in file_paths and file_paths["expend"].exists():
        for row in json.loads(file_paths["expend"].read_text(encoding="utf-8")):
            rno = clean_str(row.get("report_number"))
            if rno:
                expend_by_rno[rno].append(row)

    ies_by_rno: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "ies" in file_paths and file_paths["ies"].exists():
        for row in json.loads(file_paths["ies"].read_text(encoding="utf-8")):
            rno = clean_str(row.get("report_number"))
            if rno:
                bare = rno[3:] if rno.upper().startswith("C6-") else rno
                ies_by_rno[bare].append(row)
                ies_by_rno[f"C6-{bare}"].append(row)

    loans_by_rno: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if "loans" in file_paths and file_paths["loans"].exists():
        for row in json.loads(file_paths["loans"].read_text(encoding="utf-8")):
            rno = clean_str(row.get("report_number"))
            if rno:
                loans_by_rno[rno].append(row)

    userdata_by_rno: dict[str, dict[str, Any]] = {}
    if "userdata" in file_paths and file_paths["userdata"].exists():
        raw_ud = json.loads(file_paths["userdata"].read_text(encoding="utf-8"))
        if isinstance(raw_ud, dict):
            for k, v in raw_ud.items():
                if isinstance(v, dict):
                    userdata_by_rno[str(k).strip()] = v

    # Index reports by report_number to resolve amends_report chains to root & sort chronologically
    report_map: dict[str, dict[str, Any]] = {}
    for row in raw_reports:
        rno = clean_str(row.get("report_number"))
        origin = (clean_str(row.get("origin")) or "").upper()
        if rno and origin in ("C3", "C4", "C6"):
            report_map[rno] = row

    def find_root_and_depth(rno: str) -> tuple[str, int]:
        seen: set[str] = {rno}
        cur = rno
        depth = 0
        while True:
            row = report_map.get(cur)
            if not row:
                break
            prev = clean_str(row.get("amends_report"))
            if not prev or prev in seen:
                break
            seen.add(prev)
            depth += 1
            if prev not in report_map:
                return prev, depth
            cur = prev
        return cur, depth

    # Sort originals BEFORE amendments (by chain depth ASC, receipt_date ASC, report_number ASC)
    # so bitemporal lineage supersession resolves cleanly in a single pass!
    ordered_rnos = sorted(
        report_map.keys(),
        key=lambda rno: (
            find_root_and_depth(rno)[1],
            str(report_map[rno].get("receipt_date") or ""),
            rno,
        ),
    )

    logical_reports_by_id: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined_filings: dict[str, str] = {}
    latest_filed: datetime | None = None

    for rno in ordered_rnos:
        row = report_map[rno]
        root_rno, _ = find_root_and_depth(rno)
        bundle, q_reason = build_wa_report_bundle_from_row(
            row,
            contrib_rows=contribs_by_rno.get(rno),
            expend_rows=expend_by_rno.get(rno),
            ie_rows=ies_by_rno.get(rno),
            loan_rows=loans_by_rno.get(rno),
            userdata_payload=userdata_by_rno.get(rno),
            root_report_number=root_rno,
            committee_lookup=committees_by_id,
            tier="verified",
        )
        if bundle is None:
            continue
        if q_reason:
            quarantined_filings[rno] = q_reason

        committees_by_id.setdefault(bundle.committee.committee_ns_id, bundle.committee)
        logical_reports_by_id[bundle.logical_report.logical_report_id] = bundle.logical_report
        versions.append(bundle.version)
        lines.extend(bundle.lines)

        if bundle.version.agency_filed_at and (
            latest_filed is None or bundle.version.agency_filed_at > latest_filed
        ):
            latest_filed = bundle.version.agency_filed_at

    return ParsedBatch(
        source_system=WA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_filed or datetime.now(timezone.utc),
        committees=list(committees_by_id.values()),
        logical_reports=list(logical_reports_by_id.values()),
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined_filings,
    )

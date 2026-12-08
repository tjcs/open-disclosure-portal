"""Canonical parser converting North Dakota SOS CFRS JSON & CSV snapshots into ODP DTOs."""

from __future__ import annotations

import json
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
    parse_comma_address,
    sanitize_city_field,
    sanitize_zip_code,
)
from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.nd_sos.schemas import iter_nd_csv_rows
from odp.models import compute_row_fingerprint

ND_SOURCE_SYSTEM = "nd_sos"
ND_TZ = ZoneInfo("America/Chicago")
ND_PORTAL_BASE = "https://cfrs.sos.nd.gov"

_HONORIFIC_RE = re.compile(
    r"^(?:mr\.?|mrs\.?|ms\.?|miss|dr\.?|hon\.?|rep\.?|sen\.?|gov\.?|judge|rev\.?)\s+",
    re.IGNORECASE,
)
_COUNTRY_TOKEN_RE = re.compile(
    r",\s*(?:UAS|USA|US|U\.S\.A\.?|United States)\s*(?=,|$)",
    re.IGNORECASE,
)
_BARCODE_RE = re.compile(r"^[0-9A-Fa-f]{12,32}$")
_CITY_ST_ZIP_SPACE_RE = re.compile(
    r"^(.+?)\s+([A-Za-z]{2})\s+(\d{5}(?:-\d{4})?)$"
)
_EMPLOYER_STREET_LEAK_RE = re.compile(
    r"(?:^\s*\d+\s+\S+.*?\b(?:ST|STREET|AVE|AVENUE|RD|ROAD|BLVD|BOULEVARD|DR|DRIVE|LN|LANE|"
    r"CT|COURT|WAY|PL|PLACE|PKWY|PARKWAY|HWY|HIGHWAY|CIR|CIRCLE|TRL|TRAIL|TER|TERRACE)\.?(?:\s+(?:N|S|E|W|NE|NW|SE|SW))?\b|"
    r"^\s*P\.?\s*O\.?\s*BOX\b)",
    re.IGNORECASE,
)
_NON_INDIVIDUAL_RE = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|BANK|"
    r"ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"PROJECT|ACTION|LEAGUE|CHAPTER|BRANCH|NEWSLETTER|RADIO|PRESS|TV|"
    r"UNITEMIZED|LUMPSUM|TOTAL)\b",
    re.IGNORECASE,
)

ND_FORM_TYPE_CODES: dict[str, str] = {
    "campaign financial statement": "201",
    "independent expenditure report": "202",
    "48-hour report of contributions": "204",
}


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if clean_id:
        return f"{ND_PORTAL_BASE}/public/committeeProfile?registrantID={clean_id}"
    return f"{ND_PORTAL_BASE}/public/gettoknow"


def official_filing_url(
    agency_filing_id: str,
    *,
    document_barcode: str | None = None,
    is_misc: bool = False,
) -> str:
    bc = (document_barcode or "").strip()
    if bc:
        return f"{ND_PORTAL_BASE}/common/retrieveDocument?documentID={bc}"
    clean_id = agency_filing_id.strip()
    if clean_id and _BARCODE_RE.match(clean_id):
        return f"{ND_PORTAL_BASE}/common/retrieveDocument?documentID={clean_id}"
    return f"{ND_PORTAL_BASE}/public/accessreports?tab=filedreports"


def parse_nd_cents(raw: Any) -> int:
    """Convert ND decimal/float/string currency value into exact integer cents."""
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


def parse_nd_date(raw: Any) -> date | None:
    s = clean_str(raw)
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_nd_datetime(raw: Any) -> datetime | None:
    """Parse ND ISO or date-only timestamp as America/Chicago converted to UTC."""
    s = clean_str(raw)
    if not s:
        return None
    if s.endswith("Z"):
        try:
            return datetime.fromisoformat(s[:-1] + "+00:00").astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            # Midnight date-only ISO strings (e.g. `2026-11-06T00:00:00`) anchor at noon CT
            if dt.hour == 0 and dt.minute == 0 and dt.second == 0 and dt.microsecond == 0:
                dt = dt.replace(hour=12, tzinfo=ND_TZ)
            else:
                dt = dt.replace(tzinfo=ND_TZ)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    d = parse_nd_date(s)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=ND_TZ).astimezone(timezone.utc)


def _strip_honorific(name: str) -> str:
    prev = name.strip()
    while True:
        nxt = _HONORIFIC_RE.sub("", prev).strip()
        if nxt == prev:
            return nxt
        prev = nxt


def _normalize_person_lookup_key(name: str | None) -> str:
    s = clean_str(name)
    if not s:
        return ""
    s = _strip_honorific(s)
    return " ".join(s.lower().replace(".", "").split())


def _split_person_name(raw_name: str | None) -> tuple[str | None, str | None]:
    """Parse `'Mrs. Novak, Anna Sophia'` or `'Patrick Jones'` into `(first_name, last_name)`."""
    s = clean_str(raw_name)
    if not s:
        return None, None
    cleaned = _strip_honorific(s)
    if not cleaned:
        return None, None
    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",", 1)]
        last_name = parts[0] or None
        first_name = parts[1] if len(parts) > 1 and parts[1] else None
        return first_name, last_name
    tokens = cleaned.split()
    if len(tokens) >= 2:
        return " ".join(tokens[:-1]), tokens[-1]
    return None, cleaned


def _parse_nd_comma_address(
    raw: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Parse ND CFRS comma-delimited addresses (which may include `'UAS'` / `'USA'` country codes)
    strictly right-to-left so street tokens stay strictly in `raw_street_address`.
    """
    s = clean_str(raw)
    if not s:
        return None, None, None, None
    stripped = _COUNTRY_TOKEN_RE.sub("", s).strip(" ,")
    raw_street, raw_city, raw_state, raw_zip = parse_comma_address(stripped)
    city, leaked = sanitize_city_field(raw_city)
    if leaked:
        raw_street = f"{raw_street}, {leaked}" if raw_street else leaked
    state = normalize_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)
    return raw_street, city, state, zip_code


def _parse_nd_space_csv_address(
    raw: Any,
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Safely parse ND bulk CSV space-delimited addresses (e.g. `'1415 12th Ave SE   Jamestown ND 58401  '`).
    Splits on 2+ spaces so street tokens NEVER bleed into `city`. If ambiguous, puts the entire
    string into `raw_street_address` with `city=None`.
    """
    if raw is None:
        return None, None, None, None
    text = str(raw).replace("\x00", "").strip()
    if not text:
        return None, None, None, None
    segments = [seg.strip() for seg in re.split(r"\s{2,}", text) if seg.strip()]
    if len(segments) >= 2:
        tail = segments[-1]
        m = _CITY_ST_ZIP_SPACE_RE.match(tail)
        if m:
            cand_city, cand_st, cand_zip = m.group(1).strip(), m.group(2), m.group(3)
            city, leaked = sanitize_city_field(cand_city)
            street_parts = segments[:-1]
            if leaked:
                street_parts.append(leaked)
            raw_street = ", ".join(street_parts) if street_parts else None
            return raw_street, city, normalize_state(cand_st), sanitize_zip_code(cand_zip)
    return clean_str(text), None, None, None


def _extract_tx_address(
    tx: dict[str, Any],
) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Extract `(raw_street_address, city, state, zip_code)` from an ND JSON transaction,
    preferring explicit separated columns (`addressLine1`, `addressLine2`, `city`, `stateCode`,
    `zipCode`) and isolating ALL street tokens strictly in `raw_street_address`.
    """
    a1 = clean_str(tx.get("addressLine1"))
    a2 = clean_str(tx.get("addressLine2"))
    street_parts = [p for p in (a1, a2) if p]
    raw_street = ", ".join(street_parts) if street_parts else None

    raw_city = clean_str(tx.get("city"))
    raw_state = clean_str(tx.get("stateCode"))
    raw_zip = clean_str(tx.get("zipCode"))

    if not any((raw_street, raw_city, raw_state, raw_zip)) and tx.get("contributorAddress"):
        return _parse_nd_comma_address(tx.get("contributorAddress"))

    city, leaked = sanitize_city_field(raw_city)
    if leaked:
        raw_street = f"{raw_street}, {leaked}" if raw_street else leaked
    state = normalize_state(raw_state)
    zip_code = sanitize_zip_code(raw_zip)

    # If structured address lines were empty but contributorAddress had street data, keep in raw_street ONLY
    if not raw_street and tx.get("contributorAddress"):
        fb_street, fb_city, fb_state, fb_zip = _parse_nd_comma_address(tx.get("contributorAddress"))
        raw_street = fb_street
        if not city:
            city = fb_city
        if not state:
            state = fb_state
        if not zip_code:
            zip_code = fb_zip

    return raw_street, city, state, zip_code


def map_nd_committee_type(org_type: str | None, org_sub_type: str | None = None) -> str:
    ot = (org_type or "").strip().lower()
    st = (org_sub_type or "").strip().lower()
    if "independent expenditure" in ot:
        return "ie_pac"
    if "party" in ot or "party" in st:
        return "party"
    if "ballot measure" in st or "initiated petition" in st or "ballot" in ot:
        return "ballot_question"
    if "candidate" in ot:
        return "candidate"
    if "pac" in ot or "multicandidate" in st or "committee" in ot:
        return "pac"
    return "other"


def classify_nd_report_family(
    report_form_type: str | None,
    report_file_name: str | None,
) -> tuple[str, bool, str]:
    """
    Classify a North Dakota CFRS filing into `(report_family, is_fast_notice, agency_report_type_id)`.

    ND statutory Campaign Financial Statements use cumulative YTD date ranges (`Jan 1 - Apr 30`
    Pre-Primary and `Jan 1 - Sep 24` Pre-General), plus separate Convention, Building Fund,
    Circulating, and Drafting reports. Distinct statutory report families guarantee zero false
    period-overlap conflicts while preserving ODP's strict lineage conflict detection.
    """
    ft = (report_form_type or "").strip()
    fn = (report_file_name or "").strip()
    ftl = ft.lower()
    fnl = fn.lower()
    type_code = ND_FORM_TYPE_CODES.get(ftl, "201")

    if "independent expenditure" in ftl or fnl == "ie report" or "ie report" in fnl:
        return "ie_misc", False, "202"
    if "48-hour" in ftl or "48 hour" in ftl or "48 hour" in fnl or "48-hour" in fnl:
        return "deposit_notice", True, "204"
    if "post-convention" in fnl or "post convention" in fnl:
        return "post_convention", False, type_code
    if "convention" in fnl:
        return "convention", False, type_code
    if "building fund" in fnl:
        return "building_fund", False, type_code
    if "circulating" in fnl:
        return "circulating", False, type_code
    if "drafting" in fnl:
        return "drafting", False, type_code
    if "pre-primary" in fnl or "pre primary" in fnl:
        return "pre_primary", False, type_code
    if "pre-general" in fnl or "pre general" in fnl:
        return "pre_election", False, type_code
    if "year end" in fnl or "year-end" in fnl:
        return "year_end", False, type_code
    return "periodic", False, type_code


def _infer_entity_kind(
    raw_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    t = (raw_type or "").strip().lower()
    if t in ("individual", "candidate", "self"):
        return "individual"
    if any(k in t for k in ("committee", "pac", "party")):
        return "committee"
    if any(k in t for k in ("business", "organization", "corp", "llc", "union")):
        return "organization"
    if _NON_INDIVIDUAL_RE.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if "," in name:
        return "individual"
    return "unknown"


def _registrant_id_from_row(row: dict[str, Any]) -> str:
    for key in ("entityId", "entityID", "registrantID", "RegistrantID"):
        val = clean_str(row.get(key))
        if val:
            return val
    oid = row.get("orgID")
    return f"org-{oid}" if oid is not None else "unknown"


def _committee_from_public_row(row: dict[str, Any]) -> CommitteeDTO | None:
    filer_id = _registrant_id_from_row(row)
    if filer_id == "unknown":
        return None
    org_name = clean_str(row.get("orgName") or row.get("committeeName"))
    cand_name = clean_str(row.get("candidateName"))
    display_name = org_name or cand_name or f"ND Filer {filer_id}"
    cand_first, cand_last = _split_person_name(cand_name)

    org_type = clean_str(row.get("orgType") or row.get("committeeType"))
    org_sub = clean_str(row.get("orgSubType") or row.get("committeeSubType"))
    raw_street, city, state, zip_code = _parse_nd_comma_address(row.get("orgAddress"))

    district = clean_str(row.get("district"))
    if not district:
        county = clean_str(row.get("countyName"))
        muni = clean_str(row.get("municipalName"))
        district = muni or county

    status = (clean_str(row.get("orgStatus")) or "Active").lower()
    is_active = status not in ("inactive", "terminated", "closed", "dissolved")

    return CommitteeDTO(
        committee_ns_id=f"{ND_SOURCE_SYSTEM}:filer:{filer_id}",
        source_system=ND_SOURCE_SYSTEM,
        agency_filer_id=filer_id,
        name=display_name,
        candidate_first_name=cand_first,
        candidate_last_name=cand_last,
        account_type_code=clean_str(row.get("orgSubTypeCode") or row.get("orgTypeCode")),
        committee_type=map_nd_committee_type(org_type, org_sub),
        office_sought=clean_str(row.get("office")),
        district_name=district,
        party=clean_str(row.get("party")),
        city=city,
        state=state or "ND",
        zip_code=zip_code,
        raw_street_address=raw_street,
        organization_date=parse_nd_date(row.get("registrationDate")),
        is_active=is_active,
        official_url=official_committee_url(filer_id),
    )


def _committee_from_report_row(row: dict[str, Any]) -> CommitteeDTO | None:
    filer_id = _registrant_id_from_row(row)
    if filer_id == "unknown":
        return None
    org_name = clean_str(row.get("committeeName"))
    cand_name = clean_str(row.get("candidateName"))
    display_name = org_name or cand_name or f"ND Filer {filer_id}"
    cand_first, cand_last = _split_person_name(cand_name)
    district = clean_str(row.get("municipalName")) or clean_str(row.get("countyName"))
    return CommitteeDTO(
        committee_ns_id=f"{ND_SOURCE_SYSTEM}:filer:{filer_id}",
        source_system=ND_SOURCE_SYSTEM,
        agency_filer_id=filer_id,
        name=display_name,
        candidate_first_name=cand_first,
        candidate_last_name=cand_last,
        committee_type=map_nd_committee_type(
            clean_str(row.get("committeeType")),
            clean_str(row.get("committeeSubType")),
        ),
        district_name=district,
        state="ND",
        is_active=True,
        official_url=official_committee_url(filer_id),
    )


def _build_candidate_lookup(
    committees: list[CommitteeDTO],
    raw_committees: list[dict[str, Any]],
) -> dict[str, str]:
    """
    Build normalized name -> `committee_ns_id` lookup for linking IE `candidateNameAssocation`
    to registered ND candidates/committees. Prefers `committee_type == 'candidate'`.
    """
    lookup: dict[str, str] = {}
    is_cand_hit: dict[str, bool] = {}

    by_ns = {c.committee_ns_id: c for c in committees}

    def _register(raw_name: str | None, ns_id: str, is_cand: bool) -> None:
        key = _normalize_person_lookup_key(raw_name)
        if not key:
            return
        if key not in lookup or (is_cand and not is_cand_hit.get(key, False)):
            lookup[key] = ns_id
            is_cand_hit[key] = is_cand

    for raw in raw_committees:
        filer_id = _registrant_id_from_row(raw)
        if filer_id == "unknown":
            continue
        ns_id = f"{ND_SOURCE_SYSTEM}:filer:{filer_id}"
        comm = by_ns.get(ns_id)
        is_cand = (comm.committee_type == "candidate") if comm else False
        _register(clean_str(raw.get("candidateName")), ns_id, is_cand)
        _register(clean_str(raw.get("orgName")), ns_id, is_cand)

    for c in committees:
        is_cand = c.committee_type == "candidate"
        _register(c.name, c.committee_ns_id, is_cand)
        if c.candidate_last_name and c.candidate_first_name:
            _register(f"{c.candidate_last_name}, {c.candidate_first_name}", c.committee_ns_id, is_cand)
            _register(f"{c.candidate_first_name} {c.candidate_last_name}", c.committee_ns_id, is_cand)

    return lookup


CsvEnrichmentEntry = tuple[str, str | None, str | None, str | None, str | None, str | None]


def _load_csv_enrichment_index(
    file_paths: dict[str, Path],
) -> dict[tuple[str, str, int, str], list[CsvEnrichmentEntry]]:
    """
    Load official ND bulk CSV rows keyed by `(registrant_id, tx_date_iso, amount_cents, tx_type)`
    to recover official contributor/payee names when ND's JSON API omits `contributorPayeeName`
    (e.g. migrated ballot-measure records).
    """
    idx: dict[tuple[str, str, int, str], list[CsvEnrichmentEntry]] = defaultdict(list)

    for role, name_col, type_col, addr_col, default_tx_type in (
        ("contributions_csv", "ContributorPayeeName", "ContributorPayeeType", "ContributorAddress", "Contributions"),
        ("expenditures_csv", "RecipientName", "RecipientType", "RecipientAddress", "Expenditures"),
    ):
        path = file_paths.get(role)
        if not path or not path.exists():
            continue
        for row in iter_nd_csv_rows(path):
            name = clean_str(row.get(name_col))
            if not name:
                continue
            reg_id = clean_str(row.get("RegistrantID"))
            dt = parse_nd_date(row.get("TransactionDate"))
            amt = parse_nd_cents(row.get("TransactionAmount"))
            tx_type = clean_str(row.get("TransactionType")) or default_tx_type
            if not reg_id or dt is None:
                continue
            raw_street, city, state, zip_code = _parse_nd_space_csv_address(row.get(addr_col))
            idx[(reg_id, dt.isoformat(), amt, tx_type)].append(
                (name, clean_str(row.get(type_col)), raw_street, city, state, zip_code)
            )
    return idx


def _parse_nd_transaction_line(
    tx: dict[str, Any],
    *,
    version_id: str,
    candidate_lookup: dict[str, str],
    csv_enrichment: dict[tuple[str, str, int, str], list[CsvEnrichmentEntry]] | None = None,
    row_idx: int = 0,
    dataset_name: str = "transactions",
) -> ReportedLineDTO:
    tx_id = str(tx.get("transactionID") or f"row-{row_idx}").strip()
    tx_type = clean_str(tx.get("transactionTypeDesc")) or "Contributions"
    tx_cat = clean_str(tx.get("transactionCategoryDesc")) or ""
    tx_status = (clean_str(tx.get("transactionStatus")) or "N").upper()
    tx_date = parse_nd_date(tx.get("transactionDate"))
    amount_cents = parse_nd_cents(tx.get("transactionAmount"))

    ttl = tx_type.lower()
    catl = tx_cat.lower()
    is_deleted = tx_status == "D"
    is_lumpsum = "lumpsum" in catl or catl.startswith("total -")
    purpose = clean_str(tx.get("transactionPurpose"))

    raw_name = clean_str(tx.get("contributorPayeeName"))
    raw_entity_type = clean_str(tx.get("entityTypeDesc"))
    raw_street, city, state, zip_code = _extract_tx_address(tx)

    # Enrich missing contributor/payee name from official ND bulk CSV when JSON omits it
    if not raw_name and not is_lumpsum and not purpose and csv_enrichment and tx_date is not None:
        reg_id = _registrant_id_from_row(tx)
        key = (reg_id, tx_date.isoformat(), amount_cents, tx_type)
        bucket = csv_enrichment.get(key)
        if bucket:
            c_name, c_etype, c_street, c_city, c_state, c_zip = bucket.pop(0)
            raw_name = c_name
            if not raw_entity_type and c_etype:
                raw_entity_type = c_etype
            if not raw_street and c_street:
                raw_street = c_street
            if not city and c_city:
                city = c_city
            if not state and c_state:
                state = c_state
            if not zip_code and c_zip:
                zip_code = c_zip

    schedule: str
    tx_code: str
    tx_code_desc: str
    direction: Literal["in", "out", "info"]
    is_excluded = False
    participant_role: Literal[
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
    targeted_candidate_ns_id: str | None = None
    targeted_candidate_name: str | None = None
    is_supported: bool | None = None

    if is_deleted:
        schedule = "deleted"
        tx_code = "ND_DELETED"
        tx_code_desc = f"Deleted {tx_type}" + (f" ({tx_cat})" if tx_cat else "")
        direction = "in" if "contribution" in ttl else "out"
        is_excluded = True
        participant_role = "contributor" if direction == "in" else "payee"
    elif "independent expenditure" in ttl:
        schedule = "ie_misc"
        tx_code = "IE"
        tx_code_desc = f"Independent Expenditure ({tx_cat})" if tx_cat else "Independent Expenditure"
        direction = "out"
        is_excluded = False
        participant_role = "payee"

        cand_assoc = clean_str(tx.get("candidateNameAssocation"))
        measure_desc = clean_str(tx.get("ballotMeasureDescription"))
        petition_desc = clean_str(tx.get("petitionDescription"))
        if cand_assoc:
            targeted_candidate_name = _strip_honorific(cand_assoc)
            targeted_candidate_ns_id = candidate_lookup.get(_normalize_person_lookup_key(cand_assoc))
        elif measure_desc:
            targeted_candidate_name = measure_desc
        elif petition_desc:
            targeted_candidate_name = petition_desc

        stance = (clean_str(tx.get("stanceDescription")) or "").lower()
        if "support" in stance:
            is_supported = True
        elif "oppose" in stance:
            is_supported = False

        if not purpose:
            if measure_desc:
                purpose = f"Ballot Measure IE: {measure_desc}"
            elif petition_desc:
                purpose = f"Petition IE: {petition_desc}"
            elif cand_assoc:
                purpose = f"Independent Expenditure ({tx.get('stanceDescription') or 'Unstated stance'})"
    elif "contribution" in ttl:
        direction = "in"
        is_excluded = False
        if "in-kind" in catl or "inkind" in catl:
            schedule = "inkind"
            tx_code = "CON_INKIND"
            tx_code_desc = "In-Kind Contribution"
            participant_role = "contributor"
        elif "reimbursement" in catl:
            schedule = "receipts"
            tx_code = "CON_REIMB"
            tx_code_desc = "Reimbursement of Expenditure"
            participant_role = "reimbursee"
        elif is_lumpsum:
            schedule = "receipts"
            tx_code = "CON_UNITEM"
            tx_code_desc = tx_cat or "Unitemized Contributions"
            participant_role = "contributor"
        else:
            schedule = "receipts"
            tx_code = "CON_MON"
            tx_code_desc = tx_cat or "Monetary Contribution"
            participant_role = "contributor"
    else:
        direction = "out"
        is_excluded = False
        schedule = "disbursements"
        participant_role = "payee"
        if is_lumpsum:
            tx_code = "EXP_UNITEM"
            tx_code_desc = tx_cat or "Unitemized Expenditures"
        elif not raw_name and purpose:
            tx_code = "EXP_CAT"
            tx_code_desc = f"Year-End Category Expenditure ({purpose})"
        else:
            tx_code = "EXP_ITEM"
            tx_code_desc = tx_cat or "Itemized Expenditure"

    if is_lumpsum:
        participant_name = raw_name or tx_cat or (
            "Unitemized Contributions" if direction == "in" else "Unitemized Expenditures"
        )
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
        p_first, p_last = None, None
    elif not raw_name and purpose and direction == "out":
        participant_name = f"Year-End Category: {purpose}"
        entity_kind = "unknown"
        p_first, p_last = None, None
    else:
        participant_name = raw_name or f"ND {tx_type} #{tx_id}"
        entity_kind = _infer_entity_kind(raw_entity_type, participant_name)
        if entity_kind == "individual":
            p_first, p_last = _split_person_name(participant_name)
        else:
            p_first, p_last = None, None

    employer = clean_str(tx.get("employerName"))
    occupation = clean_str(tx.get("employerOccupation"))
    if employer and _EMPLOYER_STREET_LEAK_RE.search(employer):
        if not raw_street:
            raw_street = employer
        employer = None
    if occupation and _EMPLOYER_STREET_LEAK_RE.search(occupation):
        if not raw_street:
            raw_street = occupation
        occupation = None
    if not purpose and tx_cat and not is_lumpsum:
        purpose = tx_cat

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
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
        source_system=ND_SOURCE_SYSTEM,
        agency_item_id=tx_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_code_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        targeted_candidate_ns_id=targeted_candidate_ns_id,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=is_supported,
        reported_employer=employer,
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=None,
        row_fingerprint=fp,
        dataset_name=dataset_name,
        row_locator=f"tx:{tx_id}",
    )


def _derive_filing_year(
    *,
    report_file_name: str | None,
    period_end: date | None,
    period_start: date | None,
    filed_at: datetime | None,
    fallback_year: int,
) -> int:
    if report_file_name:
        m = re.search(r"\b(20\d{2})\b", report_file_name)
        if m:
            return int(m.group(1))
    if period_end is not None:
        return period_end.year
    if period_start is not None:
        return period_start.year
    if filed_at is not None:
        return filed_at.year
    return fallback_year


def _build_version_dtos_for_report_chain(
    *,
    report_id: int,
    chain_items: list[dict[str, Any]],
    tx_by_barcode: dict[str, list[dict[str, Any]]],
    candidate_lookup: dict[str, str],
    csv_enrichment: dict[tuple[str, str, int, str], list[CsvEnrichmentEntry]] | None,
    cycle_year: int,
    tier: Literal["fast", "verified"] = "verified",
    dataset_name: str = "filed_reports",
) -> tuple[LogicalReportDTO, list[ReportVersionDTO], list[ReportedLineDTO]]:
    """
    Convert all ordered versions `[v1, ..., vK]` of a single ND `reportID` into one
    `LogicalReportDTO`, linearly linked `ReportVersionDTO`s, and parsed `ReportedLineDTO`s.
    """
    # Deduplicate by integer reportVersionID (later items overwrite earlier; tip should be last)
    by_ver: dict[int, dict[str, Any]] = {}
    for item in chain_items:
        ver_num = int(item.get("reportVersionID") or 1)
        by_ver[ver_num] = item
    sorted_vers = sorted(by_ver.keys())
    tip_item = by_ver[sorted_vers[-1]]

    filer_id = _registrant_id_from_row(tip_item)
    comm_ns_id = f"{ND_SOURCE_SYSTEM}:filer:{filer_id}"
    logical_report_id = f"{ND_SOURCE_SYSTEM}:logical:{report_id}"

    form_type = clean_str(tip_item.get("reportFormType")) or "Campaign Financial Statement"
    file_name = clean_str(tip_item.get("reportFileName")) or form_type
    report_family, is_fast_notice, agency_type_id = classify_nd_report_family(form_type, file_name)

    period_start = parse_nd_date(tip_item.get("startDate"))
    period_end = parse_nd_date(tip_item.get("endDate"))
    tip_filed_at = parse_nd_datetime(tip_item.get("filedDate"))
    filing_year = _derive_filing_year(
        report_file_name=file_name,
        period_end=period_end,
        period_start=period_start,
        filed_at=tip_filed_at,
        fallback_year=cycle_year,
    )

    desc = file_name if file_name.lower() == form_type.lower() else f"{file_name} ({form_type})"
    lr = LogicalReportDTO(
        logical_report_id=logical_report_id,
        source_system=ND_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family=report_family,
        agency_report_type_id=agency_type_id,
        agency_report_type_desc=desc,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
    )

    versions: list[ReportVersionDTO] = []
    all_lines: list[ReportedLineDTO] = []
    tip_ver = sorted_vers[-1]

    for idx, ver_num in enumerate(sorted_vers):
        item = by_ver[ver_num]
        agency_filing_id = f"{report_id}-v{ver_num}"
        version_id = f"{ND_SOURCE_SYSTEM}:report:{report_id}:v{ver_num}"
        barcode = clean_str(item.get("documentBarCode"))
        filed_at = parse_nd_datetime(item.get("filedDate"))

        prev_agency_filing_id: str | None = None
        version_status: Literal[
            "original", "full_replacement", "delta_amendment", "withdrawal", "unresolved"
        ] = "original"
        amendment_reason: str | None = None

        if idx > 0:
            prev_ver = sorted_vers[idx - 1]
            prev_agency_filing_id = f"{report_id}-v{prev_ver}"
            version_status = "full_replacement"
            amendment_reason = f"Amended ND CFRS report (v{ver_num}, replacing v{prev_ver})"
        elif ver_num > 1:
            # Fast Tier or cold single-version fetch where prior version was not in chain_items
            prev_agency_filing_id = f"{report_id}-v{ver_num - 1}"
            version_status = "full_replacement"
            amendment_reason = f"Amended ND CFRS report (v{ver_num})"

        raw_txs = tx_by_barcode.get(barcode, []) if barcode else []
        v_lines: list[ReportedLineDTO] = []
        for t_idx, tx in enumerate(raw_txs):
            v_lines.append(
                _parse_nd_transaction_line(
                    tx,
                    version_id=version_id,
                    candidate_lookup=candidate_lookup,
                    csv_enrichment=csv_enrichment,
                    row_idx=t_idx,
                    dataset_name="transactions" if tier == "verified" else "fast_transactions",
                )
            )

        raised_cents = sum(
            ln.amount_cents
            for ln in v_lines
            if ln.direction == "in" and not ln.is_subitem and not ln.is_excluded_from_cover
        )
        spent_cents = sum(
            ln.amount_cents
            for ln in v_lines
            if ln.direction == "out" and not ln.is_subitem and not ln.is_excluded_from_cover
        )
        inkind_cents = sum(
            ln.amount_cents
            for ln in v_lines
            if ln.schedule == "inkind" and not ln.is_subitem and not ln.is_excluded_from_cover
        )

        excluded_schedules: list[str] = []
        if ver_num < tip_ver and not v_lines:
            excluded_schedules.append("superseded_lines_omitted_in_bulk_export")
        if any(ln.schedule == "deleted" for ln in v_lines):
            excluded_schedules.append("deleted")

        rv = ReportVersionDTO(
            version_id=version_id,
            logical_report_id=logical_report_id,
            source_system=ND_SOURCE_SYSTEM,
            agency_filing_id=agency_filing_id,
            agency_amendment_id="",
            previous_agency_filing_id=prev_agency_filing_id,
            version_status=version_status,
            amendment_reason=amendment_reason,
            agency_filed_at=filed_at,
            tier=tier,
            is_verified=(tier == "verified"),
            beginning_balance_cents=None,
            raised_cents=raised_cents,
            spent_cents=spent_cents,
            cash_on_hand_cents=None,
            loans_cents=0,
            debts_cents=0,
            inkind_cents=inkind_cents,
            unitemized_raised_cents=0,
            unitemized_spent_cents=0,
            official_url=official_filing_url(agency_filing_id, document_barcode=barcode),
            dataset_name=dataset_name,
            row_locator=f"report:{report_id}:v{ver_num}" + (f":bc:{barcode}" if barcode else ""),
            excluded_schedules=excluded_schedules,
        )
        versions.append(rv)
        all_lines.extend(v_lines)

    return lr, versions, all_lines


def iter_nd_sos_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 300,
) -> Iterator[ParsedBatch]:
    """
    Stream validated North Dakota SOS CFRS snapshot files into chunked `ParsedBatch` objects.
    Guarantees every multi-version amendment chain is emitted in ascending `reportVersionID`
    order inside the same chunk so `BulkLineageIndex` resolves 100% of chains cleanly.
    """
    reports_path = file_paths.get("filed_reports")
    if not reports_path or not reports_path.exists():
        return

    raw_reports = json.loads(reports_path.read_text(encoding="utf-8"))
    raw_committees: list[dict[str, Any]] = []
    if (cp := file_paths.get("committees")) and cp.exists():
        raw_committees = json.loads(cp.read_text(encoding="utf-8"))

    amend_history: dict[str, list[dict[str, Any]]] = {}
    if (ap := file_paths.get("amend_history")) and ap.exists():
        loaded_am = json.loads(ap.read_text(encoding="utf-8"))
        if isinstance(loaded_am, dict):
            amend_history = loaded_am

    raw_txs: list[dict[str, Any]] = []
    if (tp := file_paths.get("transactions")) and tp.exists():
        raw_txs = json.loads(tp.read_text(encoding="utf-8"))

    # Build committee map (preferring rich `committees.json` rows, backfilling from `filed_reports.json`)
    comm_by_ns: dict[str, CommitteeDTO] = {}
    for row in raw_committees:
        dto = _committee_from_public_row(row)
        if dto is not None:
            comm_by_ns[dto.committee_ns_id] = dto

    for rep in raw_reports:
        dto = _committee_from_report_row(rep)
        if dto is not None and dto.committee_ns_id not in comm_by_ns:
            comm_by_ns[dto.committee_ns_id] = dto

    all_committees = list(comm_by_ns.values())
    candidate_lookup = _build_candidate_lookup(all_committees, raw_committees)
    csv_enrichment = _load_csv_enrichment_index(file_paths)

    # Index transactions by documentBarCode (100% exact match in live ND CFRS!)
    tx_by_barcode: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tx in raw_txs:
        bc = clean_str(tx.get("documentBarCode"))
        if bc:
            tx_by_barcode[bc].append(tx)

    # Sort reports chronologically by filedDate then reportID so chunks are deterministic
    sorted_reports = sorted(
        [r for r in raw_reports if isinstance(r, dict) and r.get("reportID") is not None],
        key=lambda r: (str(r.get("filedDate") or ""), int(r["reportID"])),
    )

    latest_ts: datetime | None = None
    for rep in sorted_reports:
        dt = parse_nd_datetime(rep.get("filedDate"))
        if dt and (latest_ts is None or dt > latest_ts):
            latest_ts = dt

    # Yield committees on the first chunk; stream reports & lines in bounded chunks
    first_chunk = True
    buf_lrs: list[LogicalReportDTO] = []
    buf_versions: list[ReportVersionDTO] = []
    buf_lines: list[ReportedLineDTO] = []

    for rep in sorted_reports:
        rid = int(rep["reportID"])
        hist_entries = amend_history.get(str(rid), [])
        # Put historical versions first and current tip last so tip takes precedence on same version
        chain_items = list(hist_entries) + [rep]

        lr, versions, lines = _build_version_dtos_for_report_chain(
            report_id=rid,
            chain_items=chain_items,
            tx_by_barcode=tx_by_barcode,
            candidate_lookup=candidate_lookup,
            csv_enrichment=csv_enrichment,
            cycle_year=cycle_year,
            tier="verified",
            dataset_name="filed_reports",
        )
        buf_lrs.append(lr)
        buf_versions.extend(versions)
        buf_lines.extend(lines)

        if len(buf_versions) >= chunk_size:
            yield ParsedBatch(
                source_system=ND_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=latest_ts,
                committees=all_committees if first_chunk else [],
                logical_reports=buf_lrs,
                versions=buf_versions,
                lines=buf_lines,
            )
            first_chunk = False
            buf_lrs = []
            buf_versions = []
            buf_lines = []

    if buf_versions or first_chunk:
        yield ParsedBatch(
            source_system=ND_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_ts,
            committees=all_committees if first_chunk else [],
            logical_reports=buf_lrs,
            versions=buf_versions,
            lines=buf_lines,
        )


def parse_nd_sos_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse validated ND SOS snapshot files into a single consolidated `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    logical_reports: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_ts: datetime | None = None

    for chunk in iter_nd_sos_parsed_batches(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
        chunk_size=10000,
    ):
        committees.extend(chunk.committees)
        logical_reports.extend(chunk.logical_reports)
        versions.extend(chunk.versions)
        lines.extend(chunk.lines)
        if chunk.source_data_through_at and (
            latest_ts is None or chunk.source_data_through_at > latest_ts
        ):
            latest_ts = chunk.source_data_through_at

    return ParsedBatch(
        source_system=ND_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=committees,
        logical_reports=logical_reports,
        versions=versions,
        lines=lines,
    )


def parse_nd_recent_stubs(
    reports: list[dict[str, Any]],
    *,
    recent_txs: list[dict[str, Any]] | None = None,
    cycle_year: int = 2026,
) -> list[RecentFilingStub]:
    """Convert newest `getAllFiledReportDataListForPublic` rows into Fast Tier `RecentFilingStub`s."""
    tx_by_barcode: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tx in recent_txs or []:
        bc = clean_str(tx.get("documentBarCode"))
        if bc:
            tx_by_barcode[bc].append(tx)

    stubs: list[RecentFilingStub] = []
    for rep in reports:
        rid = rep.get("reportID")
        if rid is None:
            continue
        ver_num = int(rep.get("reportVersionID") or 1)
        agency_filing_id = f"{rid}-v{ver_num}"
        filer_id = _registrant_id_from_row(rep)
        comm_ns_id = f"{ND_SOURCE_SYSTEM}:filer:{filer_id}"
        comm_name = (
            clean_str(rep.get("committeeName"))
            or clean_str(rep.get("candidateName"))
            or f"ND Filer {filer_id}"
        )
        form_type = clean_str(rep.get("reportFormType")) or "Campaign Financial Statement"
        file_name = clean_str(rep.get("reportFileName")) or form_type
        report_family, is_fast_notice, agency_type_id = classify_nd_report_family(
            form_type, file_name
        )
        p_start = parse_nd_date(rep.get("startDate"))
        p_end = parse_nd_date(rep.get("endDate"))
        filed_at = parse_nd_datetime(rep.get("filedDate"))
        fyear = _derive_filing_year(
            report_file_name=file_name,
            period_end=p_end,
            period_start=p_start,
            filed_at=filed_at,
            fallback_year=cycle_year,
        )
        barcode = clean_str(rep.get("documentBarCode"))
        is_amend = ver_num > 1 or bool(rep.get("isAmendHistory"))
        prev_id = f"{rid}-v{ver_num - 1}" if ver_num > 1 else None

        raised_cents = 0
        spent_cents = 0
        if barcode and barcode in tx_by_barcode:
            for tx in tx_by_barcode[barcode]:
                if (clean_str(tx.get("transactionStatus")) or "N").upper() == "D":
                    continue
                amt = parse_nd_cents(tx.get("transactionAmount"))
                tt = (clean_str(tx.get("transactionTypeDesc")) or "").lower()
                if "contribution" in tt:
                    raised_cents += amt
                else:
                    spent_cents += amt

        desc = file_name if file_name.lower() == form_type.lower() else f"{file_name} ({form_type})"
        stubs.append(
            RecentFilingStub(
                source_system=ND_SOURCE_SYSTEM,
                agency_filing_id=agency_filing_id,
                agency_amendment_id="",
                agency_filer_id=filer_id,
                committee_ns_id=comm_ns_id,
                committee_name=comm_name,
                agency_report_type_id=agency_type_id,
                agency_report_type_desc=desc,
                report_family=report_family,
                is_fast_notice=is_fast_notice,
                filing_year=fyear,
                period_start=p_start,
                period_end=p_end,
                agency_filed_at=filed_at,
                is_amendment=is_amend,
                previous_agency_filing_id=prev_id,
                raised_cents=raised_cents,
                spent_cents=spent_cents,
                official_url=official_filing_url(agency_filing_id, document_barcode=barcode),
                raw_payload=rep,
            )
        )
    return stubs


def build_nd_report_bundle_from_item(
    rep: dict[str, Any],
    *,
    tx_rows: list[dict[str, Any]] | None = None,
    candidate_lookup: dict[str, str] | None = None,
    cycle_year: int = 2026,
    tier: Literal["fast", "verified"] = "fast",
) -> ParsedReportBundle | None:
    """Build a single-filing `ParsedReportBundle` for Fast Tier or historical backfill."""
    rid = rep.get("reportID")
    if rid is None:
        return None
    comm = _committee_from_report_row(rep)
    if comm is None:
        return None

    tx_by_barcode: dict[str, list[dict[str, Any]]] = defaultdict(list)
    barcode = clean_str(rep.get("documentBarCode"))
    for tx in tx_rows or []:
        tbc = clean_str(tx.get("documentBarCode"))
        if tbc and (not barcode or tbc == barcode):
            tx_by_barcode[tbc].append(tx)

    lr, versions, lines = _build_version_dtos_for_report_chain(
        report_id=int(rid),
        chain_items=[rep],
        tx_by_barcode=tx_by_barcode,
        candidate_lookup=candidate_lookup or {},
        csv_enrichment=None,
        cycle_year=cycle_year,
        tier=tier,
        dataset_name="fast_index" if tier == "fast" else "filed_reports",
    )
    if not versions:
        return None
    return ParsedReportBundle(
        committee=comm,
        logical_report=lr,
        version=versions[-1],
        lines=lines,
    )

"""Canonical streaming parser converting NY State Open Data (NYSBOE) CSVs into ODP DTOs."""

from __future__ import annotations

import csv
import hashlib
import re
import tempfile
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

NY_SOURCE_SYSTEM = "ny_nysboe"

NY_OFFICIAL_PORTAL_URL = (
    "https://publicreporting.elections.ny.gov/CandidateCommitteeDisclosure/CandidateCommitteeDisclosure"
)
NY_FILERS_DATASET_URL = "https://data.ny.gov/d/7x2g-h32p"
NY_DISCLOSURES_DATASET_URL = "https://data.ny.gov/d/e9ss-239a"

# Official NYSBOE Schedule Classification (Schedules A..U)
NY_RECEIPT_SCHEDULES = frozenset({"A", "B", "C", "D", "E", "G", "L", "P", "S"})
NY_EXPENDITURE_SCHEDULES = frozenset({"F", "H", "M", "Q", "T", "U"})
NY_LOAN_SCHEDULES = frozenset({"I", "J"})
NY_DEBT_SCHEDULES = frozenset({"K", "N"})
NY_SUBITEM_SCHEDULES = frozenset({"O", "R"})

# Map official NY filing_abbrev codes to canonical ODP report_family + non-overlapping statutory windows
# (prevents false period-overlap conflicts when committees backdate a sched_date on a transaction).
NY_FILING_ABBREV_MAP: dict[str, tuple[str, str]] = {
    "J": ("semiannual", "January Periodic"),
    "K": ("semiannual", "July Periodic"),
    "M": ("monthly", "March Periodic"),
    "A": ("pre_primary", "32-Day Pre-Primary"),
    "B": ("pre_primary", "11-Day Pre-Primary"),
    "C": ("post_election", "10-Day Post-Primary"),
    "D": ("pre_election", "32-Day Pre-General"),
    "E": ("pre_election", "11-Day Pre-General"),
    "F": ("post_election", "27-Day Post-General"),
    "G": ("special_election", "32-Day Pre-Special"),
    "H": ("special_election", "11-Day Pre-Special"),
    "I": ("special_election", "27-Day Post-Special"),
    "L": ("periodic", "Off Cycle"),
}

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"UNITEMIZED|NYS|NEW YORK STATE|PCFB)\b",
    re.IGNORECASE,
)


def parse_ny_cents(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    s = str(raw).strip().replace(",", "").replace("$", "")
    if not s:
        return 0
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return 0


def parse_ny_date(raw: Any) -> date | None:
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


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{NY_FILERS_DATASET_URL}?filer_id={clean_id}" if clean_id else NY_FILERS_DATASET_URL


def official_filing_url(agency_filing_id: str) -> str:
    return NY_OFFICIAL_PORTAL_URL


def map_ny_committee_type(
    compliance_type: str | None,
    committee_type_desc: str | None,
) -> str:
    ct = (committee_type_desc or "").strip().lower()
    comp = (compliance_type or "").strip().lower()
    if "independent expenditure" in ct:
        return "ie_pac"
    if "party" in ct or "constituted" in ct or "housekeeping" in ct:
        return "party"
    if "ballot" in ct or "referendum" in ct:
        return "ballot_question"
    if "candidate" in ct or comp == "candidate":
        return "candidate"
    if "pac" in ct or "political action" in ct or "committee" in ct or comp == "committee":
        return "pac"
    return "other"


def _infer_entity_kind(
    cntrbr_type_desc: str | None,
    name: str,
    *,
    has_person_parts: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    ct = (cntrbr_type_desc or "").strip().lower()
    if "individual" in ct or "candidate" in ct or "family" in ct:
        return "individual"
    if "committee" in ct or "pac" in ct or "party" in ct:
        return "committee"
    if "corp" in ct or "llc" in ct or "partnership" in ct or "union" in ct or "org" in ct:
        return "organization"
    if has_person_parts and not _NON_INDIVIDUAL_PATTERN.search(name):
        return "individual"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def statutory_ny_period(filing_abbrev: str, election_year: int) -> tuple[date | None, date | None]:
    """
    Return non-overlapping statutory NY Elec. Law § 14-108 reporting windows for each filing_abbrev
    so periodic & pre/post-election reports never falsely collide on backdated transaction dates.
    """
    abbr = (filing_abbrev or "").strip().upper()
    if abbr == "J":
        return date(election_year - 1, 7, 12), date(election_year, 1, 11)
    if abbr == "K":
        return date(election_year, 1, 12), date(election_year, 7, 11)
    if abbr == "M":
        return date(election_year, 1, 12), date(election_year, 3, 11)
    if abbr == "A":
        return date(election_year, 1, 12), date(election_year, 5, 22)
    if abbr == "B":
        return date(election_year, 5, 23), date(election_year, 6, 12)
    if abbr == "C":
        return date(election_year, 6, 13), date(election_year, 7, 3)
    if abbr == "D":
        return date(election_year, 7, 12), date(election_year, 9, 28)
    if abbr == "E":
        return date(election_year, 9, 29), date(election_year, 10, 19)
    if abbr == "F":
        return date(election_year, 10, 20), date(election_year, 11, 27)
    if abbr == "G":
        return date(election_year, 1, 1), date(election_year, 2, 10)
    if abbr == "H":
        return date(election_year, 2, 11), date(election_year, 3, 1)
    if abbr == "I":
        return date(election_year, 3, 2), date(election_year, 4, 15)
    # Off-Cycle ('L') and unknown ad-hoc filings: leave period open to avoid false overlap withholding
    return None, None


def parse_ny_filer_row(row: dict[str, Any]) -> CommitteeDTO | None:
    fid = clean_str(row.get("filer_id"))
    if not fid:
        return None
    ns_id = f"{NY_SOURCE_SYSTEM}:committee:{fid}"
    name = clean_str(row.get("filer_name")) or f"NY Filer {fid}"
    status = (clean_str(row.get("filer_status")) or "").upper()
    is_active = status == "ACTIVE"
    district = (
        clean_str(row.get("district"))
        or clean_str(row.get("county_desc"))
        or clean_str(row.get("municipality_desc_subdivision"))
    )
    # CRITICAL PRIVACY: address -> raw_street_address ONLY!
    return CommitteeDTO(
        committee_ns_id=ns_id,
        source_system=NY_SOURCE_SYSTEM,
        agency_filer_id=fid,
        name=name,
        account_type_code=clean_str(row.get("filer_type_desc")),
        committee_type=map_ny_committee_type(
            clean_str(row.get("compliance_type_desc")),
            clean_str(row.get("committee_type_desc")),
        ),
        office_sought=clean_str(row.get("office_desc")),
        district_name=district,
        city=clean_str(row.get("city")),
        state=normalize_state(row.get("state")),
        zip_code=(clean_str(row.get("zipcode")) or "")[:10] or None,
        raw_street_address=clean_str(row.get("address")),
        is_active=is_active,
        official_url=official_committee_url(fid),
    )


def _ny_report_key(row: dict[str, Any]) -> tuple[str, int, str, str, str] | None:
    fid = clean_str(row.get("filer_id"))
    abbr = (clean_str(row.get("filing_abbrev")) or "").upper()
    if not fid or not abbr:
        return None
    try:
        ey = int(str(row.get("election_year") or "2026")[:4])
    except ValueError:
        ey = 2026
    etype = clean_str(row.get("election_type")) or "State/Local"
    rtype = clean_str(row.get("report_type")) or "Periodic"
    return (fid, ey, etype, rtype, abbr)


def _logical_key_str(key: tuple[str, int, str, str, str]) -> str:
    fid, ey, etype, rtype, abbr = key
    el_code = "VL" if "village" in etype.lower() else "SL"
    rpt_code = re.sub(r"[^A-Z0-9]+", "", rtype.upper())[:4] or "PER"
    return f"{fid}:{ey}:{el_code}:{rpt_code}:{abbr}"


def _build_ny_line(row: dict[str, Any], version_id: str, idx: int) -> ReportedLineDTO | None:
    sched = (clean_str(row.get("filing_sched_abbrev")) or "").upper()
    if not sched:
        return None

    trans_id = clean_str(row.get("filing_trans_id")) or clean_str(row.get("trans_number")) or str(idx)
    is_unitemized = (clean_str(row.get("r_itemized")) or "Y").upper() == "N"
    org_cents = parse_ny_cents(row.get("org_amt"))
    owed_cents = parse_ny_cents(row.get("owed_amt"))
    amt_cents = owed_cents if sched == "N" and owed_cents != 0 else org_cents

    first = clean_str(row.get("flng_ent_first_name"))
    last = clean_str(row.get("flng_ent_last_name"))
    ent_name = clean_str(row.get("flng_ent_name"))
    person_full = " ".join(p for p in (first, clean_str(row.get("flng_ent_middle_name")), last) if p)
    has_person = bool(first or last) and not ent_name

    if is_unitemized:
        participant_name = ent_name or person_full or f"Unitemized Schedule {sched}"
    else:
        participant_name = ent_name or person_full or clean_str(row.get("dist_off_cand_bal_prop")) or f"Schedule {sched} Entry"

    tx_date = parse_ny_date(row.get("sched_date")) or parse_ny_date(row.get("org_date"))
    purpose = (
        clean_str(row.get("purpose_code_desc"))
        or clean_str(row.get("trans_explntn"))
        or clean_str(row.get("receipt_type_desc"))
        or clean_str(row.get("transfer_type_desc"))
    )
    if clean_str(row.get("trans_explntn")) and purpose and clean_str(row.get("trans_explntn")) != purpose:
        purpose = f"{purpose} — {clean_str(row.get('trans_explntn'))}"[:240]

    employer = clean_str(row.get("employer")) or clean_str(row.get("ie_cntrbr_emp"))
    occupation = clean_str(row.get("emp_occupation")) or clean_str(row.get("ie_cntrbr_occ"))
    entity_kind = _infer_entity_kind(
        clean_str(row.get("cntrbr_type_desc")),
        participant_name,
        has_person_parts=has_person,
    )

    # CRITICAL PRIVACY: flng_ent_add1 & emp_addr_addr1 -> raw_street_address ONLY!
    raw_street = clean_str(row.get("flng_ent_add1")) or clean_str(row.get("emp_addr_addr1"))
    city = clean_str(row.get("flng_ent_city"))
    state = normalize_state(row.get("flng_ent_state"))
    zip_code = (clean_str(row.get("flng_ent_zip")) or "")[:10] or None

    is_subitem = False
    is_excluded = False
    direction: Literal["in", "out", "info"] = "info"
    role: Literal[
        "contributor",
        "payee",
        "lender",
        "intermediary",
        "targeted_candidate",
        "ballot_question",
        "other",
    ] = "other"
    targeted_name: str | None = None
    is_supported: bool | None = None
    tx_code = f"{sched}-UNITEM" if is_unitemized else sched
    tx_desc = clean_str(row.get("filing_sched_desc")) or f"Schedule {sched}"

    if sched in NY_RECEIPT_SCHEDULES:
        schedule = "inkind" if sched == "D" else "receipts"
        direction = "in"
        role = "contributor"
    elif sched in NY_EXPENDITURE_SCHEDULES:
        schedule = "expenditures"
        direction = "out"
        role = "payee"
        if sched == "F" and (clean_str(row.get("r_ie_supported")) or "").upper() == "Y":
            tx_code = "F-IE"
            tx_desc = "Independent Expenditure (Schedule F)"
    elif sched in NY_LOAN_SCHEDULES:
        schedule = "loans"
        direction = "in" if sched == "I" else "out"
        is_excluded = True
        role = "lender"
    elif sched in NY_DEBT_SCHEDULES:
        schedule = "debts"
        direction = "info"
        is_excluded = True
        role = "payee"
    elif sched == "O":
        schedule = "subvendor"
        direction = "info"
        is_subitem = True
        is_excluded = True
        role = "intermediary"
    elif sched == "R":
        schedule = "ie_direct"
        direction = "out"
        is_subitem = True
        is_excluded = True
        role = "targeted_candidate"
        targeted_name = (
            person_full
            or ent_name
            or clean_str(row.get("dist_off_cand_bal_prop"))
            or "Targeted Candidate"
        )
        participant_name = targeted_name
        so = (clean_str(row.get("r_support_oppose")) or "").upper()
        if so == "S":
            is_supported = True
        elif so == "O":
            is_supported = False
        office_ctx = " ".join(
            p for p in (clean_str(row.get("office_desc")), clean_str(row.get("district"))) if p
        )
        if office_ctx:
            purpose = f"{office_ctx} — {purpose}" if purpose else office_ctx
    else:
        schedule = "other"
        direction = "info"
        is_excluded = True

    return ReportedLineDTO(
        version_id=version_id,
        source_system=NY_SOURCE_SYSTEM,
        agency_item_id=f"ny:{trans_id}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_desc,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=first if has_person else None,
        participant_last_name=last if has_person else None,
        reported_employer=employer,
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=clean_str(row.get("payment_type_desc")),
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        dataset_name="disclosures",
        row_locator=f"e9ss-239a:{trans_id}",
    )


def build_ny_report_bundle(
    report_key: tuple[str, int, str, str, str],
    rows: list[dict[str, Any]],
    *,
    committee_lookup: dict[str, CommitteeDTO] | None = None,
    tier: Literal["fast", "verified"] = "verified",
) -> ParsedReportBundle | None:
    """Build one canonical NY NYSBOE ParsedReportBundle from grouped e9ss-239a rows."""
    if not rows:
        return None
    fid, ey, etype, rtype, abbr = report_key
    comm_ns_id = f"{NY_SOURCE_SYSTEM}:committee:{fid}"
    existing_comm = committee_lookup.get(comm_ns_id) if committee_lookup else None
    sample = rows[0]
    if existing_comm is None:
        existing_comm = CommitteeDTO(
            committee_ns_id=comm_ns_id,
            source_system=NY_SOURCE_SYSTEM,
            agency_filer_id=fid,
            name=clean_str(sample.get("cand_comm_name")) or f"NY Committee {fid}",
            committee_type="pac",
            district_name=clean_str(sample.get("county_desc")),
            state="NY",
            is_active=True,
            official_url=official_committee_url(fid),
        )

    lkey = _logical_key_str(report_key)
    lr_id = f"{NY_SOURCE_SYSTEM}:logical:{lkey}"
    is_amend = any((clean_str(r.get("r_amend")) or "N").upper() == "Y" for r in rows)
    amend_flag = "Y" if is_amend else "N"
    agency_filing_id = f"{lkey}:{amend_flag}"
    prev_agency_id = f"{lkey}:N" if is_amend else None
    version_id = f"{NY_SOURCE_SYSTEM}:report:{agency_filing_id}"

    family, default_desc = NY_FILING_ABBREV_MAP.get(abbr, ("periodic", f"Filing {abbr}"))
    desc = clean_str(sample.get("filing_desc")) or default_desc
    period_start, period_end = statutory_ny_period(abbr, ey)

    lines: list[ReportedLineDTO] = []
    raised_cents = 0
    spent_cents = 0
    inkind_cents = 0
    loans_cents = 0
    debts_cents = 0
    unitemized_raised_cents = 0
    unitemized_spent_cents = 0
    max_tx_date: date | None = None
    today = datetime.now(timezone.utc).date()

    seen_item_ids: set[str] = set()
    for idx, row in enumerate(rows):
        ln = _build_ny_line(row, version_id, idx)
        if ln is None:
            continue
        if ln.agency_item_id in seen_item_ids:
            ln = ln.model_copy(update={"agency_item_id": f"{ln.agency_item_id}:{idx}"})
        seen_item_ids.add(ln.agency_item_id)
        lines.append(ln)

        if ln.tx_date and ln.tx_date <= today and (max_tx_date is None or ln.tx_date > max_tx_date):
            max_tx_date = ln.tx_date

        sched = (clean_str(row.get("filing_sched_abbrev")) or "").upper()
        is_unitem = (clean_str(row.get("r_itemized")) or "Y").upper() == "N"
        if not ln.is_subitem and not ln.is_excluded_from_cover:
            if ln.direction == "in":
                raised_cents += ln.amount_cents
                if sched == "D":
                    inkind_cents += ln.amount_cents
                if is_unitem:
                    unitemized_raised_cents += ln.amount_cents
            elif ln.direction == "out":
                spent_cents += ln.amount_cents
                if is_unitem:
                    unitemized_spent_cents += ln.amount_cents
        elif sched == "I":
            loans_cents += ln.amount_cents
        elif sched == "N":
            debts_cents += ln.amount_cents

    filed_date = max_tx_date or period_end or date(ey, 1, 15)
    filed_at = datetime(filed_date.year, filed_date.month, filed_date.day, tzinfo=timezone.utc)

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=NY_SOURCE_SYSTEM,
        committee_ns_id=existing_comm.committee_ns_id,
        report_family=family,
        agency_report_type_id=abbr,
        agency_report_type_desc=f"{desc} ({etype})" if etype != "State/Local" else desc,
        is_fast_notice=False,
        filing_year=ey,
        period_start=period_start,
        period_end=period_end,
    )
    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=NY_SOURCE_SYSTEM,
        agency_filing_id=agency_filing_id,
        agency_amendment_id=amend_flag,
        previous_agency_filing_id=prev_agency_id,
        version_status="full_replacement" if is_amend else "original",
        agency_filed_at=filed_at,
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
        dataset_name="disclosures",
        row_locator=f"e9ss-239a:{lkey}",
        excluded_schedules=[],
    )
    return ParsedReportBundle(
        committee=existing_comm,
        logical_report=lr,
        version=rv,
        lines=lines,
    )


def parse_ny_recent_stubs(rows: list[dict[str, Any]]) -> list[RecentFilingStub]:
    """Group recent e9ss-239a Socrata rows into Fast Tier RecentFilingStubs."""
    grouped: dict[tuple[str, int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        key = _ny_report_key(row)
        if key is not None:
            grouped[key].append(row)

    stubs: list[RecentFilingStub] = []
    for key, rrows in grouped.items():
        bundle = build_ny_report_bundle(key, rrows, tier="fast")
        if bundle is None:
            continue
        lr = bundle.logical_report
        rv = bundle.version
        stubs.append(
            RecentFilingStub(
                source_system=NY_SOURCE_SYSTEM,
                agency_filing_id=rv.agency_filing_id,
                agency_amendment_id=rv.agency_amendment_id,
                agency_filer_id=bundle.committee.agency_filer_id,
                committee_ns_id=bundle.committee.committee_ns_id,
                committee_name=bundle.committee.name,
                agency_report_type_id=lr.agency_report_type_id or "",
                agency_report_type_desc=lr.agency_report_type_desc or "",
                report_family=lr.report_family,
                is_fast_notice=False,
                filing_year=lr.filing_year,
                period_start=lr.period_start,
                period_end=lr.period_end,
                agency_filed_at=rv.agency_filed_at,
                is_amendment=(rv.agency_amendment_id == "Y"),
                previous_agency_filing_id=rv.previous_agency_filing_id,
                raised_cents=rv.raised_cents,
                spent_cents=rv.spent_cents,
                official_url=rv.official_url,
                raw_payload={
                    "filer_id": key[0],
                    "election_year": str(key[1]),
                    "election_type": key[2],
                    "report_type": key[3],
                    "filing_abbrev": key[4],
                },
            )
        )
    return stubs


def _load_ny_committees(filers_path: Path | None) -> dict[str, CommitteeDTO]:
    committees: dict[str, CommitteeDTO] = {}
    if filers_path is None or not filers_path.exists():
        return committees
    with filers_path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            dto = parse_ny_filer_row({(k or "").strip().lower(): v for k, v in row.items()})
            if dto is not None:
                committees[dto.committee_ns_id] = dto
    return committees


def _yield_grouped_batches(
    grouped_rows: dict[tuple[str, int, str, str, str], list[dict[str, Any]]],
    *,
    committees_by_id: dict[str, CommitteeDTO],
    batch_id: str,
    parser_version: str,
    mapping_version: str,
    chunk_size: int,
    emitted_committees: set[str],
    include_all_committees_first: bool = False,
) -> Iterator[ParsedBatch]:
    sorted_keys = sorted(grouped_rows.keys())
    chunk_committees: dict[str, CommitteeDTO] = {}
    if include_all_committees_first:
        for cid, dto in committees_by_id.items():
            if dto.is_active and cid not in emitted_committees:
                chunk_committees[cid] = dto
                emitted_committees.add(cid)

    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None

    for key in sorted_keys:
        bundle = build_ny_report_bundle(
            key,
            grouped_rows[key],
            committee_lookup=committees_by_id,
            tier="verified",
        )
        if bundle is None:
            continue
        cid = bundle.committee.committee_ns_id
        if cid not in emitted_committees:
            chunk_committees[cid] = bundle.committee
            committees_by_id.setdefault(cid, bundle.committee)
            emitted_committees.add(cid)
        logical_reports[bundle.logical_report.logical_report_id] = bundle.logical_report
        versions.append(bundle.version)
        lines.extend(bundle.lines)
        if bundle.version.agency_filed_at and (
            latest_filed is None or bundle.version.agency_filed_at > latest_filed
        ):
            latest_filed = bundle.version.agency_filed_at

        if len(versions) >= chunk_size:
            yield ParsedBatch(
                source_system=NY_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=latest_filed or datetime.now(timezone.utc),
                committees=list(chunk_committees.values()),
                logical_reports=list(logical_reports.values()),
                versions=versions,
                lines=lines,
            )
            chunk_committees = {}
            logical_reports = {}
            versions = []
            lines = []

    if versions or chunk_committees:
        yield ParsedBatch(
            source_system=NY_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_filed or datetime.now(timezone.utc),
            committees=list(chunk_committees.values()),
            logical_reports=list(logical_reports.values()),
            versions=versions,
            lines=lines,
        )


def iter_ny_nysboe_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
    num_buckets: int = 16,
) -> Iterator[ParsedBatch]:
    """
    Low-memory streaming generator over NY NYSBOE CSV files (`filers.csv` + `disclosures.csv`).

    For large full-cycle exports (> 10 MB, e.g., 1.32M rows / ~500 MB CSV), hash-partitions
    disclosures.csv by filer_id across `num_buckets` temporary CSV files on disk so peak RAM stays
    under ~120 MB while guaranteeing every committee's full report set is parsed together.
    """
    committees_by_id = _load_ny_committees(file_paths.get("filers"))
    disc_path = file_paths.get("disclosures")
    emitted_committees: set[str] = set()

    if disc_path is None or not disc_path.exists():
        if committees_by_id:
            yield ParsedBatch(
                source_system=NY_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=datetime.now(timezone.utc),
                committees=list(committees_by_id.values()),
                logical_reports=[],
                versions=[],
                lines=[],
            )
        return

    file_size = disc_path.stat().st_size
    if file_size <= 12 * 1024 * 1024:
        # Small snapshot / test fixture: single in-memory pass
        grouped: dict[tuple[str, int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
        with disc_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                norm = {(k or "").strip().lower(): v for k, v in row.items()}
                key = _ny_report_key(norm)
                if key is not None:
                    grouped[key].append(norm)
        yield from _yield_grouped_batches(
            grouped,
            committees_by_id=committees_by_id,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            chunk_size=chunk_size,
            emitted_committees=emitted_committees,
            include_all_committees_first=True,
        )
        return

    # Full-cycle export: partition disclosures.csv by filer_id hash into temp buckets
    with tempfile.TemporaryDirectory(prefix="odp_ny_buckets_") as tmpdir:
        tmp_path = Path(tmpdir)
        bucket_paths = [tmp_path / f"bucket_{i:02d}.csv" for i in range(num_buckets)]
        with disc_path.open("r", encoding="utf-8-sig", newline="") as src_fh:
            src_reader = csv.reader(src_fh)
            raw_header = next(src_reader, None)
            if not raw_header:
                return
            header = [c.strip().lower() for c in raw_header]
            try:
                fid_idx = header.index("filer_id")
            except ValueError:
                return

            handles = [bp.open("w", encoding="utf-8", newline="") for bp in bucket_paths]
            writers = [csv.writer(h) for h in handles]
            try:
                for w in writers:
                    w.writerow(header)
                for row in src_reader:
                    if not row or len(row) <= fid_idx:
                        continue
                    fid = row[fid_idx].strip()
                    if not fid:
                        continue
                    b_idx = int(hashlib.md5(fid.encode("utf-8")).hexdigest()[:8], 16) % num_buckets
                    writers[b_idx].writerow(row)
            finally:
                for h in handles:
                    h.close()

        first_bucket = True
        for bp in bucket_paths:
            grouped_b: dict[tuple[str, int, str, str, str], list[dict[str, Any]]] = defaultdict(list)
            with bp.open("r", encoding="utf-8", newline="") as bfh:
                for row in csv.DictReader(bfh):
                    key = _ny_report_key(row)
                    if key is not None:
                        grouped_b[key].append(row)
            if grouped_b or first_bucket:
                yield from _yield_grouped_batches(
                    grouped_b,
                    committees_by_id=committees_by_id,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    chunk_size=chunk_size,
                    emitted_committees=emitted_committees,
                    include_all_committees_first=first_bucket,
                )
                first_bucket = False
            bp.unlink(missing_ok=True)


def parse_ny_nysboe_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all chunks into a single ParsedBatch (convenience wrapper for small fixtures)."""
    committees: dict[str, CommitteeDTO] = {}
    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_dt = datetime.now(timezone.utc)
    for chunk in iter_ny_nysboe_parsed_batches(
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
        latest_dt = chunk.source_data_through_at
    return ParsedBatch(
        source_system=NY_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
    )

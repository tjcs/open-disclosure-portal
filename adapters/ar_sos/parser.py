"""Canonical parser converting Arkansas SOS bulk CSVs and API catalog into ODP DTOs."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from adapters._ethics_portal.address import clean_str, parse_comma_address
from adapters._ethics_portal.schemas import iter_ethics_csv_rows
from adapters._ethics_portal.version_tree import (
    VersionNode,
    VersionTreeIndex,
    build_version_tree_from_catalog,
    normalize_report_name,
    parse_ethics_bool,
    parse_ethics_cents,
    parse_ethics_date,
    parse_ethics_datetime,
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
from odp.models import compute_row_fingerprint

AR_SOURCE_SYSTEM = "ar_sos"
AR_TZ = ZoneInfo("America/Chicago")
AR_PORTAL_BASE = "https://ethics-disclosures.sos.arkansas.gov"

_NON_INDIVIDUAL_RE = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|BANK|"
    r"ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{AR_PORTAL_BASE}/public/filer/{clean_id}" if clean_id else f"{AR_PORTAL_BASE}/"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    clean_id = agency_filing_id.strip()
    return f"{AR_PORTAL_BASE}/public/report/{clean_id}" if clean_id else f"{AR_PORTAL_BASE}/"


def map_ar_committee_type(filer_type: str | None) -> str:
    ft = (filer_type or "").strip().lower()
    if "independent expenditure" in ft:
        return "ie_pac"
    if "party" in ft:
        return "party"
    if "ballot" in ft or "local option" in ft:
        return "ballot_question"
    if "candidate" in ft or "exploratory" in ft:
        return "candidate"
    if "political action" in ft or "pac" in ft or "committee" in ft:
        return "pac"
    return "other"


def classify_ar_report_family(
    report_name: str,
    report_type: str,
    start_date: date | None = None,
    end_date: date | None = None,
) -> tuple[str, bool]:
    """Return `(report_family, is_fast_notice)` for an AR SOS report."""
    rn = (report_name or "").lower()
    rt = (report_type or "").lower()

    if (
        "two day" in rn
        or "two-day" in rn
        or "2-day" in rn
        or "24 hour" in rn
        or "48 hour" in rn
        or "supplemental" in rn
        or "independent expenditure" in rt
    ):
        return "deposit_notice", True
    if "special" in rn:
        return "special_election", False
    if "runoff" in rn:
        return "runoff", False
    if "primary" in rn and "pre-election" in rn:
        return "pre_primary", False
    if "pre-election" in rn or "pre election" in rn:
        return "pre_election", False
    if "final" in rn or "post-election" in rn or "final cc&e" in rt:
        return "final", False
    if "q4" in rn or "annual" in rn or "year-end" in rn or "year end" in rn:
        return "year_end", False
    if "q1" in rn or "q2" in rn or "q3" in rn or "quarterly" in rn:
        return "quarterly", False
    if "monthly" in rn:
        return "monthly", False
    if "debt retirement" in rt or "debt retirement" in rn:
        return "periodic", False
    if start_date and end_date:
        span = (end_date - start_date).days
        if span >= 55:
            return "quarterly", False
        if span >= 20:
            return "monthly", False
    return "periodic", False


def _infer_entity_kind(
    raw_type: str | None,
    name: str,
) -> Literal["individual", "committee", "organization", "unknown"]:
    t = (raw_type or "").strip().lower()
    if "individual" in t or t == "candidate":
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


def _committee_from_catalog_item(item: dict[str, Any]) -> CommitteeDTO | None:
    eid = str(item.get("filerEntityID") or item.get("filerEntityId") or "").strip()
    if not eid:
        return None
    name = clean_str(item.get("filerName")) or f"AR Filer {eid}"
    district = clean_str(item.get("jurisdictionName"))
    return CommitteeDTO(
        committee_ns_id=f"{AR_SOURCE_SYSTEM}:filer:{eid}",
        source_system=AR_SOURCE_SYSTEM,
        agency_filer_id=eid,
        name=name,
        account_type_code=clean_str(item.get("jurisdictionTypeCode")),
        committee_type=map_ar_committee_type(clean_str(item.get("filerType"))),
        office_sought=clean_str(item.get("officeName")),
        district_name=district,
        state="AR",
        is_active=True,
        official_url=official_committee_url(eid),
    )


def _slug_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_report_name(text)).strip("_")[:64] or "report"


def _parse_ar_tcon_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction ID")) or str(row_idx)
    tx_type = clean_str(row.get("Transaction Type")) or "Contribution"
    tx_sub = clean_str(row.get("Transaction Sub Type")) or ""
    tl = tx_type.lower()
    sl = tx_sub.lower()

    amount_cents = parse_ethics_cents(row.get("Transaction Amount"))
    tx_date = parse_ethics_date(row.get("Transaction Date"))

    schedule = "receipts"
    tx_code = "TCON"
    direction: Literal["in", "out", "info"] = "in"
    is_excluded = False
    participant_role: Literal["contributor", "lender", "other"] = "contributor"

    if "loan" in tl:
        schedule = "loans"
        tx_code = "TLOAN"
        direction = "in"
        is_excluded = True
        participant_role = "lender"
    elif "return" in tl:
        schedule = "receipts"
        tx_code = "TRCON"
        direction = "in"
        is_excluded = True
    elif "nonmoney" in sl or "in-kind" in sl:
        schedule = "inkind"
        tx_code = "TINK"
        direction = "in"
        is_excluded = True
    elif "non-itemized" in sl or "unitemized" in sl:
        schedule = "receipts"
        tx_code = "TCON_U"
        direction = "in"
        is_excluded = False

    source_name = clean_str(row.get("Source Name"))
    if "non-itemized" in sl and not source_name:
        participant_name = "Non-Itemized Contributions"
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = "unknown"
    else:
        participant_name = source_name or f"AR {tx_type}"
        entity_kind = _infer_entity_kind(
            clean_str(row.get("Funding Source / Loan Source Type")),
            participant_name,
        )

    # CRITICAL PRIVACY: BOTH Source Address AND Guarantor Address -> raw_street_address ONLY!
    raw_street, city, state, zip_code = parse_comma_address(row.get("Source Address"))
    g_street, g_city, g_state, g_zip = parse_comma_address(row.get("Guarantor Address"))
    if g_street:
        raw_street = f"{raw_street}; Guarantor: {g_street}" if raw_street else g_street
    if not city and g_city:
        city = g_city
    if not state and g_state:
        state = g_state
    if not zip_code and g_zip:
        zip_code = g_zip

    occupation = clean_str(row.get("Occupation")) or clean_str(row.get("Occupation Other"))
    purpose = clean_str(row.get("Transaction Description")) or clean_str(tx_sub) or tx_type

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
        source_system=AR_SOURCE_SYSTEM,
        agency_item_id=f"tcon:{tx_id}:{row_idx}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_sub or tx_type,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=participant_role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        reported_employer=clean_str(row.get("Employer Name")),
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="tcon",
        row_locator=f"tcon:{row_idx}",
    )


def _parse_ar_texp_row(
    row: dict[str, str],
    version_id: str,
    row_idx: int,
) -> ReportedLineDTO:
    tx_id = clean_str(row.get("Transaction ID")) or str(row_idx)
    tx_type = clean_str(row.get("Transaction Type")) or "Expenditure"
    tx_sub = clean_str(row.get("Transaction Sub Type")) or ""
    filer_type = clean_str(row.get("FilerType")) or ""
    tl = tx_type.lower()
    sl = tx_sub.lower()

    amount_cents = parse_ethics_cents(row.get("Transaction Amount"))
    tx_date = parse_ethics_date(row.get("Transaction Date"))

    schedule = "expenditures"
    tx_code = "TEXP"
    direction: Literal["in", "out", "info"] = "out"
    is_excluded = False

    if "loan payment" in tl:
        schedule = "loans"
        tx_code = "TLPAY"
        direction = "out"
        is_excluded = True
    elif tl == "debt":
        schedule = "debts"
        tx_code = "TDEBT"
        direction = "info"
        is_excluded = True
    elif "debt payment" in tl:
        schedule = "debts"
        tx_code = "TDPAY"
        direction = "out"
        is_excluded = True
    elif "return" in tl:
        schedule = "expenditures"
        tx_code = "TREXP"
        direction = "out"
        is_excluded = True
    elif "nonmoney" in sl or "in-kind" in sl:
        schedule = "inkind"
        tx_code = "TINKE"
        direction = "out"
        is_excluded = True
    elif "independent expenditure" in filer_type.lower():
        schedule = "ie_misc"
        tx_code = "TIE"
        direction = "out"
        is_excluded = False

    payee_name = clean_str(row.get("Payee Name")) or f"AR {tx_type}"
    entity_kind = _infer_entity_kind(clean_str(row.get("Payee Type")), payee_name)

    # CRITICAL PRIVACY: Payee Address -> raw_street_address ONLY!
    raw_street, city, state, zip_code = parse_comma_address(row.get("Payee Address"))

    cat = clean_str(row.get("Transaction Category")) or clean_str(row.get("Transaction Category Others"))
    desc = clean_str(row.get("Transaction Description"))
    purpose_parts = [p for p in (cat, desc) if p]
    purpose = " — ".join(dict.fromkeys(purpose_parts)) if purpose_parts else (tx_sub or tx_type)

    fp = compute_row_fingerprint(
        schedule=schedule,
        tx_code=tx_code,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        participant_name=payee_name,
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
        source_system=AR_SOURCE_SYSTEM,
        agency_item_id=f"texp:{tx_id}:{row_idx}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_sub or tx_type,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=payee_name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        row_fingerprint=fp,
        dataset_name="texp",
        row_locator=f"texp:{row_idx}",
    )


def parse_ar_recent_stubs(
    items: list[dict[str, Any]],
    *,
    cycle_year: int = 2026,
    prior_guid_by_calendar: dict[str, str] | None = None,
) -> list[RecentFilingStub]:
    """Convert AR `GetPublicFilingReport` page items into Fast Tier `RecentFilingStub`s."""
    stubs: list[RecentFilingStub] = []
    seen_guids: set[str] = set()
    for item in items:
        guid = clean_str(item.get("filerReportGuid"))
        eid = str(item.get("filerEntityID") or item.get("filerEntityId") or "").strip()
        if not guid or not eid or guid in seen_guids:
            continue
        seen_guids.add(guid)

        rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
        rtype = clean_str(item.get("reportType")) or rname
        p_start = parse_ethics_date(item.get("startDate"))
        p_end = parse_ethics_date(item.get("endDate"))
        due_d = parse_ethics_date(item.get("dueDate"))
        filed_at = parse_ethics_datetime(item.get("filedDate"), default_tz=AR_TZ)
        fy = p_end.year if p_end else (due_d.year if due_d else (filed_at.year if filed_at else cycle_year))
        family, is_notice = classify_ar_report_family(rname, rtype, p_start, p_end)

        ver_id = item.get("filerReportVersionId") or item.get("filerReportVersionID") or 1
        is_amd = (
            "amend" in (clean_str(item.get("reportStatus")) or "").lower()
            or "amend" in (clean_str(item.get("reportVersion")) or "").lower()
            or (isinstance(ver_id, int) and ver_id > 1)
        )
        cal_guid = clean_str(item.get("filerFilingCalendarGuid"))
        prior_guid: str | None = None
        if prior_guid_by_calendar and cal_guid:
            cand = prior_guid_by_calendar.get(cal_guid)
            if cand and cand != guid:
                prior_guid = cand
        if prior_guid is None and (is_amd or item.get("hasChild")):
            prior_guid = f"{guid}:orig"
        comm_name = clean_str(item.get("filerName")) or f"AR Filer {eid}"
        stubs.append(
            RecentFilingStub(
                source_system=AR_SOURCE_SYSTEM,
                agency_filing_id=guid,
                agency_amendment_id=str(ver_id),
                agency_filer_id=eid,
                committee_ns_id=f"{AR_SOURCE_SYSTEM}:filer:{eid}",
                committee_name=comm_name,
                agency_report_type_id=rtype[:32],
                agency_report_type_desc=rname,
                report_family=family,
                is_fast_notice=is_notice,
                filing_year=fy,
                period_start=p_start,
                period_end=p_end,
                agency_filed_at=filed_at,
                is_amendment=is_amd,
                previous_agency_filing_id=prior_guid,
                raised_cents=0,
                spent_cents=0,
                official_url=official_filing_url(guid),
                raw_payload=item,
            )
        )
    return stubs


def build_ar_report_bundle_from_item(
    item: dict[str, Any],
    *,
    tier: Literal["fast", "verified"] = "fast",
    prior_guid: str | None = None,
) -> ParsedReportBundle | None:
    """Build a `ParsedReportBundle` from an AR `GetPublicFilingReport` item (cover-only Fast Tier)."""
    guid = clean_str(item.get("filerReportGuid"))
    eid = str(item.get("filerEntityID") or item.get("filerEntityId") or "").strip()
    if not guid or not eid:
        return None
    comm = _committee_from_catalog_item(item)
    if comm is None:
        return None

    rname = clean_str(item.get("reportName")) or clean_str(item.get("reportType")) or "Report"
    rtype = clean_str(item.get("reportType")) or rname
    p_start = parse_ethics_date(item.get("startDate"))
    p_end = parse_ethics_date(item.get("endDate"))
    due_d = parse_ethics_date(item.get("dueDate"))
    filed_at = parse_ethics_datetime(item.get("filedDate"), default_tz=AR_TZ)
    fy = p_end.year if p_end else (due_d.year if due_d else (filed_at.year if filed_at else 2026))
    family, is_notice = classify_ar_report_family(rname, rtype, p_start, p_end)

    cal_guid = clean_str(item.get("filerFilingCalendarGuid")) or guid
    lr_id = f"{AR_SOURCE_SYSTEM}:logical:{cal_guid}"
    ver_id = item.get("filerReportVersionId") or item.get("filerReportVersionID") or 1
    is_amd = (
        "amend" in (clean_str(item.get("reportStatus")) or "").lower()
        or "amend" in (clean_str(item.get("reportVersion")) or "").lower()
        or (isinstance(ver_id, int) and ver_id > 1)
    )
    if prior_guid and prior_guid != guid:
        prev_guid: str | None = prior_guid
    elif is_amd or item.get("hasChild"):
        prev_guid = f"{guid}:orig"
    else:
        prev_guid = None

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=AR_SOURCE_SYSTEM,
        committee_ns_id=comm.committee_ns_id,
        report_family=family,
        agency_report_type_id=rtype[:32],
        agency_report_type_desc=rname,
        is_fast_notice=is_notice,
        filing_year=fy,
        period_start=p_start,
        period_end=p_end,
    )
    excluded = ["paper_keyed_only"] if item.get("isPaperFile") else []
    rv = ReportVersionDTO(
        version_id=f"{AR_SOURCE_SYSTEM}:report:{guid}",
        logical_report_id=lr_id,
        source_system=AR_SOURCE_SYSTEM,
        agency_filing_id=guid,
        agency_amendment_id=str(ver_id),
        previous_agency_filing_id=prev_guid,
        version_status="full_replacement" if is_amd else "original",
        agency_filed_at=filed_at,
        tier=tier,
        is_verified=(tier == "verified"),
        raised_cents=0,
        spent_cents=0,
        cash_on_hand_cents=None,
        official_url=official_filing_url(guid),
        dataset_name="fast_index" if tier == "fast" else "catalog",
        excluded_schedules=excluded,
    )
    return ParsedReportBundle(committee=comm, logical_report=lr, version=rv, lines=[])


def iter_ar_sos_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 400,
) -> Iterator[ParsedBatch]:
    """Stream-parse AR SOS catalog + TCON/TEXP CSVs into `ParsedBatch` chunks."""
    catalog_items: list[dict[str, Any]] = []
    if "catalog" in file_paths and file_paths["catalog"].exists():
        raw_cat = json.loads(file_paths["catalog"].read_text(encoding="utf-8"))
        if isinstance(raw_cat, list):
            catalog_items = [x for x in raw_cat if isinstance(x, dict)]

    # Build catalog tree; note AR bulk CSVs may include late-2025 reports for 2026 candidates,
    # so we build target-cycle tree first and lazily pull any matching prior-cycle catalog node if needed.
    tree: VersionTreeIndex = build_version_tree_from_catalog(
        catalog_items,
        default_tz=AR_TZ,
        cycle_year=cycle_year,
    )
    all_tree: VersionTreeIndex = build_version_tree_from_catalog(
        catalog_items,
        default_tz=AR_TZ,
        cycle_year=None,
    )

    committees: dict[str, CommitteeDTO] = {}
    for item in catalog_items:
        comm = _committee_from_catalog_item(item)
        if comm is not None:
            committees[comm.committee_ns_id] = comm

    lines_by_guid: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    synthetic_chains: dict[str, list[VersionNode]] = {}
    orig_nodes_for_amended: dict[str, VersionNode] = {}

    def _ensure_csv_committee(eid: str, row: dict[str, str]) -> None:
        ns_id = f"{AR_SOURCE_SYSTEM}:filer:{eid}"
        if ns_id in committees:
            return
        name = clean_str(row.get("Entity Name")) or f"AR Filer {eid}"
        ftype = clean_str(row.get("FilerType"))
        committees[ns_id] = CommitteeDTO(
            committee_ns_id=ns_id,
            source_system=AR_SOURCE_SYSTEM,
            agency_filer_id=eid,
            name=name,
            committee_type=map_ar_committee_type(ftype),
            state="AR",
            is_active=True,
            official_url=official_committee_url(eid),
        )

    def _resolve_ar_node(row: dict[str, str]) -> VersionNode | None:
        eid = clean_str(row.get("Filing Entity ID"))
        if not eid:
            return None
        _ensure_csv_committee(eid, row)

        rname = clean_str(row.get("Report Name")) or ""
        fdate = clean_str(row.get("Report Filed Date")) or ""
        if not rname:
            return None
        is_amd = parse_ethics_bool(row.get("Amended"))

        node = tree.resolve_bulk_row(
            filer_entity_id=eid,
            report_name=rname,
            filed_date_raw=fdate,
            is_amended=is_amd,
        )
        if node is None:
            node = all_tree.resolve_bulk_row(
                filer_entity_id=eid,
                report_name=rname,
                filed_date_raw=fdate,
                is_amended=is_amd,
            )
            if node is not None and node.filer_report_guid not in tree.by_guid:
                # Adopt the matched chain from all_tree so late-2025 reports for 2026 candidates link cleanly
                chain_all = all_tree.chains.get(node.filer_filing_calendar_guid, [node])
                tree.chains[node.filer_filing_calendar_guid] = chain_all
                for n in chain_all:
                    tree.by_guid[n.filer_report_guid] = n

        if node is not None:
            # If the catalog tip is amended (version_num > 1 or is_amended) and the CSV row is
            # Amended='N' (AR retains both Amended='N' and Amended='Y' rows in bulk CSV!), split
            # the Amended='N' rows onto a deterministic prior v1 node so we get real before/after diffs!
            if not is_amd and node.is_amended and node.previous_filer_report_guid is None:
                orig_guid = f"{node.filer_report_guid}:orig"
                orig_node = orig_nodes_for_amended.get(orig_guid)
                if orig_node is None:
                    orig_node = VersionNode(
                        filer_report_guid=orig_guid,
                        filer_filing_calendar_guid=node.filer_filing_calendar_guid,
                        filer_entity_id=node.filer_entity_id,
                        filer_registration_guid=node.filer_registration_guid,
                        filer_report_id=node.filer_report_id,
                        version_num=1,
                        report_name=node.report_name,
                        report_type=node.report_type,
                        report_type_code=node.report_type_code,
                        report_status="Original",
                        filing_cycle_year=node.filing_cycle_year,
                        start_date=node.start_date,
                        end_date=node.end_date,
                        due_date=node.due_date,
                        filed_at=parse_ethics_datetime(fdate, default_tz=AR_TZ) or node.filed_at,
                        filed_date_ymd=(parse_ethics_date(fdate).isoformat() if parse_ethics_date(fdate) else ""),
                        is_amended=False,
                        is_no_activity=False,
                        is_paper_file=node.is_paper_file,
                        previous_filer_report_guid=None,
                        is_latest=False,
                        raw_item=node.raw_item,
                    )
                    orig_nodes_for_amended[orig_guid] = orig_node
                    chain = tree.chains.setdefault(node.filer_filing_calendar_guid, [node])
                    if orig_node not in chain:
                        chain.insert(0, orig_node)
                    node.previous_filer_report_guid = orig_guid
                return orig_node
            return node

        filed_d = parse_ethics_date(fdate)
        ymd = filed_d.isoformat() if filed_d else "undated"
        slug = _slug_key(rname)
        synth_guid = f"csv:{eid}:{slug}:{ymd}:{'A' if is_amd else 'O'}"
        if synth_guid in tree.by_guid:
            return tree.by_guid[synth_guid]

        cal_guid = f"csvcal:{eid}:{slug}"
        filed_at = parse_ethics_datetime(fdate, default_tz=AR_TZ)
        synth = VersionNode(
            filer_report_guid=synth_guid,
            filer_filing_calendar_guid=cal_guid,
            filer_entity_id=eid,
            filer_registration_guid="",
            filer_report_id=None,
            version_num=2 if is_amd else 1,
            report_name=rname,
            report_type="Scheduled Financial Report",
            report_type_code="SFR",
            report_status="Amended" if is_amd else "Original",
            filing_cycle_year=cycle_year,
            start_date=None,
            end_date=None,
            due_date=None,
            filed_at=filed_at,
            filed_date_ymd=ymd if ymd != "undated" else "",
            is_amended=is_amd,
            is_no_activity=False,
            is_paper_file=False,
            is_latest=True,
        )
        tree.by_guid[synth_guid] = synth
        synthetic_chains.setdefault(cal_guid, []).append(synth)
        return synth

    if "tcon" in file_paths and file_paths["tcon"].exists():
        for idx, row in enumerate(iter_ethics_csv_rows(file_paths["tcon"]), start=1):
            node = _resolve_ar_node(row)
            if node is None:
                continue
            vid = f"{AR_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_ar_tcon_row(row, vid, idx))

    if "texp" in file_paths and file_paths["texp"].exists():
        for idx, row in enumerate(iter_ethics_csv_rows(file_paths["texp"]), start=1):
            node = _resolve_ar_node(row)
            if node is None:
                continue
            vid = f"{AR_SOURCE_SYSTEM}:report:{node.filer_report_guid}"
            lines_by_guid[node.filer_report_guid].append(_parse_ar_texp_row(row, vid, idx))

    # For catalog chains where hasChild=True and no Amended='N' rows existed, preserve a clean prior
    # node (`superseded_lines_omitted_in_bulk_export`) if the node itself has version_num > 1 and
    # no prior node was linked yet.
    for cal_guid, chain in tree.chains.items():
        if len(chain) == 1 and chain[0].is_amended and chain[0].raw_item.get("hasChild"):
            tip = chain[0]
            orig_guid = f"{tip.filer_report_guid}:orig"
            if orig_guid not in orig_nodes_for_amended:
                orig_node = VersionNode(
                    filer_report_guid=orig_guid,
                    filer_filing_calendar_guid=cal_guid,
                    filer_entity_id=tip.filer_entity_id,
                    filer_registration_guid=tip.filer_registration_guid,
                    filer_report_id=tip.filer_report_id,
                    version_num=1,
                    report_name=tip.report_name,
                    report_type=tip.report_type,
                    report_type_code=tip.report_type_code,
                    report_status="Original",
                    filing_cycle_year=tip.filing_cycle_year,
                    start_date=tip.start_date,
                    end_date=tip.end_date,
                    due_date=tip.due_date,
                    filed_at=(
                        datetime.fromtimestamp(tip.filed_at.timestamp() - 1, tz=timezone.utc)
                        if tip.filed_at
                        else None
                    ),
                    filed_date_ymd=tip.filed_date_ymd,
                    is_amended=False,
                    is_no_activity=False,
                    is_paper_file=tip.is_paper_file,
                    previous_filer_report_guid=None,
                    is_latest=False,
                    raw_item=tip.raw_item,
                )
                chain.insert(0, orig_node)
                tip.previous_filer_report_guid = orig_guid

    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    all_chains: list[tuple[str, list[VersionNode]]] = list(tree.chains.items())
    for cal_guid, s_chain in synthetic_chains.items():
        s_chain.sort(key=lambda n: (n.version_num, n.filed_at or min_dt, n.filer_report_guid))
        for i, n in enumerate(s_chain):
            n.previous_filer_report_guid = s_chain[i - 1].filer_report_guid if i > 0 else None
            n.is_latest = i == len(s_chain) - 1
        all_chains.append((cal_guid, s_chain))

    seen_periods: dict[tuple[str, str], list[tuple[date, date]]] = defaultdict(list)
    all_committees_list = list(committees.values())
    emitted_committees = False

    lr_buf: list[LogicalReportDTO] = []
    rv_buf: list[ReportVersionDTO] = []
    line_buf: list[ReportedLineDTO] = []
    chain_count = 0

    for cal_guid, chain in all_chains:
        tip = chain[-1]
        if not tip.filer_entity_id:
            continue
        comm_ns_id = f"{AR_SOURCE_SYSTEM}:filer:{tip.filer_entity_id}"
        if comm_ns_id not in committees:
            committees[comm_ns_id] = CommitteeDTO(
                committee_ns_id=comm_ns_id,
                source_system=AR_SOURCE_SYSTEM,
                agency_filer_id=tip.filer_entity_id,
                name=f"AR Filer {tip.filer_entity_id}",
                committee_type="other",
                state="AR",
                official_url=official_committee_url(tip.filer_entity_id),
            )
            all_committees_list.append(committees[comm_ns_id])

        family, is_notice = classify_ar_report_family(
            tip.report_name,
            tip.report_type,
            tip.start_date,
            tip.end_date,
        )
        p_start, p_end = tip.start_date, tip.end_date
        if not is_notice and p_start is not None and p_end is not None:
            existing_wins = seen_periods[(comm_ns_id, family)]
            if any(ws <= p_end and p_start <= we for ws, we in existing_wins):
                p_start, p_end = None, None
            else:
                existing_wins.append((p_start, p_end))

        lr_id = f"{AR_SOURCE_SYSTEM}:logical:{cal_guid}"
        fy = (
            tip.filing_cycle_year
            or (tip.end_date.year if tip.end_date else None)
            or (tip.due_date.year if tip.due_date else None)
            or cycle_year
        )
        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=AR_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family=family,
            agency_report_type_id=(tip.report_type or "SFR")[:32],
            agency_report_type_desc=tip.report_name,
            is_fast_notice=is_notice,
            filing_year=fy,
            period_start=p_start,
            period_end=p_end,
        )
        lr_buf.append(lr)

        for idx, node in enumerate(chain):
            v_lines = lines_by_guid.get(node.filer_report_guid, [])
            raised = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.direction == "in" and not ln.is_subitem and not ln.is_excluded_from_cover
            )
            spent = sum(
                ln.amount_cents
                for ln in v_lines
                if ln.direction == "out" and not ln.is_subitem and not ln.is_excluded_from_cover
            )
            loans = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TLOAN")
            debts = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TDEBT")
            inkind = sum(ln.amount_cents for ln in v_lines if ln.tx_code == "TINK")

            excluded_scheds: list[str] = []
            if node.is_paper_file and not v_lines:
                excluded_scheds.append("paper_keyed_only")
            elif not node.is_latest and not v_lines and not node.is_no_activity:
                excluded_scheds.append("superseded_lines_omitted_in_bulk_export")

            rv_buf.append(
                ReportVersionDTO(
                    version_id=f"{AR_SOURCE_SYSTEM}:report:{node.filer_report_guid}",
                    logical_report_id=lr_id,
                    source_system=AR_SOURCE_SYSTEM,
                    agency_filing_id=node.filer_report_guid,
                    agency_amendment_id=str(node.version_num),
                    previous_agency_filing_id=node.previous_filer_report_guid,
                    version_status="full_replacement" if idx > 0 or node.is_amended else "original",
                    agency_filed_at=node.filed_at,
                    tier="verified",
                    is_verified=True,
                    raised_cents=raised,
                    spent_cents=spent,
                    cash_on_hand_cents=None,
                    loans_cents=loans,
                    debts_cents=debts,
                    inkind_cents=inkind,
                    official_url=official_filing_url(node.filer_report_guid),
                    dataset_name="tcon" if v_lines else "catalog",
                    row_locator=f"guid:{node.filer_report_guid}",
                    excluded_schedules=excluded_scheds,
                )
            )
            line_buf.extend(v_lines)

        chain_count += 1
        if chain_count >= chunk_size:
            yield ParsedBatch(
                source_system=AR_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                committees=(all_committees_list if not emitted_committees else []),
                logical_reports=lr_buf,
                versions=rv_buf,
                lines=line_buf,
            )
            emitted_committees = True
            lr_buf = []
            rv_buf = []
            line_buf = []
            chain_count = 0

    if lr_buf or not emitted_committees:
        yield ParsedBatch(
            source_system=AR_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            committees=(all_committees_list if not emitted_committees else []),
            logical_reports=lr_buf,
            versions=rv_buf,
            lines=line_buf,
        )


def parse_ar_sos_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse AR SOS bulk files into a single `ParsedBatch`."""
    committees: list[CommitteeDTO] = []
    lrs: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    for chunk in iter_ar_sos_parsed_batches(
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
    return ParsedBatch(
        source_system=AR_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        committees=committees,
        logical_reports=lrs,
        versions=versions,
        lines=lines,
    )

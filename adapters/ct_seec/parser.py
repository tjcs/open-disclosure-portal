"""Canonical streaming parser converting CT SEEC eCRIS 4-file CSVs into ODP DTOs."""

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
from zoneinfo import ZoneInfo

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)

CT_SOURCE_SYSTEM = "ct_seec"
CT_COMMITTEE_URL = "https://seec.ct.gov/Portal/eCRIS/eCrisSearch"
CT_FILING_URL = "https://seec.ct.gov/Portal/eCRIS/CurPreYears"
CT_TZ = ZoneInfo("America/New_York")
_CT_BUCKET_THRESHOLD_BYTES = 12 * 1024 * 1024

CT_ROLE_TAGS: dict[str, str] = {
    "receipts_cand": "rc",
    "disbursements_cand": "dc",
    "receipts_pac": "rp",
    "disbursements_pac": "dp",
}

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATIC|REPUBLICAN|DEMOCRATS|REPUBLICANS|FUND|COALITION|"
    r"COUNCIL|FEDERATION|CONSULTING|STRATEGIES|PARTNERS|SERVICES|GROUP|MEDIA|"
    r"PRINTING|BANK|ACTBLUE|WINRED|ANEDOT|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|"
    r"AMAZON|USPS|POSTMASTER|CITIZENS ELECTION FUND|SMALL CONTRIBUTORS)\b",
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


def parse_ct_cents(raw: Any) -> int:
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


def parse_ct_date(raw: Any) -> date | None:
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


def ct_date_to_utc(d: date | None) -> datetime | None:
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=CT_TZ).astimezone(timezone.utc)


def official_committee_url(agency_filer_id: str) -> str:
    return CT_COMMITTEE_URL


def official_filing_url(agency_filing_id: str) -> str:
    return CT_FILING_URL


def _map_ct_committee_type(raw_type: str | None) -> str:
    ct = (raw_type or "").strip().lower()
    if "independent expenditure" in ct or "ie-only" in ct:
        return "ie_pac"
    if "party" in ct or "town committee" in ct:
        return "party"
    if "candidate" in ct or "exploratory" in ct:
        return "candidate"
    if "political action" in ct or "pac" in ct:
        return "pac"
    return "other"


def _map_ct_report_family(report_name: str) -> tuple[str, bool]:
    rn = report_name.lower()
    if "independent expenditure" in rn:
        return "ie_misc", False
    if (
        "weekly supplemental" in rn
        or "supplemental" in rn
        or "declaration of excess" in rn
        or "deficit filing" in rn
        or "initial contribution or disbursement" in rn
    ):
        return "supplemental_notice", True
    if any(m in rn for m in ("january 10", "april 10", "july 10", "october 10")):
        return "quarterly", False
    if "following primary" in rn:
        return "post_election", False
    if "primary" in rn:
        return "pre_primary", False
    if "general election" in rn:
        return "pre_election", False
    if "special election" in rn or "referendum" in rn:
        return "special_election", False
    if "termination" in rn:
        return "final", False
    return "periodic", False


def _rid_sort_key(rid: str) -> tuple[int, str]:
    digits = "".join(ch for ch in rid if ch.isdigit())
    return (int(digits) if digits else 0, rid)


def _infer_entity_kind(
    name: str,
    *,
    has_person_parts: bool,
) -> Literal["individual", "committee", "organization", "unknown"]:
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    if has_person_parts:
        return "individual"
    return "unknown"


def _join_person(first: Any, middle: Any, last: Any) -> str | None:
    parts = [p for p in (clean_str(first), clean_str(middle), clean_str(last)) if p]
    return " ".join(parts) if parts else None


def _build_ct_receipt_line(
    row: dict[str, str],
    *,
    tag: str,
    row_no: str,
    version_id: str,
) -> ReportedLineDTO:
    sec_letter = (clean_str(row.get("section letter")) or "").upper()
    sec_name = clean_str(row.get("section name")) or ""
    rec_type = clean_str(row.get("receipt type")) or sec_name or "Receipt"
    sec_low = sec_name.lower()
    rec_low = rec_type.lower()

    amt_cents = parse_ct_cents(row.get("amount"))
    tx_date = parse_ct_date(row.get("transaction date"))

    c_first = clean_str(row.get("contributor first name"))
    c_mid = clean_str(row.get("contributor middle initial"))
    c_last = clean_str(row.get("contributor last name"))
    contrib_raw = clean_str(row.get("contributor name"))
    has_person = bool(c_first or c_last)
    participant_name = (
        contrib_raw
        or _join_person(c_first, c_mid, c_last)
        or ("Unitemized Small Contributors" if sec_letter == "A" else "Unspecified Contributor")
    )
    entity_kind = _infer_entity_kind(participant_name, has_person_parts=has_person)

    # CRITICAL PRIVACY: Street Address -> raw_street_address ONLY!
    raw_street = clean_str(row.get("street address"))
    city = clean_str(row.get("city"))
    state = normalize_state(row.get("state"))
    zip_code = (clean_str(row.get("zip")) or "")[:10] or None

    purpose = clean_str(row.get("description"))
    if clean_str(row.get("fundraising event")):
        ev = f"Event: {clean_str(row.get('fundraising event'))}"
        purpose = f"{purpose} ({ev})" if purpose else ev

    if sec_letter == "D" or "loan" in rec_low or "loan" in sec_low:
        schedule = "loans"
        tx_code = "LOAN"
        is_excluded = True
        role: Literal["contributor", "payee", "lender", "other"] = "lender"
    elif "in-kind" in sec_low or "in kind" in sec_low or "in kind" in rec_low or "in-kind" in rec_low:
        schedule = "inkind"
        tx_code = "INKIND"
        is_excluded = True
        role = "contributor"
    elif "expenses paid by candidate" in sec_low or "expenses paid by candidate" in rec_low:
        schedule = "candidate_expenses"
        tx_code = "CAND_EXP"
        is_excluded = True
        role = "contributor"
    elif sec_letter == "A" or "small contributors" in rec_low:
        schedule = "receipts"
        tx_code = "A-UNITEM"
        is_excluded = False
        role = "contributor"
    else:
        schedule = "receipts"
        tx_code = sec_letter or "REC"
        is_excluded = False
        role = "contributor"

    return ReportedLineDTO(
        version_id=version_id,
        source_system=CT_SOURCE_SYSTEM,
        agency_item_id=f"{tag}:{row_no}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=rec_type,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=c_first,
        participant_last_name=c_last,
        reported_employer=clean_str(row.get("employer")),
        reported_occupation=clean_str(row.get("occupation")),
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        tender_type=clean_str(row.get("payment method")),
        dataset_name="receipts",
        row_locator=f"{tag}:{row_no}",
    )


def _build_ct_disbursement_line(
    row: dict[str, str],
    *,
    tag: str,
    row_no: str,
    version_id: str,
) -> ReportedLineDTO:
    sec_letter = (clean_str(row.get("section letter")) or "").upper()
    sec_name = clean_str(row.get("section name")) or "Expenses Paid By Committee"
    purpose_exp = clean_str(row.get("purpose of expenditure"))
    desc = clean_str(row.get("description"))
    full_purpose = (
        f"{purpose_exp} — {desc}"[:240]
        if (purpose_exp and desc and purpose_exp != desc)
        else (purpose_exp or desc)
    )

    amt_cents = parse_ct_cents(row.get("amount"))
    tx_date = parse_ct_date(row.get("payment date"))
    payee = clean_str(row.get("payee")) or "Unspecified Payee"
    entity_kind = _infer_entity_kind(payee, has_person_parts=False)

    # CRITICAL PRIVACY: Street Address -> raw_street_address ONLY!
    # Note: CT disbursements_* omit zip column -> zip_code=None cleanly.
    raw_street = clean_str(row.get("street address"))
    city = clean_str(row.get("city"))
    state = normalize_state(row.get("state"))

    comm_type_low = (clean_str(row.get("committee type")) or "").lower()
    rname_low = (clean_str(row.get("report name")) or "").lower()
    poe_low = (purpose_exp or "").lower()
    desc_low = (desc or "").lower()

    is_ie = (
        "independent expenditure" in comm_type_low
        or "ie-only" in comm_type_low
        or "independent expenditure" in rname_low
        or "independent expenditure" in poe_low
    )
    is_supported: bool | None = None
    targeted_name: str | None = None
    if is_ie:
        schedule = "ie_misc"
        tx_code = "EXP_IE"
        if "support" in desc_low and "oppos" not in desc_low:
            is_supported = True
        elif "oppos" in desc_low and "support" not in desc_low:
            is_supported = False
        targeted_name = (desc[:160] if desc else None) or payee
    else:
        schedule = "expenditures"
        tx_code = sec_letter or "EXP"

    return ReportedLineDTO(
        version_id=version_id,
        source_system=CT_SOURCE_SYSTEM,
        agency_item_id=f"{tag}:{row_no}",
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=purpose_exp or sec_name,
        tx_date=tx_date,
        amount_cents=amt_cents,
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=payee,
        targeted_candidate_name=targeted_name,
        is_supported=is_supported,
        city=city,
        state=state,
        zip_code=None,
        raw_street_address=raw_street,
        purpose_description=full_purpose,
        tender_type=clean_str(row.get("payment method")),
        dataset_name="disbursements",
        row_locator=f"{tag}:{row_no}",
    )


def _yield_ct_bucket_batches(
    grouped_rows: dict[tuple[str, str], list[tuple[str, str, dict[str, str]]]],
    *,
    batch_id: str,
    parser_version: str,
    mapping_version: str,
    cycle_year: int,
    chunk_size: int,
    emitted_committees: set[str],
) -> Iterator[ParsedBatch]:
    """
    Build merged (Committee ID, Report ID) versions and deterministic amendment chains
    grouped by (Committee ID, Period Start, Period End, Report Name).
    """
    report_meta: dict[tuple[str, str], dict[str, Any]] = {}
    chains: dict[tuple[str, date | None, date | None, str], list[tuple[str, str]]] = defaultdict(list)

    for (cid, rid), entries in grouped_rows.items():
        sample = entries[0][2]
        rname = clean_str(sample.get("report name")) or "Campaign Finance Report"
        p_start = parse_ct_date(sample.get("period start"))
        p_end = parse_ct_date(sample.get("period end"))

        # Check all rows for File To State and Amended status (Receipt State='Amended' or Status='Amendment')
        fts_dates: list[date] = []
        is_amended = False
        comm_name = clean_str(sample.get("committee")) or f"CT Committee {cid}"
        comm_type_raw = clean_str(sample.get("committee type"))
        cand_first: str | None = None
        cand_last: str | None = None
        office: str | None = None
        district: str | None = None

        for _tag, _rno, r in entries:
            fts = parse_ct_date(r.get("file to state"))
            if fts is not None:
                fts_dates.append(fts)
            st = (clean_str(r.get("receipt state")) or clean_str(r.get("status")) or "").lower()
            if st in ("amended", "amendment"):
                is_amended = True
            if cand_first is None and clean_str(r.get("candidate first name")):
                cand_first = clean_str(r.get("candidate first name"))
            if cand_last is None and clean_str(r.get("candidate last name")):
                cand_last = clean_str(r.get("candidate last name"))
            if office is None and clean_str(r.get("office sought")):
                office = clean_str(r.get("office sought"))
            if district is None and clean_str(r.get("district")):
                district = clean_str(r.get("district"))

        filed_date = max(fts_dates) if fts_dates else p_end
        family, is_fast_notice = _map_ct_report_family(rname)
        report_meta[(cid, rid)] = {
            "cid": cid,
            "rid": rid,
            "rname": rname,
            "family": family,
            "is_fast_notice": is_fast_notice,
            "p_start": p_start,
            "p_end": p_end,
            "filed_date": filed_date,
            "is_amended": is_amended,
            "comm_name": comm_name,
            "comm_type_raw": comm_type_raw,
            "cand_first": cand_first,
            "cand_last": cand_last,
            "office": office,
            "district": district,
            "entries": entries,
        }
        if (
            not is_fast_notice
            and family != "ie_misc"
            and p_start is not None
            and p_end is not None
        ):
            chain_group = f"family:{family}"
        else:
            chain_group = rname.lower()
        chains[(cid, p_start, p_end, chain_group)].append((cid, rid))

    sorted_chain_keys = sorted(
        chains.keys(),
        key=lambda k: (k[0], k[1] or date.min, k[2] or date.min, k[3]),
    )

    seen_periods: dict[tuple[str, str], list[tuple[date, date]]] = defaultdict(list)
    chunk_committees: dict[str, CommitteeDTO] = {}
    chunk_lrs: dict[str, LogicalReportDTO] = {}
    chunk_versions: list[ReportVersionDTO] = []
    chunk_lines: list[ReportedLineDTO] = []
    latest_filed: datetime | None = None

    for ckey in sorted_chain_keys:
        cid, p_start, p_end, _chain_group = ckey
        rkeys = chains[ckey]
        rkeys_sorted = sorted(
            rkeys,
            key=lambda kr: (
                report_meta[kr]["filed_date"] or date.min,
                report_meta[kr]["is_amended"]
                or "corrected" in report_meta[kr]["rname"].lower()
                or "amended" in report_meta[kr]["rname"].lower(),
                _rid_sort_key(kr[1]),
            ),
        )

        first_meta = report_meta[rkeys_sorted[0]]
        display_rname = first_meta["rname"]
        family = first_meta["family"]
        is_fast_notice = first_meta["is_fast_notice"]
        filing_year = (p_end.year if p_end else (p_start.year if p_start else cycle_year))
        p_s_tag = p_start.isoformat() if p_start else "none"
        p_e_tag = p_end.isoformat() if p_end else "none"
        rslug = re.sub(r"[^a-z0-9]+", "_", display_rname.lower()).strip("_")[:48] or "report"
        lr_id = f"{CT_SOURCE_SYSTEM}:logical:{cid}:{p_s_tag}:{p_e_tag}:{rslug}"
        comm_ns_id = f"{CT_SOURCE_SYSTEM}:committee:{cid}"

        eff_p_start, eff_p_end = p_start, p_end
        if (
            not is_fast_notice
            and family != "ie_misc"
            and eff_p_start is not None
            and eff_p_end is not None
        ):
            existing_wins = seen_periods[(cid, family)]
            if any(ws <= eff_p_end and eff_p_start <= we for ws, we in existing_wins):
                eff_p_start, eff_p_end = None, None
            else:
                existing_wins.append((eff_p_start, eff_p_end))

        # Enrich CommitteeDTO across all versions in this chain
        comm_name = first_meta["comm_name"]
        comm_type_raw = first_meta["comm_type_raw"]
        cand_first = first_meta["cand_first"]
        cand_last = first_meta["cand_last"]
        office = first_meta["office"]
        district = first_meta["district"]
        for kr in rkeys_sorted[1:]:
            m = report_meta[kr]
            cand_first = cand_first or m["cand_first"]
            cand_last = cand_last or m["cand_last"]
            office = office or m["office"]
            district = district or m["district"]

        if comm_ns_id not in emitted_committees:
            chunk_committees[comm_ns_id] = CommitteeDTO(
                committee_ns_id=comm_ns_id,
                source_system=CT_SOURCE_SYSTEM,
                agency_filer_id=cid,
                name=comm_name,
                candidate_first_name=cand_first,
                candidate_last_name=cand_last,
                account_type_code=comm_type_raw,
                committee_type=_map_ct_committee_type(comm_type_raw),
                office_sought=office,
                district_name=district,
                state="CT",
                is_active=True,
                official_url=official_committee_url(cid),
            )
            emitted_committees.add(comm_ns_id)

        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=CT_SOURCE_SYSTEM,
            committee_ns_id=comm_ns_id,
            report_family=family,
            agency_report_type_id=rslug[:32],
            agency_report_type_desc=display_rname,
            is_fast_notice=is_fast_notice,
            filing_year=filing_year,
            period_start=eff_p_start,
            period_end=eff_p_end,
        )
        chunk_lrs[lr_id] = lr

        prev_rid: str | None = None
        for idx, (_cid, rid) in enumerate(rkeys_sorted):
            meta = report_meta[(_cid, rid)]
            version_id = f"{CT_SOURCE_SYSTEM}:report:{rid}"
            filed_at = ct_date_to_utc(meta["filed_date"])
            if filed_at and (latest_filed is None or filed_at > latest_filed):
                latest_filed = filed_at

            lines: list[ReportedLineDTO] = []
            raised_cents = 0
            spent_cents = 0
            loans_cents = 0
            inkind_cents = 0
            unitemized_raised_cents = 0

            for tag, row_no, row in meta["entries"]:
                if tag.startswith("r"):
                    ln = _build_ct_receipt_line(row, tag=tag, row_no=row_no, version_id=version_id)
                else:
                    ln = _build_ct_disbursement_line(row, tag=tag, row_no=row_no, version_id=version_id)
                lines.append(ln)
                if ln.is_excluded_from_cover:
                    if ln.schedule == "loans":
                        loans_cents += ln.amount_cents
                    elif ln.schedule == "inkind":
                        inkind_cents += ln.amount_cents
                else:
                    if ln.direction == "in":
                        raised_cents += ln.amount_cents
                        if ln.tx_code == "A-UNITEM":
                            unitemized_raised_cents += ln.amount_cents
                    elif ln.direction == "out":
                        spent_cents += ln.amount_cents

            is_amend_ver = idx > 0 or meta["is_amended"]
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=CT_SOURCE_SYSTEM,
                agency_filing_id=rid,
                agency_amendment_id="",
                previous_agency_filing_id=prev_rid,
                version_status="full_replacement" if is_amend_ver else "original",
                amendment_reason=(
                    f"Amended CT SEEC filing (supersedes {prev_rid})"
                    if prev_rid
                    else ("Amended CT SEEC filing" if meta["is_amended"] else None)
                ),
                agency_filed_at=filed_at,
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
                official_url=official_filing_url(rid),
                dataset_name="ecris_merged",
                row_locator=f"ct_seec:{rid}",
                excluded_schedules=[],
            )
            chunk_versions.append(rv)
            chunk_lines.extend(lines)
            prev_rid = rid

        # Yield at chain boundaries so every chain's prior version is always emitted first
        if len(chunk_versions) >= chunk_size or len(chunk_lines) >= 25000:
            yield ParsedBatch(
                source_system=CT_SOURCE_SYSTEM,
                batch_id=batch_id,
                parser_version=parser_version,
                mapping_version=mapping_version,
                source_data_through_at=latest_filed or datetime.now(timezone.utc),
                committees=list(chunk_committees.values()),
                logical_reports=list(chunk_lrs.values()),
                versions=chunk_versions,
                lines=chunk_lines,
            )
            chunk_committees = {}
            chunk_lrs = {}
            chunk_versions = []
            chunk_lines = []

    if chunk_versions or chunk_committees:
        yield ParsedBatch(
            source_system=CT_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=latest_filed or datetime.now(timezone.utc),
            committees=list(chunk_committees.values()),
            logical_reports=list(chunk_lrs.values()),
            versions=chunk_versions,
            lines=chunk_lines,
        )


def _partition_ct_csv_by_committee(
    src_path: Path,
    bucket_paths: list[Path],
    *,
    tag: str,
) -> None:
    if not src_path.exists():
        return
    num_buckets = len(bucket_paths)
    with src_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as src_fh:
        reader = csv.reader(src_fh)
        raw_header = next(reader, None)
        if not raw_header:
            return
        header = [c.strip().lower() for c in raw_header]
        try:
            cid_idx = header.index("committee id")
            rid_idx = header.index("report id")
        except ValueError:
            return

        out_header = ["_row_no", *header]
        handles = [bp.open("w", encoding="utf-8", newline="") for bp in bucket_paths]
        writers = [csv.writer(h) for h in handles]
        try:
            for w in writers:
                w.writerow(out_header)
            for lineno, row in enumerate(reader, start=2):
                if not row or len(row) <= max(cid_idx, rid_idx):
                    continue
                cid = row[cid_idx].strip()
                rid = row[rid_idx].strip()
                if not cid or not rid:
                    continue
                b_idx = int(hashlib.md5(cid.encode("utf-8")).hexdigest()[:8], 16) % num_buckets
                writers[b_idx].writerow([str(lineno), *row])
        finally:
            for h in handles:
                h.close()


def iter_ct_seec_parsed_batches(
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
    Stream all 4 CT SEEC CSVs, partitioning by Committee ID across disk buckets before grouping
    by (Committee ID, Report ID) so every Report ID emits exactly one merged ReportVersionDTO.
    """
    active_files = [
        (role, CT_ROLE_TAGS[role], file_paths[role])
        for role in CT_ROLE_TAGS
        if role in file_paths and file_paths[role].exists()
    ]
    if not active_files:
        return

    total_bytes = sum(p.stat().st_size for _, _, p in active_files)
    emitted_committees: set[str] = set()

    if total_bytes <= _CT_BUCKET_THRESHOLD_BYTES:
        grouped: dict[tuple[str, str], list[tuple[str, str, dict[str, str]]]] = defaultdict(list)
        for _role, tag, fpath in active_files:
            with fpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                for lineno, row in enumerate(csv.DictReader(fh), start=2):
                    norm = {(k or "").strip().lower(): (v or "") for k, v in row.items()}
                    cid = (norm.get("committee id") or "").strip()
                    rid = (norm.get("report id") or "").strip()
                    if cid and rid:
                        grouped[(cid, rid)].append((tag, str(lineno), norm))
        yield from _yield_ct_bucket_batches(
            grouped,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            cycle_year=cycle_year,
            chunk_size=chunk_size,
            emitted_committees=emitted_committees,
        )
        return

    with tempfile.TemporaryDirectory(prefix="odp_ct_buckets_") as tmpdir:
        tmp = Path(tmpdir)
        buckets_by_tag: dict[str, list[Path]] = {}
        for _role, tag, fpath in active_files:
            bpaths = [tmp / f"b{i:02d}_{tag}.csv" for i in range(num_buckets)]
            buckets_by_tag[tag] = bpaths
            _partition_ct_csv_by_committee(fpath, bpaths, tag=tag)

        for i in range(num_buckets):
            grouped_b: dict[tuple[str, str], list[tuple[str, str, dict[str, str]]]] = defaultdict(list)
            for _role, tag, _fpath in active_files:
                bp = buckets_by_tag[tag][i]
                if not bp.exists():
                    continue
                with bp.open("r", encoding="utf-8", newline="") as bfh:
                    for row in csv.DictReader(bfh):
                        row_no = row.pop("_row_no", "0")
                        cid = (row.get("committee id") or "").strip()
                        rid = (row.get("report id") or "").strip()
                        if cid and rid:
                            grouped_b[(cid, rid)].append((tag, row_no, row))
                bp.unlink(missing_ok=True)
            if grouped_b:
                yield from _yield_ct_bucket_batches(
                    grouped_b,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    cycle_year=cycle_year,
                    chunk_size=chunk_size,
                    emitted_committees=emitted_committees,
                )


def parse_ct_seec_bulk_files(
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
    latest_dt = datetime.now(timezone.utc)

    for chunk in iter_ct_seec_parsed_batches(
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
        if chunk.source_data_through_at:
            latest_dt = chunk.source_data_through_at

    return ParsedBatch(
        source_system=CT_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
    )

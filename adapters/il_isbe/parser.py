"""Canonical zero-OOM streaming parser converting Illinois ISBE bulk TSVs into ODP DTOs."""

from __future__ import annotations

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

IL_SOURCE_SYSTEM = "il_isbe"
IL_TZ = ZoneInfo("America/Chicago")

IL_COMMITTEE_BASE_URL = "https://www.elections.il.gov/CampaignDisclosure/CommitteeDetail.aspx"
IL_D2_FILING_BASE_URL = "https://www.elections.il.gov/CampaignDisclosure/D2Quarterly.aspx"
IL_A1_FILING_BASE_URL = "https://www.elections.il.gov/CampaignDisclosure/A1List.aspx"
IL_B1_FILING_BASE_URL = "https://www.elections.il.gov/CampaignDisclosure/B1List.aspx"

# IL D2Part classification
# 1A: Individual Contributions (in TotalReceipts)
# 2A: Transfers In (in TotalReceipts)
# 3A: Loans Received (in TotalReceipts!)
# 4A: Other Receipts (in TotalReceipts)
# 5A: In-Kind Contributions (in TotalInKind, NOT in TotalReceipts!)
IL_RECEIPT_OPERATING_PARTS = frozenset({"1A", "2A", "3A", "4A"})
IL_RECEIPT_INKIND_PARTS = frozenset({"5A"})

# 6A/6B: Transfers Out (in TotalExpend)
# 7A/7B: Loans Made (in TotalExpend)
# 8A/8B: Expenditures (in TotalExpend)
# 9A/9B: Independent Expenditures (in TotalExpend + v_targeted_ies)
# 10A: Debts & Obligations (out-of-scope for TotalExpend; tracked in TotalDebts)
IL_EXPEND_OPERATING_PARTS = frozenset({"6A", "6B", "7A", "7B", "8A", "8B", "9A", "9B"})
IL_EXPEND_IE_PARTS = frozenset({"9A", "9B"})
IL_EXPEND_DEBT_PARTS = frozenset({"10A", "10B"})

# Financial document names/types ingested from FiledDocs.txt
# In modern ISBE exports FiledDocType is empty ('') and DocName identifies the form;
# legacy rows also carry numeric FiledDocType codes ('10','15','20','25','30','45').
IL_PERIODIC_DOC_NAMES = frozenset(
    {
        "quarterly",
        "semiannual",
        "pre-election",
        "post-election",
        "annual",
        "final",
        "d-2",
    }
)
IL_FAST_NOTICE_DOC_NAMES = frozenset({"a-1", "b-1"})
IL_FINANCIAL_DOC_TYPES = frozenset({"D-2", "A-1", "B-1", "10", "15", "20", "25", "30", "45"})
IL_FAST_NOTICE_DOC_TYPES = frozenset({"A-1", "B-1", "25"})

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|"
    r"COUNTY|CITY OF|VILLAGE OF|TOWNSHIP|STATE OF|ILLINOIS|UNITEMIZED)\b",
    re.IGNORECASE,
)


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


def parse_il_cents(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    s = str(raw).strip().replace(",", "").replace("$", "")
    if not s:
        return 0
    if s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip().lstrip("+")
        if not inner:
            return 0
        s = inner if inner.startswith("-") else f"-{inner}"
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return 0


def parse_il_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s.split()[0], fmt).date()
        except ValueError:
            continue
    return None


def parse_il_datetime(raw: Any) -> datetime | None:
    if not raw:
        return None
    s = " ".join(str(raw).strip().split())
    if not s:
        return None
    # ISBE exports up to 9 fractional digits (nanoseconds); Python %f supports max 6.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    for fmt in (
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %H:%M:%S",
        "%m/%d/%Y",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=IL_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    d = parse_il_date(s)
    if d is not None:
        return datetime(d.year, d.month, d.day, tzinfo=IL_TZ).astimezone(timezone.utc)
    return None


def _is_true(raw: Any) -> bool:
    return (clean_str(raw) or "").lower() in ("true", "1", "y", "yes")


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{IL_COMMITTEE_BASE_URL}?ID={clean_id}" if clean_id else IL_COMMITTEE_BASE_URL


def official_filing_url(agency_filing_id: str, doc_type: str = "D-2") -> str:
    clean_id = agency_filing_id.strip()
    dt = (doc_type or "D-2").strip().upper()
    if dt == "A-1":
        return f"{IL_A1_FILING_BASE_URL}?FiledDocID={clean_id}" if clean_id else IL_A1_FILING_BASE_URL
    if dt == "B-1":
        return f"{IL_B1_FILING_BASE_URL}?FiledDocID={clean_id}" if clean_id else IL_B1_FILING_BASE_URL
    return f"{IL_D2_FILING_BASE_URL}?FiledDocID={clean_id}" if clean_id else IL_D2_FILING_BASE_URL


def map_il_committee_type(type_of_committee: str | None, *, has_candidate: bool = False) -> str:
    t = (type_of_committee or "").strip().lower()
    if "independent expenditure" in t:
        return "ie_pac"
    if "party" in t:
        return "party"
    if "ballot" in t or "referendum" in t:
        return "ballot_question"
    if "candidate" in t:
        return "candidate"
    if "political action" in t or "pac" in t or "limited activity" in t:
        return "pac"
    return "candidate" if has_candidate else "pac"


def _is_financial_doc(doc_type: str, doc_name: str) -> bool:
    dn = doc_name.strip().lower()
    dt = doc_type.strip().upper()
    if dn in IL_PERIODIC_DOC_NAMES or dn in IL_FAST_NOTICE_DOC_NAMES:
        return True
    if "pre-election" in dn or "post-election" in dn or "quarterly" in dn:
        return True
    return dt in IL_FINANCIAL_DOC_TYPES


def map_il_report_family(doc_type: str, doc_name: str | None) -> tuple[str, bool]:
    """Map IL ISBE FiledDocType + DocName to (report_family, is_fast_notice)."""
    dt = (doc_type or "").strip().upper()
    dn = (doc_name or "").strip().lower()
    if dt in IL_FAST_NOTICE_DOC_TYPES or dn in IL_FAST_NOTICE_DOC_NAMES or "a-1" in dn or "b-1" in dn:
        if dt == "B-1" or dn == "b-1" or "b-1" in dn or "independent expenditure" in dn:
            return "ie_misc", True
        return "deposit_notice", True
    if "pre-election" in dn or "pre election" in dn:
        return "pre_election", False
    if "post-election" in dn or "post election" in dn:
        return "post_election", False
    if "final" in dn or "dissolution" in dn:
        return "final", False
    if "semiannual" in dn:
        return "semiannual", False
    if "year-end" in dn or "annual" in dn:
        return "year_end", False
    return "quarterly", False


def _infer_entity_kind(
    last_only: str | None,
    first_name: str | None,
    *,
    is_redacted: bool = False,
) -> Literal["individual", "committee", "organization", "unknown"]:
    if first_name:
        return "individual"
    name = last_only or ""
    if is_redacted and not name:
        return "individual"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        u = name.upper()
        if any(tok in u for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    return "unknown"


def _join_street(*parts: str | None) -> str | None:
    cleaned = [p for p in (clean_str(x) for x in parts) if p]
    return ", ".join(cleaned) if cleaned else None


IL_VALID_D2_PARTS = frozenset(
    {
        "1A", "1B", "2A", "2B", "3A", "3B", "4A", "4B", "5A", "5B",
        "6A", "6B", "7A", "7B", "8A", "8B", "9A", "9B", "10A", "10B",
    }
)


def _normalize_tsv_parts(
    parts: list[str],
    ncols: int,
    *,
    addr1_idx: int | None = None,
    d2_part_idx: int | None = None,
    desc_idx: int | None = None,
    arch_idx: int | None = None,
) -> list[str]:
    if len(parts) < ncols:
        parts.extend([""] * (ncols - len(parts)))
    elif len(parts) > ncols:
        extra = len(parts) - ncols
        # 1. If D2Part already sits in its expected column, any embedded tab occurred AFTER D2Part
        #    (e.g. Description/Purpose) — coalesce at desc_idx without shifting City/State/Zip/D2Part!
        if d2_part_idx is not None and parts[d2_part_idx].strip().upper() in IL_VALID_D2_PARTS:
            if (
                desc_idx is not None
                and desc_idx > d2_part_idx
                and (arch_idx is None or parts[arch_idx].strip().lower() not in ("true", "false"))
            ):
                merged_desc = " ".join(p for p in parts[desc_idx : desc_idx + 1 + extra] if p)
                parts = parts[:desc_idx] + [merged_desc] + parts[desc_idx + 1 + extra :]
            else:
                parts = parts[:ncols]
        # 2. If D2Part shifted right by `extra` columns, coalesce embedded tabs in Address1/2
        elif (
            addr1_idx is not None
            and d2_part_idx is not None
            and addr1_idx < d2_part_idx
            and parts[d2_part_idx + extra].strip().upper() in IL_VALID_D2_PARTS
        ):
            merged_addr = " ".join(p for p in parts[addr1_idx : addr1_idx + 1 + extra] if p)
            parts = parts[:addr1_idx] + [merged_addr] + parts[addr1_idx + 1 + extra :]
        elif addr1_idx is not None and d2_part_idx is None and addr1_idx < ncols - 1:
            merged_addr = " ".join(p for p in parts[addr1_idx : addr1_idx + 1 + extra] if p)
            parts = parts[:addr1_idx] + [merged_addr] + parts[addr1_idx + 1 + extra :]
        else:
            parts = parts[:ncols]
    return parts


def _iter_tsv_rows(path: Path) -> Iterator[tuple[list[str], dict[str, str]]]:
    """Stream raw tab-delimited ISBE rows safely (preserving literal quotes and rejoining embedded newlines)."""
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        raw_hdr = fh.readline()
        if not raw_hdr:
            return
        header = [c.strip() for c in raw_hdr.rstrip("\r\n").split("\t")]
        ncols = len(header)
        addr1_idx = header.index("Address1") if "Address1" in header else None
        d2_part_idx = header.index("D2Part") if "D2Part" in header else None
        desc_idx = (
            header.index("Description")
            if "Description" in header
            else (header.index("Purpose") if "Purpose" in header else None)
        )
        arch_idx = header.index("Archived") if "Archived" in header else None
        for line in fh:
            if not line.strip():
                continue
            buf = line.rstrip("\r\n")
            parts = buf.split("\t")
            while len(parts) < ncols:
                cont = fh.readline()
                if not cont:
                    break
                if not cont.strip():
                    continue
                buf = f"{buf} {cont.rstrip(chr(13) + chr(10))}"
                parts = buf.split("\t")
            parts = _normalize_tsv_parts(
                parts,
                ncols,
                addr1_idx=addr1_idx,
                d2_part_idx=d2_part_idx,
                desc_idx=desc_idx,
                arch_idx=arch_idx,
            )
            yield header, dict(zip(header, parts))


def _load_candidates_and_links(
    candidates_path: Path | None,
    links_path: Path | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    candidates: dict[str, dict[str, Any]] = {}
    if candidates_path and candidates_path.exists():
        for _, row in _iter_tsv_rows(candidates_path):
            cand_id = clean_str(row.get("ID"))
            if not cand_id:
                continue
            redacted = _is_true(row.get("RedactionRequested"))
            district = _join_street(row.get("DistrictType"), row.get("District"))
            candidates[cand_id] = {
                "id": cand_id,
                "first_name": clean_str(row.get("FirstName")),
                "last_name": clean_str(row.get("LastName")),
                "office": clean_str(row.get("Office")),
                "district": district,
                "party": clean_str(row.get("PartyAffiliation")),
                "city": None if redacted else clean_str(row.get("City")),
                "state": None if redacted else normalize_state(row.get("State")),
                "zip": None if redacted else (clean_str(row.get("Zip")) or "")[:10] or None,
                "redacted": redacted,
            }

    cmte_to_cands: dict[str, list[str]] = defaultdict(list)
    if links_path and links_path.exists():
        for _, row in _iter_tsv_rows(links_path):
            cid = clean_str(row.get("CommitteeID"))
            cand_id = clean_str(row.get("CandidateID"))
            if cid and cand_id:
                cmte_to_cands[cid].append(cand_id)

    return candidates, cmte_to_cands


def _load_committees(
    committees_path: Path | None,
    candidates: dict[str, dict[str, Any]],
    cmte_to_cands: dict[str, list[str]],
) -> dict[str, CommitteeDTO]:
    committees: dict[str, CommitteeDTO] = {}
    if committees_path is None or not committees_path.exists():
        return committees

    for _, row in _iter_tsv_rows(committees_path):
        cid = clean_str(row.get("ID"))
        if not cid:
            continue
        ns_id = f"{IL_SOURCE_SYSTEM}:committee:{cid}"
        linked_cands = cmte_to_cands.get(cid, [])
        primary_cand = candidates.get(linked_cands[0]) if linked_cands else None
        cand_redacted = any(
            bool(candidates.get(cand_id, {}).get("redacted"))
            for cand_id in linked_cands
        )
        status = (clean_str(row.get("Status")) or "").upper()
        is_active = status == "A"

        # CRITICAL PRIVACY: Address1/2/3 isolated strictly in raw_street_address ONLY!
        # When any linked candidate has RedactionRequested=True, strip all committee address/location fields.
        if cand_redacted:
            raw_street = None
            cmte_city = None
            cmte_state = None
            cmte_zip = None
        else:
            raw_street = _join_street(row.get("Address1"), row.get("Address2"), row.get("Address3"))
            cmte_city = clean_str(row.get("City"))
            cmte_state = normalize_state(row.get("State"))
            cmte_zip = (clean_str(row.get("Zip")) or "")[:10] or None

        committees[ns_id] = CommitteeDTO(
            committee_ns_id=ns_id,
            source_system=IL_SOURCE_SYSTEM,
            agency_filer_id=cid,
            name=clean_str(row.get("Name")) or f"IL Committee {cid}",
            candidate_first_name=primary_cand["first_name"] if primary_cand else None,
            candidate_last_name=primary_cand["last_name"] if primary_cand else None,
            account_type_code=clean_str(row.get("TypeOfCommittee")),
            committee_type=map_il_committee_type(
                clean_str(row.get("TypeOfCommittee")),
                has_candidate=bool(primary_cand),
            ),
            office_sought=primary_cand["office"] if primary_cand else None,
            district_name=primary_cand["district"] if primary_cand else None,
            party=clean_str(row.get("PartyAffiliation")) or (primary_cand["party"] if primary_cand else None),
            city=cmte_city,
            state=cmte_state,
            zip_code=cmte_zip,
            raw_street_address=raw_street,
            organization_date=parse_il_date(row.get("CreationDate")),
            closed_date=parse_il_date(row.get("StatusDate")) if not is_active else None,
            is_active=is_active,
            related_candidate_ns_id=(
                f"{IL_SOURCE_SYSTEM}:candidate:{primary_cand['id']}" if primary_cand else None
            ),
            official_url=official_committee_url(cid),
        )

    return committees


def _doc_matches_cycle(doc: dict[str, Any], cycle_year: int) -> bool:
    ey = doc.get("election_year")
    if ey == cycle_year:
        return True
    p_end = doc.get("period_end")
    if p_end is not None and p_end.year == cycle_year:
        return True
    p_beg = doc.get("period_beg")
    if p_beg is not None and p_beg.year == cycle_year and (p_end is None or p_end.year >= cycle_year):
        return True
    rcvd = doc.get("rcvd_dt")
    if rcvd is not None and rcvd.year == cycle_year:
        return True
    return False


def _select_target_filed_docs(
    filed_docs_path: Path | None,
    *,
    cycle_year: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, str | None]]:
    """
    Stream FiledDocs.txt once to build target-cycle FiledDocID metadata and amendment chains.

    Returns (docs_by_id, prev_filing_by_id).
    """
    if filed_docs_path is None or not filed_docs_path.exists():
        return {}, {}

    all_financial_docs: dict[str, dict[str, Any]] = {}
    groups: dict[tuple[str, str, date | None, date | None], list[dict[str, Any]]] = defaultdict(list)

    for _, row in _iter_tsv_rows(filed_docs_path):
        doc_id = clean_str(row.get("ID"))
        cid = clean_str(row.get("CommitteeID"))
        doc_type = (clean_str(row.get("FiledDocType")) or "").upper()
        doc_name = clean_str(row.get("DocName")) or doc_type
        if not doc_id or not cid or not _is_financial_doc(doc_type, doc_name):
            continue

        is_amend = _is_true(row.get("Amend"))
        p_beg = parse_il_date(row.get("RptPdBegDate"))
        p_end = parse_il_date(row.get("RptPdEndDate"))
        rcvd_dt = parse_il_datetime(row.get("RcvdDateTime")) or parse_il_datetime(row.get("RcvdAt"))
        ey_raw = clean_str(row.get("ElectionYear"))
        ey = int(ey_raw) if (ey_raw and ey_raw.isdigit()) else None

        family, is_fast_notice = map_il_report_family(doc_type, doc_name)
        meta: dict[str, Any] = {
            "doc_id": doc_id,
            "doc_id_int": int(doc_id) if doc_id.isdigit() else 0,
            "committee_id": cid,
            "doc_type": doc_type or doc_name,
            "doc_name": doc_name,
            "report_family": family,
            "is_fast_notice": is_fast_notice,
            "is_amend": is_amend,
            "election_year": ey,
            "period_beg": p_beg,
            "period_end": p_end,
            "rcvd_dt": rcvd_dt,
            "clarification": clean_str(row.get("Clarification")),
            "archived": _is_true(row.get("Archived")),
            "redacted": _is_true(row.get("RedactionRequested")),
            "source": (clean_str(row.get("Source")) or "").upper(),
        }
        all_financial_docs[doc_id] = meta

        if not is_fast_notice:
            groups[(cid, family, p_beg, p_end)].append(meta)

    # Merge chains within the same (committee_id, report_family) when an amendment corrected RptPdBegDate/RptPdEndDate
    by_cmte_family: dict[tuple[str, str], list[list[dict[str, Any]]]] = defaultdict(list)
    for (cid, fam, _, _), versions in groups.items():
        versions.sort(
            key=lambda v: (
                v["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc),
                1 if v["is_amend"] else 0,
                v["doc_id_int"],
            )
        )
        by_cmte_family[(cid, fam)].append(versions)

    merged_chains: list[list[dict[str, Any]]] = []
    for chains in by_cmte_family.values():
        if len(chains) == 1:
            merged_chains.append(chains[0])
            continue
        chains.sort(
            key=lambda vs: (
                vs[0]["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc),
                vs[0]["doc_id_int"],
            )
        )
        active_chains: list[list[dict[str, Any]]] = []
        for chain in chains:
            c_beg = chain[0]["period_beg"]
            c_end = chain[0]["period_end"]
            c_rcvd = chain[0]["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc)
            c_all_arch = all(v["archived"] for v in chain)
            merged_into: list[dict[str, Any]] | None = None
            if c_beg is not None and c_end is not None:
                for prev_chain in reversed(active_chains):
                    p_last = prev_chain[-1]
                    p_beg = p_last["period_beg"]
                    p_end = p_last["period_end"]
                    p_rcvd = p_last["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc)
                    p_all_arch = all(v["archived"] for v in prev_chain)
                    if p_beg is None or p_end is None or not (p_beg <= c_end and c_beg <= p_end):
                        continue
                    if (chain[0]["is_amend"] and p_all_arch and p_rcvd <= c_rcvd) or (
                        c_all_arch and any(v["is_amend"] for v in prev_chain)
                    ):
                        merged_into = prev_chain
                        break
            if merged_into is not None:
                merged_into.extend(chain)
                merged_into.sort(
                    key=lambda v: (
                        v["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc),
                        1 if v["is_amend"] else 0,
                        v["doc_id_int"],
                    )
                )
            else:
                active_chains.append(chain)
        merged_chains.extend(active_chains)

    selected: dict[str, dict[str, Any]] = {}
    prev_by_id: dict[str, str | None] = {}

    # 1. Include complete D-2 amendment chains if any version in the chain touches cycle_year
    for versions in merged_chains:
        if not any(_doc_matches_cycle(v, cycle_year) for v in versions):
            continue
        versions.sort(
            key=lambda v: (
                v["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc),
                1 if v["is_amend"] else 0,
                v["doc_id_int"],
            )
        )
        root_id = versions[0]["doc_id"]
        for i, v in enumerate(versions):
            did = v["doc_id"]
            v["logical_key"] = f"d2:{root_id}"
            selected[did] = v
            prev_by_id[did] = versions[i - 1]["doc_id"] if i > 0 else None

    # 2. Include A-1 / B-1 notices matching cycle_year (never falsely chained as period amendments!)
    for did, meta in all_financial_docs.items():
        if not meta["is_fast_notice"]:
            continue
        if _doc_matches_cycle(meta, cycle_year):
            meta["logical_key"] = f"notice:{did}"
            selected[did] = meta
            prev_by_id[did] = None

    return selected, prev_by_id


def _load_target_d2_totals(
    d2_totals_path: Path | None,
    target_doc_ids: set[str],
) -> dict[str, dict[str, str]]:
    totals: dict[str, dict[str, str]] = {}
    if d2_totals_path is None or not d2_totals_path.exists() or not target_doc_ids:
        return totals

    for _, row in _iter_tsv_rows(d2_totals_path):
        did = clean_str(row.get("FiledDocID"))
        if not did or did not in target_doc_ids:
            continue
        totals[did] = row
    return totals


def _load_target_investments(
    investments_path: Path | None,
    expected_archived_by_doc: dict[str, bool],
) -> dict[str, list[dict[str, str]]]:
    by_doc: dict[str, list[dict[str, str]]] = defaultdict(list)
    if investments_path is None or not investments_path.exists() or not expected_archived_by_doc:
        return by_doc

    for _, row in _iter_tsv_rows(investments_path):
        did = clean_str(row.get("FiledDocID"))
        if not did or did not in expected_archived_by_doc:
            continue
        if _is_true(row.get("Archived")) != expected_archived_by_doc[did]:
            continue
        by_doc[did].append(row)
    return by_doc


def _bucket_for_key(key: str, num_buckets: int) -> int:
    if key.isdigit():
        return int(key) % num_buckets
    return int(hashlib.md5(key.encode("utf-8")).hexdigest()[:8], 16) % num_buckets


def _partition_tsv_to_buckets(
    src_path: Path | None,
    expected_archived_by_doc: dict[str, bool],
    doc_to_bucket: dict[str, int],
    bucket_paths: list[Path],
) -> list[str] | None:
    """
    Stream a massive ISBE TSV (`Receipts.txt` or `Expenditures.txt`) once, keeping only
    rows matching `expected_archived_by_doc` status for target `FiledDocID`s, partitioned
    into `num_buckets` files on disk (with embedded newlines/tabs rejoined cleanly).
    """
    if src_path is None or not src_path.exists() or not expected_archived_by_doc:
        return None

    with src_path.open("r", encoding="utf-8-sig", errors="replace") as src_fh:
        raw_hdr = src_fh.readline()
        if not raw_hdr:
            return None
        header = [c.strip() for c in raw_hdr.rstrip("\r\n").split("\t")]
        ncols = len(header)
        addr1_idx = header.index("Address1") if "Address1" in header else None
        d2_part_idx = header.index("D2Part") if "D2Part" in header else None
        desc_idx = (
            header.index("Description")
            if "Description" in header
            else (header.index("Purpose") if "Purpose" in header else None)
        )
        try:
            did_idx = header.index("FiledDocID")
            arch_idx = header.index("Archived")
        except ValueError:
            return None

        handles = [bp.open("w", encoding="utf-8", newline="") for bp in bucket_paths]
        try:
            for line in src_fh:
                if not line.strip():
                    continue
                buf = line.rstrip("\r\n")
                parts = buf.split("\t")
                while len(parts) < ncols:
                    cont = src_fh.readline()
                    if not cont:
                        break
                    if not cont.strip():
                        continue
                    buf = f"{buf} {cont.rstrip(chr(13) + chr(10))}"
                    parts = buf.split("\t")
                if len(parts) != ncols:
                    parts = _normalize_tsv_parts(
                        parts,
                        ncols,
                        addr1_idx=addr1_idx,
                        d2_part_idx=d2_part_idx,
                        desc_idx=desc_idx,
                        arch_idx=arch_idx,
                    )
                    buf = "\t".join(parts)
                did = parts[did_idx].strip()
                exp_arch = expected_archived_by_doc.get(did)
                if exp_arch is None:
                    continue
                row_arch = parts[arch_idx].strip().lower() in ("true", "1", "y", "yes")
                if row_arch != exp_arch:
                    continue
                b_idx = doc_to_bucket[did]
                handles[b_idx].write(buf + "\n")
        finally:
            for h in handles:
                h.close()
    return header


def _build_receipt_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    doc_redacted: bool = False,
) -> ReportedLineDTO:
    row_id = clean_str(row.get("ID")) or clean_str(row.get("ETransID")) or str(idx)
    d2_part = (clean_str(row.get("D2Part")) or "1A").upper()
    is_redacted = doc_redacted or _is_true(row.get("RedactionRequested"))

    amt_cents = parse_il_cents(row.get("Amount"))
    loan_cents = parse_il_cents(row.get("LoanAmount"))
    if d2_part == "3A" and amt_cents == 0 and loan_cents != 0:
        amt_cents = loan_cents

    last_only = clean_str(row.get("LastOnlyName"))
    first_name = clean_str(row.get("FirstName"))
    entity_kind = _infer_entity_kind(last_only, first_name, is_redacted=is_redacted)

    if is_redacted and entity_kind not in ("organization", "committee"):
        participant_name = "Redacted per ISBE Request"
        p_first = None
        p_last = None
    else:
        p_first = first_name if entity_kind == "individual" else None
        p_last = last_only if entity_kind == "individual" else None
        participant_name = (
            " ".join(p for p in (first_name, last_only) if p)
            or last_only
            or "Unnamed Contributor"
        )

    # CRITICAL PRIVACY: Address1/2 and VendorAddress1/2 strictly in raw_street_address ONLY!
    # When RedactionRequested == 'True', drop raw_street_address and protected personal identifiers!
    if is_redacted:
        raw_street = None
        city = None
        state = None
        zip_code = None
        employer = None
        occupation = None
    else:
        raw_street = _join_street(
            row.get("Address1"),
            row.get("Address2"),
            row.get("VendorAddress1"),
            row.get("VendorAddress2"),
        )
        city = clean_str(row.get("City"))
        state = normalize_state(row.get("State"))
        zip_code = (clean_str(row.get("Zip")) or "")[:10] or None
        employer = clean_str(row.get("Employer"))
        occupation = clean_str(row.get("Occupation"))

    is_inkind = d2_part in IL_RECEIPT_INKIND_PARTS
    schedule = "inkind" if is_inkind else "receipts"
    is_excluded = is_inkind
    role: Literal["contributor", "lender", "other"] = "lender" if d2_part == "3A" else "contributor"

    tx_desc_map = {
        "1A": "Individual Contribution",
        "2A": "Transfer In",
        "3A": "Loan Received",
        "4A": "Other Receipt",
        "5A": "In-Kind Contribution",
    }

    return ReportedLineDTO(
        version_id=version_id,
        source_system=IL_SOURCE_SYSTEM,
        agency_item_id=f"il:r:{row_id}",
        schedule=schedule,
        tx_code=d2_part,
        tx_code_desc=tx_desc_map.get(d2_part, f"Receipt Part {d2_part}"),
        tx_date=parse_il_date(row.get("RcvDate")),
        amount_cents=amt_cents,
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role=role,
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        reported_employer=employer,
        reported_occupation=occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("Description")),
        dataset_name="receipts",
        row_locator=f"Receipts:{row_id}",
    )


def _build_expenditure_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    doc_redacted: bool = False,
) -> ReportedLineDTO:
    row_id = clean_str(row.get("ID")) or clean_str(row.get("ETransID")) or str(idx)
    d2_part = (clean_str(row.get("D2Part")) or "8A").upper()
    is_redacted = doc_redacted or _is_true(row.get("RedactionRequested"))

    amt_cents = parse_il_cents(row.get("Amount"))
    last_only = clean_str(row.get("LastOnlyName"))
    first_name = clean_str(row.get("FirstName"))
    entity_kind = _infer_entity_kind(last_only, first_name, is_redacted=is_redacted)

    if is_redacted and entity_kind not in ("organization", "committee"):
        participant_name = "Redacted per ISBE Request"
        p_first = None
        p_last = None
    else:
        p_first = first_name if entity_kind == "individual" else None
        p_last = last_only if entity_kind == "individual" else None
        participant_name = (
            " ".join(p for p in (first_name, last_only) if p)
            or last_only
            or "Unnamed Payee"
        )

    if is_redacted:
        raw_street = None
        city = None
        state = None
        zip_code = None
    else:
        raw_street = _join_street(row.get("Address1"), row.get("Address2"))
        city = clean_str(row.get("City"))
        state = normalize_state(row.get("State"))
        zip_code = (clean_str(row.get("Zip")) or "")[:10] or None

    supporting = _is_true(row.get("Supporting"))
    opposing = _is_true(row.get("Opposing"))
    cand_name = clean_str(row.get("CandidateName"))
    office = clean_str(row.get("Office"))

    is_ie = supporting or opposing or (d2_part in IL_EXPEND_IE_PARTS)
    is_debt = d2_part in IL_EXPEND_DEBT_PARTS

    if is_debt:
        schedule = "debts"
        direction: Literal["in", "out", "info"] = "info"
        is_excluded = True
    elif is_ie:
        schedule = "ie_misc"
        direction = "out"
        is_excluded = False
    else:
        schedule = "expenditures"
        direction = "out"
        is_excluded = False

    is_supported: bool | None = None
    if supporting and not opposing:
        is_supported = True
    elif opposing and not supporting:
        is_supported = False

    purpose = clean_str(row.get("Purpose"))
    if office and purpose and office.lower() not in purpose.lower():
        purpose = f"{office} — {purpose}"[:240]
    elif office and not purpose:
        purpose = office

    tx_desc_map = {
        "6A": "Transfer Out",
        "6B": "Transfer Out",
        "7A": "Loan Made",
        "7B": "Loan Made",
        "8A": "Expenditure",
        "8B": "Expenditure",
        "9A": "Independent Expenditure",
        "9B": "Independent Expenditure",
        "10A": "Debt / Obligation",
    }

    return ReportedLineDTO(
        version_id=version_id,
        source_system=IL_SOURCE_SYSTEM,
        agency_item_id=f"il:e:{row_id}",
        schedule=schedule,
        tx_code=d2_part,
        tx_code_desc=tx_desc_map.get(d2_part, f"Expenditure Part {d2_part}"),
        tx_date=parse_il_date(row.get("ExpendedDate")),
        amount_cents=amt_cents,
        direction=direction,
        is_subitem=False,
        is_excluded_from_cover=is_excluded,
        participant_role="payee",
        entity_kind=entity_kind,
        participant_name=participant_name,
        participant_first_name=p_first,
        participant_last_name=p_last,
        targeted_candidate_name=cand_name if is_ie else None,
        is_supported=is_supported if is_ie else None,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=purpose,
        dataset_name="expenditures",
        row_locator=f"Expenditures:{row_id}",
    )


def _build_investment_line(
    row: dict[str, str],
    version_id: str,
    idx: int,
    *,
    doc_redacted: bool = False,
) -> ReportedLineDTO:
    row_id = clean_str(row.get("ID")) or str(idx)
    is_redacted = doc_redacted or _is_true(row.get("RedactionRequested"))
    amt_cents = parse_il_cents(row.get("CurrentValue")) or parse_il_cents(row.get("PurchasePrice"))
    last_only = clean_str(row.get("LastOnlyName"))
    first_name = clean_str(row.get("FirstName"))
    inv_kind = (
        _infer_entity_kind(last_only, first_name, is_redacted=is_redacted)
        if (last_only or first_name)
        else "organization"
    )
    if is_redacted and inv_kind not in ("organization", "committee"):
        participant_name = "Redacted per ISBE Request"
        entity_kind: Literal["individual", "committee", "organization", "unknown"] = inv_kind
    else:
        entity_kind = "organization" if not (last_only or first_name) else inv_kind
        participant_name = (
            " ".join(p for p in (first_name, last_only) if p)
            or last_only
            or clean_str(row.get("Description"))
            or "Investment"
        )
    if is_redacted:
        raw_street = None
        city = None
        state = None
        zip_code = None
    else:
        raw_street = _join_street(row.get("Address1"), row.get("Address2"))
        city = clean_str(row.get("City"))
        state = normalize_state(row.get("State"))
        zip_code = (clean_str(row.get("Zip")) or "")[:10] or None
    return ReportedLineDTO(
        version_id=version_id,
        source_system=IL_SOURCE_SYSTEM,
        agency_item_id=f"il:inv:{row_id}",
        schedule="investments",
        tx_code="INV",
        tx_code_desc="Investment",
        tx_date=parse_il_date(row.get("PurchaseDate")),
        amount_cents=amt_cents,
        direction="info",
        is_subitem=False,
        is_excluded_from_cover=True,
        participant_role="other",
        entity_kind=entity_kind,
        participant_name=participant_name,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("Description")),
        dataset_name="investments",
        row_locator=f"Investments:{row_id}",
    )


def _build_doc_dtos(
    doc: dict[str, Any],
    *,
    prev_filing_id: str | None,
    d2_row: dict[str, str] | None,
    receipt_rows: list[dict[str, str]],
    expend_rows: list[dict[str, str]],
    invest_rows: list[dict[str, str]],
    committee_lookup: dict[str, CommitteeDTO],
    cycle_year: int,
) -> tuple[CommitteeDTO | None, LogicalReportDTO, ReportVersionDTO, list[ReportedLineDTO]]:
    did = doc["doc_id"]
    cid = doc["committee_id"]
    comm_ns_id = f"{IL_SOURCE_SYSTEM}:committee:{cid}"
    stub_comm: CommitteeDTO | None = None
    if comm_ns_id not in committee_lookup:
        stub_comm = CommitteeDTO(
            committee_ns_id=comm_ns_id,
            source_system=IL_SOURCE_SYSTEM,
            agency_filer_id=cid,
            name=f"IL Committee {cid}",
            committee_type="pac",
            state="IL",
            is_active=True,
            official_url=official_committee_url(cid),
        )

    lr_id = f"{IL_SOURCE_SYSTEM}:logical:{doc['logical_key']}"
    version_id = f"{IL_SOURCE_SYSTEM}:report:{did}"
    is_fast_notice = doc["is_fast_notice"]

    lr = LogicalReportDTO(
        logical_report_id=lr_id,
        source_system=IL_SOURCE_SYSTEM,
        committee_ns_id=comm_ns_id,
        report_family=doc["report_family"],
        agency_report_type_id=doc["doc_type"],
        agency_report_type_desc=doc["doc_name"],
        is_fast_notice=is_fast_notice,
        filing_year=doc["election_year"] or (doc["period_end"].year if doc["period_end"] else cycle_year),
        period_start=None if is_fast_notice else doc["period_beg"],
        period_end=None if is_fast_notice else doc["period_end"],
    )

    doc_redacted = bool(doc.get("redacted"))
    lines: list[ReportedLineDTO] = []
    for idx, rrow in enumerate(receipt_rows):
        lines.append(_build_receipt_line(rrow, version_id, idx, doc_redacted=doc_redacted))
    for idx, erow in enumerate(expend_rows):
        lines.append(_build_expenditure_line(erow, version_id, idx, doc_redacted=doc_redacted))
    for idx, irow in enumerate(invest_rows):
        lines.append(_build_investment_line(irow, version_id, idx, doc_redacted=doc_redacted))

    if d2_row is not None:
        beg_cents = parse_il_cents(d2_row.get("BegFundsAvail"))
        raised_cents = parse_il_cents(d2_row.get("TotalReceipts"))
        unitem_raised = (
            parse_il_cents(d2_row.get("IndivContribNI"))
            + parse_il_cents(d2_row.get("XferInNI"))
            + parse_il_cents(d2_row.get("LoanRcvNI"))
            + parse_il_cents(d2_row.get("OtherRctNI"))
        )
        agency_item_raised = (
            parse_il_cents(d2_row.get("IndivContribI"))
            + parse_il_cents(d2_row.get("XferInI"))
            + parse_il_cents(d2_row.get("LoanRcvI"))
            + parse_il_cents(d2_row.get("OtherRctI"))
        )
        inkind_cents = parse_il_cents(d2_row.get("TotalInKind"))
        spent_cents = parse_il_cents(d2_row.get("TotalExpend"))
        unitem_spent = (
            parse_il_cents(d2_row.get("XferOutNI"))
            + parse_il_cents(d2_row.get("LoanMadeNI"))
            + parse_il_cents(d2_row.get("ExpendNI"))
            + parse_il_cents(d2_row.get("IndependentExpNI"))
        )
        agency_item_spent = (
            parse_il_cents(d2_row.get("XferOutI"))
            + parse_il_cents(d2_row.get("LoanMadeI"))
            + parse_il_cents(d2_row.get("ExpendI"))
            + parse_il_cents(d2_row.get("IndependentExpI"))
        )
        loans_cents = parse_il_cents(d2_row.get("LoanRcvI")) + parse_il_cents(d2_row.get("LoanRcvNI"))
        debts_cents = parse_il_cents(d2_row.get("TotalDebts"))
        coh_cents: int | None = parse_il_cents(d2_row.get("EndFundsAvail"))
    else:
        # A-1 / B-1 notice (or D-2 without D2Totals row): schedule-derived cover totals
        beg_cents = None
        coh_cents = None
        raised_cents = sum(
            ln.amount_cents for ln in lines if ln.direction == "in" and not ln.is_excluded_from_cover
        )
        spent_cents = sum(
            ln.amount_cents for ln in lines if ln.direction == "out" and not ln.is_excluded_from_cover
        )
        inkind_cents = sum(ln.amount_cents for ln in lines if ln.schedule == "inkind")
        loans_cents = sum(ln.amount_cents for ln in lines if ln.tx_code == "3A")
        debts_cents = sum(ln.amount_cents for ln in lines if ln.schedule == "debts")
        unitem_raised = 0
        unitem_spent = 0
        agency_item_raised = raised_cents
        agency_item_spent = spent_cents

    version_status: Literal["original", "full_replacement"] = (
        "full_replacement" if (prev_filing_id is not None or doc["is_amend"]) else "original"
    )
    excluded_schedules: list[str] = []
    if d2_row is not None and doc.get("source") == "D" and not receipt_rows and not expend_rows and not invest_rows:
        excluded_schedules.append("paper_keyed_only")

    rv = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=lr_id,
        source_system=IL_SOURCE_SYSTEM,
        agency_filing_id=did,
        agency_amendment_id="1" if doc["is_amend"] else "0",
        previous_agency_filing_id=prev_filing_id,
        version_status=version_status,
        amendment_reason=doc["clarification"],
        agency_filed_at=doc["rcvd_dt"],
        tier="verified",
        is_verified=True,
        beginning_balance_cents=beg_cents,
        raised_cents=raised_cents,
        spent_cents=spent_cents,
        cash_on_hand_cents=coh_cents,
        loans_cents=loans_cents,
        debts_cents=debts_cents,
        inkind_cents=inkind_cents,
        unitemized_raised_cents=unitem_raised,
        unitemized_spent_cents=unitem_spent,
        agency_itemized_raised_cents=agency_item_raised,
        agency_itemized_spent_cents=agency_item_spent,
        official_url=official_filing_url(did, doc["doc_type"]),
        excluded_schedules=excluded_schedules,
        dataset_name="filed_docs",
        row_locator=f"FiledDocs:{did}",
    )
    return stub_comm, lr, rv, lines


def iter_il_isbe_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
    num_buckets: int = 64,
) -> Iterator[ParsedBatch]:
    """
    Zero-OOM streaming generator over Illinois ISBE bulk TSVs.

    1. Loads small reference tables (`Candidates.txt`, `CmteCandidateLinks.txt`, `Committees.txt`).
    2. Streams `FiledDocs.txt` to collect target-cycle `FiledDocID`s and amendment order.
    3. Loads filtered `D2Totals.txt` and `Investments.txt` for target `FiledDocID`s only.
    4. Hash-bucket-streams `Receipts.txt` (~1.07 GB) and `Expenditures.txt` (~791 MB) into
       `num_buckets` temporary TSV files on disk, discarding non-target-cycle rows immediately.
    5. Processes one bucket at a time and yields `ParsedBatch` chunks of up to `chunk_size`
       versions, cleaning up the TemporaryDirectory deterministically in `finally:`.
    """
    candidates, cmte_to_cands = _load_candidates_and_links(
        file_paths.get("candidates"),
        file_paths.get("cmte_cand_links"),
    )
    committees_by_id = _load_committees(
        file_paths.get("committees"),
        candidates,
        cmte_to_cands,
    )
    docs_by_id, prev_by_id = _select_target_filed_docs(
        file_paths.get("filed_docs"),
        cycle_year=cycle_year,
    )
    target_doc_ids = set(docs_by_id.keys())

    if not target_doc_ids:
        if committees_by_id:
            yield ParsedBatch(
                source_system=IL_SOURCE_SYSTEM,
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

    d2_totals_by_doc = _load_target_d2_totals(file_paths.get("d2_totals"), target_doc_ids)
    expected_archived_by_doc: dict[str, bool] = {
        did: (
            _is_true(d2_totals_by_doc[did].get("Archived"))
            if did in d2_totals_by_doc
            else doc["archived"]
        )
        for did, doc in docs_by_id.items()
    }
    investments_by_doc = _load_target_investments(
        file_paths.get("investments"), expected_archived_by_doc
    )

    # Order docs within each bucket by logical_key so originals always precede amendments
    docs_by_bucket: list[list[dict[str, Any]]] = [[] for _ in range(num_buckets)]
    doc_to_bucket: dict[str, int] = {}
    for doc in docs_by_id.values():
        b_idx = _bucket_for_key(doc["logical_key"], num_buckets)
        doc_to_bucket[doc["doc_id"]] = b_idx
        docs_by_bucket[b_idx].append(doc)
    for bucket_docs in docs_by_bucket:
        bucket_docs.sort(
            key=lambda d: (
                d["rcvd_dt"] or datetime.min.replace(tzinfo=timezone.utc),
                1 if d["is_amend"] else 0,
                d["doc_id_int"],
            )
        )

    emitted_committees: set[str] = set()
    latest_filed: datetime | None = None

    with tempfile.TemporaryDirectory(prefix="odp_il_buckets_") as tmpdir:
        tmp_path = Path(tmpdir)
        rcpt_buckets = [tmp_path / f"rcpt_{i:03d}.tsv" for i in range(num_buckets)]
        expn_buckets = [tmp_path / f"expn_{i:03d}.tsv" for i in range(num_buckets)]

        rcpt_hdr = _partition_tsv_to_buckets(
            file_paths.get("receipts"), expected_archived_by_doc, doc_to_bucket, rcpt_buckets
        )
        expn_hdr = _partition_tsv_to_buckets(
            file_paths.get("expenditures"), expected_archived_by_doc, doc_to_bucket, expn_buckets
        )

        # Emit all loaded committees on the first chunk
        pending_committees: dict[str, CommitteeDTO] = {}
        for cid, dto in committees_by_id.items():
            pending_committees[cid] = dto
            emitted_committees.add(cid)

        for b_idx in range(num_buckets):
            bucket_docs = docs_by_bucket[b_idx]
            rcpt_by_doc: dict[str, list[dict[str, str]]] = defaultdict(list)
            expn_by_doc: dict[str, list[dict[str, str]]] = defaultdict(list)

            r_path = rcpt_buckets[b_idx]
            if rcpt_hdr and r_path.exists():
                ncols_r = len(rcpt_hdr)
                with r_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        parts = line.rstrip("\r\n").split("\t")
                        if len(parts) < ncols_r:
                            parts.extend([""] * (ncols_r - len(parts)))
                        elif len(parts) > ncols_r:
                            parts = parts[:ncols_r]
                        row = dict(zip(rcpt_hdr, parts))
                        rcpt_by_doc[row["FiledDocID"].strip()].append(row)
                r_path.unlink(missing_ok=True)

            e_path = expn_buckets[b_idx]
            if expn_hdr and e_path.exists():
                ncols_e = len(expn_hdr)
                with e_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        parts = line.rstrip("\r\n").split("\t")
                        if len(parts) < ncols_e:
                            parts.extend([""] * (ncols_e - len(parts)))
                        elif len(parts) > ncols_e:
                            parts = parts[:ncols_e]
                        row = dict(zip(expn_hdr, parts))
                        expn_by_doc[row["FiledDocID"].strip()].append(row)
                e_path.unlink(missing_ok=True)

            lrs: list[LogicalReportDTO] = []
            versions: list[ReportVersionDTO] = []
            lines: list[ReportedLineDTO] = []

            for doc in bucket_docs:
                did = doc["doc_id"]
                stub_comm, lr, rv, doc_lines = _build_doc_dtos(
                    doc,
                    prev_filing_id=prev_by_id.get(did),
                    d2_row=d2_totals_by_doc.get(did),
                    receipt_rows=rcpt_by_doc.get(did, []),
                    expend_rows=expn_by_doc.get(did, []),
                    invest_rows=investments_by_doc.pop(did, []),
                    committee_lookup=committees_by_id,
                    cycle_year=cycle_year,
                )
                if stub_comm is not None and stub_comm.committee_ns_id not in emitted_committees:
                    pending_committees[stub_comm.committee_ns_id] = stub_comm
                    committees_by_id[stub_comm.committee_ns_id] = stub_comm
                    emitted_committees.add(stub_comm.committee_ns_id)

                lrs.append(lr)
                versions.append(rv)
                lines.extend(doc_lines)
                if rv.agency_filed_at and (latest_filed is None or rv.agency_filed_at > latest_filed):
                    latest_filed = rv.agency_filed_at

                if len(versions) >= chunk_size or len(lines) >= 100_000:
                    yield ParsedBatch(
                        source_system=IL_SOURCE_SYSTEM,
                        batch_id=batch_id,
                        parser_version=parser_version,
                        mapping_version=mapping_version,
                        source_data_through_at=latest_filed or datetime.now(timezone.utc),
                        committees=list(pending_committees.values()),
                        logical_reports=lrs,
                        versions=versions,
                        lines=lines,
                    )
                    pending_committees = {}
                    lrs = []
                    versions = []
                    lines = []

            if versions or pending_committees:
                yield ParsedBatch(
                    source_system=IL_SOURCE_SYSTEM,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    source_data_through_at=latest_filed or datetime.now(timezone.utc),
                    committees=list(pending_committees.values()),
                    logical_reports=lrs,
                    versions=versions,
                    lines=lines,
                )
                pending_committees = {}


def parse_il_isbe_bulk_files(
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
    for chunk in iter_il_isbe_parsed_batches(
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
        if chunk.source_data_through_at and chunk.source_data_through_at > latest_dt:
            latest_dt = chunk.source_data_through_at

    return ParsedBatch(
        source_system=IL_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
    )

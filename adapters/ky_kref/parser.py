"""Deterministic parser for Kentucky KREF full-cycle 2026 campaign finance CSV exports."""

from __future__ import annotations

import csv
import hashlib
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ParsedReportBundle,
    RecentFilingStub,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.ky_kref.client import KY_KREF_BASE, parse_kref_election_date
from adapters.ky_kref.schemas import resolve_ky_schema_kind
from odp.models import compute_row_fingerprint

KY_SOURCE_SYSTEM = "ky_kref"
KY_TZ = ZoneInfo("America/New_York")

# Non-cash / loan / debt / duplicate-IE tx_codes excluded from operating cash raised_cents / spent_cents
KY_EXCLUDED_TX_CODES = frozenset(
    {
        "LOAN",
        "LOAN_OFFSET",
        "LOAN_REPAYMENT",
        "DEBT_ASSUMPTION",
        "CONTRIB_INKIND",
        "EXPEND_INKIND",
        "EXPEND_IE_DUP",
    }
)

KY_EXCLUDED_SCHEDULES = frozenset({"loans", "debts", "inkind"})

_ELECTION_RELATIVE_STMTS = frozenset(
    {"60 DAY PRE", "30 DAY PRE", "15 DAY PRE", "30 DAY POST", "60 DAY POST"}
)

_NON_EXCLUSIVE_FAMILIES = frozenset({"credit_card", "reimbursement", "subvendor", "ie_misc"})


def _norm(val: str | None) -> str:
    return " ".join((val or "").strip().lower().split())


def _clean(val: str | None) -> str:
    return " ".join((val or "").strip().split())


def _short_hash(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length].upper()


def parse_ky_cents(raw: str | None) -> int:
    """Parse KREF dollar strings ('$20,000.00', '-1000.00', '($12.34)') into exact integer cents."""
    text = (raw or "").strip()
    if not text:
        return 0
    neg = False
    if text.startswith("(") and text.endswith(")"):
        neg = True
        text = text[1:-1].strip()
    text = text.replace("$", "").replace(",", "").strip()
    if not text:
        return 0
    if text.startswith("-"):
        neg = not neg
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return 0
    cents = int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return -cents if neg else cents


def parse_ky_date(raw: str | None) -> date | None:
    """Parse KREF date values ('5/19/2026', '12/3/2026', '2026-05-19', '05/19/2026 00:00:00')."""
    text = (raw or "").strip()
    if not text:
        return None
    token = text.split()[0]
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return parse_kref_election_date(text)


def _join_street(addr1: str | None, addr2: str | None) -> str | None:
    """Combine street address lines strictly for isolated raw_street_address storage."""
    parts = [_clean(addr1), _clean(addr2)]
    joined = ", ".join(p for p in parts if p)
    return joined or None


def _looks_like_street_address(raw_street: str | None) -> bool:
    """True when string resembles a street address (digits + letters, >= 6 chars) vs city/placeholder."""
    s = _clean(raw_street)
    if len(s) < 6:
        return False
    has_digit = any(ch.isdigit() for ch in s)
    has_alpha = any(ch.isalpha() for ch in s)
    return has_digit and has_alpha


def _scrub_leaked_street(value: str | None, street_candidates: Sequence[str]) -> str | None:
    """
    Strip/clear accidental filer paste of residential street addresses inside public fields
    (e.g., filer pasted Address 1 into City, Employer, or Last Name).
    """
    cleaned = _clean(value)
    if not cleaned:
        return None
    low = cleaned.lower()
    for st in street_candidates:
        if not _looks_like_street_address(st):
            continue
        st_low = st.lower()
        idx = low.find(st_low)
        if idx != -1:
            remainder = _clean(cleaned[:idx] + " " + cleaned[idx + len(st) :]).strip(" ,;-")
            if not remainder:
                return None
            cleaned = remainder
            low = cleaned.lower()
    return cleaned or None


def _clean_zip(raw: str | None) -> str | None:
    z = _clean(raw)
    if not z:
        return None
    return z[:10]


def _clean_state(raw: str | None) -> str | None:
    st = _clean(raw).upper()
    if not st:
        return None
    return st[:2] if len(st) == 2 else st[:16]


def _map_ky_org_committee_type(org_type: str | None, *, is_ie_spender: bool = False) -> str:
    norm_t = _norm(org_type)
    if "independent expenditure" in norm_t:
        return "ie_pac"
    if "executive committee" in norm_t:
        return "party"
    if "caucus" in norm_t:
        return "caucus"
    if "issues" in norm_t:
        return "ballot_question"
    if "campaign committee" in norm_t or "exploratory" in norm_t or "inaugural" in norm_t:
        return "candidate"
    if "pac" in norm_t or "contributing organization" in norm_t:
        return "pac"
    return "ie_pac" if is_ie_spender else "pac"


def official_committee_url(
    agency_filer_id: str,
    *,
    org_name: str | None = None,
    first_name: str | None = None,
    last_name: str | None = None,
) -> str:
    """Return canonical Kentucky KREF official search/profile URL."""
    fid = (agency_filer_id or "").strip().upper()
    if fid.startswith("ORG-"):
        if org_name:
            return f"{KY_KREF_BASE}/Home/OrganizationSearch?OrganizationName={quote_plus(org_name)}"
        return f"{KY_KREF_BASE}/Home/OrganizationSearch"
    if fid.startswith("IE-"):
        if org_name:
            return f"{KY_KREF_BASE}/IndependentExpenditureSearch?OrganizationName={quote_plus(org_name)}"
        return f"{KY_KREF_BASE}/IndependentExpenditureSearch"
    if first_name or last_name:
        params: list[str] = []
        if first_name:
            params.append(f"FirstName={quote_plus(first_name)}")
        if last_name:
            params.append(f"LastName={quote_plus(last_name)}")
        return f"{KY_KREF_BASE}/CandidateSearch?{'&'.join(params)}"
    return f"{KY_KREF_BASE}/CandidateSearch"


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    """Return canonical official Kentucky KREF search URL for a filing."""
    fid = (agency_filing_id or "").strip()
    if is_misc or ":KY_IE" in fid.upper() or fid.upper().startswith("IE-"):
        return f"{KY_KREF_BASE}/IndependentExpenditureSearch"
    if fid.upper().startswith("ORG-"):
        return f"{KY_KREF_BASE}/Home/OrganizationSearch"
    return f"{KY_KREF_BASE}/AllContributors"


def _ky_primary_date(year: int) -> date:
    """Kentucky Primary Election: 1st Tuesday after 3rd Monday in May (KRS 118.025(3))."""
    may1 = date(year, 5, 1)
    days_to_mon = (0 - may1.weekday()) % 7
    third_mon = may1 + timedelta(days=days_to_mon + 14)
    return third_mon + timedelta(days=1)


def _ky_general_date(year: int) -> date:
    """Kentucky General Election: 1st Tuesday after 1st Monday in November (KRS 118.025(4))."""
    nov1 = date(year, 11, 1)
    days_to_mon = (0 - nov1.weekday()) % 7
    first_mon = nov1 + timedelta(days=days_to_mon)
    return first_mon + timedelta(days=1)


def _infer_election_date_for_blank_org(
    tx_date: date | None,
    cycle_year: int,
    known_election_dates: Sequence[date],
) -> date:
    """Infer Primary vs General election date for blank-Election-Date IE/PAC pre/post statements."""
    primary = _ky_primary_date(cycle_year)
    general = _ky_general_date(cycle_year)
    cands = sorted(d for d in known_election_dates if d.year == cycle_year)
    if len(cands) >= 2:
        primary = cands[0]
        general = cands[-1]
    elif len(cands) == 1:
        if cands[0].month <= 6:
            primary = cands[0]
        else:
            general = cands[0]

    if tx_date is None:
        return general
    # Primary post-election 60-day window ends ~mid-July (May 19 + 60d = Jul 18)
    cutoff = primary + timedelta(days=70)
    return primary if tx_date <= cutoff else general


def _statutory_window_and_family(
    *,
    statement_type: str,
    election_date: date | None,
    election_type: str,
    tx_date: date | None,
    cycle_year: int,
) -> tuple[str, str, str, date, date, str]:
    """
    Return `(slot_tag, report_family, agency_report_type_id, period_start, period_end, desc)`.

    Uses statutory KRS 121.180 disjoint reporting windows so two statements for the same
    committee and report_family never overlap and trigger false `unresolved` lineage blocks.
    """
    st = _clean(statement_type).upper() or "PERIODIC"
    et = _clean(election_type).upper()

    if st == "QUARTERLY":
        yr = tx_date.year if tx_date else cycle_year
        q = ((tx_date.month - 1) // 3 + 1) if tx_date else 1
        q_starts = {1: (1, 1), 2: (4, 1), 3: (7, 1), 4: (10, 1)}
        q_ends = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}
        p_start = date(yr, *q_starts[q])
        p_end = date(yr, *q_ends[q])
        return (
            f"CAL:{yr}-Q{q}:QUARTERLY",
            "quarterly",
            f"KY_Q{q}",
            p_start,
            p_end,
            f"Quarterly Report (Q{q} {yr})",
        )

    if st == "SEMI-ANNUAL":
        yr = tx_date.year if tx_date else cycle_year
        half = 1 if (tx_date is None or tx_date.month <= 6) else 2
        if half == 1:
            p_start, p_end = date(yr, 1, 1), date(yr, 6, 30)
        else:
            p_start, p_end = date(yr, 7, 1), date(yr, 12, 31)
        return (
            f"CAL:{yr}-H{half}:SEMI-ANNUAL",
            "semiannual",
            f"KY_H{half}",
            p_start,
            p_end,
            f"Semi-Annual Report (H{half} {yr})",
        )

    if st == "ANNUAL":
        if election_date is not None:
            # Candidate/election annual report covers prior calendar year unless tx_date is in cycle_year
            ed_iso = election_date.isoformat()
            # Keep distinct per election year; if candidate has primary+general annual, post-pass ensures disjointness
            p_yr = election_date.year - 1
            p_start = date(p_yr, 1, 1)
            p_end = date(p_yr, 12, 31)
            return (
                f"{ed_iso}:ANNUAL",
                "year_end",
                "KY_ANNUAL",
                p_start,
                p_end,
                f"Annual Report ({election_date.strftime('%m/%d/%Y')} Election)",
            )
        yr = tx_date.year if tx_date else cycle_year
        return (
            f"CAL:{yr}:ANNUAL",
            "year_end",
            "KY_ANNUAL",
            date(yr, 1, 1),
            date(yr, 12, 31),
            f"Annual Report ({yr})",
        )

    # Election-relative statements (60 DAY PRE, 30 DAY PRE, 15 DAY PRE, 30 DAY POST, 60 DAY POST)
    ed = election_date or _ky_general_date(cycle_year)
    ed_iso = ed.isoformat()
    ed_lbl = ed.strftime("%m/%d/%Y")
    is_primary = ("PRIMARY" in et) or (not et and ed.month <= 6)
    pre_family = "pre_primary" if is_primary else "pre_election"

    if st == "60 DAY PRE":
        return (
            f"{ed_iso}:60_DAY_PRE",
            pre_family,
            "KY_60_DAY_PRE",
            ed - timedelta(days=105),
            ed - timedelta(days=60),
            f"60-Day Pre-Election Report ({ed_lbl})",
        )
    if st == "30 DAY PRE":
        return (
            f"{ed_iso}:30_DAY_PRE",
            pre_family,
            "KY_30_DAY_PRE",
            ed - timedelta(days=59),
            ed - timedelta(days=30),
            f"30-Day Pre-Election Report ({ed_lbl})",
        )
    if st == "15 DAY PRE":
        return (
            f"{ed_iso}:15_DAY_PRE",
            pre_family,
            "KY_15_DAY_PRE",
            ed - timedelta(days=29),
            ed - timedelta(days=15),
            f"15-Day Pre-Election Report ({ed_lbl})",
        )
    if st == "30 DAY POST":
        return (
            f"{ed_iso}:30_DAY_POST",
            "post_election",
            "KY_30_DAY_POST",
            ed - timedelta(days=14),
            ed + timedelta(days=30),
            f"30-Day Post-Election Report ({ed_lbl})",
        )
    if st == "60 DAY POST":
        return (
            f"{ed_iso}:60_DAY_POST",
            "post_election",
            "KY_60_DAY_POST",
            ed + timedelta(days=31),
            ed + timedelta(days=60),
            f"60-Day Post-Election Report ({ed_lbl})",
        )

    # Fallback for any unexpected statement label
    slug = "".join(ch if ch.isalnum() else "_" for ch in st).strip("_") or "PERIODIC"
    yr = tx_date.year if tx_date else ed.year
    return (
        f"{ed_iso}:{slug}",
        "periodic",
        f"KY_{slug[:24]}",
        date(yr, 1, 1),
        date(yr, 12, 31),
        f"{st.title()} Report ({ed_lbl})",
    )


def _dedup_rows_across_files(
    file_rows: Sequence[Sequence[dict[str, str]]],
    key_columns: Sequence[str],
) -> list[dict[str, str]]:
    """
    Merge multiple CSV row lists using per-file maximum multiplicity.

    Eliminates duplicate rows appearing in overlapping exports (e.g., election-date vs
    calendar-year expenditure exports) while faithfully preserving genuine identical-day,
    identical-amount disbursements within a single KREF export.
    """
    max_counts: Counter[tuple[str, ...]] = Counter()
    ordered_keys: list[tuple[str, ...]] = []
    sample_row: dict[tuple[str, ...], dict[str, str]] = {}

    for rows in file_rows:
        per_file: Counter[tuple[str, ...]] = Counter()
        for row in rows:
            key = tuple(_clean(row.get(col)) for col in key_columns)
            per_file[key] += 1
            if key not in sample_row:
                sample_row[key] = row
                ordered_keys.append(key)
        for key, cnt in per_file.items():
            if cnt > max_counts[key]:
                max_counts[key] = cnt

    merged: list[dict[str, str]] = []
    for key in ordered_keys:
        row = sample_row[key]
        for _ in range(max_counts[key]):
            merged.append(row)
    return merged


def _read_csv_dict_rows(path: Path) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        for raw in reader:
            if not raw:
                continue
            normalized = {(k or "").strip().lower(): (v or "") for k, v in raw.items() if k is not None}
            if any(v.strip() for v in normalized.values()):
                rows.append(normalized)
    return rows


def _candidate_committee_id(first_name: str, last_name: str, office: str) -> tuple[str, str]:
    key = f"cand|{_norm(first_name)}|{_norm(last_name)}|{_norm(office)}"
    fid = f"CAND-{_short_hash(key)}"
    return fid, f"{KY_SOURCE_SYSTEM}:committee:{fid}"


def _org_committee_id(org_name: str) -> tuple[str, str]:
    key = f"org|{_norm(org_name)}"
    fid = f"ORG-{_short_hash(key)}"
    return fid, f"{KY_SOURCE_SYSTEM}:committee:{fid}"


def _ie_committee_id(spender_name: str) -> tuple[str, str]:
    key = f"ie|{_norm(spender_name)}"
    fid = f"IE-{_short_hash(key)}"
    return fid, f"{KY_SOURCE_SYSTEM}:committee:{fid}"


def _classify_contribution(row: dict[str, str]) -> tuple[str, str, str, str, bool, str]:
    """
    Return `(schedule, tx_code, tx_code_desc, direction, is_excluded, participant_role)`.
    """
    ctype = _clean(row.get("contribution type")).upper()
    cmode = _clean(row.get("contribution mode")).upper()
    inkind_desc = _clean(row.get("in kind description"))
    amount_cents = parse_ky_cents(row.get("amount"))

    if cmode == "LOAN":
        if amount_cents < 0:
            return (
                "loans",
                "LOAN_OFFSET",
                "Loan Balance Adjustment / Debt Assumption Offset",
                "in",
                True,
                "lender",
            )
        return ("loans", "LOAN", "Loan Received", "in", True, "lender")

    if cmode == "LOAN_REPAYMENT":
        return ("loans", "LOAN_REPAYMENT", "Loan Repayment", "out", True, "lender")

    if ctype == "CANDIDATE_DEBT_ASSUMPTION":
        return ("debts", "DEBT_ASSUMPTION", "Candidate Debt Assumption", "info", True, "lender")

    if inkind_desc:
        return ("inkind", "CONTRIB_INKIND", "In-Kind Contribution", "in", True, "contributor")

    if ctype == "UNITEMIZED":
        return ("receipts", "CONTRIB_UNITEMIZED", "Unitemized Contributions", "in", False, "contributor")
    if ctype == "ANONYMOUS":
        return ("receipts", "CONTRIB_ANONYMOUS", "Anonymous Contribution", "in", False, "contributor")
    if ctype == "CASH":
        return ("receipts", "CONTRIB_CASH", "Cash Contribution", "in", False, "contributor")
    if cmode == "TRANSFER":
        return ("receipts", "CONTRIB_TRANSFER", "Transfer In", "in", False, "contributor")
    if cmode == "EVENT_FUNDRAISING":
        return ("receipts", "CONTRIB_EVENT", "Fundraising Event Contribution", "in", False, "contributor")
    if ctype == "CANDIDATE":
        return ("receipts", "CONTRIB_CANDIDATE", "Candidate Contribution", "in", False, "contributor")
    if ctype in (
        "KYPAC",
        "EXECUTIVECOMM",
        "CAUCUS_CAMP_COMM",
        "CONTRIBUTINGORGANIZATION",
        "OTHER_CANDIDATES",
        "FEDERALPAC",
    ):
        return ("receipts", "CONTRIB_PAC", f"Committee / PAC Contribution ({ctype})", "in", False, "contributor")
    if ctype in ("INTEREST", "INCOME_TAX_CHECKOFF", "INCOME_TAX_CHECKOFF_OTHER_INTEREST"):
        return ("receipts", "CONTRIB_INTEREST", f"Interest / Public Fund Receipt ({ctype})", "in", False, "other")
    return ("receipts", "CONTRIB_MONETARY", "Monetary Contribution", "in", False, "contributor")


def _classify_expenditure(
    row: dict[str, str],
    *,
    is_ie_spender_with_disclosures: bool,
) -> tuple[str, str, str, str, bool]:
    """Return `(schedule, tx_code, tx_code_desc, direction, is_excluded)`."""
    dcode = _clean(row.get("disbursement code")).upper()
    is_ie_flag = _clean(row.get("is independent expenditure")).lower() == "true"

    if dcode == "DEBT_ASSUMPTION":
        return ("debts", "DEBT_ASSUMPTION", "Candidate Debt Assumption", "info", True)
    if dcode == "INKIND":
        return ("inkind", "EXPEND_INKIND", "In-Kind Disbursement", "out", True)
    if is_ie_flag and is_ie_spender_with_disclosures:
        return (
            "expenditures",
            "EXPEND_IE_DUP",
            "Independent Expenditure (Itemized on KY IE Disclosure)",
            "out",
            True,
        )
    if dcode == "TRANSFER":
        return ("expenditures", "EXPEND_TRANSFER", "Transfer Out", "out", False)
    if dcode == "ITC":
        return ("expenditures", "EXPEND_ITC", "Income Tax Checkoff Disbursement", "out", False)
    return ("expenditures", "EXPEND_OPERATING", "Operating Expenditure", "out", False)


def _infer_contributor_entity_kind(
    ctype: str,
    from_org: str,
    first_name: str,
    last_name: str,
) -> str:
    ct = ctype.upper()
    if ct in ("KYPAC", "EXECUTIVECOMM", "CAUCUS_CAMP_COMM", "FEDERALPAC", "OTHER_CANDIDATES"):
        return "committee"
    if ct == "CONTRIBUTINGORGANIZATION":
        return "organization"
    if ct in ("INDIVIDUAL", "CANDIDATE") and (first_name or last_name):
        return "individual"
    if from_org:
        return "organization"
    if first_name or last_name:
        return "individual"
    return "unknown"


def _parse_support_oppose(raw: str | None) -> bool | None:
    low = _norm(raw)
    if not low:
        return None
    if "support" in low:
        return True
    if "oppos" in low:
        return False
    return None


def _ensure_disjoint_committee_periods(
    buckets: dict[tuple[str, str], dict[str, Any]],
) -> None:
    """
    Guarantee zero overlapping `[period_start, period_end]` intervals for the same
    `(committee_ns_id, report_family)` across non-notice exclusive report families.

    This prevents false `unresolved` lineage blocks if a candidate runs in two elections
    sharing an `ANNUAL` report year or if a special election overlaps a regular election window.
    """
    by_comm_fam: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for b in buckets.values():
        fam = b["report_family"]
        if fam in _NON_EXCLUSIVE_FAMILIES or b.get("is_fast_notice"):
            continue
        if b["period_start"] is None or b["period_end"] is None:
            continue
        by_comm_fam[(b["committee_ns_id"], fam)].append(b)

    for (_cid, _fam), items in by_comm_fam.items():
        if len(items) <= 1:
            continue
        items.sort(key=lambda x: (x["period_start"], x["period_end"], x["slot_tag"]))
        prev_end: date | None = None
        for b in items:
            p_start: date = b["period_start"]
            p_end: date = b["period_end"]
            if prev_end is not None and p_start <= prev_end:
                new_start = prev_end + timedelta(days=1)
                new_end = max(p_end, new_start)
                b["period_start"] = new_start
                b["period_end"] = new_end
                prev_end = new_end
            else:
                prev_end = p_end


def _assemble_ky_records(
    *,
    org_rows: list[dict[str, str]],
    cand_rows: list[dict[str, str]],
    contrib_rows: list[dict[str, str]],
    expend_rows: list[dict[str, str]],
    ie_rows: list[dict[str, str]],
    cycle_year: int,
    tier: str = "verified",
) -> tuple[
    list[CommitteeDTO],
    list[LogicalReportDTO],
    list[ReportVersionDTO],
    list[ReportedLineDTO],
    datetime | None,
]:
    """Core deterministic assembler shared by Verified Tier full-cycle and Fast Tier bundles."""
    # 1. Index organization metadata (STRICTLY isolate Chair/Treasurer/Contact street addresses!)
    org_meta_by_norm: dict[str, dict[str, Any]] = {}
    cand_org_name_by_key: dict[tuple[str, str, str], str] = {}
    known_election_dates: set[date] = set()

    for r in org_rows:
        oname = _clean(r.get("organization name"))
        if not oname:
            continue
        ed = parse_ky_date(r.get("election date"))
        if ed and ed.year == cycle_year:
            known_election_dates.add(ed)

        # Isolate street addresses strictly in raw_street_address; never expose phone or officer names
        street = (
            _join_street(r.get("chair address 1"), r.get("chair address 2"))
            or _join_street(r.get("treasurer address 1"), r.get("treasurer address 2"))
            or _join_street(r.get("contact address 1"), r.get("contact address 2"))
        )
        city = _clean(r.get("chair city")) or _clean(r.get("treasurer city")) or _clean(r.get("contact city")) or None
        state = (
            _clean_state(r.get("chair state"))
            or _clean_state(r.get("treasurer state"))
            or _clean_state(r.get("contact state"))
        )
        is_act = _norm(r.get("is active")) == "active"
        otype = _clean(r.get("organization type"))
        c_first = _clean(r.get("candidate first name"))
        c_last = _clean(r.get("candidate last name"))
        office = _clean(r.get("office sought"))
        loc = _clean(r.get("location"))

        is_cand_org = _norm(otype) in (
            "campaign committee",
            "exploratory committee",
            "inaugural committee",
        )
        norm_o = _norm(oname)
        existing = org_meta_by_norm.get(norm_o)
        if existing is None or (is_act and not existing["is_active"]):
            org_meta_by_norm[norm_o] = {
                "name": oname,
                "org_type": otype,
                "is_active": is_act,
                "city": city,
                "state": state,
                "raw_street_address": street,
                "office_sought": (office or None) if is_cand_org else None,
                "district_name": (loc or None) if is_cand_org else None,
                "candidate_first_name": (c_first or None) if is_cand_org else None,
                "candidate_last_name": (c_last or None) if is_cand_org else None,
            }
        if is_cand_org and (c_first or c_last):
            ckey = (_norm(c_first), _norm(c_last), _norm(office))
            if ckey not in cand_org_name_by_key or is_act:
                cand_org_name_by_key[ckey] = oname

    # 2. Index candidate directory metadata
    cand_meta_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in cand_rows:
        c_first = _clean(r.get("first name"))
        c_last = _clean(r.get("last name"))
        office = _clean(r.get("office sought"))
        if not (c_first or c_last):
            continue
        ed = parse_ky_date(r.get("election date"))
        if ed and ed.year == cycle_year:
            known_election_dates.add(ed)
        ckey = (_norm(c_first), _norm(c_last), _norm(office))
        is_act = _norm(r.get("is active")) == "active"
        loc = _clean(r.get("location"))
        entry = cand_meta_by_key.get(ckey)
        if entry is None:
            cand_meta_by_key[ckey] = {
                "first_name": c_first,
                "last_name": c_last,
                "office_sought": office or None,
                "locations": {loc} if loc else set(),
                "is_active": is_act,
            }
        else:
            if loc:
                entry["locations"].add(loc)
            if is_act:
                entry["is_active"] = True

    # Collect known election dates from transactions too
    for r in contrib_rows:
        ed = parse_ky_date(r.get("election date"))
        if ed and ed.year == cycle_year:
            known_election_dates.add(ed)
    for r in expend_rows:
        ed = parse_ky_date(r.get("election date"))
        if ed and ed.year == cycle_year:
            known_election_dates.add(ed)
    for r in ie_rows:
        ed = parse_ky_date(r.get("election date"))
        if ed and ed.year == cycle_year:
            known_election_dates.add(ed)

    sorted_known_eds = sorted(known_election_dates)

    # 3. Pre-pass over active org names in contributions & expenditures so IE spenders match ORG-*
    active_org_norms: set[str] = set(org_meta_by_norm.keys())
    for r in contrib_rows:
        if _clean(r.get("to organization")) and not (_clean(r.get("recipient first name")) or _clean(r.get("recipient last name"))):
            active_org_norms.add(_norm(r.get("to organization")))
    for r in expend_rows:
        if _clean(r.get("from organization name")) and not (_clean(r.get("from candidate first name")) or _clean(r.get("from candidate last name"))):
            active_org_norms.add(_norm(r.get("from organization name")))

    # Pre-pass over IE rows to determine which committee_ns_ids have official IE disclosures
    # (so matching `Is Independent Expenditure=True` rows in `Export` are cleanly excluded as EXPEND_IE_DUP)
    ie_committee_ns_ids: set[str] = set()
    for r in ie_rows:
        spender = _clean(r.get("name"))
        if not spender:
            continue
        snorm = _norm(spender)
        if snorm in active_org_norms:
            _, cid = _org_committee_id(spender)
        else:
            _, cid = _ie_committee_id(spender)
        ie_committee_ns_ids.add(cid)

    # Active committees and report buckets
    committees: dict[str, CommitteeDTO] = {}
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    latest_tx_date: date | None = None

    def ensure_cand_committee(
        first_name: str,
        last_name: str,
        office: str,
        location: str,
        campaign_org_name: str,
    ) -> tuple[str, str]:
        fid, cid = _candidate_committee_id(first_name, last_name, office)
        ckey = (_norm(first_name), _norm(last_name), _norm(office))
        cmeta = cand_meta_by_key.get(ckey)
        org_alias = campaign_org_name or cand_org_name_by_key.get(ckey, "")

        locs: set[str] = set()
        if cmeta:
            locs.update(cmeta["locations"])
        if location:
            locs.add(location)
        district = " / ".join(sorted(locs)) if locs else None

        existing = committees.get(cid)
        if existing is None:
            display_name = org_alias or f"{first_name} {last_name}".strip() or f"Candidate {fid}"
            is_act = cmeta["is_active"] if cmeta else True
            committees[cid] = CommitteeDTO(
                committee_ns_id=cid,
                source_system=KY_SOURCE_SYSTEM,
                agency_filer_id=fid,
                name=display_name,
                candidate_first_name=first_name or None,
                candidate_last_name=last_name or None,
                committee_type="candidate",
                office_sought=office or (cmeta["office_sought"] if cmeta else None),
                district_name=district,
                state="KY",
                is_active=is_act,
                official_url=official_committee_url(
                    fid, first_name=first_name, last_name=last_name
                ),
            )
        else:
            updates: dict[str, Any] = {}
            if org_alias and existing.name == f"{first_name} {last_name}".strip():
                updates["name"] = org_alias
            if district and (not existing.district_name or (location and location not in existing.district_name)):
                merged_locs = set(existing.district_name.split(" / ")) if existing.district_name else set()
                merged_locs.update(locs)
                updates["district_name"] = " / ".join(sorted(merged_locs))
            if updates:
                committees[cid] = existing.model_copy(update=updates)
        return fid, cid

    def ensure_org_committee(org_name: str, *, is_ie_spender: bool = False) -> tuple[str, str]:
        norm_o = _norm(org_name)
        meta = org_meta_by_norm.get(norm_o)
        canonical_name = meta["name"] if meta else org_name
        fid, cid = _org_committee_id(canonical_name)
        if cid not in committees:
            ctype = _map_ky_org_committee_type(
                meta["org_type"] if meta else None,
                is_ie_spender=is_ie_spender or (cid in ie_committee_ns_ids),
            )
            committees[cid] = CommitteeDTO(
                committee_ns_id=cid,
                source_system=KY_SOURCE_SYSTEM,
                agency_filer_id=fid,
                name=canonical_name,
                candidate_first_name=meta["candidate_first_name"] if meta else None,
                candidate_last_name=meta["candidate_last_name"] if meta else None,
                account_type_code=meta["org_type"] if meta else None,
                committee_type=ctype,
                office_sought=meta["office_sought"] if meta else None,
                district_name=meta["district_name"] if meta else None,
                city=meta["city"] if meta else None,
                state=(meta["state"] if meta and meta["state"] else "KY"),
                raw_street_address=meta["raw_street_address"] if meta else None,
                is_active=True,
                official_url=official_committee_url(fid, org_name=canonical_name),
            )
        return fid, cid

    def ensure_ie_committee(spender_name: str) -> tuple[str, str]:
        snorm = _norm(spender_name)
        if snorm in active_org_norms:
            return ensure_org_committee(spender_name, is_ie_spender=True)
        fid, cid = _ie_committee_id(spender_name)
        if cid not in committees:
            committees[cid] = CommitteeDTO(
                committee_ns_id=cid,
                source_system=KY_SOURCE_SYSTEM,
                agency_filer_id=fid,
                name=spender_name,
                committee_type="ie_pac",
                state="KY",
                is_active=True,
                official_url=official_committee_url(fid, org_name=spender_name),
            )
        return fid, cid

    def get_or_create_bucket(
        *,
        agency_filer_id: str,
        committee_ns_id: str,
        slot_tag: str,
        report_family: str,
        agency_report_type_id: str,
        agency_report_type_desc: str,
        period_start: date | None,
        period_end: date | None,
        filing_year: int,
        is_ie_report: bool = False,
    ) -> dict[str, Any]:
        bkey = (committee_ns_id, slot_tag)
        b = buckets.get(bkey)
        if b is None:
            agency_filing_id = f"{agency_filer_id}:{slot_tag}"
            lr_id = f"{KY_SOURCE_SYSTEM}:logical:{agency_filing_id}"
            v_id = f"{KY_SOURCE_SYSTEM}:report:{agency_filing_id}"
            b = {
                "agency_filer_id": agency_filer_id,
                "committee_ns_id": committee_ns_id,
                "slot_tag": slot_tag,
                "agency_filing_id": agency_filing_id,
                "logical_report_id": lr_id,
                "version_id": v_id,
                "report_family": report_family,
                "agency_report_type_id": agency_report_type_id,
                "agency_report_type_desc": agency_report_type_desc,
                "period_start": period_start,
                "period_end": period_end,
                "filing_year": filing_year,
                "is_ie_report": is_ie_report,
                "is_fast_notice": False,
                "raised_cents": 0,
                "spent_cents": 0,
                "loans_cents": 0,
                "debts_cents": 0,
                "inkind_cents": 0,
                "max_tx_date": None,
                "min_tx_date": None,
                "lines": [],
                "item_occ": Counter(),
            }
            buckets[bkey] = b
        return b

    # 4. Process Contributions (`ExportContributors`)
    for row in contrib_rows:
        r_first = _clean(row.get("recipient first name"))
        r_last = _clean(row.get("recipient last name"))
        to_org = _clean(row.get("to organization"))
        office = _clean(row.get("office sought"))
        location = _clean(row.get("location"))

        if r_first or r_last:
            fid, cid = ensure_cand_committee(r_first, r_last, office, location, to_org)
        elif to_org:
            fid, cid = ensure_org_committee(to_org)
        else:
            continue

        tx_date = parse_ky_date(row.get("receipt date"))
        if tx_date and (latest_tx_date is None or tx_date > latest_tx_date):
            latest_tx_date = tx_date

        ed = parse_ky_date(row.get("election date"))
        et = _clean(row.get("election type"))
        stmt = _clean(row.get("statement type")).upper()
        if ed is None and stmt in _ELECTION_RELATIVE_STMTS:
            ed = _infer_election_date_for_blank_org(tx_date, cycle_year, sorted_known_eds)

        slot_tag, report_family, rtype_id, p_start, p_end, rtype_desc = _statutory_window_and_family(
            statement_type=stmt,
            election_date=ed,
            election_type=et,
            tx_date=tx_date,
            cycle_year=cycle_year,
        )
        fyear = ed.year if ed else (tx_date.year if tx_date else cycle_year)
        bucket = get_or_create_bucket(
            agency_filer_id=fid,
            committee_ns_id=cid,
            slot_tag=slot_tag,
            report_family=report_family,
            agency_report_type_id=rtype_id,
            agency_report_type_desc=rtype_desc,
            period_start=p_start,
            period_end=p_end,
            filing_year=fyear,
        )

        amount_cents = parse_ky_cents(row.get("amount"))
        schedule, tx_code, tx_code_desc, direction, is_excluded, p_role = _classify_contribution(row)

        from_org = _clean(row.get("from organization name"))
        c_first = _clean(row.get("contributor first name"))
        c_last = _clean(row.get("contributor last name"))
        ctype = _clean(row.get("contribution type")).upper()
        cmode = _clean(row.get("contribution mode")).upper()

        if from_org:
            p_name = from_org
            p_first = None
            p_last = None
        elif c_first or c_last:
            p_name = f"{c_first} {c_last}".strip()
            p_first = c_first or None
            p_last = c_last or None
        elif ctype == "UNITEMIZED":
            num_c = _clean(row.get("number of contributors"))
            p_name = f"Unitemized Contributors ({num_c})" if (num_c and num_c != "0") else "Unitemized Contributors"
            p_first = None
            p_last = None
        elif ctype == "CANDIDATE" and (r_first or r_last):
            p_name = f"{r_first} {r_last}".strip()
            p_first = r_first or None
            p_last = r_last or None
        elif ctype:
            p_name = ctype.replace("_", " ").title()
            p_first = None
            p_last = None
        else:
            p_name = "Unknown Contributor"
            p_first = None
            p_last = None

        entity_kind = _infer_contributor_entity_kind(ctype, from_org, c_first, c_last)

        # PRIVACY: Isolate Address 1 & Address 2 strictly in raw_street_address; DISCARD all Spouse * fields!
        addr1_clean = _clean(row.get("address 1"))
        raw_street = _join_street(row.get("address 1"), row.get("address 2"))
        street_scrub_targets = [s for s in (raw_street, addr1_clean) if s]
        if street_scrub_targets:
            p_name = _scrub_leaked_street(p_name, street_scrub_targets) or p_name
            if p_first:
                p_first = _scrub_leaked_street(p_first, street_scrub_targets)
            if p_last:
                p_last = _scrub_leaked_street(p_last, street_scrub_targets)
        city = _scrub_leaked_street(row.get("city"), street_scrub_targets)
        state = _clean_state(row.get("state"))
        zip_code = _clean_zip(row.get("zip"))
        employer = _scrub_leaked_street(row.get("employer"), street_scrub_targets)
        occupation = _scrub_leaked_street(
            _clean(row.get("occupation")) or _clean(row.get("other occupation")),
            street_scrub_targets,
        )

        purpose_parts = [
            _clean(row.get("in kind description")),
            _clean(row.get("othertext")),
        ]
        purpose = " — ".join(p for p in purpose_parts if p) or None

        item_sig_payload = "|".join(
            [
                "C",
                tx_code,
                tx_date.isoformat() if tx_date else "",
                str(amount_cents),
                _norm(p_name),
                _norm(city),
                (state or ""),
                (zip_code or ""),
                _norm(raw_street),
                _norm(purpose),
                cmode,
                ctype,
            ]
        )
        sig_hash = hashlib.sha256(item_sig_payload.encode("utf-8")).hexdigest()[:16]
        occ_key = (schedule, sig_hash)
        bucket["item_occ"][occ_key] += 1
        agency_item_id = f"C-{sig_hash}-{bucket['item_occ'][occ_key]}"

        line = ReportedLineDTO(
            version_id=bucket["version_id"],
            source_system=KY_SOURCE_SYSTEM,
            agency_item_id=agency_item_id,
            schedule=schedule,
            tx_code=tx_code,
            tx_code_desc=tx_code_desc,
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction=direction,
            is_subitem=False,
            is_excluded_from_cover=is_excluded,
            participant_role=p_role,
            entity_kind=entity_kind,
            participant_name=p_name,
            participant_first_name=p_first,
            participant_last_name=p_last,
            reported_employer=employer,
            reported_occupation=occupation,
            city=city,
            state=state,
            zip_code=zip_code,
            raw_street_address=raw_street,
            purpose_description=purpose,
            tender_type=cmode or None,
            dataset_name="contributors",
            row_locator=f"contributors:{agency_item_id}",
        )
        line = line.model_copy(
            update={
                "row_fingerprint": compute_row_fingerprint(
                    schedule=line.schedule,
                    tx_code=line.tx_code,
                    tx_date=line.tx_date,
                    amount_cents=line.amount_cents,
                    direction=line.direction,
                    participant_name=line.participant_name,
                    city=line.city,
                    state=line.state,
                    zip_code=line.zip_code,
                    purpose_description=line.purpose_description,
                    tender_type=line.tender_type,
                    is_subitem=line.is_subitem,
                    is_excluded_from_cover=line.is_excluded_from_cover,
                )
            }
        )
        bucket["lines"].append(line)

        if tx_date:
            if bucket["max_tx_date"] is None or tx_date > bucket["max_tx_date"]:
                bucket["max_tx_date"] = tx_date
            if bucket["min_tx_date"] is None or tx_date < bucket["min_tx_date"]:
                bucket["min_tx_date"] = tx_date

        if not is_excluded and direction == "in":
            bucket["raised_cents"] += amount_cents
        elif tx_code == "LOAN" and amount_cents > 0:
            bucket["loans_cents"] += amount_cents
        elif tx_code == "DEBT_ASSUMPTION" and amount_cents > 0:
            bucket["debts_cents"] += amount_cents
        elif tx_code == "CONTRIB_INKIND":
            bucket["inkind_cents"] += amount_cents

    # 5. Process Expenditures (`Export`)
    for row in expend_rows:
        c_first = _clean(row.get("from candidate first name"))
        c_last = _clean(row.get("from candidate last name"))
        from_org = _clean(row.get("from organization name"))
        office = _clean(row.get("office sought"))

        if c_first or c_last:
            fid, cid = ensure_cand_committee(c_first, c_last, office, "", from_org)
        elif from_org:
            fid, cid = ensure_org_committee(from_org)
        else:
            continue

        tx_date = parse_ky_date(row.get("disbursement date"))
        if tx_date and (latest_tx_date is None or tx_date > latest_tx_date):
            latest_tx_date = tx_date

        ed = parse_ky_date(row.get("election date"))
        et = _clean(row.get("election type"))
        stmt = _clean(row.get("statement type")).upper()
        if ed is None and stmt in _ELECTION_RELATIVE_STMTS:
            ed = _infer_election_date_for_blank_org(tx_date, cycle_year, sorted_known_eds)

        slot_tag, report_family, rtype_id, p_start, p_end, rtype_desc = _statutory_window_and_family(
            statement_type=stmt,
            election_date=ed,
            election_type=et,
            tx_date=tx_date,
            cycle_year=cycle_year,
        )
        fyear = ed.year if ed else (tx_date.year if tx_date else cycle_year)
        bucket = get_or_create_bucket(
            agency_filer_id=fid,
            committee_ns_id=cid,
            slot_tag=slot_tag,
            report_family=report_family,
            agency_report_type_id=rtype_id,
            agency_report_type_desc=rtype_desc,
            period_start=p_start,
            period_end=p_end,
            filing_year=fyear,
        )

        amount_cents = parse_ky_cents(row.get("disbursement amount"))
        schedule, tx_code, tx_code_desc, direction, is_excluded = _classify_expenditure(
            row,
            is_ie_spender_with_disclosures=(cid in ie_committee_ns_ids),
        )

        payee_org = _clean(row.get("organization name"))
        p_first = _clean(row.get("recipient first name"))
        p_last = _clean(row.get("recipient last name"))
        if payee_org:
            p_name = payee_org
            entity_kind = "organization"
            pf, pl = None, None
        elif p_first or p_last:
            p_name = f"{p_first} {p_last}".strip()
            entity_kind = "individual"
            pf, pl = p_first or None, p_last or None
        else:
            p_name = "Unknown Payee"
            entity_kind = "unknown"
            pf, pl = None, None

        purpose = _clean(row.get("purpose")) or None
        occupation = _clean(row.get("occupation")) or None
        dcode = _clean(row.get("disbursement code")).upper() or None

        item_sig_payload = "|".join(
            [
                "E",
                tx_code,
                tx_date.isoformat() if tx_date else "",
                str(amount_cents),
                _norm(p_name),
                _norm(purpose),
                (dcode or ""),
            ]
        )
        sig_hash = hashlib.sha256(item_sig_payload.encode("utf-8")).hexdigest()[:16]
        occ_key = (schedule, sig_hash)
        bucket["item_occ"][occ_key] += 1
        agency_item_id = f"E-{sig_hash}-{bucket['item_occ'][occ_key]}"

        line = ReportedLineDTO(
            version_id=bucket["version_id"],
            source_system=KY_SOURCE_SYSTEM,
            agency_item_id=agency_item_id,
            schedule=schedule,
            tx_code=tx_code,
            tx_code_desc=tx_code_desc,
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction=direction,
            is_subitem=False,
            is_excluded_from_cover=is_excluded,
            participant_role="payee",
            entity_kind=entity_kind,
            participant_name=p_name,
            participant_first_name=pf,
            participant_last_name=pl,
            reported_occupation=occupation,
            purpose_description=purpose,
            tender_type=dcode,
            dataset_name="expenditures",
            row_locator=f"expenditures:{agency_item_id}",
        )
        line = line.model_copy(
            update={
                "row_fingerprint": compute_row_fingerprint(
                    schedule=line.schedule,
                    tx_code=line.tx_code,
                    tx_date=line.tx_date,
                    amount_cents=line.amount_cents,
                    direction=line.direction,
                    participant_name=line.participant_name,
                    purpose_description=line.purpose_description,
                    tender_type=line.tender_type,
                    is_subitem=line.is_subitem,
                    is_excluded_from_cover=line.is_excluded_from_cover,
                )
            }
        )
        bucket["lines"].append(line)

        if tx_date:
            if bucket["max_tx_date"] is None or tx_date > bucket["max_tx_date"]:
                bucket["max_tx_date"] = tx_date
            if bucket["min_tx_date"] is None or tx_date < bucket["min_tx_date"]:
                bucket["min_tx_date"] = tx_date

        if not is_excluded and direction == "out":
            bucket["spent_cents"] += amount_cents
        elif tx_code == "DEBT_ASSUMPTION" and amount_cents > 0:
            bucket["debts_cents"] += amount_cents

    # 6. Process Independent Expenditure Disclosures (`ExportIndependentExpenditures`)
    # First-class v_targeted_ies with explicit `targeted_candidate_name` & `is_supported`!
    for row in ie_rows:
        spender = _clean(row.get("name"))
        if not spender:
            continue
        fid, cid = ensure_ie_committee(spender)

        tx_date = parse_ky_date(row.get("date"))
        if tx_date and (latest_tx_date is None or tx_date > latest_tx_date):
            latest_tx_date = tx_date

        ed = parse_ky_date(row.get("election date"))
        ed_iso = ed.isoformat() if ed else f"{cycle_year}-IE"
        ed_lbl = ed.strftime("%m/%d/%Y") if ed else str(cycle_year)
        fyear = ed.year if ed else (tx_date.year if tx_date else cycle_year)

        bucket = get_or_create_bucket(
            agency_filer_id=fid,
            committee_ns_id=cid,
            slot_tag=f"{ed_iso}:KY_IE",
            report_family="ie_misc",
            agency_report_type_id="KY_IE",
            agency_report_type_desc=f"Independent Expenditure Disclosure ({ed_lbl} Election)",
            period_start=tx_date,
            period_end=tx_date,
            filing_year=fyear,
            is_ie_report=True,
        )

        payee = _clean(row.get("to whome made") or row.get("to whom made")) or "Unknown Payee"
        cand_target = _clean(row.get("candidate name")) or None
        support_raw = _clean(row.get("support / oppose"))
        is_supported = _parse_support_oppose(support_raw)
        office_measure = _clean(row.get("office / ballot measure"))
        amount_cents = parse_ky_cents(row.get("amount"))

        purpose_bits: list[str] = []
        if support_raw:
            purpose_bits.append(f"Independent Expenditure ({support_raw})")
        else:
            purpose_bits.append("Independent Expenditure")
        if office_measure:
            purpose_bits.append(office_measure)
        purpose = ": ".join(purpose_bits)

        item_sig_payload = "|".join(
            [
                "IE",
                tx_date.isoformat() if tx_date else "",
                str(amount_cents),
                _norm(payee),
                _norm(cand_target),
                str(is_supported),
                _norm(office_measure),
                ed_iso,
            ]
        )
        sig_hash = hashlib.sha256(item_sig_payload.encode("utf-8")).hexdigest()[:16]
        occ_key = ("ie_direct", sig_hash)
        bucket["item_occ"][occ_key] += 1
        agency_item_id = f"IE-{sig_hash}-{bucket['item_occ'][occ_key]}"

        line = ReportedLineDTO(
            version_id=bucket["version_id"],
            source_system=KY_SOURCE_SYSTEM,
            agency_item_id=agency_item_id,
            schedule="ie_direct",
            tx_code="IE_DIRECT",
            tx_code_desc="Independent Expenditure",
            tx_date=tx_date,
            amount_cents=amount_cents,
            direction="out",
            is_subitem=False,
            is_excluded_from_cover=False,
            participant_role="payee",
            entity_kind="organization",
            participant_name=payee,
            targeted_candidate_name=cand_target,
            is_supported=is_supported,
            purpose_description=purpose,
            tender_type="IE",
            dataset_name="independent_expenditures",
            row_locator=f"independent_expenditures:{agency_item_id}",
        )
        line = line.model_copy(
            update={
                "row_fingerprint": compute_row_fingerprint(
                    schedule=line.schedule,
                    tx_code=line.tx_code,
                    tx_date=line.tx_date,
                    amount_cents=line.amount_cents,
                    direction=line.direction,
                    participant_name=line.participant_name,
                    purpose_description=line.purpose_description,
                    tender_type=line.tender_type,
                    is_subitem=line.is_subitem,
                    is_excluded_from_cover=line.is_excluded_from_cover,
                )
            }
        )
        bucket["lines"].append(line)
        bucket["spent_cents"] += amount_cents

        if tx_date:
            if bucket["min_tx_date"] is None or tx_date < bucket["min_tx_date"]:
                bucket["min_tx_date"] = tx_date
            if bucket["max_tx_date"] is None or tx_date > bucket["max_tx_date"]:
                bucket["max_tx_date"] = tx_date
            if bucket["period_start"] is None or tx_date < bucket["period_start"]:
                bucket["period_start"] = tx_date
            if bucket["period_end"] is None or tx_date > bucket["period_end"]:
                bucket["period_end"] = tx_date

    # 7. Guarantee strictly disjoint periods per (committee_ns_id, report_family) -> unresolved == 0!
    _ensure_disjoint_committee_periods(buckets)

    # 8. Build canonical DTO lists deterministically
    logical_reports: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    all_lines: list[ReportedLineDTO] = []

    for bkey in sorted(buckets.keys()):
        b = buckets[bkey]
        if not b["lines"]:
            continue
        filed_d: date | None = b["max_tx_date"] or b["period_end"]
        filed_at: datetime | None = (
            datetime(filed_d.year, filed_d.month, filed_d.day, 17, 0, 0, tzinfo=KY_TZ).astimezone(
                timezone.utc
            )
            if filed_d is not None
            else None
        )
        lr = LogicalReportDTO(
            logical_report_id=b["logical_report_id"],
            source_system=KY_SOURCE_SYSTEM,
            committee_ns_id=b["committee_ns_id"],
            report_family=b["report_family"],
            agency_report_type_id=b["agency_report_type_id"],
            agency_report_type_desc=b["agency_report_type_desc"],
            is_fast_notice=False,
            filing_year=b["filing_year"],
            period_start=b["period_start"],
            period_end=b["period_end"],
        )
        excluded_scheds = sorted(
            {ln.schedule for ln in b["lines"] if ln.is_excluded_from_cover or ln.is_subitem}
        )
        rv = ReportVersionDTO(
            version_id=b["version_id"],
            logical_report_id=b["logical_report_id"],
            source_system=KY_SOURCE_SYSTEM,
            agency_filing_id=b["agency_filing_id"],
            agency_amendment_id="",
            previous_agency_filing_id=None,
            version_status="original",
            agency_filed_at=filed_at,
            tier="verified" if tier == "verified" else "fast",
            is_verified=(tier == "verified"),
            beginning_balance_cents=None,
            raised_cents=b["raised_cents"],
            spent_cents=b["spent_cents"],
            cash_on_hand_cents=None,
            loans_cents=b["loans_cents"],
            debts_cents=b["debts_cents"],
            inkind_cents=b["inkind_cents"],
            unitemized_raised_cents=0,
            unitemized_spent_cents=0,
            official_url=official_filing_url(b["agency_filing_id"], is_misc=b["is_ie_report"]),
            dataset_name="independent_expenditures" if b["is_ie_report"] else "contributors",
            row_locator=f"slot:{b['agency_filing_id']}",
            excluded_schedules=excluded_scheds,
        )
        logical_reports.append(lr)
        versions.append(rv)
        all_lines.extend(b["lines"])

    ordered_committees = [committees[cid] for cid in sorted(committees.keys())]
    source_through = (
        datetime(
            latest_tx_date.year,
            latest_tx_date.month,
            latest_tx_date.day,
            23,
            59,
            59,
            tzinfo=KY_TZ,
        ).astimezone(timezone.utc)
        if latest_tx_date is not None
        else None
    )
    return ordered_committees, logical_reports, versions, all_lines, source_through


def _load_and_dedup_ky_files(
    file_paths: dict[str, Path],
    *,
    cycle_year: int,
) -> tuple[
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
    list[dict[str, str]],
]:
    org_file_rows: list[list[dict[str, str]]] = []
    cand_file_rows: list[list[dict[str, str]]] = []
    contrib_file_rows: list[list[dict[str, str]]] = []
    expend_file_rows: list[list[dict[str, str]]] = []
    ie_file_rows: list[list[dict[str, str]]] = []

    for role, path in sorted(file_paths.items()):
        if not path.exists():
            continue
        kind = resolve_ky_schema_kind(role)
        if kind == "organizations":
            org_file_rows.append(_read_csv_dict_rows(path))
        elif kind == "candidates":
            cand_file_rows.append(_read_csv_dict_rows(path))
        elif kind == "contributors":
            rows = _read_csv_dict_rows(path)
            if role == "contributors_org":
                # Filter calendar org export strictly to blank Election Date or cycle_year elections
                rows = [
                    r
                    for r in rows
                    if not _clean(r.get("election date"))
                    or (
                        (ed := parse_ky_date(r.get("election date"))) is not None
                        and ed.year == cycle_year
                    )
                ]
            contrib_file_rows.append(rows)
        elif kind == "expenditures":
            rows = _read_csv_dict_rows(path)
            if role == "expenditures_cal":
                # Keep blank-Election-Date PAC/org disbursements + cycle_year election disbursements only
                rows = [
                    r
                    for r in rows
                    if not _clean(r.get("election date"))
                    or (
                        (ed := parse_ky_date(r.get("election date"))) is not None
                        and ed.year == cycle_year
                    )
                ]
            expend_file_rows.append(rows)
        elif kind == "independent_expenditures":
            ie_file_rows.append(_read_csv_dict_rows(path))

    org_rows = [r for grp in org_file_rows for r in grp]
    cand_rows = [r for grp in cand_file_rows for r in grp]

    contrib_dedup_cols = (
        "to organization",
        "from organization name",
        "contributor last name",
        "contributor first name",
        "recipient last name",
        "recipient first name",
        "office sought",
        "location",
        "election date",
        "election type",
        "othertext",
        "address 1",
        "address 2",
        "city",
        "state",
        "zip",
        "amount",
        "contribution type",
        "contribution mode",
        "in kind description",
        "receipt date",
        "statement type",
    )
    expend_dedup_cols = (
        "recipient last name",
        "recipient first name",
        "organization name",
        "purpose",
        "occupation",
        "disbursement code",
        "disbursement amount",
        "disbursement date",
        "from candidate first name",
        "from candidate last name",
        "from organization name",
        "statement type",
        "office sought",
        "election date",
        "election type",
        "is independent expenditure",
    )
    ie_dedup_cols = (
        "to whome made",
        "name",
        "date",
        "candidate name",
        "support / oppose",
        "office / ballot measure",
        "election date",
        "amount",
    )

    contrib_rows = _dedup_rows_across_files(contrib_file_rows, contrib_dedup_cols)
    expend_rows = _dedup_rows_across_files(expend_file_rows, expend_dedup_cols)
    ie_rows = _dedup_rows_across_files(ie_file_rows, ie_dedup_cols)

    return org_rows, cand_rows, contrib_rows, expend_rows, ie_rows


def parse_ky_kref_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Parse validated Kentucky KREF CSV files into one canonical full-cycle ParsedBatch."""
    org_rows, cand_rows, contrib_rows, expend_rows, ie_rows = _load_and_dedup_ky_files(
        file_paths, cycle_year=cycle_year
    )
    committees, logical_reports, versions, lines, source_through = _assemble_ky_records(
        org_rows=org_rows,
        cand_rows=cand_rows,
        contrib_rows=contrib_rows,
        expend_rows=expend_rows,
        ie_rows=ie_rows,
        cycle_year=cycle_year,
        tier="verified",
    )
    return ParsedBatch(
        source_system=KY_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=source_through,
        committees=committees,
        logical_reports=logical_reports,
        versions=versions,
        lines=lines,
    )


def iter_ky_kref_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 500,
) -> Iterator[ParsedBatch]:
    """Stream full-cycle Kentucky KREF ParsedBatch chunks for zero-cap Neon PostgreSQL COPY ingestion."""
    full = parse_ky_kref_bulk_files(
        file_paths,
        batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        cycle_year=cycle_year,
    )
    if not full.versions:
        yield full
        return

    comm_by_id = {c.committee_ns_id: c for c in full.committees}
    lr_by_id = {lr.logical_report_id: lr for lr in full.logical_reports}
    lines_by_vid: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    for ln in full.lines:
        lines_by_vid[ln.version_id].append(ln)

    step = max(1, chunk_size)
    emitted_comms: set[str] = set()
    for start in range(0, len(full.versions), step):
        v_slice = full.versions[start : start + step]
        lr_slice = [lr_by_id[v.logical_report_id] for v in v_slice if v.logical_report_id in lr_by_id]
        c_slice: list[CommitteeDTO] = []
        for lr in lr_slice:
            if lr.committee_ns_id not in emitted_comms and lr.committee_ns_id in comm_by_id:
                emitted_comms.add(lr.committee_ns_id)
                c_slice.append(comm_by_id[lr.committee_ns_id])
        line_slice: list[ReportedLineDTO] = []
        for v in v_slice:
            line_slice.extend(lines_by_vid.get(v.version_id, []))

        yield ParsedBatch(
            source_system=KY_SOURCE_SYSTEM,
            batch_id=batch_id,
            parser_version=parser_version,
            mapping_version=mapping_version,
            source_data_through_at=full.source_data_through_at,
            committees=c_slice,
            logical_reports=lr_slice,
            versions=v_slice,
            lines=line_slice,
        )


def parse_ky_recent_stubs_and_bundles(
    rows_by_role: dict[str, list[dict[str, str]]],
    *,
    cycle_year: int = 2026,
) -> tuple[list[RecentFilingStub], dict[str, ParsedReportBundle]]:
    """Build Fast Tier RecentFilingStubs and matching cached ParsedReportBundles from recent KREF CSVs."""
    norm_contribs = [
        {(k or "").strip().lower(): (v or "") for k, v in r.items() if k is not None}
        for r in rows_by_role.get("contributors", [])
    ]
    norm_expends = [
        {(k or "").strip().lower(): (v or "") for k, v in r.items() if k is not None}
        for r in rows_by_role.get("expenditures", [])
    ]
    norm_ies = [
        {(k or "").strip().lower(): (v or "") for k, v in r.items() if k is not None}
        for r in rows_by_role.get("independent_expenditures", [])
    ]

    committees, logical_reports, versions, lines, _ = _assemble_ky_records(
        org_rows=[],
        cand_rows=[],
        contrib_rows=norm_contribs,
        expend_rows=norm_expends,
        ie_rows=norm_ies,
        cycle_year=cycle_year,
        tier="fast",
    )

    comm_by_id = {c.committee_ns_id: c for c in committees}
    lr_by_id = {lr.logical_report_id: lr for lr in logical_reports}
    lines_by_vid: dict[str, list[ReportedLineDTO]] = defaultdict(list)
    for ln in lines:
        lines_by_vid[ln.version_id].append(ln)

    stubs: list[RecentFilingStub] = []
    bundles: dict[str, ParsedReportBundle] = {}

    for v in versions:
        lr = lr_by_id[v.logical_report_id]
        c = comm_by_id[lr.committee_ns_id]
        v_lines = lines_by_vid.get(v.version_id, [])
        stubs.append(
            RecentFilingStub(
                source_system=KY_SOURCE_SYSTEM,
                agency_filing_id=v.agency_filing_id,
                agency_amendment_id=v.agency_amendment_id,
                agency_filer_id=c.agency_filer_id,
                committee_ns_id=c.committee_ns_id,
                committee_name=c.name,
                agency_report_type_id=lr.agency_report_type_id,
                agency_report_type_desc=lr.agency_report_type_desc,
                report_family=lr.report_family,
                is_fast_notice=lr.is_fast_notice,
                filing_year=lr.filing_year,
                period_start=lr.period_start,
                period_end=lr.period_end,
                agency_filed_at=v.agency_filed_at,
                is_amendment=False,
                raised_cents=v.raised_cents,
                spent_cents=v.spent_cents,
                official_url=v.official_url,
            )
        )
        bundles[v.agency_filing_id] = ParsedReportBundle(
            committee=c,
            logical_report=lr,
            version=v,
            lines=v_lines,
        )

    stubs.sort(
        key=lambda s: (
            s.agency_filed_at or datetime(1970, 1, 1, tzinfo=timezone.utc),
            s.raised_cents + s.spent_cents,
            s.agency_filing_id,
        ),
        reverse=True,
    )
    return stubs, bundles

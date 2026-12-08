"""Canonical streaming parser converting Pennsylvania DOS campaign finance files into ODP DTOs."""

from __future__ import annotations

import csv
import hashlib
import html as _html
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
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.pa_dos.schemas import open_pa_text_file

PA_SOURCE_SYSTEM = "pa_dos"

PA_OFFICIAL_FILER_URL = "https://www.campaignfinanceonline.pa.gov/pages/CFAnnualTotals.aspx"
PA_OFFICIAL_DATA_URL = (
    "https://www.pa.gov/agencies/dos/resources/voting-and-elections-resources/campaign-finance-data"
)

PA_INKIND_SECTIONS = frozenset({"IIF", "IIG"})
_PA_BUCKET_THRESHOLD_BYTES = 15 * 1024 * 1024

_NON_INDIVIDUAL_PATTERN = re.compile(
    r"\b(LLC|L\.L\.C\.|INC|CORP|CORPORATION|PAC|COMMITTEE|ASSOCIATION|ASSOC|"
    r"UNION|PARTY|DEMOCRATS|REPUBLICANS|FUND|COALITION|COUNCIL|FEDERATION|"
    r"LOCAL\s+\d+|STRATEGIES|CONSULTING|PARTNERS|SERVICES|GROUP|MEDIA|PRINTING|"
    r"BANK|ACTBLUE|WINRED|STRIPE|PAYPAL|GOOGLE|META|FACEBOOK|AMAZON|USPS|UNITEMIZED)\b",
    re.IGNORECASE,
)


def parse_pa_cents(raw: Any) -> int:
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


def parse_pa_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s or s == "0":
        return None
    if len(s) == 8 and s.isdigit():
        try:
            return datetime.strptime(s, "%Y%m%d").date()
        except ValueError:
            return None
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


def parse_pa_datetime_utc(raw: Any) -> datetime | None:
    d = parse_pa_date(raw)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def clean_str(raw: Any) -> str | None:
    if raw is None:
        return None
    s = _html.unescape(str(raw))
    s = " ".join(s.split()).strip()
    return s if s else None


def normalize_state(raw: Any) -> str | None:
    s = clean_str(raw)
    if not s:
        return None
    u = s.upper()
    return u[:2] if len(u) >= 2 else u


def join_street_address(*parts: Any) -> str | None:
    cleaned = [c for p in parts if (c := clean_str(p))]
    return ", ".join(cleaned) if cleaned else None


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"{PA_OFFICIAL_FILER_URL}?Filer={clean_id}" if clean_id else PA_OFFICIAL_DATA_URL


def official_filing_url(agency_filing_id: str) -> str:
    return PA_OFFICIAL_DATA_URL


def map_pa_committee_type(filer_type: str | None, office: str | None) -> str:
    ft = (filer_type or "").strip()
    if ft == "1":
        return "candidate"
    if ft == "2":
        return "candidate" if clean_str(office) else "pac"
    if ft == "3":
        return "other"
    return "pac"


def _infer_entity_kind(
    name: str,
    *,
    section: str = "",
) -> Literal["individual", "committee", "organization", "unknown"]:
    sec = section.upper()
    if sec in ("IA", "IC"):
        return "committee"
    if _NON_INDIVIDUAL_PATTERN.search(name):
        if any(tok in name.upper() for tok in ("PAC", "COMMITTEE", "FUND", "PARTY")):
            return "committee"
        return "organization"
    # PA contributor names for individuals typically contain two+ words without corporate suffixes
    if sec in ("IB", "ID", "IIF", "IIG") and " " in name:
        return "individual"
    return "unknown"


def _cycle_metadata(cycle: str, eyear: int) -> tuple[str, str, date | None, date | None]:
    """
    Map PA DOS CYCLE code (1-9) to (report_family, description, period_start, period_end).
    Special election cycles (8, 9) leave periods open (None, None) to prevent false period collisions.
    """
    c = (cycle or "").strip()
    if c == "1":
        return (
            "pre_primary",
            "Cycle 1: 6th Tuesday Pre-Primary",
            date(eyear, 1, 1),
            date(eyear, 3, 30),
        )
    if c == "2":
        return (
            "pre_primary",
            "Cycle 2: 2nd Friday Pre-Primary",
            date(eyear, 3, 31),
            date(eyear, 5, 4),
        )
    if c == "3":
        return (
            "post_election",
            "Cycle 3: 30-Day Post-Primary",
            date(eyear, 5, 5),
            date(eyear, 6, 8),
        )
    if c == "4":
        return (
            "pre_election",
            "Cycle 4: 6th Tuesday Pre-General",
            date(eyear, 6, 9),
            date(eyear, 9, 14),
        )
    if c == "5":
        return (
            "pre_election",
            "Cycle 5: 2nd Friday Pre-General",
            date(eyear, 9, 15),
            date(eyear, 10, 19),
        )
    if c == "6":
        return (
            "post_election",
            "Cycle 6: 30-Day Post-General",
            date(eyear, 10, 20),
            date(eyear, 11, 23),
        )
    if c == "7":
        return (
            "year_end",
            "Cycle 7: Annual Report",
            date(eyear, 11, 24),
            date(eyear, 12, 31),
        )
    if c == "8":
        return ("special_election", "Cycle 8: Special Election Report", None, None)
    if c == "9":
        return ("special_election", "Cycle 9: Special Election Report", None, None)
    return ("periodic", f"Cycle {c or 'Unknown'} Report", None, None)


def _normalize_row_dict(row: dict[str, Any]) -> dict[str, str]:
    return {
        (k or "").lstrip("\ufeff").strip(): (v if v is not None else "")
        for k, v in row.items()
    }


def _build_pa_committee(filer_id: str, rows: list[dict[str, str]]) -> CommitteeDTO:
    # Prefer the latest SubmittedDate row for committee metadata
    ordered = sorted(
        rows,
        key=lambda r: (
            clean_str(r.get("SubmittedDate")) or "",
            int(clean_str(r.get("CampaignfinanceID")) or "0")
            if (clean_str(r.get("CampaignfinanceID")) or "").isdigit()
            else 0,
        ),
    )
    latest = ordered[-1]
    is_terminated = any((clean_str(r.get("TERMINATE")) or "N").upper() == "Y" for r in rows)

    name = clean_str(latest.get("FILERNAME")) or f"PA Filer {filer_id}"
    ftype = clean_str(latest.get("FILERTYPE"))
    office = clean_str(latest.get("OFFICE"))
    cand_first = None
    cand_last = None
    if ftype == "1" and "," in name:
        parts = [p.strip() for p in name.split(",", 1)]
        cand_last = parts[0] or None
        cand_first = parts[1].split()[0] if parts[1] else None

    # CRITICAL PRIVACY: ADDRESS1/ADDRESS2 -> raw_street_address ONLY; PHONE is ignored!
    raw_street = join_street_address(latest.get("ADDRESS1"), latest.get("ADDRESS2"))
    return CommitteeDTO(
        committee_ns_id=f"{PA_SOURCE_SYSTEM}:committee:{filer_id}",
        source_system=PA_SOURCE_SYSTEM,
        agency_filer_id=filer_id,
        name=name,
        candidate_first_name=cand_first,
        candidate_last_name=cand_last,
        account_type_code=ftype,
        committee_type=map_pa_committee_type(ftype, office),
        office_sought=office,
        district_name=clean_str(latest.get("DISTRICT")) or clean_str(latest.get("COUNTY")),
        party=clean_str(latest.get("PARTY")),
        city=clean_str(latest.get("CITY")),
        state=normalize_state(latest.get("STATE")),
        zip_code=(clean_str(latest.get("ZIPCODE")) or "")[:10] or None,
        raw_street_address=raw_street,
        is_active=not is_terminated,
        official_url=official_committee_url(filer_id),
    )


def _unroll_contrib_row(
    row: dict[str, str],
    version_id: str,
    cfid: str,
    row_idx: int,
) -> list[ReportedLineDTO]:
    """
    Unroll up to 3 contribution date/amount slots (CONTDATE1-3 / CONTAMT1-3) per row.

    Privacy isolation:
      - Contributor ADDRESS1/ADDRESS2 AND employer EADDRESS1/EADDRESS2 -> raw_street_address ONLY.
      - Employer ECITY/ESTATE/EZIPCODE MUST NEVER overwrite contributor city/state/zip_code.
    """
    sec = (clean_str(row.get("Section")) or "").upper()
    is_inkind = sec in PA_INKIND_SECTIONS
    schedule = "inkind" if is_inkind else "receipts"
    tx_code = f"PA_{sec}" if sec else "PA_CONTRIB"
    tx_desc = {
        "IA": "Schedule I Part A Contribution ($0.01-$250 PAC)",
        "IB": "Schedule I Part B Contribution ($50.01-$250)",
        "IC": "Schedule I Part C Contribution (Over $250 PAC)",
        "ID": "Schedule I Part D Contribution (Over $250)",
        "IIF": "Schedule II Part F In-Kind ($50.01-$250)",
        "IIG": "Schedule II Part G In-Kind (Over $250)",
    }.get(sec, f"PA Contribution ({sec or 'Schedule I'})")

    contributor = clean_str(row.get("CONTRIBUTOR")) or "Unknown Contributor"
    ekind = _infer_entity_kind(contributor, section=sec)
    occ = clean_str(row.get("OCCUPATION"))
    emp_name = clean_str(row.get("ENAME"))
    if emp_name and emp_name.lower() in ("none", "n/a"):
        emp_name = None

    # Contributor city/state/zip ONLY — never ECITY/ESTATE/EZIPCODE!
    city = clean_str(row.get("CITY"))
    state = normalize_state(row.get("STATE"))
    zip_code = (clean_str(row.get("ZIPCODE")) or "")[:10] or None

    # Isolate BOTH contributor street address and employer street address in raw_street_address
    contrib_street = join_street_address(row.get("ADDRESS1"), row.get("ADDRESS2"))
    emp_street = join_street_address(row.get("EADDRESS1"), row.get("EADDRESS2"))
    if contrib_street and emp_street:
        raw_street = f"{contrib_street} | Emp: {emp_street}"
    else:
        raw_street = contrib_street or emp_street

    purpose = clean_str(row.get("CONTDESC"))

    lines: list[ReportedLineDTO] = []
    for slot in (1, 2, 3):
        raw_amt = row.get(f"CONTAMT{slot}", "")
        raw_date = (row.get(f"CONTDATE{slot}", "") or "").strip()
        amt_cents = parse_pa_cents(raw_amt)
        # Skip empty slots where amt == 0 and date is blank or "0"
        if amt_cents == 0 and (not raw_date or raw_date == "0"):
            continue
        tx_date = parse_pa_date(raw_date)
        lines.append(
            ReportedLineDTO(
                version_id=version_id,
                source_system=PA_SOURCE_SYSTEM,
                agency_item_id=f"pa:c:{cfid}:{row_idx}:s{slot}",
                schedule=schedule,
                tx_code=tx_code,
                tx_code_desc=tx_desc,
                tx_date=tx_date,
                amount_cents=amt_cents,
                direction="in",
                is_subitem=False,
                is_excluded_from_cover=is_inkind,
                participant_role="contributor",
                entity_kind=ekind,
                participant_name=contributor,
                reported_employer=emp_name,
                reported_occupation=occ,
                city=city,
                state=state,
                zip_code=zip_code,
                raw_street_address=raw_street,
                purpose_description=purpose,
                dataset_name="contrib",
                row_locator=f"contrib:{cfid}:{row_idx}:s{slot}",
            )
        )
    return lines


def _build_expense_line(
    row: dict[str, str], version_id: str, cfid: str, row_idx: int
) -> ReportedLineDTO:
    name = clean_str(row.get("EXPNAME")) or "Unknown Payee"
    raw_street = join_street_address(row.get("ADDRESS1"), row.get("ADDRESS2"))
    return ReportedLineDTO(
        version_id=version_id,
        source_system=PA_SOURCE_SYSTEM,
        agency_item_id=f"pa:e:{cfid}:{row_idx}",
        schedule="expenditures",
        tx_code="PA_EXPENSE",
        tx_code_desc="Campaign Expenditure",
        tx_date=parse_pa_date(row.get("EXPDATE")),
        amount_cents=parse_pa_cents(row.get("EXPAMT")),
        direction="out",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="payee",
        entity_kind=_infer_entity_kind(name),
        participant_name=name,
        city=clean_str(row.get("CITY")),
        state=normalize_state(row.get("STATE")),
        zip_code=(clean_str(row.get("ZIPCODE")) or "")[:10] or None,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("EXPDESC")),
        dataset_name="expense",
        row_locator=f"expense:{cfid}:{row_idx}",
    )


def _build_receipt_line(
    row: dict[str, str], version_id: str, cfid: str, row_idx: int
) -> ReportedLineDTO:
    name = clean_str(row.get("RECNAME")) or "Other Receipt"
    raw_street = join_street_address(row.get("ADDRESS1"), row.get("ADDRESS2"))
    return ReportedLineDTO(
        version_id=version_id,
        source_system=PA_SOURCE_SYSTEM,
        agency_item_id=f"pa:r:{cfid}:{row_idx}",
        schedule="receipts_other",
        tx_code="PA_RECEIPT",
        tx_code_desc="Other Receipt (Interest/Refund)",
        tx_date=parse_pa_date(row.get("RECDATE")),
        amount_cents=parse_pa_cents(row.get("RECAMT")),
        direction="in",
        is_subitem=False,
        is_excluded_from_cover=False,
        participant_role="contributor",
        entity_kind=_infer_entity_kind(name),
        participant_name=name,
        city=clean_str(row.get("CITY")),
        state=normalize_state(row.get("STATE")),
        zip_code=(clean_str(row.get("ZIPCODE")) or "")[:10] or None,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("RECDESC")),
        dataset_name="receipt",
        row_locator=f"receipt:{cfid}:{row_idx}",
    )


def _build_debt_line(
    row: dict[str, str], version_id: str, cfid: str, row_idx: int
) -> ReportedLineDTO:
    name = clean_str(row.get("DBTNAME")) or "Unknown Creditor"
    raw_street = join_street_address(row.get("ADDRESS1"), row.get("ADDRESS2"))
    return ReportedLineDTO(
        version_id=version_id,
        source_system=PA_SOURCE_SYSTEM,
        agency_item_id=f"pa:d:{cfid}:{row_idx}",
        schedule="debts",
        tx_code="PA_DEBT",
        tx_code_desc="Unpaid Debt / Obligation",
        tx_date=parse_pa_date(row.get("DBTDATE")),
        amount_cents=parse_pa_cents(row.get("DBTAMT")),
        direction="info",
        is_subitem=False,
        is_excluded_from_cover=True,
        participant_role="payee",
        entity_kind=_infer_entity_kind(name),
        participant_name=name,
        city=clean_str(row.get("CITY")),
        state=normalize_state(row.get("STATE")),
        zip_code=(clean_str(row.get("ZIPCODE")) or "")[:10] or None,
        raw_street_address=raw_street,
        purpose_description=clean_str(row.get("DBTDESC")),
        dataset_name="debt",
        row_locator=f"debt:{cfid}:{row_idx}",
    )


def _load_grouped_side_table(
    file_path: Path | None,
) -> dict[str, list[tuple[int, dict[str, str]]]]:
    grouped: dict[str, list[tuple[int, dict[str, str]]]] = defaultdict(list)
    if file_path is None or not file_path.exists():
        return grouped
    with open_pa_text_file(file_path) as fh:
        reader = csv.DictReader(fh)
        for idx, raw in enumerate(reader, start=1):
            row = _normalize_row_dict(raw)
            cfid = clean_str(row.get("CampaignFinanceID")) or clean_str(row.get("CampaignfinanceID"))
            if cfid:
                grouped[cfid].append((idx, row))
    return grouped


def iter_pa_dos_parsed_batches(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
    chunk_size: int = 400,
    num_buckets: int = 16,
) -> Iterator[ParsedBatch]:
    """
    Low-memory streaming generator over PA DOS bulk files (`filer`, `contrib`, `expense`, `debt`, `receipt`).

    Hash-buckets `contrib_*.txt` and report chains by FILERID (falling back to CampaignFinanceID for
    unmatched orphans) when > 15 MB so peak memory stays bounded while keeping each
    (FILERID, EYEAR, CYCLE) amendment chain together in chronological order.
    """
    filer_path = file_paths.get("filer")
    contrib_path = file_paths.get("contrib")
    expense_by_cfid = _load_grouped_side_table(file_paths.get("expense"))
    debt_by_cfid = _load_grouped_side_table(file_paths.get("debt"))
    receipt_by_cfid = _load_grouped_side_table(file_paths.get("receipt"))

    filer_rows_by_cfid: dict[str, dict[str, str]] = {}
    filer_rows_by_filer: dict[str, list[dict[str, str]]] = defaultdict(list)

    if filer_path and filer_path.exists():
        with open_pa_text_file(filer_path) as fh:
            for raw in csv.DictReader(fh):
                row = _normalize_row_dict(raw)
                cfid = clean_str(row.get("CampaignfinanceID")) or clean_str(
                    row.get("CampaignFinanceID")
                )
                fid = clean_str(row.get("FILERID"))
                if not cfid or not fid:
                    continue
                filer_rows_by_cfid[cfid] = row
                filer_rows_by_filer[fid].append(row)

    # Collect orphan CampaignFinanceIDs from side tables first
    for side_map in (expense_by_cfid, debt_by_cfid, receipt_by_cfid):
        for cfid, items in side_map.items():
            if cfid not in filer_rows_by_cfid and items:
                sample = items[0][1]
                fid = clean_str(sample.get("FILERID")) or clean_str(sample.get("FilerID")) or cfid
                stub_row = {
                    "CampaignfinanceID": cfid,
                    "FILERID": fid,
                    "EYEAR": clean_str(sample.get("EYEAR")) or str(cycle_year),
                    "SubmittedDate": clean_str(sample.get("SubmittedDate")) or "",
                    "CYCLE": clean_str(sample.get("CYCLE")) or "7",
                    "AMMEND": "N",
                    "TERMINATE": "N",
                    "FILERTYPE": "2",
                    "FILERNAME": f"PA Filer {fid}",
                    "BEGINNING": "",
                    "MONETARY": "0.00",
                    "INKIND": "0.00",
                }
                filer_rows_by_cfid[cfid] = stub_row
                filer_rows_by_filer[fid].append(stub_row)

    # Scan contrib once to either bucket to disk (large) or group in memory (small)
    contrib_small_by_cfid: dict[str, list[tuple[int, dict[str, str]]]] = defaultdict(list)
    use_buckets = bool(
        contrib_path
        and contrib_path.exists()
        and contrib_path.stat().st_size > _PA_BUCKET_THRESHOLD_BYTES
    )
    bucket_paths: list[Path] = []
    tmpdir_ctx: tempfile.TemporaryDirectory[str] | None = None

    try:
        if contrib_path and contrib_path.exists():
            if use_buckets:
                tmpdir_ctx = tempfile.TemporaryDirectory(prefix="odp_pa_buckets_")
                tmp_path = Path(tmpdir_ctx.name)
                bucket_paths = [tmp_path / f"contrib_bucket_{i:02d}.csv" for i in range(num_buckets)]
                with open_pa_text_file(contrib_path) as src_fh:
                    src_reader = csv.reader(src_fh)
                    raw_header = next(src_reader, None)
                    if raw_header:
                        header = [c.lstrip("\ufeff").strip() for c in raw_header]
                        cfid_idx = header.index("CampaignFinanceID")
                        fid_idx = (
                            header.index("FilerID")
                            if "FilerID" in header
                            else header.index("FILERID")
                        )
                        ey_idx = header.index("EYEAR")
                        sub_idx = header.index("SubmittedDate")
                        cyc_idx = header.index("CYCLE")
                        handles = [bp.open("w", encoding="utf-8", newline="") for bp in bucket_paths]
                        writers = [csv.writer(h) for h in handles]
                        try:
                            for w in writers:
                                w.writerow(["_ROW_IDX", *header])
                            for row_idx, raw_row in enumerate(src_reader, start=1):
                                if not raw_row or len(raw_row) <= cfid_idx:
                                    continue
                                cfid = raw_row[cfid_idx].strip()
                                if not cfid:
                                    continue
                                if cfid not in filer_rows_by_cfid:
                                    fid = (
                                        raw_row[fid_idx].strip()
                                        if len(raw_row) > fid_idx and raw_row[fid_idx].strip()
                                        else cfid
                                    )
                                    stub_row = {
                                        "CampaignfinanceID": cfid,
                                        "FILERID": fid,
                                        "EYEAR": (
                                            raw_row[ey_idx].strip()
                                            if len(raw_row) > ey_idx and raw_row[ey_idx].strip()
                                            else str(cycle_year)
                                        ),
                                        "SubmittedDate": (
                                            raw_row[sub_idx].strip()
                                            if len(raw_row) > sub_idx
                                            else ""
                                        ),
                                        "CYCLE": (
                                            raw_row[cyc_idx].strip()
                                            if len(raw_row) > cyc_idx and raw_row[cyc_idx].strip()
                                            else "7"
                                        ),
                                        "AMMEND": "N",
                                        "TERMINATE": "N",
                                        "FILERTYPE": "2",
                                        "FILERNAME": f"PA Filer {fid}",
                                        "BEGINNING": "",
                                        "MONETARY": "0.00",
                                        "INKIND": "0.00",
                                    }
                                    filer_rows_by_cfid[cfid] = stub_row
                                    filer_rows_by_filer[fid].append(stub_row)
                                fid_key = clean_str(filer_rows_by_cfid[cfid].get("FILERID")) or cfid
                                b_idx = (
                                    int(hashlib.md5(fid_key.encode("utf-8")).hexdigest()[:8], 16)
                                    % num_buckets
                                )
                                writers[b_idx].writerow([str(row_idx), *raw_row])
                        finally:
                            for h in handles:
                                h.close()
            else:
                with open_pa_text_file(contrib_path) as fh:
                    for row_idx, raw in enumerate(csv.DictReader(fh), start=1):
                        row = _normalize_row_dict(raw)
                        cfid = clean_str(row.get("CampaignFinanceID"))
                        if not cfid:
                            continue
                        if cfid not in filer_rows_by_cfid:
                            fid = clean_str(row.get("FilerID")) or cfid
                            stub_row = {
                                "CampaignfinanceID": cfid,
                                "FILERID": fid,
                                "EYEAR": clean_str(row.get("EYEAR")) or str(cycle_year),
                                "SubmittedDate": clean_str(row.get("SubmittedDate")) or "",
                                "CYCLE": clean_str(row.get("CYCLE")) or "7",
                                "AMMEND": "N",
                                "TERMINATE": "N",
                                "FILERTYPE": "2",
                                "FILERNAME": f"PA Filer {fid}",
                                "BEGINNING": "",
                                "MONETARY": "0.00",
                                "INKIND": "0.00",
                            }
                            filer_rows_by_cfid[cfid] = stub_row
                            filer_rows_by_filer[fid].append(stub_row)
                        contrib_small_by_cfid[cfid].append((row_idx, row))

        # Precompute amendment chains per (FILERID, EYEAR, CYCLE)
        # For regular Cycles 1-7: chain all versions sharing (FILERID, EYEAR, CYCLE)
        # For special election Cycles 8-9: each filing is distinct unless AMMEND='Y' cleanly pairs
        lineage_info: dict[str, tuple[str, str | None, str]] = {}
        period_groups: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
        for cfid, frow in filer_rows_by_cfid.items():
            fid = clean_str(frow.get("FILERID")) or ""
            ey = clean_str(frow.get("EYEAR")) or str(cycle_year)
            cyc = clean_str(frow.get("CYCLE")) or ""
            period_groups[(fid, ey, cyc)].append(frow)

        def _filer_bucket(fid_key: str) -> int:
            return int(hashlib.md5(fid_key.encode("utf-8")).hexdigest()[:8], 16) % num_buckets

        ordered_chains: list[tuple[str, list[str]]] = []
        for (fid, ey, cyc) in sorted(period_groups.keys()):
            grp = period_groups[(fid, ey, cyc)]
            ordered = sorted(
                grp,
                key=lambda r: (
                    clean_str(r.get("SubmittedDate")) or "",
                    1 if (clean_str(r.get("AMMEND")) or "N").upper() == "Y" else 0,
                    int(clean_str(r.get("CampaignfinanceID")) or "0")
                    if (clean_str(r.get("CampaignfinanceID")) or "").isdigit()
                    else 0,
                ),
            )
            ordered_cfids: list[str] = []
            if cyc in ("8", "9"):
                # Special elections: do not chain distinct special-election reports into one logical_report
                for r in ordered:
                    cfid = clean_str(r.get("CampaignfinanceID")) or ""
                    is_amm = (clean_str(r.get("AMMEND")) or "N").upper() == "Y"
                    lr_id = f"{PA_SOURCE_SYSTEM}:logical:{fid}:{ey}:{cyc}:{cfid}"
                    v_status = "full_replacement" if is_amm else "original"
                    lineage_info[cfid] = (lr_id, None, v_status)
                    ordered_cfids.append(cfid)
            else:
                lr_id = f"{PA_SOURCE_SYSTEM}:logical:{fid}:{ey}:{cyc}"
                prev_cfid: str | None = None
                for idx_pos, r in enumerate(ordered):
                    cfid = clean_str(r.get("CampaignfinanceID")) or ""
                    is_amm = (clean_str(r.get("AMMEND")) or "N").upper() == "Y"
                    if idx_pos == 0:
                        v_status = "full_replacement" if is_amm else "original"
                        lineage_info[cfid] = (lr_id, None, v_status)
                    else:
                        lineage_info[cfid] = (lr_id, prev_cfid, "full_replacement")
                    prev_cfid = cfid
                    ordered_cfids.append(cfid)
            if ordered_cfids:
                ordered_chains.append((fid or ordered_cfids[0], ordered_cfids))

        committees_by_fid: dict[str, CommitteeDTO] = {
            fid: _build_pa_committee(fid, frows) for fid, frows in filer_rows_by_filer.items()
        }
        emitted_committees: set[str] = set()

        chains_by_bucket: dict[int, list[list[str]]] = defaultdict(list)
        if use_buckets:
            for fid_key, chain_cfids in ordered_chains:
                chains_by_bucket[_filer_bucket(fid_key)].append(chain_cfids)
        else:
            chains_by_bucket[0] = [chain_cfids for _, chain_cfids in ordered_chains]

        bucket_iter = range(num_buckets) if use_buckets else [0]
        for b_idx in bucket_iter:
            contrib_bucket_map: dict[str, list[tuple[int, dict[str, str]]]] = (
                defaultdict(list) if use_buckets else contrib_small_by_cfid
            )
            if use_buckets and bucket_paths[b_idx].exists():
                with bucket_paths[b_idx].open("r", encoding="utf-8", newline="") as bfh:
                    for raw in csv.DictReader(bfh):
                        r_idx = int(raw.pop("_ROW_IDX", "0") or "0")
                        cfid = (raw.get("CampaignFinanceID") or "").strip()
                        if cfid:
                            contrib_bucket_map[cfid].append((r_idx, raw))
                bucket_paths[b_idx].unlink(missing_ok=True)

            chunk_committees: list[CommitteeDTO] = []
            chunk_lrs: dict[str, LogicalReportDTO] = {}
            chunk_versions: list[ReportVersionDTO] = []
            chunk_lines: list[ReportedLineDTO] = []
            latest_filed: datetime | None = None

            # Ensure all committees emit cleanly even if first bucket has no reports
            if b_idx == 0 and not chains_by_bucket[0]:
                for fid, cdto in committees_by_fid.items():
                    if cdto.committee_ns_id not in emitted_committees:
                        emitted_committees.add(cdto.committee_ns_id)
                        chunk_committees.append(cdto)

            for chain_cfids in chains_by_bucket[b_idx]:
                for cfid in chain_cfids:
                    frow = filer_rows_by_cfid[cfid]
                    fid = clean_str(frow.get("FILERID")) or ""
                    ey_raw = clean_str(frow.get("EYEAR")) or str(cycle_year)
                    try:
                        eyear = int(ey_raw[:4])
                    except ValueError:
                        eyear = cycle_year
                    cyc = clean_str(frow.get("CYCLE")) or ""
                    submitted_raw = clean_str(frow.get("SubmittedDate"))
                    filed_dt = parse_pa_datetime_utc(submitted_raw) or datetime(
                        eyear, 1, 1, tzinfo=timezone.utc
                    )
                    if latest_filed is None or filed_dt > latest_filed:
                        latest_filed = filed_dt

                    comm = committees_by_fid[fid]
                    if comm.committee_ns_id not in emitted_committees:
                        emitted_committees.add(comm.committee_ns_id)
                        chunk_committees.append(comm)

                    lr_id, prev_cfid, v_status = lineage_info[cfid]
                    family, cyc_desc, p_start, p_end = _cycle_metadata(cyc, eyear)
                    version_id = f"{PA_SOURCE_SYSTEM}:report:{cfid}"

                    v_lines: list[ReportedLineDTO] = []
                    regular_raised = 0
                    regular_spent = 0
                    itemized_inkind = 0
                    debts_cents = 0

                    for r_idx, crow in contrib_bucket_map.get(cfid, []):
                        for ln in _unroll_contrib_row(crow, version_id, cfid, r_idx):
                            v_lines.append(ln)
                            if ln.schedule == "inkind":
                                itemized_inkind += ln.amount_cents
                            elif not ln.is_excluded_from_cover:
                                regular_raised += ln.amount_cents

                    for r_idx, rrow in receipt_by_cfid.get(cfid, []):
                        ln = _build_receipt_line(rrow, version_id, cfid, r_idx)
                        v_lines.append(ln)
                        regular_raised += ln.amount_cents

                    for r_idx, erow in expense_by_cfid.get(cfid, []):
                        ln = _build_expense_line(erow, version_id, cfid, r_idx)
                        v_lines.append(ln)
                        regular_spent += ln.amount_cents

                    for r_idx, drow in debt_by_cfid.get(cfid, []):
                        ln = _build_debt_line(drow, version_id, cfid, r_idx)
                        v_lines.append(ln)
                        debts_cents += ln.amount_cents

                    beg_cents = (
                        parse_pa_cents(frow.get("BEGINNING"))
                        if clean_str(frow.get("BEGINNING")) is not None
                        else None
                    )
                    # PA DSEB-502: MONETARY & INKIND on filer_2026.txt are official unitemized <= $50 totals
                    unitemized_raised_cents = parse_pa_cents(frow.get("MONETARY"))
                    unitemized_inkind_cents = parse_pa_cents(frow.get("INKIND"))
                    raised_cents = regular_raised + unitemized_raised_cents
                    spent_cents = regular_spent
                    inkind_cents = unitemized_inkind_cents + itemized_inkind

                    is_amm = (clean_str(frow.get("AMMEND")) or "N").upper() == "Y"

                    lr = LogicalReportDTO(
                        logical_report_id=lr_id,
                        source_system=PA_SOURCE_SYSTEM,
                        committee_ns_id=comm.committee_ns_id,
                        report_family=family,
                        agency_report_type_id=cyc or "0",
                        agency_report_type_desc=cyc_desc,
                        is_fast_notice=False,
                        filing_year=eyear,
                        period_start=p_start,
                        period_end=p_end,
                    )
                    rv = ReportVersionDTO(
                        version_id=version_id,
                        logical_report_id=lr_id,
                        source_system=PA_SOURCE_SYSTEM,
                        agency_filing_id=cfid,
                        agency_amendment_id="Y" if is_amm else "N",
                        previous_agency_filing_id=prev_cfid,
                        version_status=v_status,  # type: ignore[arg-type]
                        agency_filed_at=filed_dt,
                        tier="verified",
                        is_verified=True,
                        beginning_balance_cents=beg_cents,
                        raised_cents=raised_cents,
                        spent_cents=spent_cents,
                        cash_on_hand_cents=None,
                        loans_cents=0,
                        debts_cents=debts_cents,
                        inkind_cents=inkind_cents,
                        unitemized_raised_cents=unitemized_raised_cents,
                        unitemized_spent_cents=0,
                        official_url=official_filing_url(cfid),
                        dataset_name="filer",
                        row_locator=f"filer:{cfid}",
                        excluded_schedules=[],
                    )
                    chunk_lrs[lr.logical_report_id] = lr
                    chunk_versions.append(rv)
                    chunk_lines.extend(v_lines)

                # Yield only at chain boundaries so prior versions are always emitted first
                if len(chunk_versions) >= chunk_size:
                    yield ParsedBatch(
                        source_system=PA_SOURCE_SYSTEM,
                        batch_id=batch_id,
                        parser_version=parser_version,
                        mapping_version=mapping_version,
                        source_data_through_at=latest_filed or datetime.now(timezone.utc),
                        committees=chunk_committees,
                        logical_reports=list(chunk_lrs.values()),
                        versions=chunk_versions,
                        lines=chunk_lines,
                    )
                    chunk_committees = []
                    chunk_lrs = {}
                    chunk_versions = []
                    chunk_lines = []

            if chunk_versions or chunk_committees:
                yield ParsedBatch(
                    source_system=PA_SOURCE_SYSTEM,
                    batch_id=batch_id,
                    parser_version=parser_version,
                    mapping_version=mapping_version,
                    source_data_through_at=latest_filed or datetime.now(timezone.utc),
                    committees=chunk_committees,
                    logical_reports=list(chunk_lrs.values()),
                    versions=chunk_versions,
                    lines=chunk_lines,
                )
    finally:
        if tmpdir_ctx is not None:
            tmpdir_ctx.cleanup()


def parse_pa_dos_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int = 2026,
) -> ParsedBatch:
    """Aggregate all chunks into a single ParsedBatch."""
    committees: dict[str, CommitteeDTO] = {}
    logical_reports: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    latest_dt = datetime.now(timezone.utc)

    for chunk in iter_pa_dos_parsed_batches(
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
        if chunk.source_data_through_at:
            latest_dt = chunk.source_data_through_at

    return ParsedBatch(
        source_system=PA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_dt,
        committees=list(committees.values()),
        logical_reports=list(logical_reports.values()),
        versions=versions,
        lines=lines,
    )

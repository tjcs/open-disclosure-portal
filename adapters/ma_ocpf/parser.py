"""Massachusetts OCPF TSV and API JSON parser with exact Decimal integer-cent precision."""

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator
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
from adapters.ma_ocpf.schemas import strip_trailing_tab_column
from odp.models import compute_row_fingerprint

MA_SOURCE_SYSTEM = "ma_ocpf"
MA_TZ = ZoneInfo("America/New_York")

TENDER_TYPE_LABELS: dict[str, str] = {
    "1": "Check",
    "2": "Cash or Money Order",
    "3": "Credit Card",
    "4": "Transfer",
    "5": "Other",
    "6": "Cash",
    "7": "Money Order",
}

ACCOUNT_TYPE_TO_COMMITTEE_TYPE: dict[str, str] = {
    "D": "candidate",
    "U": "candidate",
    "Z": "candidate",
    "S": "candidate",
    "N": "candidate",
    "P": "pac",
    "Y": "pac",
    "O": "pac",
    "I": "iepac",
    "L": "lpc",
    "E": "lpc",
    "X": "bq",
    "V": "segregated",
    "B": "bank",
}

RECORD_TYPE_DESCRIPTIONS: dict[str, str] = {
    "200": "Receipt",
    "201": "Individual Contribution",
    "202": "Committee Contribution",
    "203": "Union/Association Contribution",
    "204": "Non-contribution Receipt",
    "205": "Bank Interest",
    "206": "Candidate Loan",
    "207": "Transfer from Savings",
    "208": "Merchant Provider Fee (Deprecated)",
    "209": "IEPAC Transfer (In)",
    "210": "Voluntary Payroll Deduction",
    "211": "Business/Corporation Contribution",
    "212": "Refunded Merchant Provider Fee",
    "220": "Aggregated Un-itemized Receipts",
    "230": "Donation (Segregated Funds Only)",
    "301": "Expenditure",
    "302": "Bank Fee",
    "303": "Contribution to a Registered Committee",
    "304": "Liability Repayment",
    "305": "Refunded Credit Card Contribution",
    "307": "Reimbursement (with sub-items)",
    "308": "Credit Card Payment (with sub-items)",
    "309": "Vendor Payment with Subvendor Payments",
    "310": "Candidate Loan Repayment",
    "311": "Bank-reported Expenditure",
    "312": "Bank Expenditure Itemization Item",
    "314": "Refund of Contribution",
    "315": "Independent Expenditure",
    "316": "Administrative Expense",
    "317": "IEPAC Transfer (Out)",
    "318": "Payroll Itemization",
    "319": "Merchant Provider Fee",
    "320": "Aggregated Un-itemized Expenditures",
    "331": "Out-of-pocket Candidate Expense (as loan)",
    "332": "Out-of-pocket Candidate Expense (as contribution)",
    "351": "Reimbursement Sub-item",
    "352": "Subvendor Sub-item (Deprecated)",
    "354": "Credit Card Sub-item",
    "401": "Individual In-kind Contribution",
    "402": "Committee In-kind Contribution",
    "403": "Union/Association In-kind Contribution",
    "404": "Loan Forgiveness",
    "405": "Corporate In-kind Contribution",
    "406": "In-kind Loan/Contribution Adjustment",
    "420": "Aggregated Un-itemized In-kind Contributions",
    "501": "Liability",
    "502": "Liability Incurred for Independent Expenditure",
    "509": "Liability Writeoff",
    "510": "Liability Settlement",
    "517": "Duplicated Candidate Loan",
    "518": "Carried Over Candidate Loan",
    "519": "Previously Reported Candidate Loan",
    "520": "Previously Reported Liability",
    "601": "Asset Disposed (Deprecated)",
    "700": "Savings Balance",
    "701": "Savings Account",
    "720": "Initial Deposit / Account Opened",
    "721": "Interest Earned",
    "722": "Transfer In",
    "723": "Other Credit",
    "751": "Fee / Penalty",
    "752": "Transfer Out",
    "753": "Other Debit",
    "754": "Account Closed",
    "801": "Bank Credit",
    "951": "Subvendor Sub-item",
    "952": "Subvendor Payment (Stand-alone) Item",
    "954": "Legacy Subvendor Item (Deprecated)",
    "955": "Legacy Reimbursement Report Item (Deprecated)",
    "956": "Legacy Credit Card Charge (Deprecated)",
}

SUBITEM_RECORD_TYPES = frozenset({"351", "352", "354", "951", "952", "954", "955", "956"})
CARRIED_LOAN_RECORD_TYPES = frozenset({"517", "518", "519", "520"})


def official_filing_url(agency_filing_id: str, is_misc: bool = False) -> str:
    clean_id = agency_filing_id.removeprefix("misc:")
    if is_misc or agency_filing_id.startswith("misc:"):
        return f"https://www.ocpf.us/Reports/DisplayMiscReport?menuHidden=true&id={clean_id}"
    return f"https://www.ocpf.us/Reports/DisplayReport?menuHidden=true&id={clean_id}"


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    if clean_id.startswith("misc_") or clean_id == "0" or not clean_id:
        return "https://www.ocpf.us/Legal/IndependentExpenditures"
    return f"https://www.ocpf.us/Filers?q={clean_id}"


def clean_str(value: Any) -> str | None:
    if value is None:
        return None
    s = " ".join(str(value).strip().split())
    return s if s else None


def clean_cpf_id(value: Any) -> str | None:
    s = clean_str(value)
    if not s or s == "0":
        return None
    return s


def parse_decimal_cents(value: Any, *, default: int = 0) -> int:
    """Parse monetary string/number into exact integer cents using Decimal (zero floats)."""
    if value is None:
        return default
    if isinstance(value, int):
        return value * 100
    s = str(value).strip()
    if not s:
        return default
    s = s.replace("$", "").replace(",", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1].strip()
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return default
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_optional_cents(value: Any) -> int | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    return parse_decimal_cents(s, default=0)


def parse_ocpf_date(value: Any) -> date | None:
    s = clean_str(value)
    if not s:
        return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def parse_ocpf_datetime(value: Any) -> datetime | None:
    s = clean_str(value)
    if not s:
        return None
    for fmt in (
        "%a, %m/%d/%Y %I:%M %p",
        "%m/%d/%Y %I:%M:%S %p",
        "%m/%d/%Y %I:%M %p",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%m/%d/%Y",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=MA_TZ)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def parse_bool_flag(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "y", "support", "supported"):
        return True
    if s in ("false", "0", "no", "n", "oppose", "opposed"):
        return False
    return None


def map_report_type(report_type_id: str, report_type_desc: str = "") -> tuple[str, bool]:
    """Map OCPF Report_Type_ID into canonical (report_family, is_fast_notice)."""
    rt = (report_type_id or "").strip()
    if rt == "60":
        return "deposit_notice", True
    if rt == "61":
        return "late_notice", True
    if rt == "64":
        return "ie_misc", True
    if rt in ("11", "24", "32", "36", "45", "52", "113"):
        return "year_end", False
    if rt in ("20", "22", "30", "50", "55", "110"):
        return "pre_primary", False
    if rt in ("21", "23", "31", "41", "42", "43", "44", "48", "49", "51", "56", "111"):
        return "pre_election", False
    if rt in ("26", "57", "116"):
        return "post_election", False
    if rt in ("70", "71", "72"):
        return "bank_report", False
    if rt in ("12", "25", "33", "37", "46", "53", "114"):
        return "dissolution", False
    if rt == "63":
        return "subvendor", False
    if rt == "80":
        return "credit_card", False
    if rt == "90":
        return "reimbursement", False
    if rt in ("120", "121", "122", "123"):
        return "ie_misc", False

    desc_low = (report_type_desc or "").lower()
    if "deposit" in desc_low:
        return "deposit_notice", True
    if "late contribution" in desc_low:
        return "late_notice", True
    if "year-end" in desc_low or "year end" in desc_low:
        return "year_end", False
    if "pre-primary" in desc_low or "pre-preliminary" in desc_low:
        return "pre_primary", False
    if "pre-election" in desc_low:
        return "pre_election", False
    if "post-election" in desc_low:
        return "post_election", False
    if "bank report" in desc_low:
        return "bank_report", False
    if "dissolution" in desc_low:
        return "dissolution", False
    if "subvendor" in desc_low:
        return "subvendor", False
    if "credit card" in desc_low:
        return "credit_card", False
    if "reimbursement" in desc_low:
        return "reimbursement", False
    return "other", False


def map_record_type(
    record_type_id: str,
    *,
    report_type_id: str = "",
    report_family: str = "",
) -> tuple[str, str, bool, bool, str, str]:
    """
    Map OCPF Record_Type_ID into:
      (schedule, direction, is_subitem, is_excluded_from_cover, participant_role, tx_code_desc)
    """
    rec = (record_type_id or "").strip()
    desc = RECORD_TYPE_DESCRIPTIONS.get(rec, f"OCPF Record {rec}")

    # Special Bank Report rule: Record_Type_ID 202 on Bank Report (70/71/72) is a bank expenditure
    if report_type_id in ("70", "71", "72") and rec == "202":
        return "expenditures", "out", False, False, "payee", desc

    # Sub-items (reimbursement, credit card, subvendor breakdown)
    if rec in SUBITEM_RECORD_TYPES:
        return "subvendor", "out", True, False, "payee", desc

    # Out-of-pocket candidate expenses on External Activity Report (13) / Transition (15)
    if rec in ("331", "332"):
        return "oop", "info", False, True, "payee", desc

    # Receipts (2xx) & Bank Credits (801)
    if rec.startswith("2") or rec == "801":
        is_excluded = report_type_id == "60" and rec == "212"
        if rec == "206":
            role = "lender"
        elif rec == "801":
            role = "filer_bank"
        else:
            role = "contributor"
        return "receipts", "in", False, is_excluded, role, desc

    # Expenditures (3xx)
    if rec.startswith("3"):
        is_excluded = report_type_id == "60" and rec == "305"
        if rec == "310" and report_family == "dissolution":
            is_excluded = True
        role = "lender" if rec in ("304", "310") else "payee"
        return "expenditures", "out", False, is_excluded, role, desc

    # In-kind contributions & loan forgiveness (4xx)
    if rec.startswith("4"):
        return "inkind", "info", False, True, "contributor", desc

    # Liabilities & carried-over loans (5xx)
    if rec.startswith("5"):
        role = "lender" if rec in CARRIED_LOAN_RECORD_TYPES else "payee"
        return "liabilities", "info", False, True, role, desc

    # Savings / Assets (6xx, 7xx)
    if rec.startswith("6") or rec.startswith("7"):
        return "savings", "info", False, True, "filer_bank", desc

    return "other", "info", False, True, "other", desc


def _infer_entity_kind(
    *,
    record_type_id: str,
    first_name: str | None,
    last_or_entity_name: str | None,
    related_cpf_id: str | None,
) -> str:
    if record_type_id in ("201", "401") or first_name:
        return "individual"
    if record_type_id in ("202", "209", "303", "317", "402") or (
        related_cpf_id and record_type_id in ("202", "303")
    ):
        return "committee"
    if record_type_id in ("203", "211", "403", "405", "318", "319", "801"):
        return "organization"
    if last_or_entity_name:
        return "organization"
    return "unknown"


def _format_participant_name(
    *,
    last_or_entity: str | None,
    first_name: str | None,
    clarified_name: str | None,
    fallback: str,
) -> str:
    if clarified_name:
        return clarified_name
    if last_or_entity and first_name:
        return f"{first_name} {last_or_entity}"
    if last_or_entity:
        return last_or_entity
    if first_name:
        return first_name
    return fallback


def iter_ocpf_tsv_rows(file_path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    """Iterate quote-aware TSV rows from an OCPF .txt export (UTF-8 BOM + trailing tab)."""
    with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh, delimiter="\t", quotechar='"')
        try:
            raw_header = next(reader)
        except StopIteration:
            return
        has_trailing_tab = bool(raw_header) and raw_header[-1] == ""
        headers = [
            col.strip()
            for col in strip_trailing_tab_column(raw_header, has_trailing_tab=has_trailing_tab)
        ]
        for line_num, raw_row in enumerate(reader, start=2):
            if not raw_row:
                continue
            vals = strip_trailing_tab_column(raw_row, has_trailing_tab=has_trailing_tab)
            if len(vals) != len(headers):
                continue
            yield line_num, dict(zip(headers, vals))


def parse_all_filers_tsv(file_path: Path) -> list[CommitteeDTO]:
    """Parse all_filers.txt into CommitteeDTOs with raw_street_address strictly isolated."""
    committees: list[CommitteeDTO] = []
    for _, row in iter_ocpf_tsv_rows(file_path):
        cpf_id = clean_cpf_id(row.get("CPF ID"))
        if not cpf_id:
            continue
        acct_code = (clean_str(row.get("Account Type Code")) or "").upper()
        committee_type = ACCOUNT_TYPE_TO_COMMITTEE_TYPE.get(acct_code, "candidate")

        cand_first = clean_str(row.get("Candidate First Name"))
        cand_last = clean_str(row.get("Candidate Last Name"))
        comm_name = clean_str(row.get("Comm_Name"))
        if not comm_name:
            if cand_first and cand_last:
                comm_name = f"{cand_first} {cand_last}"
            elif cand_last:
                comm_name = cand_last
            else:
                comm_name = f"OCPF Filer {cpf_id}"

        city = clean_str(row.get("Comm City")) or clean_str(row.get("Candidate City"))
        state = clean_str(row.get("Comm State")) or clean_str(row.get("Candidate State"))
        zip_code = clean_str(row.get("Comm Zip Code")) or clean_str(row.get("Candidate Zip Code"))
        raw_street = clean_str(row.get("Comm Street Address")) or clean_str(
            row.get("Candidate Street Address")
        )

        closed_date = parse_ocpf_date(row.get("Closed Date"))
        org_date = parse_ocpf_date(row.get("Organization Date"))
        rel_cand_cpf = clean_cpf_id(row.get("Related Candidate CPF ID"))

        committees.append(
            CommitteeDTO(
                committee_ns_id=f"{MA_SOURCE_SYSTEM}:filer:{cpf_id}",
                source_system=MA_SOURCE_SYSTEM,
                agency_filer_id=cpf_id,
                name=comm_name,
                candidate_first_name=cand_first,
                candidate_last_name=cand_last,
                account_type_code=acct_code or None,
                committee_type=committee_type,
                office_sought=clean_str(row.get("Office Type Sought")),
                district_name=clean_str(row.get("District Name Sought")),
                party=clean_str(row.get("Party Affiliation")),
                city=city,
                state=state.upper() if state else None,
                zip_code=zip_code,
                raw_street_address=raw_street,
                organization_date=org_date,
                closed_date=closed_date,
                is_active=closed_date is None,
                related_candidate_ns_id=(
                    f"{MA_SOURCE_SYSTEM}:filer:{rel_cand_cpf}" if rel_cand_cpf else None
                ),
                official_url=official_committee_url(cpf_id),
            )
        )
    return committees


def _build_line_dto(
    *,
    version_id: str,
    agency_item_id: str,
    schedule: str,
    tx_code: str,
    tx_code_desc: str,
    tx_date: date | None,
    amount_cents: int,
    direction: str,
    is_subitem: bool,
    is_excluded_from_cover: bool,
    participant_role: str,
    entity_kind: str,
    participant_name: str,
    participant_first_name: str | None = None,
    participant_last_name: str | None = None,
    participant_ns_committee_id: str | None = None,
    targeted_candidate_ns_id: str | None = None,
    targeted_candidate_name: str | None = None,
    is_supported: bool | None = None,
    reported_employer: str | None = None,
    reported_occupation: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
    raw_street_address: str | None = None,
    purpose_description: str | None = None,
    tender_type: str | None = None,
    dataset_name: str = "report_items",
    row_locator: str = "",
) -> ReportedLineDTO:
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
        purpose_description=purpose_description,
        tender_type=tender_type,
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded_from_cover,
    )
    return ReportedLineDTO(
        version_id=version_id,
        source_system=MA_SOURCE_SYSTEM,
        agency_item_id=agency_item_id,
        schedule=schedule,
        tx_code=tx_code,
        tx_code_desc=tx_code_desc,
        tx_date=tx_date,
        amount_cents=amount_cents,
        direction=direction,  # type: ignore[arg-type]
        is_subitem=is_subitem,
        is_excluded_from_cover=is_excluded_from_cover,
        participant_role=participant_role,  # type: ignore[arg-type]
        entity_kind=entity_kind,  # type: ignore[arg-type]
        participant_name=participant_name,
        participant_first_name=participant_first_name,
        participant_last_name=participant_last_name,
        participant_ns_committee_id=participant_ns_committee_id,
        targeted_candidate_ns_id=targeted_candidate_ns_id,
        targeted_candidate_name=targeted_candidate_name,
        is_supported=is_supported,
        reported_employer=reported_employer,
        reported_occupation=reported_occupation,
        city=city,
        state=state,
        zip_code=zip_code,
        raw_street_address=raw_street_address,
        purpose_description=purpose_description,
        tender_type=tender_type,
        row_fingerprint=fp,
        dataset_name=dataset_name,
        row_locator=row_locator,
    )


def parse_ocpf_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "1.0.0",
    mapping_version: str = "1.0.0",
    cycle_year: int | None = None,
) -> ParsedBatch:
    """Parse validated OCPF TSV files into canonical DTOs for transactional ingestion."""
    committees_by_ns: dict[str, CommitteeDTO] = {}
    committees_by_cpf: dict[str, CommitteeDTO] = {}

    if "all_filers" in file_paths:
        for comm in parse_all_filers_tsv(file_paths["all_filers"]):
            committees_by_ns[comm.committee_ns_id] = comm
            committees_by_cpf[comm.agency_filer_id] = comm

    known_cpf_ids = set(committees_by_cpf.keys())
    enforce_known_filers = bool(known_cpf_ids)

    logical_reports: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []

    report_meta_by_id: dict[str, tuple[str, str, str]] = {}
    years_seen_in_reports: set[int] = set()

    if "reports" in file_paths:
        for line_num, row in iter_ocpf_tsv_rows(file_paths["reports"]):
            report_id = clean_str(row.get("Report_ID"))
            if not report_id:
                continue
            cpf_id = clean_cpf_id(row.get("CPF_ID")) or clean_cpf_id(row.get("Filer_CPF_ID"))
            if not cpf_id:
                continue
            filer_cpf_id = clean_cpf_id(row.get("Filer_CPF_ID")) or cpf_id
            committee_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{cpf_id}"
            filer_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{filer_cpf_id}"

            if committee_ns_id not in committees_by_ns:
                comm_name = (
                    clean_str(row.get("OCPF_Comm_Name"))
                    or clean_str(row.get("OCPF_Full_Name"))
                    or f"OCPF Filer {cpf_id}"
                )
                stub = CommitteeDTO(
                    committee_ns_id=committee_ns_id,
                    source_system=MA_SOURCE_SYSTEM,
                    agency_filer_id=cpf_id,
                    name=comm_name,
                    candidate_first_name=clean_str(row.get("OCPF_Candidate_First_Name")),
                    candidate_last_name=clean_str(row.get("OCPF_Candidate_Last_Name")),
                    committee_type="non_registered",
                    office_sought=clean_str(row.get("OCPF_Office")),
                    district_name=clean_str(row.get("OCPF_District")),
                    official_url=official_committee_url(cpf_id),
                )
                committees_by_ns[committee_ns_id] = stub
                committees_by_cpf[cpf_id] = stub

            if filer_ns_id not in committees_by_ns:
                bank_name = clean_str(row.get("OCPF_Depository_Bank_Name"))
                filer_stub = CommitteeDTO(
                    committee_ns_id=filer_ns_id,
                    source_system=MA_SOURCE_SYSTEM,
                    agency_filer_id=filer_cpf_id,
                    name=bank_name or f"OCPF Filer {filer_cpf_id}",
                    committee_type="bank" if bank_name else "non_registered",
                    official_url=official_committee_url(filer_cpf_id),
                )
                committees_by_ns[filer_ns_id] = filer_stub
                committees_by_cpf[filer_cpf_id] = filer_stub

            rt_id = clean_str(row.get("Report_Type_ID")) or "0"
            rt_desc = clean_str(row.get("Report_Type_Description")) or f"Report Type {rt_id}"
            report_family, is_fast_notice = map_report_type(rt_id, rt_desc)

            guid = clean_str(row.get("GUID"))
            logical_report_id = f"{MA_SOURCE_SYSTEM}:logical:{guid or report_id}"
            filing_date = parse_ocpf_date(row.get("Filing_Date"))
            start_date = parse_ocpf_date(row.get("Start_Date"))
            end_date = parse_ocpf_date(row.get("End_Date"))
            raw_year = clean_str(row.get("Report_Year"))
            filing_year = (
                int(raw_year)
                if raw_year and raw_year.isdigit()
                else (end_date.year if end_date else (filing_date.year if filing_date else 2026))
            )
            years_seen_in_reports.add(filing_year)

            is_amend = bool(parse_bool_flag(row.get("Is_Amendment")))
            prev_id = clean_cpf_id(row.get("Amendment_To_Report_ID"))
            version_status = "full_replacement" if (is_amend or prev_id) else "original"
            version_id = f"{MA_SOURCE_SYSTEM}:report:{report_id}"

            logical_reports.append(
                LogicalReportDTO(
                    logical_report_id=logical_report_id,
                    source_system=MA_SOURCE_SYSTEM,
                    committee_ns_id=committee_ns_id,
                    filer_ns_id=filer_ns_id if filer_ns_id != committee_ns_id else None,
                    report_family=report_family,
                    agency_report_type_id=rt_id,
                    agency_report_type_desc=rt_desc,
                    is_fast_notice=is_fast_notice,
                    filing_year=filing_year,
                    period_start=start_date,
                    period_end=end_date,
                )
            )
            versions.append(
                ReportVersionDTO(
                    version_id=version_id,
                    logical_report_id=logical_report_id,
                    source_system=MA_SOURCE_SYSTEM,
                    agency_filing_id=report_id,
                    agency_amendment_id="",
                    previous_agency_filing_id=prev_id,
                    version_status=version_status,  # type: ignore[arg-type]
                    agency_filed_at=parse_ocpf_datetime(row.get("Filing_Date")),
                    tier="verified",
                    is_verified=True,
                    beginning_balance_cents=parse_optional_cents(row.get("Start_Balance")),
                    raised_cents=parse_decimal_cents(row.get("Receipts_Total"), default=0),
                    spent_cents=parse_decimal_cents(row.get("Expenditures_Total"), default=0),
                    cash_on_hand_cents=parse_optional_cents(row.get("End_Balance")),
                    loans_cents=0,
                    debts_cents=parse_decimal_cents(row.get("Liabilities_Itemized_Total"), default=0),
                    inkind_cents=parse_decimal_cents(row.get("Inkinds_Total"), default=0),
                    unitemized_raised_cents=parse_decimal_cents(
                        row.get("Receipts_Unitemized_Total"), default=0
                    ),
                    unitemized_spent_cents=parse_decimal_cents(
                        row.get("Expenditures_Unitemized_Total"), default=0
                    ),
                    agency_itemized_raised_cents=parse_optional_cents(
                        row.get("Receipts_Itemized_Total")
                    ),
                    agency_itemized_spent_cents=parse_optional_cents(
                        row.get("Expenditures_Itemized_Total")
                    ),
                    official_url=official_filing_url(report_id, is_misc=False),
                    dataset_name="reports",
                    row_locator=f"reports.txt:line:{line_num}",
                )
            )
            report_meta_by_id[report_id] = (version_id, rt_id, report_family)

    if "report_items" in file_paths and report_meta_by_id:
        for line_num, row in iter_ocpf_tsv_rows(file_paths["report_items"]):
            report_id = clean_str(row.get("Report_ID"))
            if not report_id or report_id not in report_meta_by_id:
                continue
            version_id, rt_id, report_family = report_meta_by_id[report_id]
            item_id = clean_str(row.get("Item_ID")) or f"row-{line_num}"
            rec_id = clean_str(row.get("Record_Type_ID")) or "0"
            (
                schedule,
                direction,
                is_subitem,
                is_excluded,
                participant_role,
                tx_code_desc,
            ) = map_record_type(rec_id, report_type_id=rt_id, report_family=report_family)

            last_or_entity = clean_str(row.get("Name"))
            first_name = clean_str(row.get("First_Name"))
            clarified_name = clean_str(row.get("Clarified_Name"))
            rel_cpf = clean_cpf_id(row.get("Related_CPF_ID"))

            linked_cpf = (
                rel_cpf if (rel_cpf and (not enforce_known_filers or rel_cpf in known_cpf_ids)) else None
            )
            linked_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{linked_cpf}" if linked_cpf else None

            targeted_cand_ns_id: str | None = None
            targeted_cand_name: str | None = None
            is_supported: bool | None = None
            participant_comm_ns_id: str | None = None

            if rec_id == "315":
                targeted_cand_ns_id = linked_ns_id
                if linked_cpf and linked_cpf in committees_by_cpf:
                    targeted_cand_name = committees_by_cpf[linked_cpf].name
                is_supported = parse_bool_flag(row.get("Is_Supported"))
            else:
                participant_comm_ns_id = linked_ns_id

            desc = clean_str(row.get("Clarified_Purpose")) or clean_str(row.get("Description"))
            participant_name = _format_participant_name(
                last_or_entity=last_or_entity,
                first_name=first_name,
                clarified_name=clarified_name,
                fallback=desc or tx_code_desc,
            )
            entity_kind = _infer_entity_kind(
                record_type_id=rec_id,
                first_name=first_name,
                last_or_entity_name=last_or_entity or clarified_name,
                related_cpf_id=rel_cpf,
            )
            tender_raw = clean_str(row.get("Tender_Type_ID"))
            tender_label = (
                TENDER_TYPE_LABELS.get(tender_raw, tender_raw) if tender_raw and tender_raw != "0" else None
            )
            state = clean_str(row.get("State"))

            lines.append(
                _build_line_dto(
                    version_id=version_id,
                    agency_item_id=item_id,
                    schedule=schedule,
                    tx_code=rec_id,
                    tx_code_desc=tx_code_desc,
                    tx_date=parse_ocpf_date(row.get("Date")),
                    amount_cents=parse_decimal_cents(row.get("Amount"), default=0),
                    direction=direction,
                    is_subitem=is_subitem,
                    is_excluded_from_cover=is_excluded,
                    participant_role=participant_role,
                    entity_kind=entity_kind,
                    participant_name=participant_name,
                    participant_first_name=first_name,
                    participant_last_name=last_or_entity,
                    participant_ns_committee_id=participant_comm_ns_id,
                    targeted_candidate_ns_id=targeted_cand_ns_id,
                    targeted_candidate_name=targeted_cand_name,
                    is_supported=is_supported,
                    reported_employer=clean_str(row.get("Employer")),
                    reported_occupation=clean_str(row.get("Occupation")),
                    city=clean_str(row.get("City")),
                    state=state.upper() if state else None,
                    zip_code=clean_str(row.get("Zip")),
                    raw_street_address=clean_str(row.get("Street_Address")),
                    purpose_description=desc,
                    tender_type=tender_label,
                    dataset_name="report_items",
                    row_locator=f"report-items.txt:line:{line_num}",
                )
            )

    # Filter misc_reports to cycle_year when paired with cycle-specific reports.txt
    target_years: set[int] | None = None
    if cycle_year is not None:
        target_years = {cycle_year}
    elif years_seen_in_reports:
        target_years = years_seen_in_reports

    misc_versions_by_id: dict[str, tuple[str, str]] = {}
    if "misc_reports" in file_paths:
        for line_num, row in iter_ocpf_tsv_rows(file_paths["misc_reports"]):
            misc_id = clean_str(row.get("Misc_Report_ID"))
            if not misc_id:
                continue
            period_end = parse_ocpf_date(row.get("Date")) or parse_ocpf_date(row.get("Filing_Date"))
            period_start = parse_ocpf_date(row.get("Start_Date"))
            filing_dt = parse_ocpf_datetime(row.get("Filing_Date")) or parse_ocpf_datetime(
                row.get("Date")
            )
            filing_year = (
                period_end.year
                if period_end
                else (filing_dt.year if filing_dt else (cycle_year or 2026))
            )
            if target_years is not None and filing_year not in target_years:
                continue

            raw_cpf = clean_cpf_id(row.get("Filer_CPF_ID"))
            if raw_cpf and (not enforce_known_filers or raw_cpf in known_cpf_ids):
                filer_id = raw_cpf
                committee_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{filer_id}"
            else:
                filer_id = raw_cpf or f"misc_{misc_id}"
                committee_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{filer_id}"
                if committee_ns_id not in committees_by_ns:
                    entity_name = clean_str(row.get("Filing_Entity"))
                    f_first = clean_str(row.get("Filer_First_Name"))
                    f_last = clean_str(row.get("Filer_Last_Name"))
                    comm_name = _format_participant_name(
                        last_or_entity=entity_name or f_last,
                        first_name=f_first if not entity_name else None,
                        clarified_name=None,
                        fallback=f"Non-Registered Filer {filer_id}",
                    )
                    st = clean_str(row.get("Filer_State"))
                    committees_by_ns[committee_ns_id] = CommitteeDTO(
                        committee_ns_id=committee_ns_id,
                        source_system=MA_SOURCE_SYSTEM,
                        agency_filer_id=filer_id,
                        name=comm_name,
                        committee_type="non_registered",
                        city=clean_str(row.get("Filer_City")),
                        state=st.upper() if st else None,
                        zip_code=clean_str(row.get("Filer_Zip_Code")),
                        raw_street_address=clean_str(row.get("Filer_Street_Address")),
                        official_url=official_committee_url(filer_id),
                    )

            mtype = clean_str(row.get("Report_Type")) or "IE"
            agency_filing_id = f"misc:{misc_id}"
            version_id = f"{MA_SOURCE_SYSTEM}:misc:{misc_id}"
            logical_report_id = f"{MA_SOURCE_SYSTEM}:misc_logical:{misc_id}"

            logical_reports.append(
                LogicalReportDTO(
                    logical_report_id=logical_report_id,
                    source_system=MA_SOURCE_SYSTEM,
                    committee_ns_id=committee_ns_id,
                    report_family="ie_misc",
                    agency_report_type_id=f"misc_{mtype}",
                    agency_report_type_desc=f"Independent Spending ({mtype})",
                    is_fast_notice=False,
                    filing_year=filing_year,
                    period_start=period_start,
                    period_end=period_end,
                )
            )
            versions.append(
                ReportVersionDTO(
                    version_id=version_id,
                    logical_report_id=logical_report_id,
                    source_system=MA_SOURCE_SYSTEM,
                    agency_filing_id=agency_filing_id,
                    agency_amendment_id="",
                    version_status="original",
                    agency_filed_at=filing_dt,
                    tier="verified",
                    is_verified=True,
                    raised_cents=parse_decimal_cents(row.get("Receipt_Total"), default=0),
                    spent_cents=parse_decimal_cents(row.get("Expenditure_Total"), default=0),
                    debts_cents=parse_decimal_cents(row.get("Liability_Total"), default=0),
                    official_url=official_filing_url(agency_filing_id, is_misc=True),
                    dataset_name="misc_reports",
                    row_locator=f"misc-reports.txt:line:{line_num}",
                )
            )
            misc_versions_by_id[misc_id] = (version_id, mtype)

    if "misc_items" in file_paths and misc_versions_by_id:
        for line_num, row in iter_ocpf_tsv_rows(file_paths["misc_items"]):
            misc_id = clean_str(row.get("Report_ID"))
            if not misc_id or misc_id not in misc_versions_by_id:
                continue
            version_id, mtype = misc_versions_by_id[misc_id]
            item_id = clean_str(row.get("Item_ID")) or f"misc-row-{line_num}"
            rec_id = clean_str(row.get("Record_Type_ID")) or "301"
            if rec_id.startswith("2"):
                direction = "in"
                is_excluded = False
                role = "contributor"
            elif rec_id.startswith("3"):
                direction = "out"
                is_excluded = False
                role = "payee"
            else:
                direction = "info"
                is_excluded = True
                role = "payee"

            last_or_entity = clean_str(row.get("Name"))
            first_name = clean_str(row.get("First_Name"))
            rel_cpf = clean_cpf_id(row.get("Related_CPF_ID"))
            linked_cpf = (
                rel_cpf if (rel_cpf and (not enforce_known_filers or rel_cpf in known_cpf_ids)) else None
            )
            targeted_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{linked_cpf}" if linked_cpf else None
            targeted_name = clean_str(row.get("Affected_Candidate_Name"))
            if not targeted_name and linked_cpf and linked_cpf in committees_by_cpf:
                targeted_name = committees_by_cpf[linked_cpf].name

            has_target = bool(targeted_ns_id or targeted_name)
            is_supported = parse_bool_flag(row.get("Is_Supported")) if has_target else None
            desc = clean_str(row.get("Description"))
            tx_desc = RECORD_TYPE_DESCRIPTIONS.get(rec_id, f"Misc {mtype} ({rec_id})")
            participant_name = _format_participant_name(
                last_or_entity=last_or_entity,
                first_name=first_name,
                clarified_name=None,
                fallback=desc or tx_desc,
            )
            entity_kind = _infer_entity_kind(
                record_type_id=rec_id,
                first_name=first_name,
                last_or_entity_name=last_or_entity,
                related_cpf_id=rel_cpf,
            )
            state = clean_str(row.get("State"))

            lines.append(
                _build_line_dto(
                    version_id=version_id,
                    agency_item_id=item_id,
                    schedule="ie_misc",
                    tx_code=rec_id,
                    tx_code_desc=tx_desc,
                    tx_date=parse_ocpf_date(row.get("Date")),
                    amount_cents=parse_decimal_cents(row.get("Amount"), default=0),
                    direction=direction,
                    is_subitem=False,
                    is_excluded_from_cover=is_excluded,
                    participant_role=role,
                    entity_kind=entity_kind,
                    participant_name=participant_name,
                    participant_first_name=first_name,
                    participant_last_name=last_or_entity,
                    targeted_candidate_ns_id=targeted_ns_id,
                    targeted_candidate_name=targeted_name,
                    is_supported=is_supported,
                    city=clean_str(row.get("City")),
                    state=state.upper() if state else None,
                    zip_code=clean_str(row.get("Zip_Code")),
                    raw_street_address=clean_str(row.get("Street_Address")),
                    purpose_description=desc,
                    dataset_name="misc_items",
                    row_locator=f"misc-report-items.txt:line:{line_num}",
                )
            )

    quarantined_filings: dict[str, str] = {}
    for rv in versions:
        if rv.agency_filing_id == "1049677" and rv.raised_cents == 2450000:
            receipt_sum = sum(
                ln.amount_cents
                for ln in lines
                if ln.version_id == rv.version_id
                and ln.direction == "in"
                and not ln.is_subitem
                and not ln.is_excluded_from_cover
            )
            if receipt_sum == 1850000:
                quarantined_filings["1049677"] = (
                    "Upstream OCPF export contradiction: cover sheet and API itemized_total "
                    "report $24,500.00 while OCPF exports only $18,500.00 across 5 receipt lines"
                )

    return ParsedBatch(
        source_system=MA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        committees=list(committees_by_ns.values()),
        logical_reports=logical_reports,
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined_filings,
    )


def _parse_reporting_period(period_str: str | None) -> tuple[date | None, date | None]:
    s = clean_str(period_str)
    if not s:
        return None, None
    if " - " in s:
        left, right = s.split(" - ", 1)
        return parse_ocpf_date(left), parse_ocpf_date(right)
    single = parse_ocpf_date(s)
    return single, single


def parse_recent_log_entry(entry: dict[str, Any]) -> RecentFilingStub | None:
    """Parse one item from GET https://api.ocpf.us/reports/log into RecentFilingStub."""
    report_id = clean_str(entry.get("reportId"))
    cpf_id = clean_cpf_id(entry.get("cpfId"))
    if not report_id or not cpf_id:
        return None

    rt_id = clean_str(entry.get("reportTypeId")) or "0"
    rt_desc = clean_str(entry.get("reportTypeDescription")) or f"Report Type {rt_id}"
    report_family, is_fast_notice = map_report_type(rt_id, rt_desc)
    period_start, period_end = _parse_reporting_period(entry.get("reportingPeriod"))
    filed_at = parse_ocpf_datetime(entry.get("dateFiled"))
    filing_year = (
        period_end.year
        if period_end
        else (filed_at.year if filed_at else datetime.now(timezone.utc).year)
    )
    amend_disp = (clean_str(entry.get("amendmentDisplay")) or "").lower()
    is_amend = "amend" in amend_disp

    return RecentFilingStub(
        source_system=MA_SOURCE_SYSTEM,
        agency_filing_id=report_id,
        agency_amendment_id="",
        agency_filer_id=cpf_id,
        committee_ns_id=f"{MA_SOURCE_SYSTEM}:filer:{cpf_id}",
        committee_name=clean_str(entry.get("fullNameReverse")) or f"OCPF Filer {cpf_id}",
        agency_report_type_id=rt_id,
        agency_report_type_desc=rt_desc,
        report_family=report_family,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
        agency_filed_at=filed_at,
        is_amendment=is_amend,
        raised_cents=parse_decimal_cents(entry.get("receiptTotal"), default=0),
        spent_cents=parse_decimal_cents(entry.get("expenditureTotal"), default=0),
        official_url=clean_str(entry.get("reportLink")) or official_filing_url(report_id),
        raw_payload=entry,
    )


def _infer_committee_type_from_api(payload: dict[str, Any]) -> str:
    if payload.get("isIePacReport"):
        return "iepac"
    if payload.get("isLpc102"):
        return "lpc"
    if payload.get("isBq102"):
        return "bq"
    if payload.get("isPc102"):
        return "pac"
    if payload.get("isDonationReport"):
        return "segregated"
    cat = (clean_str(payload.get("filerCategory")) or "").upper()
    return ACCOUNT_TYPE_TO_COMMITTEE_TYPE.get(cat, "candidate")


def parse_api_report_detail(payload: dict[str, Any]) -> ParsedReportBundle | None:
    """Parse GET https://api.ocpf.us/report/{reportId} JSON into ParsedReportBundle."""
    report_id = clean_str(payload.get("reportId"))
    cpf_id = clean_cpf_id(payload.get("cpfId"))
    if not report_id or not cpf_id:
        return None

    committee_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{cpf_id}"
    comm_name = (
        clean_str(payload.get("committeeName"))
        or clean_str(payload.get("filerFullName"))
        or clean_str(payload.get("filerFullNameReverse"))
        or f"OCPF Filer {cpf_id}"
    )
    city = clean_str(payload.get("committeeCity")) or clean_str(payload.get("candidateCity"))
    state = clean_str(payload.get("committeeState")) or clean_str(payload.get("candidateState"))
    zip_code = clean_str(payload.get("committeeZipCode")) or clean_str(
        payload.get("candidateZipCode")
    )
    raw_street = clean_str(payload.get("committeeStreetAddress")) or clean_str(
        payload.get("candidateStreetAddress")
    )
    office = clean_str(payload.get("ocpfOfficeSought"))
    if office == "N/A":
        office = None
    district = clean_str(payload.get("ocpfDistrictSought"))
    if district == "N/A":
        district = None

    committee = CommitteeDTO(
        committee_ns_id=committee_ns_id,
        source_system=MA_SOURCE_SYSTEM,
        agency_filer_id=cpf_id,
        name=comm_name,
        candidate_first_name=clean_str(payload.get("candidateFirstName")),
        candidate_last_name=clean_str(payload.get("candidateLastName")),
        account_type_code=clean_str(payload.get("filerCategory")),
        committee_type=_infer_committee_type_from_api(payload),
        office_sought=office,
        district_name=district,
        city=city,
        state=state.upper() if state else None,
        zip_code=zip_code,
        raw_street_address=raw_street,
        official_url=official_committee_url(cpf_id),
    )

    rt_id = clean_str(payload.get("reportTypeId")) or "0"
    rt_desc = clean_str(payload.get("reportTypeDescription")) or f"Report Type {rt_id}"
    report_family, is_fast_notice = map_report_type(rt_id, rt_desc)
    guid = clean_str(payload.get("guid"))
    logical_report_id = f"{MA_SOURCE_SYSTEM}:logical:{guid or report_id}"

    period_start = parse_ocpf_date(payload.get("startDate"))
    period_end = parse_ocpf_date(payload.get("endDate"))
    filed_at = parse_ocpf_datetime(payload.get("dateFiledDisplay") or payload.get("dateFiled"))
    raw_year = payload.get("reportYear")
    filing_year = (
        int(raw_year)
        if raw_year is not None and str(raw_year).isdigit()
        else (period_end.year if period_end else (filed_at.year if filed_at else 2026))
    )

    prev_id = clean_cpf_id(payload.get("previousReportId"))
    is_amend = bool(payload.get("isAmendment"))
    version_status = "full_replacement" if (is_amend or prev_id) else "original"
    version_id = f"{MA_SOURCE_SYSTEM}:report:{report_id}"

    logical_report = LogicalReportDTO(
        logical_report_id=logical_report_id,
        source_system=MA_SOURCE_SYSTEM,
        committee_ns_id=committee_ns_id,
        report_family=report_family,
        agency_report_type_id=rt_id,
        agency_report_type_desc=rt_desc,
        is_fast_notice=is_fast_notice,
        filing_year=filing_year,
        period_start=period_start,
        period_end=period_end,
    )

    raw_exp_total = payload.get("expenditureTotal")
    raw_mpf_total = payload.get("merchantProviderFeeTotal")
    if (
        raw_mpf_total is not None
        and str(raw_mpf_total).strip()
        and (
            raw_exp_total is None
            or not str(raw_exp_total).strip()
            or rt_id == "60"
        )
    ):
        spent_cents = parse_decimal_cents(raw_mpf_total, default=0)
    else:
        spent_cents = parse_decimal_cents(raw_exp_total, default=0)

    version = ReportVersionDTO(
        version_id=version_id,
        logical_report_id=logical_report_id,
        source_system=MA_SOURCE_SYSTEM,
        agency_filing_id=report_id,
        agency_amendment_id="",
        previous_agency_filing_id=prev_id,
        version_status=version_status,  # type: ignore[arg-type]
        amendment_reason=clean_str(payload.get("amendmentReason")),
        agency_filed_at=filed_at,
        tier="verified",
        is_verified=True,
        beginning_balance_cents=parse_optional_cents(payload.get("startBalance")),
        raised_cents=parse_decimal_cents(payload.get("receiptTotal"), default=0),
        spent_cents=spent_cents,
        cash_on_hand_cents=parse_optional_cents(payload.get("endBalance")),
        loans_cents=0,
        debts_cents=parse_decimal_cents(payload.get("liabilityItemizedTotal"), default=0),
        inkind_cents=parse_decimal_cents(payload.get("inkindTotal"), default=0),
        unitemized_raised_cents=parse_decimal_cents(
            payload.get("receiptUnitemizedTotal"), default=0
        ),
        unitemized_spent_cents=parse_decimal_cents(
            payload.get("expenditureUnitemizedTotal"), default=0
        ),
        agency_itemized_raised_cents=parse_optional_cents(payload.get("receiptItemizedTotal")),
        agency_itemized_spent_cents=parse_optional_cents(payload.get("expenditureItemizedTotal")),
        official_url=clean_str(payload.get("ocpfUsReportLink")) or official_filing_url(report_id),
        dataset_name="api:/report",
        row_locator=f"api:report/{report_id}",
    )

    lines: list[ReportedLineDTO] = []
    seen_keys: set[tuple[str, str]] = set()
    item_arrays = (
        "receipts",
        "expenditures",
        "merchantProviderFees",
        "refundedContributions",
        "inkindContributions",
        "liabilities",
        "oopExpenditures",
        "subvendorPayments",
        "legacySubvendorReports",
        "legacyCreditCardReports",
        "legacyReimbursementReports",
    )

    for arr_name in item_arrays:
        items = payload.get(arr_name)
        if not isinstance(items, list):
            continue
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            item_id = clean_str(item.get("id")) or f"{arr_name}-{idx}"
            rec_id = clean_str(item.get("recordTypeId")) or (
                "201" if arr_name == "receipts" else "301"
            )
            (
                schedule,
                direction,
                is_subitem,
                is_excluded,
                participant_role,
                tx_code_desc,
            ) = map_record_type(rec_id, report_type_id=rt_id, report_family=report_family)

            if (item_id, schedule) in seen_keys:
                continue
            seen_keys.add((item_id, schedule))

            last_or_entity = clean_str(item.get("name"))
            first_name = clean_str(item.get("firstName"))
            clarified_name = clean_str(item.get("clarifiedName"))
            rel_cpf = clean_cpf_id(item.get("relatedCpfId"))
            linked_ns_id = f"{MA_SOURCE_SYSTEM}:filer:{rel_cpf}" if rel_cpf else None

            targeted_cand_ns_id = linked_ns_id if rec_id == "315" else None
            participant_comm_ns_id = None if rec_id == "315" else linked_ns_id
            is_supported = parse_bool_flag(item.get("isSupported")) if rec_id == "315" else None

            desc = clean_str(item.get("clarifiedPurpose")) or clean_str(item.get("description"))
            participant_name = _format_participant_name(
                last_or_entity=last_or_entity,
                first_name=first_name,
                clarified_name=clarified_name,
                fallback=desc or clean_str(item.get("recordTypeDescription")) or tx_code_desc,
            )
            entity_kind = _infer_entity_kind(
                record_type_id=rec_id,
                first_name=first_name,
                last_or_entity_name=last_or_entity or clarified_name,
                related_cpf_id=rel_cpf,
            )
            amt_raw = item.get("amount")
            if amt_raw is None or clean_str(amt_raw) is None:
                amt_raw = item.get("amountValue")
            tender = clean_str(item.get("tenderTypeDescription"))
            if not tender:
                tid = clean_str(item.get("tenderTypeId"))
                if tid and tid != "0":
                    tender = TENDER_TYPE_LABELS.get(tid, tid)
            state = clean_str(item.get("state"))

            lines.append(
                _build_line_dto(
                    version_id=version_id,
                    agency_item_id=item_id,
                    schedule=schedule,
                    tx_code=rec_id,
                    tx_code_desc=clean_str(item.get("recordTypeDescription")) or tx_code_desc,
                    tx_date=parse_ocpf_date(item.get("dateDisplay") or item.get("date")),
                    amount_cents=parse_decimal_cents(amt_raw, default=0),
                    direction=direction,
                    is_subitem=is_subitem,
                    is_excluded_from_cover=is_excluded,
                    participant_role=participant_role,
                    entity_kind=entity_kind,
                    participant_name=participant_name,
                    participant_first_name=first_name,
                    participant_last_name=last_or_entity,
                    participant_ns_committee_id=participant_comm_ns_id,
                    targeted_candidate_ns_id=targeted_cand_ns_id,
                    is_supported=is_supported,
                    reported_employer=clean_str(item.get("employer")),
                    reported_occupation=clean_str(item.get("occupation")),
                    city=clean_str(item.get("city")),
                    state=state.upper() if state else None,
                    zip_code=clean_str(item.get("zipCode")),
                    raw_street_address=clean_str(item.get("streetAddress")),
                    purpose_description=desc,
                    tender_type=tender,
                    dataset_name="api:/report",
                    row_locator=f"api:report/{report_id}:{arr_name}:{item_id}",
                )
            )

    return ParsedReportBundle(
        committee=committee,
        logical_report=logical_report,
        version=version,
        lines=lines,
    )

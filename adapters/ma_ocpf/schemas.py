"""Fail-closed per-file TSV header & column schema validators for MA OCPF bulk files."""

from __future__ import annotations

import csv
import sys
from dataclasses import dataclass
from pathlib import Path

from adapters.base import SchemaValidationResult

csv.field_size_limit(min(sys.maxsize, 10 * 1024 * 1024))


@dataclass(frozen=True)
class OcpfFileSchemaSpec:
    file_role: str
    schedule: str | None
    expected_columns: tuple[str, ...]
    require_non_empty_rows: bool = False


ALL_FILERS_COLUMNS: tuple[str, ...] = (
    "CPF ID",
    "Account Type Code",
    "Comm_Name",
    "Is_Candidate_Only",
    "Candidate First Name",
    "Candidate Last Name",
    "Candidate Street Address",
    "Candidate City",
    "Candidate State",
    "Candidate Zip Code",
    "Treasurer First Name",
    "Treasurer Last Name",
    "Comm Street Address",
    "Comm City",
    "Comm State",
    "Comm Zip Code",
    "Chair First Name",
    "Chair Last Name",
    "Organization Date",
    "District Code Sought",
    "Office Type Sought",
    "District Name Sought",
    "District Code Held",
    "Office Type Held",
    "District Name Held",
    "Related Candidate CPF ID",
    "Closed Date",
    "Party Affiliation",
)

REPORTS_COLUMNS: tuple[str, ...] = (
    "Report_ID",
    "GUID",
    "CPF_ID",
    "Filer_CPF_ID",
    "Report_Type_ID",
    "Report_Type_Description",
    "Is_Amendment",
    "Amendment_To_Report_ID",
    "Filing_Date",
    "Reporting_Period",
    "Report_Year",
    "Start_Date",
    "End_Date",
    "Start_Balance",
    "Receipts_Total",
    "Subtotal",
    "Expenditures_Total",
    "End_Balance",
    "Inkinds_Total",
    "Receipts_Unitemized_Total",
    "Receipts_Itemized_Total",
    "Expenditures_Unitemized_Total",
    "Expenditures_Itemized_Total",
    "Inkinds_Unitemized_Total",
    "Inkinds_Itemized_Total",
    "Liabilities_Itemized_Total",
    "Savings_Total",
    "Out_Of_Pocket_Itemized_Total",
    "Out_Of_Pocket_Unitemized_Total",
    "Deposit_Sequence",
    "Reimbursee",
    "Payments_Made",
    "Interest",
    "Account_Name",
    "Check_Number",
    "OCPF_Candidate_First_Name",
    "OCPF_Candidate_Last_Name",
    "OCPF_Full_Name",
    "OCPF_Depository_Bank_Name",
    "OCPF_District_Code",
    "OCPF_Office",
    "OCPF_District",
    "OCPF_Comm_Name",
    "Payment_Date",
    "In_Transit_Adjustment",
    "Vendor_Name",
)

REPORT_ITEMS_COLUMNS: tuple[str, ...] = (
    "Item_ID",
    "Report_ID",
    "Record_Type_ID",
    "Date",
    "Amount",
    "Name",
    "First_Name",
    "Street_Address",
    "City",
    "State",
    "Zip",
    "Description",
    "Related_CPF_ID",
    "Occupation",
    "Employer",
    "Principal_Officer",
    "Tender_Type_ID",
    "Clarified_Name",
    "Clarified_Purpose",
    "Is_Supported",
    "Is_Previous_Year_Receipt",
)

MISC_REPORTS_COLUMNS: tuple[str, ...] = (
    "Misc_Report_ID",
    "Report_Type",
    "Date",
    "Start_Date",
    "Filing_Date",
    "Filing_Entity",
    "Filer_CPF_ID",
    "Filer_Type",
    "Filer_First_Name",
    "Filer_Last_Name",
    "Filer_Street_Address",
    "Filer_City",
    "Filer_State",
    "Filer_Zip_Code",
    "Signatory_Name",
    "Signatory_First_Name",
    "Signatory_Last_Name",
    "Signatory_Title",
    "Position",
    "Expenditure_Total",
    "Receipt_Total",
    "Liability_Total",
    "BQ_Type",
    "State_BQ_Number",
    "State_BQ_Description",
    "Local_BQ_City",
    "Local_BQ_Election_Date",
    "Local_BQ_Number",
    "Local_BQ_Description",
    "Candidates",
)

MISC_ITEMS_COLUMNS: tuple[str, ...] = (
    "Item_ID",
    "Report_ID",
    "Record_Type_ID",
    "Date",
    "Amount",
    "Name",
    "First_Name",
    "Street_Address",
    "City",
    "State",
    "Zip_Code",
    "Description",
    "Related_CPF_ID",
    "Affected_Candidate_Name",
    "Is_Supported",
)

ROLE_ALIAS_MAP: dict[str, str] = {
    "all_filers": "all_filers",
    "filers": "all_filers",
    "reports": "reports",
    "report_items": "report_items",
    "report-items": "report_items",
    "items": "report_items",
    "misc_reports": "misc_reports",
    "misc-reports": "misc_reports",
    "misc_items": "misc_items",
    "misc_report_items": "misc_items",
    "misc-report-items": "misc_items",
}

FILE_SCHEMAS: dict[str, OcpfFileSchemaSpec] = {
    "all_filers": OcpfFileSchemaSpec(
        file_role="all_filers",
        schedule=None,
        expected_columns=ALL_FILERS_COLUMNS,
        require_non_empty_rows=False,
    ),
    "reports": OcpfFileSchemaSpec(
        file_role="reports",
        schedule=None,
        expected_columns=REPORTS_COLUMNS,
        require_non_empty_rows=False,
    ),
    "report_items": OcpfFileSchemaSpec(
        file_role="report_items",
        schedule=None,
        expected_columns=REPORT_ITEMS_COLUMNS,
        require_non_empty_rows=False,
    ),
    "misc_reports": OcpfFileSchemaSpec(
        file_role="misc_reports",
        schedule="ie_misc",
        expected_columns=MISC_REPORTS_COLUMNS,
        require_non_empty_rows=False,
    ),
    "misc_items": OcpfFileSchemaSpec(
        file_role="misc_items",
        schedule="ie_misc",
        expected_columns=MISC_ITEMS_COLUMNS,
        require_non_empty_rows=False,
    ),
}


def canonical_file_role(file_role: str) -> str:
    return ROLE_ALIAS_MAP.get(file_role.strip().lower(), file_role.strip().lower())


def strip_trailing_tab_column(row: list[str], *, has_trailing_tab: bool) -> list[str]:
    """Strip OCPF's single trailing empty tab column when present."""
    if has_trailing_tab and row and row[-1] == "":
        return row[:-1]
    return row


def validate_ocpf_tsv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed TSV schema validator for MA OCPF bulk exports.

    Handles UTF-8 BOM (`utf-8-sig`), OCPF's trailing empty tab column, and
    quote-aware tab-delimited row width checks across all rows in the file.
    """
    canon_role = canonical_file_role(file_role)
    spec = FILE_SCHEMAS.get(canon_role)
    if spec is None:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            errors=[f"Unknown OCPF file_role '{file_role}' (fail-closed)."],
        )

    if not file_path.exists() or not file_path.is_file():
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=spec.schedule,
            expected_columns=list(spec.expected_columns),
            errors=[f"File does not exist: {file_path}"],
        )

    if file_path.stat().st_size == 0:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=spec.schedule,
            expected_columns=list(spec.expected_columns),
            errors=[f"File is empty (0 bytes): {file_path}"],
        )

    errors: list[str] = []
    observed_columns: list[str] = []
    row_count = 0

    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh, delimiter="\t", quotechar='"')
            try:
                raw_header = next(reader)
            except StopIteration:
                return SchemaValidationResult(
                    file_role=file_role,
                    file_path=file_path,
                    is_valid=False,
                    schedule=spec.schedule,
                    expected_columns=list(spec.expected_columns),
                    errors=["Missing header row."],
                )

            has_trailing_tab = bool(raw_header) and raw_header[-1] == ""
            observed_columns = [
                col.strip() for col in strip_trailing_tab_column(raw_header, has_trailing_tab=has_trailing_tab)
            ]
            expected = list(spec.expected_columns)

            if observed_columns != expected:
                missing = [c for c in expected if c not in observed_columns]
                extra = [c for c in observed_columns if c not in expected]
                if missing:
                    errors.append(f"Missing required columns: {missing}")
                if extra:
                    errors.append(f"Unexpected extra columns: {extra}")
                if not missing and not extra:
                    errors.append(
                        f"Column order mismatch: observed {observed_columns} != expected {expected}"
                    )
                return SchemaValidationResult(
                    file_role=file_role,
                    file_path=file_path,
                    is_valid=False,
                    schedule=spec.schedule,
                    expected_columns=expected,
                    observed_columns=observed_columns,
                    row_count=0,
                    errors=errors,
                )

            expected_raw_width = len(raw_header)
            expected_col_count = len(expected)
            for line_num, raw_row in enumerate(reader, start=2):
                if not raw_row:
                    continue
                row_count += 1
                if has_trailing_tab:
                    if len(raw_row) != expected_raw_width or raw_row[-1] != "":
                        errors.append(
                            f"Row {line_num}: expected {expected_raw_width} tab fields (with trailing tab), got {len(raw_row)}"
                        )
                else:
                    if len(raw_row) != expected_col_count:
                        errors.append(
                            f"Row {line_num}: expected {expected_col_count} tab fields, got {len(raw_row)}"
                        )
                if len(errors) >= 10:
                    errors.append("Stopping row validation after 10 structural errors.")
                    break

            if spec.require_non_empty_rows and row_count == 0:
                errors.append(f"File '{file_path.name}' contains header only and 0 data rows.")

    except UnicodeDecodeError as exc:
        errors.append(f"Invalid UTF-8 encoding in {file_path.name}: {exc}")
    except csv.Error as exc:
        errors.append(f"CSV/TSV parse error in {file_path.name}: {exc}")

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=spec.schedule,
        expected_columns=list(spec.expected_columns),
        observed_columns=observed_columns,
        row_count=row_count,
        errors=errors,
    )

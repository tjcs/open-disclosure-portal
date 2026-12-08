"""Fail-closed CSV schema definitions and validators for CT SEEC eCRIS exports."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

# Exact verified CT SEEC eCRIS headers (preserving exact spellings like 'Candidate Middle Intial')
CT_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "receipts_cand": (
        "Committee",
        "Contributor Name",
        "District",
        "Office Sought",
        "Employer",
        "Receipt Type",
        "Committee Type",
        "Transaction Date",
        "File To State",
        "Amount",
        "Receipt State",
        "Occupation",
        "ElectionYear",
        "Contractor Executive Branch",
        "Contractor Legislative Branch",
        "Contractor",
        "Lobbyist",
        "Data Source",
        "Refiled Electronically",
        "Street Address",
        "City",
        "State",
        "zip",
        "Fundraising Event",
        "Report Name",
        "Committee ID",
        "Section Letter",
        "Section Name",
        "Period Start",
        "Period End",
        "Contributor First Name",
        "Contributor Middle Initial",
        "Contributor Last Name",
        "Candidate First Name",
        "Candidate Middle Intial",
        "Candidate Last Name",
        "Report ID",
        "Form",
        "IsReimbursementClaimed",
        "Description",
        "Payment Method",
    ),
    "disbursements_cand": (
        "Committee",
        "Committee Type",
        "Payee",
        "Purpose of Expenditure",
        "Description",
        "Payment Method",
        "Payment Date",
        "Amount",
        "File to State",
        "Period Start",
        "Period End",
        "Election Year",
        "Status",
        "Data Source",
        "Refiled Electronically",
        "Street Address",
        "City",
        "State",
        "Fundraising Event",
        "Report Name",
        "Committee ID",
        "Section Letter",
        "Section Name",
        "Candidate First Name",
        "Candidate Middle Intial",
        "Candidate Last Name",
        "Report ID",
        "Form",
    ),
    "receipts_pac": (
        "Committee",
        "Contributor Name",
        "District",
        "Office Sought",
        "Employer",
        "Receipt Type",
        "Committee Type",
        "Transaction Date",
        "File To State",
        "Amount",
        "Receipt State",
        "Occupation",
        "ElectionYear",
        "Contractor Executive Branch",
        "Contractor Legislative Branch",
        "Contractor",
        "Lobbyist",
        "Data Source",
        "Refiled Electronically",
        "Street Address",
        "City",
        "State",
        "zip",
        "Fundraising Event",
        "Report Name",
        "Committee ID",
        "Section Letter",
        "Section Name",
        "Period Start",
        "Period End",
        "Contributor First Name",
        "Contributor Middle Initial",
        "Contributor Last Name",
        "Report ID",
        "Payment Method",
    ),
    "disbursements_pac": (
        "Committee",
        "Committee Type",
        "Payee",
        "Purpose of Expenditure",
        "Description",
        "Payment Method",
        "Payment Date",
        "Amount",
        "File to State",
        "Period Start",
        "Period End",
        "Election Year",
        "Status",
        "Data Source",
        "Refiled Electronically",
        "Street Address",
        "City",
        "State",
        "Fundraising Event",
        "Report Name",
        "Committee ID",
        "Section Letter",
        "Section Name",
        "Report ID",
    ),
}

CT_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "receipts_cand": "receipts",
    "disbursements_cand": "expenditures",
    "receipts_pac": "receipts",
    "disbursements_pac": "expenditures",
}


def validate_ct_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed CSV header validator for all 4 CT SEEC eCRIS export files."""
    expected_orig = list(CT_REQUIRED_COLUMNS.get(file_role, ()))
    expected_lower = [c.strip().lower() for c in expected_orig]
    schedule = CT_ROLE_TO_SCHEDULE.get(file_role)
    errors: list[str] = []

    if not expected_orig:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=[],
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown CT SEEC file role '{file_role}'"],
        )

    if not file_path.exists():
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected_orig,
            observed_columns=[],
            row_count=0,
            errors=[f"File does not exist: {file_path}"],
        )

    observed: list[str] = []
    row_count = 0
    try:
        with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                errors.append(f"CT SEEC CSV '{file_path.name}' is empty or missing header row")
            else:
                observed = [col.strip() for col in header if col is not None]
                obs_lower_set = {col.lower() for col in observed}
                missing = [
                    orig
                    for orig, low in zip(expected_orig, expected_lower)
                    if low not in obs_lower_set
                ]
                if missing:
                    errors.append(
                        f"Missing required columns for CT SEEC '{file_role}': {', '.join(missing)}"
                    )
                for _ in reader:
                    row_count += 1
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        errors.append(f"Failed to read CT SEEC CSV '{file_path.name}': {exc}")

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=schedule,
        expected_columns=expected_orig,
        observed_columns=observed,
        row_count=row_count,
        errors=errors,
    )

"""Fail-closed CSV schema validation for Wisconsin Ethics Commission CFIS bulk exports."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

WI_REQUIRED_COLUMNS: dict[str, list[str]] = {
    "committees": [
        "Registrant ID",
        "Registrant Name",
        "Registrant Address",
        "Registrant Email",
        "Registrant Phone",
        "Registrant Registration date",
        "Registrant Type",
        "Candidate Name",
        "Registrant Party",
        "Registrant Status",
        "Reports submitted",
        "Exempt",
        "Has a segregated fund",
        "Ballot events",
    ],
    "reports": [
        "ID",
        "Updated at",
        "Report name",
        "Filing period",
        "Period start",
        "Period end",
        "Registrant ID",
        "Registrant Name",
        "Registrant Address",
        "Registrant Email",
        "Registrant Phone",
        "Registrant Registration date",
        "Registrant Type",
        "Registrant Party",
        "Number of transactions",
        "Number of submissions",
        "Amended",
    ],
    "transactions": [
        "ID",
        "Date",
        "Amount",
        "Comment",
        "Contributor Entity ID (-> Related Payer Entity ID if applicable)",
        "Contributor Name (-> Related Payer Name if applicable)",
        "Contributor Entity Type",
        "Contributor Address 1",
        "Contributor Address 2",
        "Contributor City",
        "Contributor State",
        "Contributor Zip",
        "Contributor Occupation",
        "Payee Entity ID",
        "Payee Name",
        "Payee Entity Type",
        "Payee Address 1",
        "Payee Address 2",
        "Payee City",
        "Payee State",
        "Payee Zip",
        "Transaction Type ID",
        "Transaction Type",
        "Transaction Category ID",
        "Transaction Category",
        "Transaction Purpose ID",
        "Transaction Purpose",
        "Related Entity ID",
        "Related Entity",
        "Related Entity Type",
        "Related Entity Address 1",
        "Related Entity Address 2",
        "Related Entity City",
        "Related Entity State",
        "Related Entity Zip",
        "Final Recipient ID",
        "Final Recipient",
        "Final Recipient Type",
        "Final Recipient Address 1",
        "Final Recipient Address 2",
        "Final Recipient City",
        "Final Recipient State",
        "Final Recipient Zip",
        "Communication Date",
        "Support Stance",
        "Related Ballot Event Name",
        "Related Office",
        "Related District",
        "Registrant ID",
        "Registrant Name",
        "Registrant Address",
        "Registrant Type",
        "Registrant Party",
        "Reports",
    ],
}

WI_ROLE_SCHEDULES: dict[str, str | None] = {
    "committees": None,
    "reports": None,
    "transactions": "transactions",
}


def _iter_csv_paths(file_path: Path) -> list[Path]:
    """Support either a single CSV file or a directory of chunked transaction CSVs."""
    if file_path.is_dir():
        return sorted(p for p in file_path.glob("*.csv") if p.is_file())
    return [file_path] if file_path.is_file() else []


def validate_wi_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed header and non-empty validator for Wisconsin Ethics CFIS CSV files."""
    expected = WI_REQUIRED_COLUMNS.get(file_role)
    schedule = WI_ROLE_SCHEDULES.get(file_role)
    if expected is None:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            errors=[f"Unknown Wisconsin Ethics file_role: '{file_role}'"],
        )

    csv_paths = _iter_csv_paths(file_path)
    if not csv_paths:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            errors=[f"File or chunk directory missing/empty: {file_path}"],
        )

    observed: list[str] = []
    errors: list[str] = []
    row_count = 0

    for idx, cpath in enumerate(csv_paths):
        if cpath.stat().st_size == 0:
            errors.append(f"Empty CSV file: {cpath.name}")
            continue
        with cpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            try:
                hdr = [c.strip() for c in next(reader)]
            except StopIteration:
                errors.append(f"Empty CSV file (no header): {cpath.name}")
                continue
            if idx == 0:
                observed = hdr
            elif hdr != observed:
                errors.append(f"Header mismatch in chunk {cpath.name}")
            missing = [col for col in expected if col not in set(hdr)]
            if missing and idx == 0:
                errors.append(f"Missing required columns for '{file_role}': {missing}")
            for row in reader:
                if any(cell.strip() for cell in row):
                    row_count += 1

    if row_count == 0 and not errors:
        errors.append(f"File '{file_path.name}' contains zero data rows")

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=observed,
        row_count=row_count,
        errors=errors,
    )

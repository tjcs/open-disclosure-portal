"""Fail-closed CSV schema validation for Iowa Data Hub IECDB bulk exports."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

from adapters.base import SchemaValidationResult

IA_REQUIRED_COLUMNS: dict[str, list[str]] = {
    "contributions": [
        "contribution_received_date",
        "committee_cd",
        "committee_type",
        "committee_nm",
        "transaction_type",
        "first_nm",
        "last_nm",
        "address_line_1",
        "address_line_2",
        "city",
        "state",
        "zip_code",
        "amount",
        "check_number",
        "contr_committee_cd",
        "organization_nm",
    ],
    "expenditures": [
        "calendar_date",
        "transaction_type",
        "committee_cd",
        "committee_type",
        "committee_nm",
        "organization_nm",
        "address_line_1",
        "city",
        "state_cd",
        "zip_code",
        "amount",
        "check_number",
        "first_nm",
        "last_nm",
        "address_line_2",
        "rec_committee_cd",
    ],
    "independent_expenditures": [
        "organization_name",
        "organization_city",
        "organization_state",
        "organization_zip",
        "organization_email",
        "contact_first_name",
        "contact_last_name",
        "expenditure_date",
        "amount",
        "type_of_communication",
        "vendor",
        "dist_date",
        "for_candidate",
        "signed_date",
        "contact_email",
        "position",
        "is_corp",
        "description_of_communication",
        "against_candidate",
        "for_ballot",
        "against_ballot",
    ],
}

IA_ROLE_SCHEDULES: dict[str, str] = {
    "contributions": "contributions",
    "expenditures": "expenditures",
    "independent_expenditures": "ie_direct",
}


def _read_csv_header_and_count(file_path: Path) -> tuple[list[str], int, list[str]]:
    """Read header columns and count non-empty data rows from a CSV or ZIP of CSVs."""
    errors: list[str] = []
    headers: list[str] = []
    row_count = 0

    if zipfile.is_zipfile(file_path):
        with zipfile.ZipFile(file_path) as zf:
            csv_members = sorted(m for m in zf.namelist() if m.lower().endswith(".csv"))
            if not csv_members:
                return [], 0, [f"ZIP archive {file_path.name} contains no .csv members"]
            for idx, member in enumerate(csv_members):
                with zf.open(member) as raw_fh:
                    text_fh = io.TextIOWrapper(
                        raw_fh, encoding="utf-8-sig", errors="replace", newline=""
                    )
                    reader = csv.reader(text_fh)
                    try:
                        hdr = [c.strip() for c in next(reader)]
                    except StopIteration:
                        errors.append(f"Empty CSV member {member} inside {file_path.name}")
                        continue
                    if idx == 0:
                        headers = hdr
                    elif hdr != headers:
                        errors.append(
                            f"Header mismatch in member {member}: expected {headers}, got {hdr}"
                        )
                    for row in reader:
                        if any(cell.strip() for cell in row):
                            row_count += 1
        return headers, row_count, errors

    with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        try:
            headers = [c.strip() for c in next(reader)]
        except StopIteration:
            return [], 0, [f"Empty CSV file: {file_path.name}"]
        for row in reader:
            if any(cell.strip() for cell in row):
                row_count += 1
    return headers, row_count, errors


def validate_ia_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed header and non-empty validator for Iowa Data Hub CSV/ZIP exports."""
    expected = IA_REQUIRED_COLUMNS.get(file_role)
    schedule = IA_ROLE_SCHEDULES.get(file_role)
    if expected is None:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            errors=[f"Unknown Iowa IECDB file_role: '{file_role}'"],
        )

    if not file_path.exists() or file_path.stat().st_size == 0:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            errors=[f"File missing or empty: {file_path}"],
        )

    observed, row_count, read_errors = _read_csv_header_and_count(file_path)
    errors = list(read_errors)
    observed_set = set(observed)
    missing = [col for col in expected if col not in observed_set]
    if missing:
        errors.append(f"Missing required columns for '{file_role}': {missing}")
    if row_count == 0:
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

"""Fail-closed CSV schema definitions and validators for NM SOS CFIS exports."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

NM_ZIAFILE_CUTOVER_WARNING = (
    "New Mexico CFIS is scheduled to migrate to the ZiaFile platform in March 2027; "
    "schema or endpoint drift likely reflects the March 2027 ZiaFile platform cutover."
)

NM_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "contributions": (
        "OrgID",
        "Transaction Amount",
        "Transaction Date",
        "Last Name",
        "First Name",
        "Middle Name",
        "Prefix",
        "Suffix",
        "Contributor Address Line 1",
        "Contributor Address Line 2",
        "Contributor City",
        "Contributor State",
        "Contributor Zip Code",
        "Description",
        "Check Number",
        "Transaction ID",
        "Filed Date",
        "Election",
        "Report Name",
        "Start of Period",
        "End of Period",
        "Contributor Code",
        "Contribution Type",
        "Report Entity Type",
        "Committee Name",
        "Candidate Last Name",
        "Candidate First Name",
        "Candidate Middle Name",
        "Candidate Prefix",
        "Candidate Suffix",
        "Amended",
        "Contributor Employer",
        "Contributor Occupation",
        "Occupation Comment",
        "Employment Information Requested",
    ),
    "expenditures": (
        "OrgID",
        "Expenditure Amount",
        "Expenditure Date",
        "Payee Last Name",
        "Payee First Name",
        "Payee Middle Name",
        "Payee Prefix",
        "Payee Suffix",
        "Payee Address 1",
        "Payee Address 2",
        "Payee City",
        "Payee State",
        "Payee Zip Code",
        "Description",
        "Expenditure ID",
        "Filed Date",
        "Election",
        "Report Name",
        "Start of Period",
        "End of Period",
        "Purpose",
        "Expenditure Type",
        "Reason",
        "Stance",
        "Report Entity Type",
        "Committee Name",
        "Candidate Last Name",
        "Candidate First Name",
        "Candidate Middle Name",
        "Candidate Prefix",
        "Candidate Suffix",
        "Amended",
    ),
}

NM_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "contributions": "receipts",
    "expenditures": "expenditures",
}


def validate_nm_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed CSV header validator for NM SOS CFIS (`CON_{year}.csv` & `EXP_{year}.csv`).

    Emits an explicit error referencing New Mexico's scheduled March 2027 ZiaFile platform
    cutover if headers or file roles drift.
    """
    expected_orig = list(NM_REQUIRED_COLUMNS.get(file_role, ()))
    expected_lower = [c.strip().lower() for c in expected_orig]
    schedule = NM_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[
                f"Unknown NM CFIS file role '{file_role}'. {NM_ZIAFILE_CUTOVER_WARNING}"
            ],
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
            errors=[
                f"NM CFIS file does not exist: {file_path}. {NM_ZIAFILE_CUTOVER_WARNING}"
            ],
        )

    observed: list[str] = []
    row_count = 0
    try:
        with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            first_line = fh.readline()
            if not first_line or not first_line.strip():
                errors.append(
                    f"NM CFIS CSV '{file_path.name}' is empty or missing header row. "
                    f"{NM_ZIAFILE_CUTOVER_WARNING}"
                )
            else:
                header = next(csv.reader([first_line.rstrip("\r\n")]), [])
                observed = [col.strip() for col in header if col is not None]
                obs_lower_set = {col.lower() for col in observed}
                missing = [
                    orig
                    for orig, low in zip(expected_orig, expected_lower)
                    if low not in obs_lower_set
                ]
                if missing:
                    errors.append(
                        f"Missing required columns for NM CFIS '{file_role}': {', '.join(missing)}. "
                        f"{NM_ZIAFILE_CUTOVER_WARNING}"
                    )
                for raw in fh:
                    if raw.strip():
                        row_count += 1
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        errors.append(
            f"Failed to read NM CFIS CSV '{file_path.name}': {exc}. {NM_ZIAFILE_CUTOVER_WARNING}"
        )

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

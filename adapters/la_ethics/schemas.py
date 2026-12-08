"""Fail-closed per-file CSV schema definitions and validator for Louisiana Board of Ethics."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

# Required columns per Louisiana bulk CSV role.
# NOTE: Live upstream Contributions_2024_to_2027.csv has a double-'r' typo `ContributorrState`.
# We validate `LA_CONTRIBUTOR_STATE_ALIASES` fail-closed so either the live typo OR a future
# upstream fix (`ContributorState`) validates while rejecting any truly missing state column.
LA_CONTRIBUTOR_STATE_ALIASES: tuple[str, ...] = ("ContributorrState", "ContributorState")

LA_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "contributions": (
        "FilerNumber",
        "FilerLastName",
        "FilerFirstName",
        "ReportCode",
        "ReportType",
        "ReportNumber",
        "ContributorTypeCode",
        "ContributorName",
        "ContributorAddr1",
        "ContributorAddr2",
        "ContributorCity",
        "ContributorrState",
        "ContributorZip",
        "ContributionType",
        "ContributionDescription",
        "ContributionDate",
        "ContributionAmt",
        "ContributionDesignatedElectionAdditionInfo",
    ),
    "expenditures": (
        "FilerNumber",
        "FilerLastName",
        "FilerFirstName",
        "ReportCode",
        "ReportType",
        "ReportNumber",
        "Schedule",
        "RecipientName",
        "RecipientAddr1",
        "RecipientAddr2",
        "RecipientCity",
        "RecipientState",
        "RecipientZip",
        "ExpenditureDescription",
        "CandidateBeneficiary",
        "ExpenditureDate",
        "ExpenditureAmt",
    ),
    "loans": (
        "FilerNumber",
        "FilerLastName",
        "FilerFirstName",
        "ReportCode",
        "ReportType",
        "ReportNumber",
        "ContributorTypeCode",
        "LoanHolderName",
        "LoanHolderAddr1",
        "LoanHolderAddr2",
        "LoanHolderCity",
        "LoanHolderState",
        "LoanHolderZip",
        "LoanDate",
        "LoanAmt",
        "LoanRate",
    ),
}

LA_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "contributions": "receipts",
    "expenditures": "expenditures",
    "loans": "loans",
}


def validate_la_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed streaming CSV header validator for Louisiana Ethics bulk CSV exports."""
    expected = list(LA_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = LA_ROLE_TO_SCHEDULE.get(file_role)
    errors: list[str] = []

    if not expected:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=[],
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown LA Ethics file_role '{file_role}'"],
        )

    if not file_path.exists():
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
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
                errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
            else:
                observed = [col.strip() for col in header if col is not None]
                obs_set = set(observed)
                missing: list[str] = []
                for col in expected:
                    if file_role == "contributions" and col == "ContributorrState":
                        if not any(alias in obs_set for alias in LA_CONTRIBUTOR_STATE_ALIASES):
                            missing.append("ContributorrState|ContributorState")
                    elif col not in obs_set:
                        missing.append(col)
                if missing:
                    errors.append(
                        f"Missing required columns for LA Ethics '{file_role}': {', '.join(missing)}"
                    )
                for row in reader:
                    if not row or (len(row) == 1 and row[0] == ""):
                        continue
                    row_count += 1
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        errors.append(f"Failed to read LA Ethics CSV '{file_path.name}': {exc}")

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

"""Fail-closed CSV schema definitions and validators for Kentucky KREF exports."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

KY_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "organizations": (
        "organization name",
        "organization type",
        "candidate first name",
        "candidate last name",
        "ballot measure",
        "political view",
        "office sought",
        "location",
        "election date",
        "election type",
        "chair name",
        "chair address 1",
        "chair address 2",
        "chair city",
        "chair state",
        "chair phone",
        "treasurer name",
        "treasurer address 1",
        "treasurer address 2",
        "treasurer city",
        "treasurer state",
        "treasurer phone",
        "contact name",
        "contact address 1",
        "contact address 2",
        "contact city",
        "contact state",
        "contact phone",
        "is active",
    ),
    "candidates": (
        "last name",
        "first name",
        "office sought",
        "is active",
        "location",
        "election date",
        "election type",
        "exemption status",
        "total receipts",
        "total disburse",
    ),
    "contributors": (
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
        "exemption status",
        "othertext",
        "address 1",
        "address 2",
        "city",
        "state",
        "zip",
        "amount",
        "contribution type",
        "contribution mode",
        "occupation",
        "other occupation",
        "employer",
        "spouse prefix",
        "spouse last name",
        "spouse first name",
        "spouse middle initial",
        "spouse suffix",
        "spouse occupation",
        "spouse employer",
        "number of contributors",
        "in kind description",
        "receipt date",
        "statement type",
    ),
    "expenditures": (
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
    ),
    "independent_expenditures": (
        "to whome made",
        "name",
        "date",
        "candidate name",
        "support / oppose",
        "office / ballot measure",
        "election date",
        "amount",
    ),
}

KY_SCHEMA_SCHEDULE: dict[str, str | None] = {
    "organizations": None,
    "candidates": None,
    "contributors": "receipts",
    "expenditures": "expenditures",
    "independent_expenditures": "ie_direct",
}


def resolve_ky_schema_kind(file_role: str) -> str | None:
    """Map dynamic per-election or calendar file_role names to a canonical KREF schema kind."""
    role = (file_role or "").strip().lower()
    if role == "organizations":
        return "organizations"
    if role == "candidates" or role.startswith("candidates_"):
        return "candidates"
    if role == "contributors" or role == "contributors_org" or role.startswith("contributors_"):
        return "contributors"
    if role == "expenditures" or role == "expenditures_cal" or role.startswith("expenditures_"):
        return "expenditures"
    if role == "independent_expenditures" or role.startswith("independent_expenditures_"):
        return "independent_expenditures"
    return None


def validate_ky_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed header and column validator for Kentucky KREF CSV exports."""
    schema_kind = resolve_ky_schema_kind(file_role)
    expected = list(KY_REQUIRED_COLUMNS.get(schema_kind or "", ()))
    schedule = KY_SCHEMA_SCHEDULE.get(schema_kind or "")

    if schema_kind is None:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=None,
            expected_columns=[],
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown Kentucky KREF file_role '{file_role}'"],
        )

    if not file_path.exists() or file_path.stat().st_size == 0:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"File is missing or empty: {file_path}"],
        )

    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            raw_header = next(reader, None)
            if not raw_header:
                return SchemaValidationResult(
                    file_role=file_role,
                    file_path=file_path,
                    is_valid=False,
                    schedule=schedule,
                    expected_columns=expected,
                    observed_columns=[],
                    row_count=0,
                    errors=["CSV file has no header row"],
                )
            observed = [col.strip().lower() for col in raw_header]
            row_count = sum(1 for row in reader if any(cell.strip() for cell in row))
    except (OSError, csv.Error, UnicodeDecodeError) as exc:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"Failed to read CSV file: {exc}"],
        )

    observed_set = set(observed)
    missing = [col for col in expected if col not in observed_set]
    errors: list[str] = []
    if missing:
        errors.append(f"Missing required columns for {file_role}: {', '.join(missing)}")

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=not errors,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=observed,
        row_count=row_count,
        errors=errors,
    )

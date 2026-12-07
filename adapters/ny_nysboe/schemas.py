"""Fail-closed per-file CSV schema definitions and validators for NY State Open Data (NYSBOE)."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

NY_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "filers": (
        "filer_id",
        "filer_name",
        "compliance_type_desc",
        "filer_type_desc",
        "filer_status",
        "committee_type_desc",
    ),
    "disclosures": (
        "filer_id",
        "cand_comm_name",
        "election_year",
        "election_type",
        "report_type",
        "filing_abbrev",
        "filing_desc",
        "r_amend",
        "filing_sched_abbrev",
        "org_amt",
        "r_itemized",
        "filing_trans_id",
    ),
}

NY_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "filers": None,
    "disclosures": "receipts",
}


def validate_ny_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed CSV header validator for NY Open Data NYSBOE exports (`7x2g-h32p` & `e9ss-239a`).
    """
    expected = list(NY_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = NY_ROLE_TO_SCHEDULE.get(file_role)
    errors: list[str] = []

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
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
            else:
                observed = [col.strip().lower() for col in header if col is not None]
                obs_set = set(observed)
                missing = [col for col in expected if col not in obs_set]
                if missing:
                    errors.append(
                        f"Missing required columns for NY NYSBOE '{file_role}': {', '.join(missing)}"
                    )
                for _ in reader:
                    row_count += 1
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        errors.append(f"Failed to read NY NYSBOE CSV '{file_path.name}': {exc}")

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

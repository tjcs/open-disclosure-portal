"""Fail-closed CSV schema definitions and validators for Hawaii CSC Socrata exports."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

HI_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "cand_contributions": (
        "candidate_name",
        "contributor_type",
        "contributor_name",
        "date",
        "amount",
        "street_address_1",
        "street_address_2",
        "city",
        "state",
        "zip_code",
        "non_monetary_yes_or_no",
        "office",
        "district",
        "county",
        "party",
        "reg_no",
        "election_period",
    ),
    "cand_expenditures": (
        "candidate_name",
        "vendor_type",
        "vendor_name",
        "date",
        "amount",
        "expenditure_category",
        "purpose_of_expenditure",
        "address_1",
        "address_2",
        "city",
        "state",
        "zip_code",
        "office",
        "district",
        "county",
        "party",
        "reg_no",
        "election_period",
    ),
    "nc_contributions": (
        "noncandidate_committee_name",
        "contributor_type",
        "contributor_name",
        "date",
        "amount",
        "address_1",
        "address_2",
        "city",
        "state",
        "zip_code",
        "non_monetary_yes_or_no",
        "reg_no",
        "election_period",
    ),
    "nc_expenditures": (
        "noncandidate_committee_name",
        "vendor_type",
        "vendor_name",
        "date",
        "amount",
        "expenditure_category",
        "purpose_of_expenditure",
        "independent_expenditure",
        "candidate_name_s",
        "support_oppose",
        "address_1",
        "address_2",
        "city",
        "state",
        "zip_code",
        "reg_no",
        "election_period",
    ),
    "cand_loans": (
        "candidate_name",
        "lender_type",
        "lender_name",
        "date",
        "amount",
        "loan_type",
        "loan_source",
        "purpose_of_loan",
        "repay_amount",
        "loan_id",
        "forgiven",
        "address_1",
        "address_2",
        "city",
        "state",
        "zip_code",
        "office",
        "district",
        "county",
        "party",
        "reg_no",
        "election_period",
    ),
    "cand_other_receipts": (
        "candidate_name",
        "source_type",
        "source_name",
        "date",
        "amount",
        "other_receipt_category",
        "other_receipt_description",
        "address_1",
        "address_2",
        "city",
        "state",
        "zip_code",
        "office",
        "district",
        "county",
        "party",
        "reg_no",
        "election_period",
    ),
}

HI_ROLE_SCHEDULE: dict[str, str | None] = {
    "cand_contributions": "receipts",
    "cand_expenditures": "expenditures",
    "nc_contributions": "receipts",
    "nc_expenditures": "expenditures",
    "cand_loans": "loans",
    "cand_other_receipts": "receipts",
}


def validate_hi_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed header and column validator for Hawaii CSC Socrata CSV snapshots."""
    expected = list(HI_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = HI_ROLE_SCHEDULE.get(file_role)

    if file_role not in HI_REQUIRED_COLUMNS:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown Hawaii CSC file_role '{file_role}'"],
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
            row_count = sum(1 for row in reader if row)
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

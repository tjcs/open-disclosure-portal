"""Fail-closed CSV & JSON schema definitions for Georgia PeachFile (`ga_peachfile`)."""

from __future__ import annotations

from pathlib import Path

from adapters._ethics_portal.schemas import (
    validate_ethics_csv_schema,
    validate_ethics_json_schema,
)
from adapters.base import SchemaValidationResult

GA_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "tcon": (
        "Filing Entity ID",
        "Filing Entity Name",
        "Transaction Id",
        "Transaction Type",
        "Transaction Sub Type",
        "Contributor Last Name",
        "Contributor Address Line 1",
        "Contributor Address City",
        "Contributor Address State",
        "Contributor Address Zip Code",
        "Person Responsible for Loan Repayment Address line 1",
        "Transaction Date",
        "Transaction Amount",
        "Amended",
        "Disclosure Report Name",
        "Report Filed Date",
    ),
    "texp": (
        "Filing Entity Id",
        "Filing Entity Name",
        "Transaction ID",
        "Transaction Type",
        "Transaction Sub Type",
        "Payee Last Name",
        "Payee Address Line 1",
        "Payee Address City",
        "Payee Address State",
        "Payee Address Zip Code",
        "End Recipient Address 1",
        "End Recipient Transaction Amount",
        "Candidate/Measure Mentioned in the Independent Expenditure",
        "Stance",
        "Transaction Date",
        "Transaction Amount",
        "Amended",
        "Report Name",
        "Report Filed Date",
    ),
    "tinvt": (
        "Filing Entity Id",
        "Filing Entity Name",
        "Transaction ID",
        "Transaction Type",
        "Institution/Person Holding Account Details Address 1",
        "Institution/Person Holding Account Details City",
        "Institution/Person Holding Account Details State",
        "Institution/Person Holding Account Details Zip Code",
        "Transaction Date",
        "Investment Transaction Amount",
        "Amended",
        "Report Name",
        "Report Filed Date",
    ),
}

GA_REQUIRED_CATALOG_FIELDS: dict[str, tuple[str, ...]] = {
    "catalog": (
        "filerReportGuid",
        "filerEntityId",
        "reportName",
        "filedDate",
        "reportType",
    ),
}

GA_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "catalog": None,
    "tcon": "receipts",
    "texp": "expenditures",
    "tinvt": "investments",
}


def validate_ga_file_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed schema validator for Georgia PeachFile bulk CSVs and report catalog JSON."""
    if file_role == "catalog":
        return validate_ethics_json_schema(
            file_role,
            file_path,
            required_fields=GA_REQUIRED_CATALOG_FIELDS,
            role_to_schedule=GA_ROLE_TO_SCHEDULE,
            source_label="GA PeachFile",
        )
    return validate_ethics_csv_schema(
        file_role,
        file_path,
        required_columns=GA_REQUIRED_COLUMNS,
        role_to_schedule=GA_ROLE_TO_SCHEDULE,
        source_label="GA PeachFile",
    )

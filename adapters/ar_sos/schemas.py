"""Fail-closed CSV & JSON schema definitions for Arkansas SOS (`ar_sos`)."""

from __future__ import annotations

from pathlib import Path

from adapters._ethics_portal.schemas import (
    validate_ethics_csv_schema,
    validate_ethics_json_schema,
)
from adapters.base import SchemaValidationResult

AR_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "tcon": (
        "Filing Entity ID",
        "Entity Name",
        "FilerType",
        "Transaction Type",
        "Transaction Sub Type",
        "Funding Source / Loan Source Type",
        "Source Name",
        "Source Address",
        "Employer Name",
        "Occupation",
        "Transaction Date",
        "Transaction Amount",
        "Transaction ID",
        "Guarantor Name",
        "Guarantor Address",
        "Report Filed Date",
        "Report Name",
        "Amended",
    ),
    "texp": (
        "Filing Entity ID",
        "Entity Name",
        "FilerType",
        "Transaction Type",
        "Transaction Sub Type",
        "Payee Type",
        "Payee Name",
        "Payee Address",
        "Transaction Date",
        "Transaction Amount",
        "Transaction Description",
        "Transaction ID",
        "Transaction Category",
        "Report Filed Date",
        "Report Name",
        "Amended",
    ),
}

AR_REQUIRED_CATALOG_FIELDS: dict[str, tuple[str, ...]] = {
    "catalog": (
        "filerReportGuid",
        "filerEntityID",
        "reportName",
        "filedDate",
        "reportType",
    ),
}

AR_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "catalog": None,
    "tcon": "receipts",
    "texp": "expenditures",
}


def validate_ar_file_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed schema validator for Arkansas SOS bulk CSVs and report catalog JSON."""
    if file_role == "catalog":
        return validate_ethics_json_schema(
            file_role,
            file_path,
            required_fields=AR_REQUIRED_CATALOG_FIELDS,
            role_to_schedule=AR_ROLE_TO_SCHEDULE,
            source_label="AR SOS",
        )
    return validate_ethics_csv_schema(
        file_role,
        file_path,
        required_columns=AR_REQUIRED_COLUMNS,
        role_to_schedule=AR_ROLE_TO_SCHEDULE,
        source_label="AR SOS",
    )

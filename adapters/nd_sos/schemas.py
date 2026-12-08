"""Fail-closed per-file schema validation for North Dakota SOS CFRS (`nd_sos`) exports."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from adapters.base import SchemaValidationResult

ND_JSON_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "filed_reports": (
        "orgID",
        "reportID",
        "reportVersionID",
        "registrantID",
        "reportFormType",
        "filedDate",
        "reportStatus",
    ),
    "committees": (
        "orgID",
        "entityId",
        "orgType",
    ),
    "transactions": (
        "transactionID",
        "entityID",
        "transactionAmount",
        "transactionDate",
        "transactionTypeDesc",
        "documentBarCode",
    ),
}

ND_AMEND_HISTORY_ITEM_FIELDS: tuple[str, ...] = (
    "reportID",
    "reportVersionID",
    "filedDate",
    "reportStatus",
)

ND_CSV_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "contributions_csv": (
        "RegistrantID",
        "CommitteeName",
        "CandidateName",
        "TransactionType",
        "TransactionCategory",
        "TransactionDate",
        "TransactionAmount",
        "ContributorPayeeType",
        "ContributorPayeeName",
        "ContributorAddress",
        "EmployerName",
        "FiledDate",
    ),
    "expenditures_csv": (
        "RegistrantID",
        "CommitteeName",
        "CandidateName",
        "TransactionType",
        "ExpenditureType",
        "ExpenditurePurpose",
        "TransactionDate",
        "TransactionAmount",
        "RecipientType",
        "RecipientName",
        "RecipientAddress",
        "FiledDate",
    ),
    "reporting_schedule_csv": (
        "ElectionName",
        "ReportingCycle",
        "ReportingPeriodDescription",
        "FormType",
        "ReportType",
        "BeginDate",
        "Enddate",
        "DueDate",
    ),
}

ND_ROLE_SCHEDULES: dict[str, str | None] = {
    "filed_reports": None,
    "amend_history": None,
    "committees": None,
    "transactions": None,
    "contributions_csv": "receipts",
    "expenditures_csv": "disbursements",
    "reporting_schedule_csv": None,
}


def iter_nd_csv_rows(file_path: Path) -> Iterator[dict[str, str]]:
    """Stream normalized CSV rows from a North Dakota CFRS bulk CSV file."""
    with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            if not row:
                continue
            cleaned: dict[str, str] = {}
            for k, v in row.items():
                if k is None:
                    continue
                cleaned[k.strip()] = (v or "").replace("\x00", "").strip()
            yield cleaned


def _validate_json_list_role(
    file_role: str,
    file_path: Path,
    required_fields: tuple[str, ...],
) -> SchemaValidationResult:
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            expected_columns=list(required_fields),
            errors=[f"Failed to parse JSON for role '{file_role}': {exc}"],
        )

    if not isinstance(raw, list):
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            expected_columns=list(required_fields),
            errors=[f"Expected JSON list for role '{file_role}', got {type(raw).__name__}"],
        )

    if not raw:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=True,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            expected_columns=list(required_fields),
            observed_columns=[],
            row_count=0,
        )

    sample = raw[0]
    if not isinstance(sample, dict):
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            expected_columns=list(required_fields),
            errors=[f"First item in '{file_role}' is not a JSON object"],
        )

    observed = sorted(str(k) for k in sample.keys())
    observed_set = set(observed)
    missing = [col for col in required_fields if col not in observed_set]
    if missing:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            expected_columns=list(required_fields),
            observed_columns=observed,
            row_count=len(raw),
            errors=[f"Missing required JSON fields in '{file_role}': {', '.join(missing)}"],
        )

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=True,
        schedule=ND_ROLE_SCHEDULES.get(file_role),
        expected_columns=list(required_fields),
        observed_columns=observed,
        row_count=len(raw),
    )


def _validate_amend_history_role(file_path: Path) -> SchemaValidationResult:
    try:
        raw = json.loads(file_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return SchemaValidationResult(
            file_role="amend_history",
            file_path=file_path,
            is_valid=False,
            schedule=None,
            expected_columns=list(ND_AMEND_HISTORY_ITEM_FIELDS),
            errors=[f"Failed to parse amend_history JSON: {exc}"],
        )

    if not isinstance(raw, dict):
        return SchemaValidationResult(
            file_role="amend_history",
            file_path=file_path,
            is_valid=False,
            schedule=None,
            expected_columns=list(ND_AMEND_HISTORY_ITEM_FIELDS),
            errors=[f"Expected JSON object for 'amend_history', got {type(raw).__name__}"],
        )

    total_entries = 0
    observed: list[str] = []
    errors: list[str] = []
    for rep_id, entries in raw.items():
        if not isinstance(entries, list):
            errors.append(f"amend_history[{rep_id!r}] must be a list")
            break
        total_entries += len(entries)
        for item in entries:
            if not isinstance(item, dict):
                errors.append(f"amend_history[{rep_id!r}] contains non-object entry")
                break
            if not observed:
                observed = sorted(str(k) for k in item.keys())
            missing = [f for f in ND_AMEND_HISTORY_ITEM_FIELDS if f not in item]
            if missing:
                errors.append(
                    f"amend_history[{rep_id!r}] missing required fields: {', '.join(missing)}"
                )
                break
        if errors:
            break

    return SchemaValidationResult(
        file_role="amend_history",
        file_path=file_path,
        is_valid=not errors,
        schedule=None,
        expected_columns=list(ND_AMEND_HISTORY_ITEM_FIELDS),
        observed_columns=observed,
        row_count=total_entries,
        errors=errors,
    )


def _validate_csv_role(
    file_role: str,
    file_path: Path,
    required_columns: tuple[str, ...],
) -> SchemaValidationResult:
    schedule = ND_ROLE_SCHEDULES.get(file_role)
    try:
        with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            raw_header = next(reader, None)
            if not raw_header:
                return SchemaValidationResult(
                    file_role=file_role,
                    file_path=file_path,
                    is_valid=False,
                    schedule=schedule,
                    expected_columns=list(required_columns),
                    errors=[f"CSV file '{file_path.name}' is empty (missing header row)"],
                )
            observed = [col.strip() for col in raw_header]
            observed_norm = {col.lower() for col in observed}
            missing = [col for col in required_columns if col.lower() not in observed_norm]
            row_count = sum(1 for row in reader if any(cell.strip() for cell in row))
    except OSError as exc:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=list(required_columns),
            errors=[f"Unable to read CSV '{file_path}': {exc}"],
        )

    if missing:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=list(required_columns),
            observed_columns=observed,
            row_count=row_count,
            errors=[f"Missing required CSV columns in '{file_role}': {', '.join(missing)}"],
        )

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=True,
        schedule=schedule,
        expected_columns=list(required_columns),
        observed_columns=observed,
        row_count=row_count,
    )


def validate_nd_file_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed per-file schema validator for North Dakota SOS CFRS roles."""
    if not file_path.exists():
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=ND_ROLE_SCHEDULES.get(file_role),
            errors=[f"File does not exist: {file_path}"],
        )

    if file_role == "amend_history":
        return _validate_amend_history_role(file_path)

    if file_role in ND_JSON_REQUIRED_FIELDS:
        return _validate_json_list_role(file_role, file_path, ND_JSON_REQUIRED_FIELDS[file_role])

    if file_role in ND_CSV_REQUIRED_COLUMNS:
        return _validate_csv_role(file_role, file_path, ND_CSV_REQUIRED_COLUMNS[file_role])

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=False,
        errors=[f"Unknown North Dakota SOS file role: '{file_role}'"],
    )

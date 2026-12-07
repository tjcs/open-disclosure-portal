"""Fail-closed per-file schema definitions and validators for Washington PDC Socrata JSON exports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from adapters.base import SchemaValidationResult

WA_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "committees": (
        "committee_id",
        "filer_id",
        "filer_name",
        "election_year",
    ),
    "reports": (
        "report_number",
        "origin",
        "filer_id",
        "filer_name",
        "election_year",
        "receipt_date",
    ),
    "contribs": (
        "id",
        "report_number",
        "origin",
        "amount",
    ),
    "expend": (
        "id",
        "report_number",
        "origin",
        "amount",
    ),
    "ies": (
        "id",
        "report_number",
        "origin",
        "sponsor_name",
    ),
    "loans": (
        "id",
        "report_number",
        "amount",
    ),
}

WA_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "committees": None,
    "reports": None,
    "contribs": "receipts",
    "expend": "expenditures",
    "ies": "ie_misc",
    "loans": "loans",
    "userdata": None,
}


def validate_wa_json_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed validator for Washington PDC Socrata JSON array snapshots.

    Because Socrata JSON omits null keys on individual objects, we check the union of keys
    across up to the first 200 records (or accept an empty list for optional tables like ies
    when no rows match) and fail closed on invalid JSON, non-list roots, or missing core keys.
    """
    expected = list(WA_REQUIRED_FIELDS.get(file_role, ()))
    schedule = WA_ROLE_TO_SCHEDULE.get(file_role)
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

    try:
        raw: Any = json.loads(file_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"Invalid JSON in WA PDC file '{file_path.name}': {exc}"],
        )

    if file_role == "userdata":
        if not isinstance(raw, dict):
            return SchemaValidationResult(
                file_role=file_role,
                file_path=file_path,
                is_valid=False,
                schedule=schedule,
                expected_columns=[],
                observed_columns=[],
                row_count=0,
                errors=[f"Expected JSON object map for WA PDC 'userdata', got {type(raw).__name__}"],
            )
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=True,
            schedule=schedule,
            expected_columns=[],
            observed_columns=["user_data", "metadata", "version"],
            row_count=len(raw),
            errors=[],
        )

    if not isinstance(raw, list):
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"Expected JSON array for WA PDC '{file_role}', got {type(raw).__name__}"],
        )

    row_count = len(raw)
    observed_keys: set[str] = set()
    for idx, item in enumerate(raw[:200]):
        if not isinstance(item, dict):
            errors.append(f"Row {idx} in '{file_role}' is not a JSON object")
            break
        observed_keys.update(item.keys())

    if row_count > 0 and expected:
        missing = [col for col in expected if col not in observed_keys]
        if missing:
            errors.append(
                f"Missing required columns for WA PDC '{file_role}': {', '.join(missing)}"
            )

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=sorted(observed_keys),
        row_count=row_count,
        errors=errors,
    )

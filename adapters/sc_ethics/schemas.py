"""Fail-closed JSON & JSONL schema definitions for South Carolina Ethics (`sc_ethics`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from adapters.base import SchemaValidationResult

SC_REQUIRED_INDEX_FIELDS: tuple[str, ...] = (
    "candidateFilerId",
    "campaignId",
    "reportId",
    "office",
    "reportName",
    "candidateName",
    "electionyear",
    "electionType",
    "lastUpdated",
)

SC_REQUIRED_DETAIL_RECORD_FIELDS: tuple[str, ...] = (
    "reportId",
    "index",
    "detail",
)

SC_REQUIRED_DETAIL_INNER_FIELDS: tuple[str, ...] = (
    "reportType",
    "filingPeriod",
    "overview",
    "contributions",
    "expenditures",
    "accountCredits",
    "loans",
    "versions",
)

SC_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "reports_index": None,
    "report_details": None,
}


def validate_sc_file_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed schema validator for South Carolina Ethics snapshot files:
      - `reports_index`: JSON array of campaign report index entries
      - `report_details`: JSONL stream of `{reportId, index, detail, prior_versions}` records
    """
    schedule = SC_ROLE_TO_SCHEDULE.get(file_role)
    errors: list[str] = []

    if file_role == "reports_index":
        expected = list(SC_REQUIRED_INDEX_FIELDS)
    elif file_role == "report_details":
        expected = list(SC_REQUIRED_DETAIL_RECORD_FIELDS) + [
            f"detail.{k}" for k in SC_REQUIRED_DETAIL_INNER_FIELDS
        ]
    else:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=[],
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown SC Ethics file_role '{file_role}'"],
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

    if file_role == "reports_index":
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
                errors=[f"Invalid JSON in SC Ethics '{file_path.name}': {exc}"],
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
                errors=[f"Expected JSON array for SC Ethics '{file_role}', got {type(raw).__name__}"],
            )
        row_count = len(raw)
        observed_keys: set[str] = set()
        for idx, item in enumerate(raw[:200]):
            if not isinstance(item, dict):
                errors.append(f"Row {idx} in SC Ethics '{file_role}' is not a JSON object")
                break
            observed_keys.update(item.keys())
        if row_count > 0:
            missing = [k for k in SC_REQUIRED_INDEX_FIELDS if k not in observed_keys]
            if missing:
                errors.append(
                    f"Missing required columns for SC Ethics '{file_role}': {', '.join(missing)}"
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

    # `report_details` JSONL validation (streaming, inspect up to 200 non-empty lines for keys + count all)
    row_count = 0
    observed_top: set[str] = set()
    observed_detail: set[str] = set()
    try:
        with file_path.open("r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, 1):
                s = raw_line.strip()
                if not s:
                    continue
                row_count += 1
                if row_count <= 200:
                    try:
                        obj = json.loads(s)
                    except Exception as exc:
                        errors.append(
                            f"Invalid JSON on line {line_no} of SC Ethics '{file_path.name}': {exc}"
                        )
                        break
                    if not isinstance(obj, dict):
                        errors.append(
                            f"Line {line_no} in SC Ethics '{file_path.name}' is not a JSON object"
                        )
                        break
                    observed_top.update(obj.keys())
                    det = obj.get("detail")
                    if isinstance(det, dict):
                        observed_detail.update(det.keys())
                    else:
                        errors.append(
                            f"Line {line_no} in SC Ethics '{file_path.name}' missing object 'detail'"
                        )
                        break
    except OSError as exc:
        errors.append(f"Unable to read SC Ethics '{file_path.name}': {exc}")

    if row_count > 0 and not errors:
        missing_top = [k for k in SC_REQUIRED_DETAIL_RECORD_FIELDS if k not in observed_top]
        missing_det = [k for k in SC_REQUIRED_DETAIL_INNER_FIELDS if k not in observed_detail]
        if missing_top:
            errors.append(
                f"Missing required record keys for SC Ethics '{file_role}': {', '.join(missing_top)}"
            )
        if missing_det:
            errors.append(
                f"Missing required detail keys for SC Ethics '{file_role}': {', '.join(missing_det)}"
            )

    observed_all = sorted(observed_top | {f"detail.{k}" for k in observed_detail})
    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=observed_all,
        row_count=row_count,
        errors=errors,
    )

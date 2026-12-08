"""Fail-closed per-file CSV schema definitions and lenient quote-aware reader for Oklahoma Guardian."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from adapters.base import SchemaValidationResult

OK_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "contributions": (
        "Receipt ID",
        "Org ID",
        "Receipt Type",
        "Receipt Date",
        "Receipt Amount",
        "Description",
        "Receipt Source Type",
        "Last Name",
        "First Name",
        "Middle Name",
        "Suffix",
        "Address 1",
        "Address 2",
        "City",
        "State",
        "Zip",
        "Filed Date",
        "Committee Type",
        "Committee Name",
        "Candidate Name",
        "Amended",
        "Employer",
        "Occupation",
    ),
    "expenditures": (
        "Expenditure ID",
        "Org ID",
        "Expenditure Type",
        "Expenditure Date",
        "Expenditure Amount",
        "Description",
        "Purpose",
        "Last Name",
        "First Name",
        "Middle Name",
        "Suffix",
        "Address 1",
        "Address 2",
        "City",
        "State",
        "Zip",
        "Filed Date",
        "Committee Type",
        "Committee Name",
        "Candidate Name",
        "Amended",
        "Employer",
        "Occupation",
    ),
}

OK_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "contributions": "receipts",
    "expenditures": "expenditures",
}


def iter_ok_lenient_csv_rows(file_path: Path, *, encoding: str = "cp1252") -> Iterator[list[str]]:
    """
    Stream-wise lenient quote-aware CSV row parser for Oklahoma Guardian exports.

    Handles:
      1. Standard RFC 4180 doubled quotes inside quoted fields (`"He said ""yes"", then left"`).
      2. Unescaped interior double quotes inside quoted fields (`"GERALD "JERRY" SMITH"`).
      3. Trailing unescaped double quote before closing quote (`"PERVAIZ "PK"","..."`).
      4. Single literal double-quote field wrapped in quotes (three quotes between commas -> `"`).
      5. Literal embedded newlines inside quoted fields (multi-line descriptions & addresses).
      6. Windows-1252 punctuation (e.g. `\\x96` en-dash) decoded cleanly via `cp1252`.
    """
    text = file_path.read_text(encoding=encoding, errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]

    row: list[str] = []
    field: list[str] = []
    in_quotes = False
    at_field_start = True
    saw_unescaped_interior_quote = False
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if at_field_start:
            if ch == '"':
                in_quotes = True
                at_field_start = False
                saw_unescaped_interior_quote = False
            elif ch == ",":
                row.append("".join(field))
                field.clear()
                at_field_start = True
                saw_unescaped_interior_quote = False
            elif ch == "\r":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 1
                row.append("".join(field))
                field.clear()
                yield row
                row = []
                at_field_start = True
                saw_unescaped_interior_quote = False
            elif ch == "\n":
                row.append("".join(field))
                field.clear()
                yield row
                row = []
                at_field_start = True
                saw_unescaped_interior_quote = False
            else:
                in_quotes = False
                at_field_start = False
                saw_unescaped_interior_quote = False
                field.append(ch)
            i += 1
        elif in_quotes:
            if ch == '"':
                nxt = text[i + 1] if i + 1 < n else ""
                if nxt == '"':
                    nxt2 = text[i + 2] if i + 2 < n else ""
                    if nxt2 in (",", "\r", "\n", "") and (
                        saw_unescaped_interior_quote or len(field) == 0
                    ):
                        field.append('"')
                        in_quotes = False
                        saw_unescaped_interior_quote = False
                        i += 2
                    else:
                        field.append('"')
                        i += 2
                elif nxt in (",", "\r", "\n", ""):
                    in_quotes = False
                    saw_unescaped_interior_quote = False
                    i += 1
                else:
                    field.append('"')
                    saw_unescaped_interior_quote = True
                    i += 1
            else:
                field.append(ch)
                i += 1
        else:
            if ch == ",":
                row.append("".join(field))
                field.clear()
                at_field_start = True
            elif ch == "\r":
                if i + 1 < n and text[i + 1] == "\n":
                    i += 1
                row.append("".join(field))
                field.clear()
                yield row
                row = []
                at_field_start = True
            elif ch == "\n":
                row.append("".join(field))
                field.clear()
                yield row
                row = []
                at_field_start = True
            else:
                field.append(ch)
            i += 1

    if field or row:
        row.append("".join(field))
        yield row


def validate_ok_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed CSV header validator for Oklahoma Guardian bulk CSV files."""
    expected = list(OK_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = OK_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[f"Unknown OK Guardian file_role '{file_role}'"],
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
        rows_iter = iter_ok_lenient_csv_rows(file_path)
        header = next(rows_iter, None)
        if not header:
            errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
        else:
            observed = [col.strip() for col in header if col is not None]
            obs_set = set(observed)
            missing = [col for col in expected if col not in obs_set]
            if missing:
                errors.append(
                    f"Missing required columns for OK Guardian '{file_role}': {', '.join(missing)}"
                )
            for row in rows_iter:
                if len(row) == 1 and row[0] == "":
                    continue
                row_count += 1
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"Failed to read OK Guardian CSV '{file_path.name}': {exc}")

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

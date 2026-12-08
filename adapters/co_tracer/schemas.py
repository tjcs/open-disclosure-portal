"""Fail-closed per-file CSV schema definitions and lenient quote-aware reader for Colorado TRACER."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from adapters.base import SchemaValidationResult

CO_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "contributions": (
        "CO_ID",
        "ContributionAmount",
        "ContributionDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "Explanation",
        "RecordID",
        "FiledDate",
        "ContributionType",
        "ReceiptType",
        "ContributorType",
        "Electioneering",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Employer",
        "Occupation",
        "Amended",
        "Amendment",
        "AmendedRecordID",
        "Jurisdiction",
        "OccupationComments",
    ),
    "expenditures": (
        "CO_ID",
        "ExpenditureAmount",
        "ExpenditureDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "Explanation",
        "RecordID",
        "FiledDate",
        "ExpenditureType",
        "PaymentType",
        "DisbursementType",
        "Electioneering",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Employer",
        "Occupation",
        "Amended",
        "Amendment",
        "AmendedRecordID",
        "Jurisdiction",
    ),
    "loans": (
        "CO_ID",
        "PaymentAmount",
        "PaymentDate",
        "Name",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "Description",
        "RecordID",
        "FiledDate",
        "Type",
        "LoanSourceType",
        "LoanAmount",
        "LoanDate",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "InterestRate",
        "InterestPayment",
        "Amended",
        "Amendment",
        "AmendedRecordID",
        "Jurisdiction",
        "LoanBalance",
    ),
}

CO_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "contributions": "receipts",
    "expenditures": "expenditures",
    "loans": "loans",
}


def iter_lenient_csv_rows(file_path: Path, *, encoding: str = "latin-1") -> Iterator[list[str]]:
    """
    Stream-wise lenient quote-aware CSV row parser for Colorado TRACER exports.

    TRACER CSVs contain:
      1. Unescaped interior double quotes inside quoted fields (e.g. `"GERALD "JERRY" DITULLIO"`).
      2. Trailing unescaped double quotes before closing quote (`"PERVAIZ 'PK"","..."`).
      3. Literal embedded newlines inside quoted fields (`"6803 JAY RD\\nBOULDER, CO 80301"`).

    Only treats `"` as closing a quoted field when immediately followed by `,`, `\\r`, `\\n`, or EOF
    (with lookahead for `""` followed by `,`/`\\r`/`\\n`/EOF).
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
                    if nxt2 in (",", "\r", "\n", "") and saw_unescaped_interior_quote:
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


def validate_co_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed CSV header validator for Colorado TRACER bulk CSV files."""
    expected = list(CO_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = CO_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[f"Unknown CO TRACER file_role '{file_role}'"],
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
        rows_iter = iter_lenient_csv_rows(file_path)
        header = next(rows_iter, None)
        if not header:
            errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
        else:
            observed = [col.strip() for col in header if col is not None]
            obs_set = set(observed)
            missing = [col for col in expected if col not in obs_set]
            if missing:
                errors.append(
                    f"Missing required columns for CO TRACER '{file_role}': {', '.join(missing)}"
                )
            for _ in rows_iter:
                row_count += 1
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"Failed to read CO TRACER CSV '{file_path.name}': {exc}")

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

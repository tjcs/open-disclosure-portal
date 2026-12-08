"""Fail-closed CSV schema definitions and lenient unquoted-record reader for Alabama FCPA."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from pathlib import Path

from adapters.base import SchemaValidationResult

AL_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "cash_contributions": (
        "CommitteeId",
        "ContributionAmount",
        "ContributionDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "City",
        "State",
        "Zip",
        "ContributionID",
        "FiledDate",
        "ContributionType",
        "ContributorType",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Amended",
    ),
    "inkind_contributions": (
        "CommitteeId",
        "ContributionAmount",
        "ContributionDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "City",
        "State",
        "Zip",
        "InKindContributionID",
        "FiledDate",
        "ContributionType",
        "ContributorType",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Amended",
        "NatureOfInKindContribution",
    ),
    "other_receipts": (
        "CommitteeId",
        "ReceiptAmount",
        "ReceiptDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "City",
        "State",
        "Zip",
        "ReceiptID",
        "FiledDate",
        "ReceiptType",
        "ReceiptSourceType",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Amended",
        "EndorserName1",
        "EndorserAddress1",
        "EndorserGuaranteedAMT1",
        "EndorserName2",
        "EndorserAddress2",
        "EndorserGuaranteedAMT2",
        "EndorserName3",
        "EndorserAddress3",
        "EndorserGuaranteedAMT3",
    ),
    "expenditures": (
        "CommitteeId",
        "ExpenditureAmount",
        "ExpenditureDate",
        "LastName",
        "FirstName",
        "MI",
        "Suffix",
        "Address1",
        "City",
        "State",
        "Zip",
        "Explanation",
        "ExpenditureID",
        "FiledDate",
        "Purpose",
        "ExpenditureType",
        "CommitteeType",
        "CommitteeName",
        "CandidateName",
        "Amended",
    ),
}

AL_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "cash_contributions": "receipts",
    "inkind_contributions": "inkind",
    "other_receipts": "other_receipts",
    "expenditures": "expenditures",
}

# Every logical Alabama FCPA data row begins with:
#   <CommitteeId digits>,<optional-minus Amount>,<MM/DD/YYYY or YYYY-MM-DD>,
# (optionally RFC-4180 quoted if a future export or fixture wraps fields in double quotes).
_AL_RECORD_START_RE = re.compile(
    r'^"?\d+"?,"?-?(?:\d+(?:\.\d*)?|\.\d+)"?,"?(?:\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"?,'
)


def _split_al_logical_line(line: str, expected_cols: int) -> list[str]:
    """
    Split a stitched Alabama FCPA record into columns.

    Live Alabama FCPA extracts emit raw unquoted comma-separated fields where
    internal commas were scrubbed by the agency, stray literal double quotes
    (e.g. `"Forest Park`) occur inside values, and embedded newlines inside
    `Address1` or `Explanation` split physical lines. If a row matches
    `expected_cols` on plain comma splitting (100% of live 2026 rows once
    continuation lines are stitched), avoid RFC 4180 quote swallowing. Fall
    back to `csv.reader` only when plain splitting yields a different count
    and the line contains quotes (supporting quoted fixtures or future exports).
    """
    plain = line.split(",")
    if len(plain) == expected_cols:
        # Handle fully RFC-4180 quoted rows with no internal commas
        if plain and plain[0].startswith('"') and plain[0].endswith('"'):
            try:
                parsed = next(csv.reader([line]))
                if len(parsed) == expected_cols:
                    return parsed
            except csv.Error:
                pass
        return plain

    if '"' in line:
        try:
            parsed = next(csv.reader([line]))
            if len(parsed) == expected_cols:
                return parsed
        except csv.Error:
            pass

    return plain


def iter_al_fcpa_rows(
    file_path: Path,
    *,
    encoding: str = "utf-8-sig",
) -> Iterator[tuple[int, list[str]]]:
    """
    Stream `(start_line_number, columns)` tuples from an Alabama FCPA CSV extract.

    First yielded item is `(1, header_columns)`. Subsequent items are logical
    data records with unquoted embedded newlines cleanly stitched into their
    owning record in bounded O(1) memory.
    """
    with file_path.open("r", encoding=encoding, errors="replace", newline="") as fh:
        header_raw = fh.readline()
        if not header_raw:
            return
        header_line = header_raw.rstrip("\r\n")
        if header_line.startswith("\ufeff"):
            header_line = header_line[1:]
        if '"' in header_line:
            try:
                header = [c.strip() for c in next(csv.reader([header_line]))]
            except csv.Error:
                header = [c.strip() for c in header_line.split(",")]
        else:
            header = [c.strip() for c in header_line.split(",")]

        ncols = len(header)
        yield (1, header)

        cur_line_no: int | None = None
        cur_buf: list[str] = []

        for line_no, raw in enumerate(fh, start=2):
            stripped_nl = raw.rstrip("\r\n")
            if not stripped_nl and cur_line_no is None:
                continue

            if _AL_RECORD_START_RE.match(stripped_nl):
                if cur_line_no is not None:
                    joined = " ".join(cur_buf)
                    yield (cur_line_no, _split_al_logical_line(joined, ncols))
                cur_line_no = line_no
                cur_buf = [stripped_nl]
            else:
                if cur_line_no is not None:
                    cur_buf.append(stripped_nl)
                elif stripped_nl.strip():
                    # Malformed leading line that doesn't start like a normal record
                    yield (line_no, _split_al_logical_line(stripped_nl, ncols))

        if cur_line_no is not None:
            joined = " ".join(cur_buf)
            yield (cur_line_no, _split_al_logical_line(joined, ncols))


def validate_al_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed CSV header validator for Alabama FCPA bulk extract files."""
    expected = list(AL_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = AL_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[f"Unknown AL FCPA file_role '{file_role}'"],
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
        rows_iter = iter_al_fcpa_rows(file_path)
        first = next(rows_iter, None)
        if first is None or not first[1]:
            errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
        else:
            observed = [col.strip() for col in first[1] if col is not None]
            obs_set = set(observed)
            missing = [col for col in expected if col not in obs_set]
            if missing:
                errors.append(
                    f"Missing required columns for AL FCPA '{file_role}': {', '.join(missing)}"
                )
            for _ln, row in rows_iter:
                if len(row) == 1 and row[0] == "":
                    continue
                row_count += 1
    except (OSError, UnicodeDecodeError) as exc:
        errors.append(f"Failed to read AL FCPA CSV '{file_path.name}': {exc}")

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

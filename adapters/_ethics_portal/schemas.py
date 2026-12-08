"""Fail-closed CSV/JSON schema validation and lenient quote-aware CSV streaming for civic ethics portals."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from adapters._ethics_portal.address import clean_excel_str
from adapters.base import SchemaValidationResult


def _decode_csv_text(file_path: Path) -> str:
    raw = file_path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_lenient_csv_line(
    line: str,
    *,
    force_unquoted_starts: frozenset[int] = frozenset(),
) -> tuple[list[str], list[int]]:
    """
    Parse a single CSV record tolerant of:
      - Unescaped interior double quotes (e.g. `"1919 50 "N" STREET, FORT SMITH, AR 72901"`)
      - Trailing doubled quote closing a field (e.g. `"Lead, ... "LEE PAC"","PO BOX..."`)
      - Unquoted fields that start with `"` (e.g. `,"Monday" Organizing Tool,` or `,"Big Mike" Fesi,"PO Box..."`)
    Returns `(fields, suspect_quote_start_positions)`.
    """
    fields: list[str] = []
    suspect_starts: list[int] = []
    n = len(line)
    i = 0
    cur: list[str] = []
    in_quotes = False
    at_field_start = True
    quote_start_i = -1
    quote_start_fields_len = 0
    saw_interior_quote = False

    while i < n:
        ch = line[i]
        if at_field_start and not in_quotes:
            if ch == '"' and i not in force_unquoted_starts:
                in_quotes = True
                at_field_start = False
                quote_start_i = i
                quote_start_fields_len = len(fields)
                saw_interior_quote = False
                i += 1
                continue
            at_field_start = False

        if in_quotes:
            if ch == '"':
                nxt = line[i + 1] if i + 1 < n else ""
                if i + 1 == n or nxt == ",":
                    if saw_interior_quote and quote_start_i >= 0:
                        suspect_starts.append(quote_start_i)
                    in_quotes = False
                    i += 1
                    continue
                if nxt == '"':
                    after = line[i + 2] if i + 2 < n else ""
                    if (i + 2 == n or after == ",") and saw_interior_quote:
                        if i > quote_start_i + 1:
                            cur.append('"')
                        in_quotes = False
                        i += 2
                        continue
                    cur.append('"')
                    i += 2
                    continue
                saw_interior_quote = True
                cur.append('"')
                i += 1
                continue
            cur.append(ch)
            i += 1
        else:
            if ch == ",":
                fields.append("".join(cur))
                cur.clear()
                at_field_start = True
                i += 1
                continue
            cur.append(ch)
            i += 1

        if i >= n and in_quotes and quote_start_i >= 0:
            fields = fields[:quote_start_fields_len]
            cur.clear()
            in_quotes = False
            at_field_start = False
            i = quote_start_i
            quote_start_i = -1

    fields.append("".join(cur))
    return fields, suspect_starts


def _parse_row_matching_len(line: str, expected_len: int) -> list[str]:
    fields, suspects = _parse_lenient_csv_line(line)
    if len(fields) == expected_len or not suspects:
        return fields
    if len(fields) < expected_len:
        for pos in suspects:
            cand, _ = _parse_lenient_csv_line(line, force_unquoted_starts=frozenset({pos}))
            if len(cand) == expected_len:
                return cand
    return fields


def _clean_field_value(val: str) -> str:
    if val.startswith('="') and val.endswith('"'):
        cleaned = clean_excel_str(val)
        return cleaned if cleaned is not None else ""
    return val


def iter_ethics_csv_rows(
    file_path: Path,
    *,
    malformed_collector: list[tuple[int, int, str]] | None = None,
) -> Iterator[dict[str, str]]:
    """
    Stream normalized `dict[str, str]` rows from a GA PeachFile / AR SOS CSV export.

    Handles:
      - `utf-8-sig` / `cp1252` / `latin-1` encoding
      - Trailing spaces in header names (`'Filing Entity Name '` -> `'Filing Entity Name'`)
      - Bare `\\n` embedded inside unquoted fields (when records are `\\r\\n` delimited)
      - Rare embedded `\\r\\n` splits across 2 physical lines (merges when combined field count matches)
      - Unescaped interior `"` inside quoted fields
      - Excel formula wrappers (`="30026"` -> `30026`, `=""` -> `""`)
    """
    text = _decode_csv_text(file_path)
    if not text:
        return

    use_crlf = "\r\n" in text[:16384]
    raw_lines = text.split("\r\n") if use_crlf else text.split("\n")
    if not raw_lines:
        return

    header_line = raw_lines[0].replace("\n", " ").strip()
    if not header_line:
        return
    header = [col.strip() for col in next(csv.reader([header_line]))]
    expected_len = len(header)
    if expected_len == 0:
        return

    idx = 1
    total_phys = len(raw_lines)
    while idx < total_phys:
        line = raw_lines[idx]
        idx += 1
        if not line:
            continue
        if use_crlf and "\n" in line:
            line = line.replace("\n", " ")

        fields = _parse_row_matching_len(line, expected_len)
        # Attempt merge with next physical line if an unquoted newline broke a row in two
        while len(fields) < expected_len and idx < total_phys:
            nxt = raw_lines[idx]
            if not nxt:
                idx += 1
                continue
            if use_crlf and "\n" in nxt:
                nxt = nxt.replace("\n", " ")
            nxt_fields = _parse_row_matching_len(nxt, expected_len)
            if len(nxt_fields) == expected_len:
                # Next line is a standalone complete record; do not swallow it
                break
            joiner = "" if nxt.startswith(",") else " "
            combined = line + joiner + nxt
            comb_fields = _parse_row_matching_len(combined, expected_len)
            if len(comb_fields) <= expected_len:
                line = combined
                fields = comb_fields
                idx += 1
                if len(fields) == expected_len:
                    break
            else:
                break

        if len(fields) != expected_len:
            if malformed_collector is not None:
                malformed_collector.append((idx, len(fields), line[:200]))
            continue

        yield {header[i]: _clean_field_value(fields[i]) for i in range(expected_len)}


def validate_ethics_csv_schema(
    file_role: str,
    file_path: Path,
    *,
    required_columns: dict[str, tuple[str, ...]],
    role_to_schedule: dict[str, str | None],
    source_label: str,
) -> SchemaValidationResult:
    """Fail-closed CSV header & row-readability validator for GA PeachFile / AR SOS CSVs."""
    expected = list(required_columns.get(file_role, ()))
    schedule = role_to_schedule.get(file_role)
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
        text = _decode_csv_text(file_path)
        use_crlf = "\r\n" in text[:16384]
        first_line = (text.split("\r\n", 1)[0] if use_crlf else text.split("\n", 1)[0]).strip()
        if not first_line:
            errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
        else:
            observed = [col.strip() for col in next(csv.reader([first_line])) if col is not None]
            obs_lower = {c.lower() for c in observed}
            missing = [col for col in expected if col.strip().lower() not in obs_lower]
            if missing:
                errors.append(
                    f"Missing required columns for {source_label} '{file_role}': {', '.join(missing)}"
                )
            else:
                for _ in iter_ethics_csv_rows(file_path):
                    row_count += 1
    except (OSError, csv.Error, ValueError) as exc:
        errors.append(f"Failed to read {source_label} CSV '{file_path.name}': {exc}")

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


def validate_ethics_json_schema(
    file_role: str,
    file_path: Path,
    *,
    required_fields: dict[str, tuple[str, ...]],
    role_to_schedule: dict[str, str | None],
    source_label: str,
) -> SchemaValidationResult:
    """Fail-closed JSON catalog validator for GA PeachFile / AR SOS cached API metadata."""
    expected = list(required_fields.get(file_role, ()))
    schedule = role_to_schedule.get(file_role)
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
            errors=[f"Invalid JSON in {source_label} '{file_path.name}': {exc}"],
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
            errors=[f"Expected JSON array for {source_label} '{file_role}', got {type(raw).__name__}"],
        )

    observed_keys: set[str] = set()
    for idx, item in enumerate(raw[:200]):
        if not isinstance(item, dict):
            errors.append(f"Row {idx} in '{file_role}' is not a JSON object")
            break
        observed_keys.update(item.keys())

    if raw and expected:
        missing = [col for col in expected if col not in observed_keys]
        if missing:
            errors.append(
                f"Missing required keys for {source_label} '{file_role}': {', '.join(missing)}"
            )

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=len(errors) == 0,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=sorted(observed_keys),
        row_count=len(raw),
        errors=errors,
    )

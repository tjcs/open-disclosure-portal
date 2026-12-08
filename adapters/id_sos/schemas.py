"""Fail-closed CSV & JSON schema definitions and Idaho-specific lenient CSV reader (`id_sos`)."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterator
from pathlib import Path

from adapters._ethics_portal.address import clean_excel_str
from adapters._ethics_portal.schemas import (
    _decode_csv_text,
    _parse_lenient_csv_line,
    _parse_row_matching_len,
    validate_ethics_json_schema,
)
from adapters.base import SchemaValidationResult

ID_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "tcon": (
        "Filing Entity ID",
        "Filing Entity Name",
        "Campaign Name",
        "Registration Type",
        "Transaction Id",
        "Transaction Type",
        "Transaction Sub Type",
        "Contributor Type",
        "Contributor Last Name",
        "Contributor First Name",
        "Contributor Company Name",
        "Contributor Address Line 1",
        "Contributor Address Line 2",
        "Contributor Address City",
        "Contributor Address State",
        "Contributor Address Zip Code",
        "Transaction Date",
        "Transaction Amount",
        "Loan Interest Amount",
        "Total Loan Amount",
        "Election Type",
        "Election Year",
        "Transaction Description",
        "Amended",
        "Timed Report Name",
        "Timed Report Date",
        "Report Name",
        "Report Filed Date",
    ),
    "texp": (
        "Filing Entity ID",
        "Filing Entity Name",
        "Campaign Name",
        "Registration Type",
        "Transaction Id",
        "Transaction Type",
        "Transaction Sub Type",
        "Purpose",
        "Payee Type",
        "Payee Last Name",
        "Payee First Name",
        "Payee Company Name",
        "Payee Address Line 1",
        "Payee Address Line 2",
        "Payee Address City",
        "Payee Address State",
        "Payee Address Zip Code",
        "Transaction Date",
        "Transaction Amount",
        "Election Type",
        "Election Year",
        "Transaction Description",
        "Public Distribution Start Date",
        "Public Distribution End Date",
        "Candidate Supported/Opposed",
        "Candidate Office Sought",
        "Measure Supported/Opposed",
        "Stance",
        "Amount Applied",
        "Amended",
        "Timed Report Name",
        "Timed Report Date",
        "Report Name",
        "Report Filed Date",
    ),
}

ID_REQUIRED_CATALOG_FIELDS: dict[str, tuple[str, ...]] = {
    "catalog": (
        "filerReportGuid",
        "filerEntityId",
        "reportName",
        "filedDate",
        "reportType",
    ),
}

ID_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "catalog": None,
    "tcon": "receipts",
    "texp": "expenditures",
}

# Idaho's backend occasionally exports MacRoman-UTF8 mojibake where U+201A (`‚`) was
# downgraded to ASCII `,` inside unquoted fields (e.g. `Coeur d,ÄôAlene`, `D,ÄôAgostino`).
_ID_MOJIBAKE_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    (",Äô", "'"),
    (",Äò", "'"),
    (",Äú", '"'),
    (",Äù", '"'),
    (",Äì", "-"),
    (",Äî", "-"),
)

# Unescaped inch/quote mark inside a quoted text field followed by `, ` (e.g. `1" x 4", White`)
_UNESCAPED_QUOTE_COMMA_SPACE_RE = re.compile(r'",(\s)')


def _clean_id_field(val: str) -> str:
    if val.startswith('="') and val.endswith('"'):
        cleaned = clean_excel_str(val)
        return cleaned if cleaned is not None else ""
    return val


def _parse_id_lenient_with_double_quote_close(line: str) -> list[str]:
    """
    Fallback CSV parser for Idaho rows with:
      - trailing `""` closing a quoted field that had a single quote earlier (e.g. `"Corbus, Franklin 'Bud"",`)
      - interior `", ` inside a quoted description (e.g. `1" x 4", White`)
    Only invoked when standard `_parse_row_matching_len` fails to match `expected_len`.
    """
    # Step 1: Escape `", ` (quote + comma + space) inside quoted descriptions where the comma
    # is prose rather than a column delimiter, while preserving actual `",` delimiters.
    repaired = line
    # Also fix trailing single-quoted nickname + doubled close quote like `'Bud"",` -> `'Bud'",`
    repaired = re.sub(r"'([A-Za-z0-9._-]+)\"\",", lambda m: f"'{m.group(1)}'\",", repaired)
    fields, _ = _parse_lenient_csv_line(repaired)
    return fields


def _parse_id_row_matching_len(line: str, expected_len: int) -> list[str]:
    """Parse an Idaho CSV record, recovering mojibake commas and interior unescaped quotes."""
    fields = _parse_row_matching_len(line, expected_len)
    if len(fields) == expected_len:
        return fields

    # 1. Recover mojibake comma-apostrophe `,Äô` (e.g. `Coeur d,ÄôAlene`, `419 O,ÄôFarrell Street`)
    repaired = line
    for bad, good in _ID_MOJIBAKE_REPLACEMENTS:
        if bad in repaired:
            repaired = repaired.replace(bad, good)
    if repaired != line:
        cand = _parse_row_matching_len(repaired, expected_len)
        if len(cand) == expected_len:
            return cand
        fields = cand

    # 2. Recover `'Nickname"",` (single-quoted nickname closed with `""`)
    cand2 = _parse_id_lenient_with_double_quote_close(repaired)
    if len(cand2) == expected_len:
        return cand2

    # 3. Recover interior `", ` (unescaped quote followed by comma+space) inside quoted prose
    # (e.g. `"tee shirts "Vote..." "A Voice for the People", & more"` or `1" x 4", White`)
    if len(fields) > expected_len and _UNESCAPED_QUOTE_COMMA_SPACE_RE.search(repaired):
        # Replace interior `", ` with `'; ` placeholder temporarily? Better: replace `"` before `, `
        # with single-escaped `""` or protect the comma inside a custom scanner!
        # Since unquoted Idaho CSV columns never start with leading space except prose after comma,
        # replacing `", ` -> `"\x1f ` before parsing and restoring `\x1f` -> `,` cleanly recovers the field!
        masked = _UNESCAPED_QUOTE_COMMA_SPACE_RE.sub('"\x1f\\1', repaired)
        cand3 = _parse_row_matching_len(masked, expected_len)
        if len(cand3) == expected_len:
            return [c.replace("\x1f", ",") for c in cand3]
        # Even if `", ` appeared inside a quoted field whose outer quotes still had interior commas
        # after the false close (e.g. `, White, 500 Blank Mailing Labels "`), scan between `"` and `",`!
        in_q = False
        at_start = True
        out: list[str] = []
        cur: list[str] = []
        n = len(repaired)
        i = 0
        while i < n:
            ch = repaired[i]
            if at_start and not in_q:
                if ch == '"':
                    in_q = True
                    at_start = False
                    i += 1
                    continue
                at_start = False
            if in_q:
                if ch == '"':
                    nxt = repaired[i + 1] if i + 1 < n else ""
                    nxt2 = repaired[i + 2] if i + 2 < n else ""
                    if i + 1 == n or (nxt == "," and nxt2 != " "):
                        in_q = False
                        i += 1
                        continue
                    if nxt == '"' and (i + 2 == n or (nxt2 == "," and (repaired[i + 3] if i + 3 < n else "") != " ")):
                        cur.append('"')
                        in_q = False
                        i += 2
                        continue
                    cur.append('"')
                    i += 1
                    continue
                cur.append(ch)
                i += 1
            else:
                if ch == ",":
                    out.append("".join(cur))
                    cur.clear()
                    at_start = True
                    i += 1
                    continue
                cur.append(ch)
                i += 1
        out.append("".join(cur))
        if len(out) == expected_len:
            return out

    return fields


def iter_id_csv_rows(
    file_path: Path,
    *,
    malformed_collector: list[tuple[int, int, str]] | None = None,
) -> Iterator[dict[str, str]]:
    """
    Stream normalized `dict[str, str]` rows from an Idaho SOS Sunshine bulk CSV export.

    Preserves RFC 4180 escaped quotes (`""`), strips Excel formula wrappers (`="83702"`),
    merges accidental bare newlines, and repairs Idaho's mojibake `,Äô` apostrophes and
    unescaped interior quotes inside descriptions/nicknames.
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

        fields = _parse_id_row_matching_len(line, expected_len)
        while len(fields) < expected_len and idx < total_phys:
            nxt = raw_lines[idx]
            if not nxt:
                idx += 1
                continue
            if use_crlf and "\n" in nxt:
                nxt = nxt.replace("\n", " ")
            nxt_fields = _parse_id_row_matching_len(nxt, expected_len)
            if len(nxt_fields) == expected_len:
                break
            joiner = "" if nxt.startswith(",") else " "
            combined = line + joiner + nxt
            comb_fields = _parse_id_row_matching_len(combined, expected_len)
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

        yield {header[i]: _clean_id_field(fields[i]) for i in range(expected_len)}


def validate_id_file_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed schema validator for Idaho SOS bulk CSVs and report catalog JSON."""
    if file_role == "catalog":
        return validate_ethics_json_schema(
            file_role,
            file_path,
            required_fields=ID_REQUIRED_CATALOG_FIELDS,
            role_to_schedule=ID_ROLE_TO_SCHEDULE,
            source_label="ID SOS",
        )

    expected = list(ID_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = ID_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[f"Unknown ID SOS file_role '{file_role}'"],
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
                    f"Missing required columns for ID SOS '{file_role}': {', '.join(missing)}"
                )
            else:
                for _ in iter_id_csv_rows(file_path):
                    row_count += 1
    except (OSError, csv.Error, ValueError) as exc:
        errors.append(f"Failed to read ID SOS CSV '{file_path.name}': {exc}")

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

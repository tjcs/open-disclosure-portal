"""Pure-stdlib OOXML (.xlsx) streaming reader & fail-closed schema validator for Oregon ORESTAR."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from pathlib import Path

from adapters.base import SchemaValidationResult

_OOXML_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_TAG_ROW = f"{{{_OOXML_MAIN_NS}}}row"
_TAG_C = f"{{{_OOXML_MAIN_NS}}}c"
_TAG_V = f"{{{_OOXML_MAIN_NS}}}v"
_TAG_IS = f"{{{_OOXML_MAIN_NS}}}is"
_TAG_T = f"{{{_OOXML_MAIN_NS}}}t"
_TAG_SI = f"{{{_OOXML_MAIN_NS}}}si"

_COL_LETTERS_RE = re.compile(r"^([A-Z]+)")

OR_REQUIRED_COLUMNS: tuple[str, ...] = (
    "Tran Id",
    "Original Id",
    "Tran Date",
    "Tran Status",
    "Filer",
    "Contributor/Payee",
    "Sub Type",
    "Payer of Personal Expenditure",
    "Amount",
    "Aggregate Amount",
    "Contributor/Payee Committee ID",
    "Filer Id",
    "Due Date",
    "Purp Desc",
    "Filed Date",
    "Book Type",
    "Occptn Txt",
    "Emp Name",
    "Addr Line1",
    "Addr Line2",
    "City",
    "State",
    "Zip",
    "Purpose Codes",
    "Exp Date",
)

OR_ROLE_SCHEDULE: dict[str, str | None] = {
    "transactions": None,
    "ie_transactions": "ie_misc",
}


def _col_ref_to_index(cell_ref: str) -> int:
    """Convert OOXML cell reference (e.g. 'AA2', 'AK15') to 0-based column index."""
    m = _COL_LETTERS_RE.match(cell_ref)
    if not m:
        return -1
    idx = 0
    for ch in m.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    """Stream-parse xl/sharedStrings.xml using pure stdlib xml.etree.ElementTree."""
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    strings: list[str] = []
    with zf.open("xl/sharedStrings.xml") as fh:
        for _event, elem in ET.iterparse(fh, events=("end",)):
            if elem.tag == _TAG_SI:
                parts = [t.text or "" for t in elem.iter(_TAG_T)]
                strings.append("".join(parts))
                elem.clear()
    return strings


def _first_worksheet_member(zf: zipfile.ZipFile) -> str:
    """Locate the primary worksheet XML member inside an OOXML .xlsx archive."""
    names = zf.namelist()
    if "xl/worksheets/sheet1.xml" in names:
        return "xl/worksheets/sheet1.xml"
    sheets = sorted(n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
    if not sheets:
        raise ValueError("OOXML workbook contains no xl/worksheets/sheet*.xml entry")
    return sheets[0]


def iter_xlsx_rows(xlsx_path: Path) -> Iterator[list[str]]:
    """
    Stream rows from an OOXML .xlsx workbook using pure stdlib zipfile + ElementTree.

    CRITICAL: Maps every <c r="..."/> cell via its exact OOXML column-letter reference so
    omitted empty cells NEVER shift subsequent columns (such as Addr Line1 into public fields).
    """
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        shared_strings = _load_shared_strings(zf)
        sheet_member = _first_worksheet_member(zf)
        header_len = 0

        with zf.open(sheet_member) as fh:
            for _event, elem in ET.iterparse(fh, events=("end",)):
                if elem.tag != _TAG_ROW:
                    continue

                cells: dict[int, str] = {}
                max_col = -1
                for c_el in elem:
                    if c_el.tag != _TAG_C:
                        continue
                    ref = c_el.attrib.get("r", "")
                    ci = _col_ref_to_index(ref)
                    if ci < 0:
                        ci = max_col + 1
                    if ci > max_col:
                        max_col = ci

                    cell_type = c_el.attrib.get("t", "")
                    if cell_type == "s":
                        v_el = c_el.find(_TAG_V)
                        if v_el is not None and v_el.text:
                            ss_idx = int(v_el.text)
                            val = shared_strings[ss_idx] if 0 <= ss_idx < len(shared_strings) else ""
                        else:
                            val = ""
                    elif cell_type == "inlineStr":
                        is_el = c_el.find(_TAG_IS)
                        val = (
                            "".join(t.text or "" for t in is_el.iter(_TAG_T))
                            if is_el is not None
                            else ""
                        )
                    elif cell_type == "b":
                        v_el = c_el.find(_TAG_V)
                        val = "TRUE" if (v_el is not None and v_el.text == "1") else "FALSE"
                    else:
                        v_el = c_el.find(_TAG_V)
                        val = v_el.text if (v_el is not None and v_el.text is not None) else ""

                    cells[ci] = val

                if header_len == 0:
                    width = max_col + 1
                    header_len = width
                else:
                    width = max(header_len, max_col + 1)

                row_vals = [cells.get(i, "") for i in range(width)]
                elem.clear()
                if any(v != "" for v in row_vals):
                    yield row_vals


def iter_xlsx_dicts(xlsx_path: Path) -> Iterator[dict[str, str]]:
    """Yield header-keyed row dicts from an ORESTAR OOXML .xlsx workbook."""
    rows_iter = iter_xlsx_rows(xlsx_path)
    raw_header = next(rows_iter, None)
    if not raw_header:
        return
    header = [col.strip() for col in raw_header]
    ncols = len(header)
    for row in rows_iter:
        yield {header[i]: (row[i] if i < len(row) else "") for i in range(ncols)}


def count_xlsx_data_rows(xlsx_path: Path) -> int:
    """Return exact number of non-empty data rows (excluding header) in an .xlsx file."""
    rows_iter = iter_xlsx_rows(xlsx_path)
    header = next(rows_iter, None)
    if not header:
        return 0
    return sum(1 for _ in rows_iter)


def list_xlsx_files(path: Path) -> list[Path]:
    """Return sorted .xlsx files from either a single file path or a chunks directory."""
    if path.is_file():
        return [path] if path.suffix.lower() == ".xlsx" else []
    if path.is_dir():
        return sorted(p for p in path.glob("*.xlsx") if p.is_file() and not p.name.startswith("."))
    return []


def validate_or_xlsx_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed OOXML .xlsx header & column validator for Oregon ORESTAR exports.

    Accepts either a single `.xlsx` file or a directory of chunked `.xlsx` files
    (validating EVERY chunk fail-closed).
    """
    expected = list(OR_REQUIRED_COLUMNS)
    schedule = OR_ROLE_SCHEDULE.get(file_role)

    if file_role not in OR_ROLE_SCHEDULE:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown Oregon ORESTAR file_role '{file_role}'"],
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
            errors=[f"Path does not exist: {file_path}"],
        )

    xlsx_files = list_xlsx_files(file_path)
    if not xlsx_files:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            row_count=0,
            errors=[f"No .xlsx files found at {file_path}"],
        )

    errors: list[str] = []
    observed_header: list[str] = []
    total_rows = 0

    for xf in xlsx_files:
        if xf.stat().st_size == 0:
            errors.append(f"Empty XLSX file: {xf.name}")
            continue
        try:
            rows_iter = iter_xlsx_rows(xf)
            raw_header = next(rows_iter, None)
            if not raw_header:
                errors.append(f"XLSX file has no header row: {xf.name}")
                continue
            header = [col.strip() for col in raw_header]
            if not observed_header:
                observed_header = header
            header_set = set(header)
            missing = [col for col in expected if col not in header_set]
            if missing:
                errors.append(
                    f"Missing required ORESTAR columns in {xf.name}: {', '.join(missing)}"
                )
            total_rows += sum(1 for _ in rows_iter)
        except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError) as exc:
            errors.append(f"Corrupt or unreadable XLSX {xf.name}: {exc}")

    return SchemaValidationResult(
        file_role=file_role,
        file_path=file_path,
        is_valid=not errors,
        schedule=schedule,
        expected_columns=expected,
        observed_columns=observed_header,
        row_count=total_rows,
        errors=errors,
    )

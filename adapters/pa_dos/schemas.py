"""Fail-closed per-file CSV schema definitions and validators for Pennsylvania DOS."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

PA_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "filer": (
        "CampaignfinanceID",
        "FILERID",
        "EYEAR",
        "SubmittedDate",
        "CYCLE",
        "AMMEND",
        "TERMINATE",
        "FILERTYPE",
        "FILERNAME",
        "OFFICE",
        "DISTRICT",
        "PARTY",
        "ADDRESS1",
        "ADDRESS2",
        "CITY",
        "STATE",
        "ZIPCODE",
        "COUNTY",
        "PHONE",
        "BEGINNING",
        "MONETARY",
        "INKIND",
    ),
    "contrib": (
        "CampaignFinanceID",
        "FilerID",
        "EYEAR",
        "SubmittedDate",
        "CYCLE",
        "Section",
        "CONTRIBUTOR",
        "ADDRESS1",
        "ADDRESS2",
        "CITY",
        "STATE",
        "ZIPCODE",
        "OCCUPATION",
        "ENAME",
        "EADDRESS1",
        "EADDRESS2",
        "ECITY",
        "ESTATE",
        "EZIPCODE",
        "CONTDATE1",
        "CONTAMT1",
        "CONTDATE2",
        "CONTAMT2",
        "CONTDATE3",
        "CONTAMT3",
        "CONTDESC",
    ),
    "expense": (
        "CampaignFinanceID",
        "FILERID",
        "EYEAR",
        "SubmittedDate",
        "CYCLE",
        "EXPNAME",
        "ADDRESS1",
        "ADDRESS2",
        "CITY",
        "STATE",
        "ZIPCODE",
        "EXPDATE",
        "EXPAMT",
        "EXPDESC",
    ),
    "debt": (
        "CampaignFinanceID",
        "FILERID",
        "EYEAR",
        "SubmittedDate",
        "CYCLE",
        "DBTNAME",
        "ADDRESS1",
        "ADDRESS2",
        "CITY",
        "STATE",
        "ZIPCODE",
        "DBTDATE",
        "DBTAMT",
        "DBTDESC",
    ),
    "receipt": (
        "CampaignFinanceID",
        "FILERID",
        "EYEAR",
        "SubmittedDate",
        "CYCLE",
        "RECNAME",
        "ADDRESS1",
        "ADDRESS2",
        "CITY",
        "STATE",
        "ZIPCODE",
        "RECDESC",
        "RECDATE",
        "RECAMT",
    ),
}

PA_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "filer": None,
    "contrib": "receipts",
    "expense": "expenditures",
    "debt": "debts",
    "receipt": "receipts_other",
}


def open_pa_text_file(file_path: Path):
    """Open a PA DOS .txt CSV file using UTF-8-SIG if valid, else Windows-1252."""
    raw_head = file_path.read_bytes()[:65536]
    # Quick probe + full UTF-8 check only if needed; cp1252 is superset of ASCII and handles 0x80-0x9f
    try:
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            for _ in fh:
                pass
        return file_path.open("r", encoding="utf-8-sig", newline="")
    except UnicodeDecodeError:
        return file_path.open("r", encoding="cp1252", errors="replace", newline="")


def validate_pa_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed CSV header validator for PA DOS campaign finance exports."""
    expected = list(PA_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = PA_ROLE_TO_SCHEDULE.get(file_role)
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
            errors=[f"Unknown PA DOS file_role '{file_role}'"],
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
        with open_pa_text_file(file_path) as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                errors.append(f"CSV file '{file_path.name}' is empty or missing header row")
            else:
                observed = [col.lstrip("\ufeff").strip() for col in header if col is not None]
                obs_set = set(observed)
                missing = [col for col in expected if col not in obs_set]
                if missing:
                    errors.append(
                        f"Missing required columns for PA DOS '{file_role}': {', '.join(missing)}"
                    )
                for _ in reader:
                    row_count += 1
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        errors.append(f"Failed to read PA DOS CSV '{file_path.name}': {exc}")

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

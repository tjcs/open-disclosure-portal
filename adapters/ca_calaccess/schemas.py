"""Fail-closed per-file TSV header validators for California SOS CAL-ACCESS exports."""

from __future__ import annotations

from pathlib import Path

from adapters.base import SchemaValidationResult

CA_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "cvr": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "FILER_ID",
        "FILER_NAML",
        "RPT_DATE",
        "FROM_DATE",
        "THRU_DATE",
    ),
    "smry": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "LINE_ITEM",
        "AMOUNT_A",
    ),
    "rcpt": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
        "AMOUNT",
    ),
    "expn": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
        "AMOUNT",
    ),
    "s496": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
        "AMOUNT",
    ),
    "s497": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
        "AMOUNT",
    ),
    "loan": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
    ),
    "debt": (
        "FILING_ID",
        "AMEND_ID",
        "FORM_TYPE",
        "TRAN_ID",
    ),
    "cvr_so": (
        "FILING_ID",
        "AMEND_ID",
        "FILER_ID",
        "FILER_NAML",
        "RPT_DATE",
    ),
}

CA_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "cvr": None,
    "smry": None,
    "cvr_so": None,
    "rcpt": "receipts",
    "expn": "expenditures",
    "s496": "ie_direct",
    "s497": "late_contribution",
    "loan": "loans",
    "debt": "debts",
}


def validate_ca_tsv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed header validator for tab-delimited CAL-ACCESS TSV files."""
    expected = list(CA_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = CA_ROLE_TO_SCHEDULE.get(file_role)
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
        with file_path.open("rb") as fh:
            first_line = fh.readline()
            if not first_line:
                errors.append(f"Empty CAL-ACCESS TSV file: {file_path.name}")
            else:
                observed = [
                    col.strip()
                    for col in first_line.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                ]
                for _ in fh:
                    row_count += 1
    except Exception as exc:
        errors.append(f"Failed reading CAL-ACCESS TSV '{file_path.name}': {exc}")

    if observed and expected:
        obs_set = set(observed)
        missing = [col for col in expected if col not in obs_set]
        if missing:
            errors.append(
                f"Missing required columns for CAL-ACCESS '{file_role}': {', '.join(missing)}"
            )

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

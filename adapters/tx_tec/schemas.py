"""Fail-closed per-file CSV header validators for Texas Ethics Commission bulk archives."""

from __future__ import annotations

import csv
from pathlib import Path

from adapters.base import SchemaValidationResult

TX_FILE_ROLE_SCHEDULES: dict[str, str | None] = {
    "filers": None,
    "cover": None,
    "cover_ss": None,
    "cover_t": None,
    "contribs": "receipts",
    "cont_ss": "receipts",
    "cont_t": "receipts",
    "expend": "expenditures",
    "expn_t": "expenditures",
    "cand": "ie_direct",
    "loans": "loans",
    "debts": "debts",
}

TX_REQUIRED_COLUMNS: dict[str, list[str]] = {
    "filers": [
        "recordType",
        "filerIdent",
        "filerTypeCd",
        "filerName",
        "filerStreetCity",
        "filerStreetStateCd",
        "filerStreetPostalCode",
        "filerFilerpersStatusCd",
    ],
    "cover": [
        "recordType",
        "formTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "filerTypeCd",
        "filerName",
        "reportTypeCd1",
        "periodStartDt",
        "periodEndDt",
        "unitemizedContribAmount",
        "totalContribAmount",
        "unitemizedExpendAmount",
        "totalExpendAmount",
        "loanBalanceAmount",
        "contribsMaintainedAmount",
    ],
    "cover_ss": [
        "recordType",
        "formTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "filerTypeCd",
        "filerName",
    ],
    "cover_t": [
        "recordType",
        "formTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "filerTypeCd",
        "filerName",
    ],
    "contribs": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "contributionInfoId",
        "contributionDt",
        "contributionAmount",
        "contributorPersentTypeCd",
    ],
    "cont_ss": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "contributionInfoId",
        "contributionDt",
        "contributionAmount",
    ],
    "cont_t": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "contributionInfoId",
        "contributionDt",
        "contributionAmount",
    ],
    "expend": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "expendInfoId",
        "expendDt",
        "expendAmount",
        "payeePersentTypeCd",
    ],
    "expn_t": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "expendInfoId",
        "expendDt",
        "expendAmount",
    ],
    "cand": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "expendInfoId",
        "expendDt",
        "expendAmount",
        "candidatePersentTypeCd",
    ],
    "loans": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "loanInfoId",
        "loanDt",
        "loanAmount",
    ],
    "debts": [
        "recordType",
        "formTypeCd",
        "schedFormTypeCd",
        "reportInfoIdent",
        "receivedDt",
        "infoOnlyFlag",
        "filerIdent",
        "loanInfoId",
    ],
}


def base_role_name(file_role: str) -> str:
    """Normalize sharded role keys like 'contribs:contribs_113.csv' -> 'contribs'."""
    return file_role.split(":", 1)[0]


def validate_tx_csv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """Fail-closed per-file CSV header validator for Texas TEC bulk exports."""
    role_key = base_role_name(file_role)
    expected = TX_REQUIRED_COLUMNS.get(role_key, [])
    schedule = TX_FILE_ROLE_SCHEDULES.get(role_key)

    if not expected:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=[],
            observed_columns=[],
            errors=[f"Unknown Texas TEC file_role '{file_role}'"],
        )

    if not file_path.exists():
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=expected,
            observed_columns=[],
            errors=[f"Missing file: {file_path}"],
        )

    errors: list[str] = []
    observed: list[str] = []
    row_count = 0

    try:
        with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None)
            if not header:
                return SchemaValidationResult(
                    file_role=file_role,
                    file_path=file_path,
                    is_valid=False,
                    schedule=schedule,
                    expected_columns=expected,
                    observed_columns=[],
                    errors=["Empty CSV file (missing header row)"],
                )
            observed = [col.strip() for col in header]
            observed_set = set(observed)
            missing = [col for col in expected if col not in observed_set]
            if missing:
                errors.append(
                    f"Missing required columns for {file_role}: {', '.join(missing)}"
                )
            for _ in reader:
                row_count += 1
    except Exception as exc:
        errors.append(f"Failed reading CSV {file_path.name}: {exc}")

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

"""Fail-closed per-file TSV schema definitions and validators for IL ISBE bulk exports."""

from __future__ import annotations

from pathlib import Path

from adapters.base import SchemaValidationResult

IL_REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "committees": (
        "ID",
        "TypeOfCommittee",
        "StateCommittee",
        "StateID",
        "LocalCommittee",
        "LocalID",
        "ReferName",
        "Name",
        "Address1",
        "Address2",
        "Address3",
        "City",
        "State",
        "Zip",
        "Status",
        "StatusDate",
        "CreationDate",
        "CreationAmount",
        "DispFundsReturn",
        "DispFundsPolComm",
        "DispFundsCharity",
        "DispFunds95",
        "DispFundsDescrip",
        "CanSuppOpp",
        "PolicySuppOpp",
        "PartyAffiliation",
        "Purpose",
    ),
    "candidates": (
        "ID",
        "LastName",
        "FirstName",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "Office",
        "DistrictType",
        "District",
        "ResidenceCounty",
        "PartyAffiliation",
        "RedactionRequested",
    ),
    "cmte_cand_links": (
        "ID",
        "CommitteeID",
        "CandidateID",
    ),
    "filed_docs": (
        "ID",
        "CommitteeID",
        "FiledDocType",
        "DocName",
        "Amend",
        "Comment",
        "Pages",
        "ElectionType",
        "ElectionYear",
        "RptPdBegDate",
        "RptPdEndDate",
        "RcvdAt",
        "RcvdDateTime",
        "Source",
        "Provider",
        "SignerLastOnlyName",
        "SignerFirstName",
        "SbmttrLastOnlyName",
        "SbmttrFirstName",
        "SbmttrAddress1",
        "SbmttrAddress2",
        "SbmttrCity",
        "SbmttrState",
        "SbmttrZip",
        "B9SignerLastOnlyName",
        "B9SignerFirstName",
        "Archived",
        "Clarification",
        "RedactionRequested",
    ),
    "d2_totals": (
        "ID",
        "CommitteeID",
        "FiledDocID",
        "BegFundsAvail",
        "IndivContribI",
        "IndivContribNI",
        "XferInI",
        "XferInNI",
        "LoanRcvI",
        "LoanRcvNI",
        "OtherRctI",
        "OtherRctNI",
        "TotalReceipts",
        "InKindI",
        "InKindNI",
        "TotalInKind",
        "XferOutI",
        "XferOutNI",
        "LoanMadeI",
        "LoanMadeNI",
        "ExpendI",
        "ExpendNI",
        "IndependentExpI",
        "IndependentExpNI",
        "TotalExpend",
        "DebtsI",
        "DebtsNI",
        "TotalDebts",
        "TotalInvest",
        "EndFundsAvail",
        "Archived",
    ),
    "investments": (
        "ID",
        "CommitteeID",
        "FiledDocID",
        "Description",
        "PurchaseDate",
        "PurchaseShares",
        "PurchasePrice",
        "CurrentValue",
        "LiquidValue",
        "LiquidDate",
        "LastOnlyName",
        "FirstName",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "Archived",
        "Country",
    ),
    "receipts": (
        "ID",
        "CommitteeID",
        "FiledDocID",
        "ETransID",
        "LastOnlyName",
        "FirstName",
        "RcvDate",
        "Amount",
        "AggregateAmount",
        "LoanAmount",
        "Occupation",
        "Employer",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "D2Part",
        "Description",
        "VendorLastOnlyName",
        "VendorFirstName",
        "VendorAddress1",
        "VendorAddress2",
        "VendorCity",
        "VendorState",
        "VendorZip",
        "Archived",
        "Country",
        "RedactionRequested",
    ),
    "expenditures": (
        "ID",
        "CommitteeID",
        "FiledDocID",
        "ETransID",
        "LastOnlyName",
        "FirstName",
        "ExpendedDate",
        "Amount",
        "AggregateAmount",
        "Address1",
        "Address2",
        "City",
        "State",
        "Zip",
        "D2Part",
        "Purpose",
        "CandidateName",
        "Office",
        "Supporting",
        "Opposing",
        "Archived",
        "Country",
        "RedactionRequested",
    ),
}

IL_ROLE_TO_SCHEDULE: dict[str, str | None] = {
    "committees": None,
    "candidates": None,
    "cmte_cand_links": None,
    "filed_docs": None,
    "d2_totals": None,
    "investments": "investments",
    "receipts": "receipts",
    "expenditures": "expenditures",
}


def validate_il_tsv_schema(file_role: str, file_path: Path) -> SchemaValidationResult:
    """
    Fail-closed TSV header validator for Illinois ISBE bulk `.txt` exports.

    Uses buffered binary newline counting so 1+ GB TSV files validate in ~1s with O(1) RAM.
    """
    expected = list(IL_REQUIRED_COLUMNS.get(file_role, ()))
    schedule = IL_ROLE_TO_SCHEDULE.get(file_role)
    errors: list[str] = []

    if file_role not in IL_REQUIRED_COLUMNS:
        return SchemaValidationResult(
            file_role=file_role,
            file_path=file_path,
            is_valid=False,
            schedule=schedule,
            expected_columns=[],
            observed_columns=[],
            row_count=0,
            errors=[f"Unknown IL ISBE file_role: '{file_role}'"],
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
        with file_path.open("rb") as fh:
            first_line = fh.readline()
            if not first_line:
                errors.append(f"Empty IL ISBE TSV file: {file_path.name}")
            else:
                decoded = first_line.decode("utf-8-sig", errors="replace").rstrip("\r\n")
                observed = [col.strip() for col in decoded.split("\t") if col is not None]
                obs_set = set(observed)
                missing = [col for col in expected if col not in obs_set]
                if missing:
                    errors.append(
                        f"Missing required columns for IL ISBE '{file_role}': {', '.join(missing)}"
                    )
                last_byte = b"\n"
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    row_count += chunk.count(b"\n")
                    last_byte = chunk[-1:]
                if last_byte not in (b"\n", b"\r"):
                    row_count += 1
    except OSError as exc:
        errors.append(f"Failed reading IL ISBE TSV '{file_path.name}': {exc}")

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

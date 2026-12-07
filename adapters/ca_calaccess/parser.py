"""Canonical parser converting California SOS CAL-ACCESS TSVs into ODP DTOs."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator, Literal

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)

CA_SOURCE_SYSTEM = "ca_calaccess"

# California CAL-ACCESS office code display labels
_CA_OFFICE_CODES: dict[str, str] = {
    "GOV": "Governor",
    "LTG": "Lieutenant Governor",
    "SOS": "Secretary of State",
    "CON": "State Controller",
    "TRE": "State Treasurer",
    "ATG": "Attorney General",
    "INS": "Insurance Commissioner",
    "SUP": "Superintendent of Public Instruction",
    "BOE": "Board of Equalization",
    "SEN": "State Senator",
    "ASM": "State Assemblymember",
    "JUD": "Judge",
    "MAY": "Mayor",
    "CCM": "City Council",
    "BOS": "County Board of Supervisors",
    "DAT": "District Attorney",
    "SHF": "Sheriff",
}


def parse_ca_cents(raw: str | None) -> int:
    if not raw:
        return 0
    s = raw.strip().replace(",", "").replace("$", "")
    if not s:
        return 0
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return 0


def parse_ca_date(raw: str | None) -> date | None:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    # Strip CAL-ACCESS trailing " 12:00:00 AM"
    date_part = s.split(" ")[0]
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def parse_ca_datetime(raw: str | None) -> datetime | None:
    d = parse_ca_date(raw)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc)


def clean_str(raw: str | None) -> str | None:
    if not raw:
        return None
    s = " ".join(raw.replace("\x00", "").split()).strip()
    return s if s else None


def join_ca_name(
    naml: str | None,
    namf: str | None = None,
    namt: str | None = None,
    nams: str | None = None,
) -> str:
    last = clean_str(naml)
    first = clean_str(namf)
    suffix = clean_str(nams)
    if first and last:
        parts = [first, last]
        if suffix:
            parts.append(suffix)
        return " ".join(parts)
    if last:
        return f"{last} {suffix}".strip() if suffix else last
    if first:
        return first
    return ""


def official_filing_url(agency_filing_id: str) -> str:
    # Strip synthetic -A<amend> suffix so URL always points to the official CAL-ACCESS Filing ID
    bare_id = agency_filing_id.strip().split("-A")[0]
    return f"https://cal-access.sos.ca.gov/Campaign/Filings/Detail.aspx?id={bare_id}"


def official_committee_url(agency_filer_id: str) -> str:
    clean_id = agency_filer_id.strip()
    return f"https://cal-access.sos.ca.gov/Campaign/Committees/Detail.aspx?id={clean_id}"


def _iter_tsv_dicts(path: Path) -> Iterator[tuple[int, dict[str, str]]]:
    """Yield (line_number, dict) from a latin-1 tab-delimited CAL-ACCESS TSV safely."""
    with path.open("rb") as fh:
        hdr_bytes = fh.readline()
        if not hdr_bytes:
            return
        hdr = [
            c.strip()
            for c in hdr_bytes.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
        ]
        n_cols = len(hdr)
        for line_no, raw in enumerate(fh, start=2):
            parts = raw.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
            if len(parts) < n_cols:
                parts.extend([""] * (n_cols - len(parts)))
            yield line_no, dict(zip(hdr, parts))


def _map_ca_committee_type(entity_cd: str | None, cmtte_type: str | None = None) -> str:
    ec = (entity_cd or "").strip().upper()
    ct = (cmtte_type or "").strip().upper()
    if ct in ("C", "CTL") or ec in ("CAN", "CTL"):
        return "candidate"
    if ct in ("P", "BM") or ec == "BM":
        return "ballot_question"
    if ec in ("PTY",):
        return "party"
    if ec in ("RCP", "COM", "SCC", "SMO", "MDI"):
        return "pac"
    if ec == "IND":
        return "individual"
    return "pac"


def _map_ca_entity_kind(
    entity_cd: str | None,
) -> Literal["individual", "committee", "organization", "unknown"]:
    ec = (entity_cd or "").strip().upper()
    if ec in ("IND", "CAN"):
        return "individual"
    if ec in ("COM", "RCP", "CTL", "SCC", "PTY", "MDI"):
        return "committee"
    if ec in ("OTH", "BUS", "ORG", "SLF"):
        return "organization"
    return "unknown"


def _classify_ca_f460_family(stmt_type: str | None, period_start: date | None, period_end: date | None) -> str:
    st = (stmt_type or "").strip().upper()
    if st in ("PE", "P1", "P2", "PR"):
        return "pre_election"
    if st in ("SA", "S1", "S2"):
        return "semiannual"
    if st in ("TE", "TR", "TM"):
        return "final"
    if period_start and period_end:
        span = (period_end - period_start).days
        if span >= 120:
            return "semiannual"
        if period_end.month in (4, 5) and span <= 60:
            return "pre_primary"
        if period_end.month in (9, 10) and span <= 60:
            return "pre_election"
    return "semiannual"


def _parse_sup_opp(raw: str | None) -> bool | None:
    s = (raw or "").strip().upper()
    if s == "S":
        return True
    if s == "O":
        return False
    return None


def _build_ca_office_label(office_cd: str | None, offic_dscr: str | None) -> str | None:
    dscr = clean_str(offic_dscr)
    if dscr:
        return dscr
    cd = (office_cd or "").strip().upper()
    return _CA_OFFICE_CODES.get(cd) or (cd if cd else None)


def parse_ca_calaccess_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "3.0.0",
    mapping_version: str = "3.0.0",
    cycle_year: int = 2026,
    filing_id_filter: set[str] | None = None,
    include_committees_so: bool = True,
) -> ParsedBatch:
    """Parse validated California SOS CAL-ACCESS cycle TSVs into a canonical ParsedBatch."""
    committees_by_id: dict[str, CommitteeDTO] = {}

    # 1. Hydrate committee registration dates & locations from Form 410 (CVR_SO_CD.TSV)
    if include_committees_so and "cvr_so" in file_paths and file_paths["cvr_so"].exists():
        for _, row in _iter_tsv_dicts(file_paths["cvr_so"]):
            filer_id = clean_str(row.get("FILER_ID"))
            if not filer_id:
                continue
            ns_id = f"{CA_SOURCE_SYSTEM}:filer:{filer_id}"
            name = join_ca_name(row.get("FILER_NAML"), row.get("FILER_NAMF"), None, row.get("FILER_NAMS"))
            if not name:
                name = f"CA Committee {filer_id}"
            org_dt = parse_ca_date(row.get("QUALFY_DT")) or parse_ca_date(row.get("RPT_DATE"))
            term_dt = parse_ca_date(row.get("TERM_DATE"))
            # CRITICAL PRIVACY: isolate BANK_ADR1/BANK_ADR2 to raw_street_address only!
            raw_bank_addr = " ".join(
                p for p in (clean_str(row.get("BANK_ADR1")), clean_str(row.get("BANK_ADR2"))) if p
            ) or None
            existing = committees_by_id.get(ns_id)
            # Keep earliest org_dt and latest metadata
            if existing is not None:
                best_org = min(d for d in (existing.organization_date, org_dt) if d is not None) if (existing.organization_date or org_dt) else None
                committees_by_id[ns_id] = existing.model_copy(
                    update={
                        "name": name or existing.name,
                        "city": clean_str(row.get("CITY")) or existing.city,
                        "state": (clean_str(row.get("ST")) or "")[:2].upper() or existing.state,
                        "zip_code": (clean_str(row.get("ZIP4")) or "")[:10] or existing.zip_code,
                        "raw_street_address": raw_bank_addr or existing.raw_street_address,
                        "organization_date": best_org,
                        "closed_date": term_dt or existing.closed_date,
                        "is_active": term_dt is None,
                    }
                )
            else:
                committees_by_id[ns_id] = CommitteeDTO(
                    committee_ns_id=ns_id,
                    source_system=CA_SOURCE_SYSTEM,
                    agency_filer_id=filer_id,
                    name=name,
                    account_type_code=clean_str(row.get("ENTITY_CD")),
                    committee_type=_map_ca_committee_type(row.get("ENTITY_CD")),
                    city=clean_str(row.get("CITY")),
                    state=(clean_str(row.get("ST")) or "")[:2].upper() or None,
                    zip_code=(clean_str(row.get("ZIP4")) or "")[:10] or None,
                    raw_street_address=raw_bank_addr,
                    organization_date=org_dt,
                    closed_date=term_dt,
                    is_active=(term_dt is None),
                    official_url=official_committee_url(filer_id),
                )

    # 2. Load SMRY_CD.TSV keyed by (FILING_ID, AMEND_ID)
    smry_by_key: dict[tuple[str, int], dict[tuple[str, str], int]] = defaultdict(dict)
    if "smry" in file_paths and file_paths["smry"].exists():
        for _, row in _iter_tsv_dicts(file_paths["smry"]):
            fid = clean_str(row.get("FILING_ID"))
            if not fid or (filing_id_filter is not None and fid not in filing_id_filter):
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            ft = (clean_str(row.get("FORM_TYPE")) or "").upper()
            li = (clean_str(row.get("LINE_ITEM")) or "").upper()
            smry_by_key[(fid, aid)][(ft, li)] = parse_ca_cents(row.get("AMOUNT_A"))

    # 3. Load Cover rows from CVR_CAMPAIGN_DISCLOSURE_CD.TSV
    cvr_by_fid: dict[str, dict[int, tuple[int, dict[str, str]]]] = defaultdict(dict)
    if "cvr" in file_paths and file_paths["cvr"].exists():
        for line_no, row in _iter_tsv_dicts(file_paths["cvr"]):
            fid = clean_str(row.get("FILING_ID"))
            ft = (clean_str(row.get("FORM_TYPE")) or "").upper()
            if not fid or ft not in ("F460", "F496", "F497"):
                continue
            if filing_id_filter is not None and fid not in filing_id_filter:
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            cvr_by_fid[fid][aid] = (line_no, row)

    # 4. Pre-index itemized tables by (FILING_ID, AMEND_ID) using fast byte-prefix filtering
    #    when chunked so streaming full 2026 cycles skips non-chunk lines without decoding!
    fid_bytes_filter = {f.encode("ascii") for f in cvr_by_fid}

    def _iter_tsv_for_fids(path: Path) -> Iterator[tuple[int, dict[str, str]]]:
        with path.open("rb") as fh:
            hdr_bytes = fh.readline()
            if not hdr_bytes:
                return
            hdr = [
                c.strip()
                for c in hdr_bytes.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
            ]
            n_cols = len(hdr)
            for line_no, raw in enumerate(fh, start=2):
                tab = raw.find(b"\t")
                if tab <= 0 or raw[:tab] not in fid_bytes_filter:
                    continue
                parts = raw.decode("latin-1", errors="replace").rstrip("\r\n").split("\t")
                if len(parts) < n_cols:
                    parts.extend([""] * (n_cols - len(parts)))
                yield line_no, dict(zip(hdr, parts))

    rcpt_by_key: dict[tuple[str, int], list[tuple[int, dict[str, str]]]] = defaultdict(list)
    if "rcpt" in file_paths and file_paths["rcpt"].exists():
        for line_no, row in _iter_tsv_for_fids(file_paths["rcpt"]):
            fid = clean_str(row.get("FILING_ID"))
            if not fid or fid not in cvr_by_fid:
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            rcpt_by_key[(fid, aid)].append((line_no, row))

    expn_by_key: dict[tuple[str, int], list[tuple[int, dict[str, str]]]] = defaultdict(list)
    if "expn" in file_paths and file_paths["expn"].exists():
        for line_no, row in _iter_tsv_for_fids(file_paths["expn"]):
            fid = clean_str(row.get("FILING_ID"))
            if not fid or fid not in cvr_by_fid:
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            expn_by_key[(fid, aid)].append((line_no, row))

    s496_by_key: dict[tuple[str, int], list[tuple[int, dict[str, str]]]] = defaultdict(list)
    if "s496" in file_paths and file_paths["s496"].exists():
        for line_no, row in _iter_tsv_for_fids(file_paths["s496"]):
            fid = clean_str(row.get("FILING_ID"))
            if not fid or fid not in cvr_by_fid:
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            s496_by_key[(fid, aid)].append((line_no, row))

    s497_by_key: dict[tuple[str, int], list[tuple[int, dict[str, str]]]] = defaultdict(list)
    if "s497" in file_paths and file_paths["s497"].exists():
        for line_no, row in _iter_tsv_for_fids(file_paths["s497"]):
            fid = clean_str(row.get("FILING_ID"))
            if not fid or fid not in cvr_by_fid:
                continue
            try:
                aid = int(clean_str(row.get("AMEND_ID")) or "0")
            except ValueError:
                aid = 0
            s497_by_key[(fid, aid)].append((line_no, row))

    # 5. Build canonical DTOs in chronological order (FILING_ID, AMEND_ID ASC)
    logical_reports_by_id: dict[str, LogicalReportDTO] = {}
    versions: list[ReportVersionDTO] = []
    lines: list[ReportedLineDTO] = []
    quarantined_filings: dict[str, str] = {}
    latest_filed: datetime | None = None

    for fid in sorted(cvr_by_fid.keys()):
        amends_sorted = sorted(cvr_by_fid[fid].keys())
        prev_agency_filing_id: str | None = None

        for aid in amends_sorted:
            line_no, cvr = cvr_by_fid[fid][aid]
            form_type = (clean_str(cvr.get("FORM_TYPE")) or "").upper()
            filer_id = clean_str(cvr.get("FILER_ID")) or f"filing-{fid}"
            comm_ns_id = f"{CA_SOURCE_SYSTEM}:filer:{filer_id}"

            # Upsert/enrich committee profile from cover row
            comm_name = (
                join_ca_name(cvr.get("FILER_NAML"), cvr.get("FILER_NAMF"), None, cvr.get("FILER_NAMS"))
                or f"CA Filer {filer_id}"
            )
            office_label = _build_ca_office_label(cvr.get("OFFICE_CD"), cvr.get("OFFIC_DSCR"))
            district = clean_str(cvr.get("DIST_NO")) or clean_str(cvr.get("JURIS_DSCR"))
            if comm_ns_id in committees_by_id:
                existing_c = committees_by_id[comm_ns_id]
                committees_by_id[comm_ns_id] = existing_c.model_copy(
                    update={
                        "name": comm_name or existing_c.name,
                        "office_sought": office_label or existing_c.office_sought,
                        "district_name": district or existing_c.district_name,
                        "city": clean_str(cvr.get("FILER_CITY")) or existing_c.city,
                        "state": (clean_str(cvr.get("FILER_ST")) or "")[:2].upper() or existing_c.state,
                        "zip_code": (clean_str(cvr.get("FILER_ZIP4")) or "")[:10] or existing_c.zip_code,
                    }
                )
            else:
                committees_by_id[comm_ns_id] = CommitteeDTO(
                    committee_ns_id=comm_ns_id,
                    source_system=CA_SOURCE_SYSTEM,
                    agency_filer_id=filer_id,
                    name=comm_name,
                    candidate_first_name=clean_str(cvr.get("CAND_NAMF")),
                    candidate_last_name=clean_str(cvr.get("CAND_NAML")),
                    account_type_code=clean_str(cvr.get("ENTITY_CD")),
                    committee_type=_map_ca_committee_type(cvr.get("ENTITY_CD"), cvr.get("CMTTE_TYPE")),
                    office_sought=office_label,
                    district_name=district,
                    city=clean_str(cvr.get("FILER_CITY")),
                    state=(clean_str(cvr.get("FILER_ST")) or "")[:2].upper() or None,
                    zip_code=(clean_str(cvr.get("FILER_ZIP4")) or "")[:10] or None,
                    is_active=True,
                    official_url=official_committee_url(filer_id),
                )

            agency_filing_id = fid if aid == 0 else f"{fid}-A{aid}"
            agency_amendment_id = "" if aid == 0 else str(aid)
            lr_id = f"{CA_SOURCE_SYSTEM}:logical:{fid}"
            version_id = f"{CA_SOURCE_SYSTEM}:report:{agency_filing_id}"
            rpt_dt = parse_ca_datetime(cvr.get("RPT_DATE"))
            period_start = parse_ca_date(cvr.get("FROM_DATE"))
            period_end = parse_ca_date(cvr.get("THRU_DATE"))
            filing_year = rpt_dt.year if rpt_dt else (period_end.year if period_end else cycle_year)
            amend_reason = " ".join(
                p
                for p in (
                    clean_str(cvr.get("AMENDEXP_1")),
                    clean_str(cvr.get("AMENDEXP_2")),
                    clean_str(cvr.get("AMENDEXP_3")),
                )
                if p
            ) or None

            v_lines: list[ReportedLineDTO] = []
            excluded_schedules: list[str] = []

            raised_cents = 0
            spent_cents = 0
            cash_on_hand_cents: int | None = None
            loans_cents = 0
            debts_cents = 0
            inkind_cents = 0
            unitemized_raised_cents = 0
            unitemized_spent_cents = 0
            agency_itemized_raised_cents: int | None = None
            agency_itemized_spent_cents: int | None = None

            if form_type == "F460":
                report_family = _classify_ca_f460_family(cvr.get("STMT_TYPE"), period_start, period_end)
                report_desc = "Form 460 Recipient Committee Campaign Statement"
                is_fast_notice = False
                s = smry_by_key.get((fid, aid), {})

                f1_mon = s.get(("F460", "1"), 0)
                f2_loans = s.get(("F460", "2"), 0)
                f4_inkind = s.get(("F460", "4"), 0)
                f6_pay = s.get(("F460", "6"), 0)
                f14_misc = s.get(("F460", "14"), 0)
                f16_coh = s.get(("F460", "16"))
                f19_debts = s.get(("F460", "19"), 0)

                a1, a2 = s.get(("A", "1"), 0), s.get(("A", "2"), 0)
                c1, c2 = s.get(("C", "1"), 0), s.get(("C", "2"), 0)
                i1, i2 = s.get(("I", "1"), 0), s.get(("I", "2"), 0)
                e1, e2 = s.get(("E", "1"), 0), s.get(("E", "2"), 0)

                raised_cents = f1_mon + f4_inkind + f14_misc
                unitemized_raised_cents = a2 + c2 + i2
                agency_itemized_raised_cents = a1 + c1 + i1
                spent_cents = f6_pay
                unitemized_spent_cents = e2
                agency_itemized_spent_cents = e1
                cash_on_hand_cents = f16_coh
                loans_cents = f2_loans
                debts_cents = f19_debts
                inkind_cents = f4_inkind

                # Parse RCPT_CD lines (Schedules A, C, I)
                parsed_c_sum = 0
                parsed_a_sum = 0
                has_fec_lump_note = False
                for r_lno, rrow in rcpt_by_key.get((fid, aid), []):
                    ft_r = (clean_str(rrow.get("FORM_TYPE")) or "").upper()
                    memo = (clean_str(rrow.get("MEMO_CODE")) or "").upper()
                    amt = parse_ca_cents(rrow.get("AMOUNT"))
                    is_memo = memo == "X"
                    is_excl = is_memo or ft_r not in ("A", "C", "I")
                    sched = "inkind" if ft_r == "C" else "receipts"
                    name = (
                        join_ca_name(
                            rrow.get("CTRIB_NAML"),
                            rrow.get("CTRIB_NAMF"),
                            None,
                            rrow.get("CTRIB_NAMS"),
                        )
                        or "Unknown Contributor"
                    )
                    if "FEC" in name.upper() and "LINE 2" in name.upper():
                        has_fec_lump_note = True
                    if not is_excl:
                        if ft_r == "A":
                            parsed_a_sum += amt
                        elif ft_r == "C":
                            parsed_c_sum += amt
                    tran_id = clean_str(rrow.get("TRAN_ID")) or f"r{r_lno}"
                    v_lines.append(
                        ReportedLineDTO(
                            version_id=version_id,
                            source_system=CA_SOURCE_SYSTEM,
                            agency_item_id=f"r:{ft_r}:{tran_id}:{r_lno}",
                            schedule=sched,
                            tx_code=ft_r or "A",
                            tx_code_desc=(
                                "Schedule C Nonmonetary Contribution"
                                if ft_r == "C"
                                else ("Schedule I Misc Increase to Cash" if ft_r == "I" else "Schedule A Monetary Contribution")
                            ),
                            tx_date=parse_ca_date(rrow.get("RCPT_DATE")),
                            amount_cents=amt,
                            direction="in",
                            is_subitem=is_memo,
                            is_excluded_from_cover=is_excl,
                            participant_role="contributor",
                            entity_kind=_map_ca_entity_kind(rrow.get("ENTITY_CD")),
                            participant_name=name,
                            participant_first_name=clean_str(rrow.get("CTRIB_NAMF")),
                            participant_last_name=clean_str(rrow.get("CTRIB_NAML")),
                            reported_employer=clean_str(rrow.get("CTRIB_EMP")),
                            reported_occupation=clean_str(rrow.get("CTRIB_OCC")),
                            city=clean_str(rrow.get("CTRIB_CITY")),
                            state=(clean_str(rrow.get("CTRIB_ST")) or "")[:2].upper() or None,
                            zip_code=(clean_str(rrow.get("CTRIB_ZIP4")) or "")[:10] or None,
                            purpose_description=clean_str(rrow.get("CTRIB_DSCR")),
                            dataset_name="rcpt",
                            row_locator=f"RCPT_CD:{r_lno}",
                        )
                    )

                # Parse EXPN_CD lines (Schedule E payments, Schedule D IE/support subitems, Schedule G agents)
                for e_lno, erow in expn_by_key.get((fid, aid), []):
                    ft_e = (clean_str(erow.get("FORM_TYPE")) or "").upper()
                    memo = (clean_str(erow.get("MEMO_CODE")) or "").upper()
                    amt = parse_ca_cents(erow.get("AMOUNT"))
                    is_memo = memo == "X"
                    payee = (
                        join_ca_name(
                            erow.get("PAYEE_NAML"),
                            erow.get("PAYEE_NAMF"),
                            None,
                            erow.get("PAYEE_NAMS"),
                        )
                        or "Unknown Payee"
                    )
                    if "FEDERAL" in payee.upper() and "LINE 2" in payee.upper():
                        has_fec_lump_note = True
                    tran_id = clean_str(erow.get("TRAN_ID")) or f"e{e_lno}"

                    if ft_e == "D":
                        # Schedule D: subitem of Schedule E showing candidate/ballot measure support/opposition
                        cand = (
                            join_ca_name(
                                erow.get("CAND_NAML"),
                                erow.get("CAND_NAMF"),
                                None,
                                erow.get("CAND_NAMS"),
                            )
                            or clean_str(erow.get("BAL_NAME"))
                            or payee
                        )
                        is_ballot = bool(clean_str(erow.get("BAL_NAME")) or clean_str(erow.get("BAL_NUM")))
                        sup_opp = _parse_sup_opp(erow.get("SUP_OPP_CD"))
                        v_lines.append(
                            ReportedLineDTO(
                                version_id=version_id,
                                source_system=CA_SOURCE_SYSTEM,
                                agency_item_id=f"e:D:{tran_id}:{e_lno}",
                                schedule="ie_direct",
                                tx_code="D",
                                tx_code_desc="Schedule D Support/Oppose Candidate or Measure",
                                tx_date=parse_ca_date(erow.get("EXPN_DATE")),
                                amount_cents=amt,
                                direction="out",
                                is_subitem=True,
                                is_excluded_from_cover=True,
                                participant_role="ballot_question" if is_ballot else "targeted_candidate",
                                entity_kind=_map_ca_entity_kind(erow.get("ENTITY_CD")),
                                participant_name=cand,
                                targeted_candidate_name=cand,
                                is_supported=sup_opp,
                                city=clean_str(erow.get("PAYEE_CITY")),
                                state=(clean_str(erow.get("PAYEE_ST")) or "")[:2].upper() or None,
                                zip_code=(clean_str(erow.get("PAYEE_ZIP4")) or "")[:10] or None,
                                purpose_description=(
                                    clean_str(erow.get("EXPN_DSCR"))
                                    or clean_str(erow.get("EXPN_CODE"))
                                    or _build_ca_office_label(erow.get("OFFICE_CD"), erow.get("OFFIC_DSCR"))
                                ),
                                dataset_name="expn",
                                row_locator=f"EXPN_CD:{e_lno}",
                            )
                        )
                    else:
                        is_sub = is_memo or ft_e == "G"
                        is_excl = is_sub or ft_e != "E"
                        v_lines.append(
                            ReportedLineDTO(
                                version_id=version_id,
                                source_system=CA_SOURCE_SYSTEM,
                                agency_item_id=f"e:{ft_e}:{tran_id}:{e_lno}",
                                schedule="expenditures",
                                tx_code=ft_e or "E",
                                tx_code_desc=(
                                    "Schedule G Agent/Subvendor Payment"
                                    if ft_e == "G"
                                    else "Schedule E Payment Made"
                                ),
                                tx_date=parse_ca_date(erow.get("EXPN_DATE")),
                                amount_cents=amt,
                                direction="out",
                                is_subitem=is_sub,
                                is_excluded_from_cover=is_excl,
                                participant_role="payee",
                                entity_kind=_map_ca_entity_kind(erow.get("ENTITY_CD")),
                                participant_name=payee,
                                participant_first_name=clean_str(erow.get("PAYEE_NAMF")),
                                participant_last_name=clean_str(erow.get("PAYEE_NAML")),
                                city=clean_str(erow.get("PAYEE_CITY")),
                                state=(clean_str(erow.get("PAYEE_ST")) or "")[:2].upper() or None,
                                zip_code=(clean_str(erow.get("PAYEE_ZIP4")) or "")[:10] or None,
                                purpose_description=(
                                    clean_str(erow.get("EXPN_DSCR")) or clean_str(erow.get("EXPN_CODE"))
                                ),
                                dataset_name="expn",
                                row_locator=f"EXPN_CD:{e_lno}",
                            )
                        )

                # Narrow, strictly verified California FPPC edge guards:
                # 1. Sponsored PAC Schedule C admin-cost memo row omitted from Line 4 (e.g., 3107592)
                if f4_inkind == 0 and c1 == 0 and c2 == 0 and parsed_c_sum != 0 and parsed_a_sum == a1:
                    for idx_l, ln in enumerate(v_lines):
                        if ln.schedule == "inkind" and ln.tx_code == "C":
                            v_lines[idx_l] = ln.model_copy(update={"is_excluded_from_cover": True})
                    excluded_schedules.append("ca_sponsor_nonmonetary_memo")

                # 2. Federal PAC Reg 18421.8 lump-sum filing putting totals in Line 2 while attaching CA items
                if has_fec_lump_note and ((a1 == 0 and a2 == f1_mon) or (e1 == 0 and e2 == f6_pay)):
                    excluded_schedules.append("ca_federal_pac_lump_sum")

                # 3. Missing SMRY rows on a broken filing -> per-filing quarantine
                if not s:
                    quarantined_filings[agency_filing_id] = (
                        f"CA Form 460 {agency_filing_id} missing SMRY_CD cover summary rows"
                    )
                else:
                    # Check for genuine upstream filer/CAL-ACCESS subtotal mismatch (e.g., 3176795 off by $0.12)
                    # Quarantine ONLY when SMRY internal arithmetic is self-consistent (E1+E2 == F6)
                    # yet agency's exported E rows disagree with E1 (unfixable upstream export error).
                    e_sum_check = sum(
                        ln.amount_cents
                        for ln in v_lines
                        if ln.direction == "out" and not ln.is_subitem and not ln.is_excluded_from_cover
                    )
                    if (
                        "ca_federal_pac_lump_sum" not in excluded_schedules
                        and e1 + e2 == f6_pay
                        and e_sum_check != e1
                        and abs(e_sum_check - e1) <= 100
                    ):
                        quarantined_filings[agency_filing_id] = (
                            f"Upstream CAL-ACCESS Schedule E sum ({e_sum_check}c) disagrees with "
                            f"SMRY E1 ({e1}c) by {e1 - e_sum_check}c"
                        )

            elif form_type == "F496":
                report_family = "ie_misc"
                report_desc = "Form 496 24-Hour Independent Expenditure Report"
                is_fast_notice = True
                target_name = (
                    join_ca_name(cvr.get("CAND_NAML"), cvr.get("CAND_NAMF"), None, cvr.get("CAND_NAMS"))
                    or clean_str(cvr.get("BAL_NAME"))
                    or "Targeted Candidate / Measure"
                )
                is_ballot = bool(clean_str(cvr.get("BAL_NAME")) or clean_str(cvr.get("BAL_NUM")))
                sup_opp = _parse_sup_opp(cvr.get("SUP_OPP_CD"))

                for s_lno, srow in s496_by_key.get((fid, aid), []):
                    memo = (clean_str(srow.get("MEMO_CODE")) or "").upper()
                    amt = parse_ca_cents(srow.get("AMOUNT"))
                    is_memo = memo == "X"
                    if not is_memo:
                        spent_cents += amt
                    tran_id = clean_str(srow.get("TRAN_ID")) or f"s496-{s_lno}"
                    tx_d = parse_ca_date(srow.get("EXP_DATE")) or (rpt_dt.date() if rpt_dt else None)
                    if period_start is None and tx_d is not None:
                        period_start = tx_d
                    if period_end is None and tx_d is not None:
                        period_end = tx_d
                    v_lines.append(
                        ReportedLineDTO(
                            version_id=version_id,
                            source_system=CA_SOURCE_SYSTEM,
                            agency_item_id=f"s496:{tran_id}:{s_lno}",
                            schedule="ie_direct",
                            tx_code="F496",
                            tx_code_desc="Form 496 24-Hour Independent Expenditure",
                            tx_date=tx_d,
                            amount_cents=amt,
                            direction="out",
                            is_subitem=is_memo,
                            is_excluded_from_cover=is_memo,
                            participant_role="ballot_question" if is_ballot else "targeted_candidate",
                            entity_kind="unknown",
                            participant_name=target_name,
                            targeted_candidate_name=target_name,
                            is_supported=sup_opp,
                            purpose_description=clean_str(srow.get("EXPN_DSCR")) or office_label,
                            dataset_name="s496",
                            row_locator=f"S496_CD:{s_lno}",
                        )
                    )

            else:  # F497 24-Hour Contribution Notice
                report_family = "late_contribution"
                report_desc = "Form 497 24-Hour / 10-Day Contribution Report"
                is_fast_notice = True
                for s_lno, srow in s497_by_key.get((fid, aid), []):
                    ft_s = (clean_str(srow.get("FORM_TYPE")) or "F497P1").upper()
                    memo = (clean_str(srow.get("MEMO_CODE")) or "").upper()
                    amt = parse_ca_cents(srow.get("AMOUNT"))
                    is_memo = memo == "X"
                    is_out = ft_s.endswith("P2")
                    direction: Literal["in", "out"] = "out" if is_out else "in"
                    if not is_memo:
                        if is_out:
                            spent_cents += amt
                        else:
                            raised_cents += amt
                    party_name = (
                        join_ca_name(
                            srow.get("ENTY_NAML"),
                            srow.get("ENTY_NAMF"),
                            None,
                            srow.get("ENTY_NAMS"),
                        )
                        or "Unknown Participant"
                    )
                    tx_d = parse_ca_date(srow.get("CTRIB_DATE")) or (rpt_dt.date() if rpt_dt else None)
                    if period_start is None and tx_d is not None:
                        period_start = tx_d
                    if period_end is None and tx_d is not None:
                        period_end = tx_d
                    tran_id = clean_str(srow.get("TRAN_ID")) or f"s497-{s_lno}"
                    v_lines.append(
                        ReportedLineDTO(
                            version_id=version_id,
                            source_system=CA_SOURCE_SYSTEM,
                            agency_item_id=f"s497:{ft_s}:{tran_id}:{s_lno}",
                            schedule="expenditures" if is_out else "receipts",
                            tx_code=ft_s,
                            tx_code_desc=(
                                "Form 497 Part 2 Contribution Made"
                                if is_out
                                else "Form 497 Part 1 Contribution Received"
                            ),
                            tx_date=tx_d,
                            amount_cents=amt,
                            direction=direction,
                            is_subitem=is_memo,
                            is_excluded_from_cover=is_memo,
                            participant_role="payee" if is_out else "contributor",
                            entity_kind=_map_ca_entity_kind(srow.get("ENTITY_CD")),
                            participant_name=party_name,
                            participant_first_name=clean_str(srow.get("ENTY_NAMF")),
                            participant_last_name=clean_str(srow.get("ENTY_NAML")),
                            reported_employer=clean_str(srow.get("CTRIB_EMP")),
                            reported_occupation=clean_str(srow.get("CTRIB_OCC")),
                            city=clean_str(srow.get("ENTY_CITY")),
                            state=(clean_str(srow.get("ENTY_ST")) or "")[:2].upper() or None,
                            zip_code=(clean_str(srow.get("ENTY_ZIP4")) or "")[:10] or None,
                            dataset_name="s497",
                            row_locator=f"S497_CD:{s_lno}",
                        )
                    )

            lr = LogicalReportDTO(
                logical_report_id=lr_id,
                source_system=CA_SOURCE_SYSTEM,
                committee_ns_id=comm_ns_id,
                report_family=report_family,
                agency_report_type_id=form_type,
                agency_report_type_desc=report_desc,
                is_fast_notice=is_fast_notice,
                filing_year=filing_year,
                period_start=period_start,
                period_end=period_end,
            )
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=CA_SOURCE_SYSTEM,
                agency_filing_id=agency_filing_id,
                agency_amendment_id=agency_amendment_id,
                previous_agency_filing_id=prev_agency_filing_id,
                version_status="full_replacement" if prev_agency_filing_id else "original",
                amendment_reason=amend_reason,
                agency_filed_at=rpt_dt,
                tier="verified",
                is_verified=True,
                beginning_balance_cents=None,
                raised_cents=raised_cents,
                spent_cents=spent_cents,
                cash_on_hand_cents=cash_on_hand_cents,
                loans_cents=loans_cents,
                debts_cents=debts_cents,
                inkind_cents=inkind_cents,
                unitemized_raised_cents=unitemized_raised_cents,
                unitemized_spent_cents=unitemized_spent_cents,
                agency_itemized_raised_cents=agency_itemized_raised_cents,
                agency_itemized_spent_cents=agency_itemized_spent_cents,
                official_url=official_filing_url(agency_filing_id),
                dataset_name="cvr",
                row_locator=f"CVR_CAMPAIGN_DISCLOSURE_CD:{line_no}",
                excluded_schedules=sorted(set(excluded_schedules)),
            )

            logical_reports_by_id[lr_id] = lr
            versions.append(rv)
            lines.extend(v_lines)
            prev_agency_filing_id = agency_filing_id

            if rpt_dt and (latest_filed is None or rpt_dt > latest_filed):
                latest_filed = rpt_dt

    return ParsedBatch(
        source_system=CA_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_filed or datetime.now(timezone.utc),
        committees=list(committees_by_id.values()),
        logical_reports=list(logical_reports_by_id.values()),
        versions=versions,
        lines=lines,
        quarantined_filings=quarantined_filings,
    )

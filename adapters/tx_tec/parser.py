"""Canonical parser for Texas Ethics Commission (TEC) bulk campaign finance CSVs."""

from __future__ import annotations

import csv
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Literal

from adapters.base import (
    CommitteeDTO,
    LogicalReportDTO,
    ParsedBatch,
    ReportedLineDTO,
    ReportVersionDTO,
)
from adapters.tx_tec.schemas import base_role_name
from odp.models import compute_row_fingerprint

TX_SOURCE_SYSTEM = "tx_tec"

TX_OFFICIAL_SEARCH_URL = "https://www.ethics.texas.gov/data-reports/campaign-finance/search/"

TX_FILER_TYPE_MAP: dict[str, str] = {
    "COH": "candidate",
    "JCOH": "candidate",
    "SCCOH": "candidate",
    "SPK": "candidate",
    "GPAC": "pac",
    "MPAC": "pac",
    "SPAC": "pac",
    "JSPAC": "pac",
    "SCSPAC": "pac",
    "ASIFSPAC": "pac",
    "LEG": "pac",
    "DCE": "iepac",
    "CEC": "lpc",
    "MCEC": "lpc",
    "PTYCORP": "lpc",
}

TX_REPORT_TYPE_DESC: dict[str, str] = {
    "SEMIJAN": "January Semiannual Report",
    "SEMIJUL": "July Semiannual Report",
    "CFJAN": "Monthly January Report",
    "CFFEB": "Monthly February Report",
    "CFMAR": "Monthly March Report",
    "CFAPR": "Monthly April Report",
    "CFMAY": "Monthly May Report",
    "CFJUN": "Monthly June Report",
    "CFJUL": "Monthly July Report",
    "CFAUG": "Monthly August Report",
    "CFSEP": "Monthly September Report",
    "CFOCT": "Monthly October Report",
    "CFNOV": "Monthly November Report",
    "CFDEC": "Monthly December Report",
    "E08DAYBEF": "8-Day Pre-Election Report",
    "E30DAYBEF": "30-Day Pre-Election Report",
    "E50DAYBEF": "50-Day Pre-Election Report",
    "RUNOFF": "Runoff Election Report",
    "DAILYCCOH": "Daily Pre-Election Report (Candidate/Officeholder)",
    "DAILYCPAC": "Daily Pre-Election Report (PAC Contributions)",
    "DAILYEPAC": "Daily Pre-Election Report (PAC Expenditures)",
    "FINAL": "Final Report",
    "PACDR": "PAC Dissolution Report",
    "UNEXPCONT": "Unexpended Contributions Report",
    "UNEXPCONT_FINAL": "Final Unexpended Contributions Report",
    "SS": "Special Session Report",
    "A10DAYAFT": "10th Day After Treasurer Appointment",
    "A15DAYAFT": "15th Day After Treasurer Appointment",
}

TX_OFFICE_DESC: dict[str, str] = {
    "GOVERNOR": "Governor",
    "LTGOVERNOR": "Lieutenant Governor",
    "ATTYGEN": "Attorney General",
    "COMPTROLLER": "Comptroller",
    "LANDCOMM": "Land Commissioner",
    "AGRICULTUR": "Agriculture Commissioner",
    "RRCOMM": "Railroad Commissioner",
    "RRCOMM_UNEXPIRED": "Railroad Commissioner (Unexpired Term)",
    "STATEREP": "State Representative",
    "STATESEN": "State Senator",
    "STATEEDU": "State Board of Education",
    "CHIEFJUSTICE_SC": "Supreme Court Chief Justice",
    "JUSTICE_SC": "Supreme Court Justice",
    "PRESIDINGJUDGE_COCA": "Court of Criminal Appeals Presiding Judge",
    "JUDGE_COCA": "Court of Criminal Appeals Judge",
    "CHIEFJUSTICE_COA": "Court of Appeals Chief Justice",
    "JUSTICE_COA": "Court of Appeals Justice",
    "JUDGEDIST": "District Judge",
    "DISTATTY": "District Attorney",
    "SOS": "Secretary of State",
}

TX_CONTRIB_SCHEDULES = frozenset(
    {"A1", "A2", "A2SS", "AJ1", "AL", "AS1", "AS2", "C1", "C2", "C3", "C4"}
)
TX_INKIND_SCHEDULES = frozenset({"A2", "A2SS", "AS2", "C2", "C4"})
TX_POLITICAL_EXPEND_SCHEDULES = frozenset({"F1", "F2", "F4", "FL", "FS", "G", "H"})
TX_EXCLUDED_EXPEND_SCHEDULES = frozenset({"I", "F3", "COHUC2", "SPKUCFS"})

# Specifically audited 2026 TEC bulk-export contradictions (exact cover vs. itemized sums verified
# across all 113 contribs shards and 13 expend shards; guarded on exact totals so no future bug is masked).
TX_AUDITED_UPSTREAM_CONTRADICTIONS: dict[str, tuple[int, int, int, int, str]] = {
    "101032309": (
        4516334,
        2734367,
        4515334,
        2466945,
        "Upstream TEC export contradiction: cover totalContribAmount ($45,163.34) exceeds exported itemized A1 receipts ($45,153.34) by $10.00 with blank unitemizedContribAmount",
    ),
    "101035609": (
        30527536,
        35869322,
        30527536,
        35629328,
        "Upstream TEC export contradiction: cover totalExpendAmount ($358,693.22) exceeds exported itemized F1 ($356,293.28) + unitemized ($1,085.16) by $1,314.78",
    ),
    "101045130": (
        1082000,
        228745,
        1082000,
        225341,
        "Upstream TEC export contradiction: cover totalExpendAmount ($2,287.45) exceeds exported itemized F1 ($2,253.41) by $34.04 with blank unitemizedExpendAmount",
    ),
    "101061778": (
        31951762,
        21557055,
        31927662,
        20932585,
        "Upstream TEC export contradiction: cover totalContribAmount ($319,517.62) exceeds exported itemized A1+A2 ($319,276.62) + unitemized ($91.00) by $150.00",
    ),
}


def official_committee_url(agency_filer_id: str) -> str:
    clean = agency_filer_id.strip()
    return f"{TX_OFFICIAL_SEARCH_URL}#filer-{clean}" if clean else TX_OFFICIAL_SEARCH_URL


def official_filing_url(agency_filing_id: str) -> str:
    clean = agency_filing_id.strip()
    return f"{TX_OFFICIAL_SEARCH_URL}#report-{clean}" if clean else TX_OFFICIAL_SEARCH_URL


def _clean_str(val: str | None) -> str | None:
    if val is None:
        return None
    s = val.strip()
    return s if s else None


def _parse_yyyymmdd(raw: str | None) -> date | None:
    if not raw:
        return None
    s = raw.strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def _parse_yyyymmdd_ts(raw: str | None) -> datetime | None:
    d = _parse_yyyymmdd(raw)
    if d is None:
        return None
    return datetime(d.year, d.month, d.day, 12, 0, 0, tzinfo=timezone.utc)


def _parse_cents(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = raw.strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        dec = Decimal(s)
    except InvalidOperation:
        return None
    return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _join_street(addr1: str | None, addr2: str | None) -> str | None:
    parts = [p for p in (_clean_str(addr1), _clean_str(addr2)) if p]
    return ", ".join(parts) if parts else None


def _map_report_family(report_type_cd: str, form_type_cd: str, is_fast_notice: bool) -> str:
    rt = (report_type_cd or "").strip().upper()
    ft = (form_type_cd or "").strip().upper()
    if is_fast_notice or ft in ("DAILYCCOH", "DAILYCPAC", "DAILYEPAC", "DIRE", "COHSS", "SPACSS", "JSPACSS"):
        if rt == "SS" or ft.endswith("SS"):
            return "special_session"
        return "late_notice"
    if rt in ("SEMIJAN", "SEMIJUL"):
        return "semiannual"
    if rt.startswith("CF") and len(rt) == 5:
        return "monthly"
    if rt in ("E08DAYBEF", "E30DAYBEF", "E50DAYBEF"):
        return "pre_election"
    if rt == "RUNOFF":
        return "runoff"
    if rt in ("FINAL", "PACDR") or ft.endswith("FR") or ft.endswith("DR"):
        return "dissolution"
    if rt.startswith("UNEXPCONT") or ft.endswith("UC"):
        return "unexpended"
    if ft in ("LEG", "CORLEG"):
        return "caucus"
    if ft == "DCE":
        return "ie_misc"
    return "other"


def _compose_person_or_org(
    persent_type: str | None,
    org_name: str | None,
    first_name: str | None,
    last_name: str | None,
    suffix: str | None = None,
) -> tuple[str, Literal["individual", "committee", "organization", "unknown"], str | None, str | None]:
    ptype = (persent_type or "").strip().upper()
    org = _clean_str(org_name)
    first = _clean_str(first_name)
    last = _clean_str(last_name)
    suf = _clean_str(suffix)

    if ptype == "ENTITY" or (org and not last):
        name = org or " ".join(p for p in (first, last, suf) if p) or "Unknown Entity"
        kind: Literal["individual", "committee", "organization", "unknown"] = (
            "committee" if "pac" in name.lower() or "committee" in name.lower() else "organization"
        )
        return name, kind, None, None

    if ptype == "INDIVIDUAL" or first or last:
        name = " ".join(p for p in (first, last, suf) if p) or org or "Unknown Individual"
        return name, "individual", first, last

    return org or "Unknown Participant", "unknown", None, None


def _format_office(code: str | None, descr: str | None) -> str | None:
    d = _clean_str(descr)
    if d:
        return d
    c = (_clean_str(code) or "").upper()
    if not c or c == "NONE":
        return None
    return TX_OFFICE_DESC.get(c, c.replace("_", " ").title())


def parse_filers_csv(
    file_path: Path,
    *,
    filer_id_filter: set[str] | None = None,
) -> dict[str, CommitteeDTO]:
    """Parse Texas TEC filers.csv into canonical CommitteeDTOs indexed by agency_filer_id."""
    committees: dict[str, CommitteeDTO] = {}
    with file_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            fid = _clean_str(row.get("filerIdent"))
            if not fid:
                continue
            if filer_id_filter is not None and fid not in filer_id_filter:
                continue

            ftype_cd = (_clean_str(row.get("filerTypeCd")) or "").upper()
            ctype = TX_FILER_TYPE_MAP.get(ftype_cd, "pac")
            name = _clean_str(row.get("filerName")) or _clean_str(row.get("filerNameOrganization")) or f"TX Filer {fid}"
            office = _format_office(
                row.get("contestSeekOfficeCd") or row.get("ctaSeekOfficeCd") or row.get("filerHoldOfficeCd"),
                row.get("contestSeekOfficeDescr") or row.get("ctaSeekOfficeDescr") or row.get("filerHoldOfficeDescr"),
            )
            district = _clean_str(
                row.get("contestSeekOfficeDistrict")
                or row.get("ctaSeekOfficeDistrict")
                or row.get("filerHoldOfficeDistrict")
            )
            city = _clean_str(row.get("filerStreetCity")) or _clean_str(row.get("filerMailingCity"))
            state = _clean_str(row.get("filerStreetStateCd")) or _clean_str(row.get("filerMailingStateCd")) or "TX"
            zip_raw = _clean_str(row.get("filerStreetPostalCode")) or _clean_str(row.get("filerMailingPostalCode"))
            zip_code = zip_raw[:10] if zip_raw else None
            raw_street = _join_street(row.get("filerStreetAddr1"), row.get("filerStreetAddr2"))

            org_date = _parse_yyyymmdd(row.get("filerEffStartDt"))
            closed_date = _parse_yyyymmdd(row.get("filerEffStopDt"))
            status_cd = (_clean_str(row.get("filerFilerpersStatusCd")) or "").upper()
            comm_status = (_clean_str(row.get("committeeStatusCd")) or "").upper()
            is_active = closed_date is None and comm_status != "TERMINATED" and status_cd != "TERMINATED"

            committees[fid] = CommitteeDTO(
                committee_ns_id=f"{TX_SOURCE_SYSTEM}:filer:{fid}",
                source_system=TX_SOURCE_SYSTEM,
                agency_filer_id=fid,
                name=name,
                candidate_first_name=_clean_str(row.get("filerNameFirst")),
                candidate_last_name=_clean_str(row.get("filerNameLast")),
                account_type_code=ftype_cd or None,
                committee_type=ctype,
                office_sought=office,
                district_name=f"District {district}" if district and district.isdigit() else district,
                party=None,
                city=city,
                state=state[:2].upper() if state else "TX",
                zip_code=zip_code,
                raw_street_address=raw_street,
                organization_date=org_date,
                closed_date=closed_date,
                is_active=is_active,
                official_url=official_committee_url(fid),
            )
    return committees


def _build_cover_committee_fallback(row: dict[str, str], fid: str) -> CommitteeDTO:
    ftype_cd = (_clean_str(row.get("filerTypeCd")) or "").upper()
    name = _clean_str(row.get("filerName")) or _clean_str(row.get("filerNameOrganization")) or f"TX Filer {fid}"
    office = _format_office(
        row.get("filerSeekOfficeCd") or row.get("filerHoldOfficeCd"),
        row.get("filerSeekOfficeDescr") or row.get("filerHoldOfficeDescr"),
    )
    district = _clean_str(row.get("filerSeekOfficeDistrict") or row.get("filerHoldOfficeDistrict"))
    zip_raw = _clean_str(row.get("filerStreetPostalCode"))
    return CommitteeDTO(
        committee_ns_id=f"{TX_SOURCE_SYSTEM}:filer:{fid}",
        source_system=TX_SOURCE_SYSTEM,
        agency_filer_id=fid,
        name=name,
        candidate_first_name=_clean_str(row.get("filerNameFirst")),
        candidate_last_name=_clean_str(row.get("filerNameLast")),
        account_type_code=ftype_cd or None,
        committee_type=TX_FILER_TYPE_MAP.get(ftype_cd, "pac"),
        office_sought=office,
        district_name=f"District {district}" if district and district.isdigit() else district,
        party=_clean_str(row.get("politicalPartyCd")),
        city=_clean_str(row.get("filerStreetCity")),
        state=(_clean_str(row.get("filerStreetStateCd")) or "TX")[:2].upper(),
        zip_code=zip_raw[:10] if zip_raw else None,
        raw_street_address=_join_street(row.get("filerStreetAddr1"), row.get("filerStreetAddr2")),
        is_active=True,
        official_url=official_committee_url(fid),
    )


def parse_tx_tec_bulk_files(
    file_paths: dict[str, Path],
    batch_id: str,
    *,
    parser_version: str = "3.0.0",
    mapping_version: str = "3.0.0",
    cycle_year: int = 2026,
    max_reports: int | None = None,
    report_id_filter: set[str] | None = None,
    include_cycle_filers: bool = True,
) -> ParsedBatch:
    """
    Parse validated Texas TEC bulk CSVs for a given cycle year into canonical DTOs.

    Preserves both superseded (`infoOnlyFlag == 'Y'`) and active (`infoOnlyFlag == 'N'`)
    versions from `cover.csv` in chronological order so bitemporal amendment chains
    and side-by-side diffs work natively.
    """
    target_year_str = str(cycle_year)
    cover_path = file_paths.get("cover")
    filers_path = file_paths.get("filers")

    # 1. Read cover.csv filtered to cycle_year filings (receivedDt in cycle_year and periodEndDt
    #    within cycle_year - 1 .. cycle_year + 1 so pre-cycle historical amendments & typo dates are excluded)
    min_period_end = f"{cycle_year - 1}0101"
    raw_cover_rows: list[tuple[int, dict[str, str], bool]] = []
    if cover_path and cover_path.exists():
        with cover_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rd = (row.get("receivedDt") or "").strip()
                pe = (row.get("periodEndDt") or "").strip()
                if not rd.startswith(target_year_str):
                    continue
                if pe and len(pe) >= 8 and pe < min_period_end:
                    continue
                rid = _clean_str(row.get("reportInfoIdent"))
                fid = _clean_str(row.get("filerIdent"))
                if not rid or not fid:
                    continue
                raw_cover_rows.append((row_idx, row, False))

    # Also read fast-notice cover sheets (cover_ss.csv & cover_t.csv) for cycle_year
    for notice_role in ("cover_ss", "cover_t"):
        npath = file_paths.get(notice_role)
        if not npath or not npath.exists():
            continue
        with npath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rd = (row.get("receivedDt") or "").strip()
                if not rd.startswith(target_year_str):
                    continue
                rid = _clean_str(row.get("reportInfoIdent"))
                fid = _clean_str(row.get("filerIdent"))
                if not rid or not fid:
                    continue
                raw_cover_rows.append((row_idx, row, True))

    # Optional bounded cap: preserve a balanced mix of (a) amendment chains, (b) top active
    # originals (statewide/legislative/major PACs), and (c) fast notices for selected filers
    if max_reports is not None and max_reports > 0 and len(raw_cover_rows) > max_reports:
        grouped_for_cap: dict[tuple[str, str, str, str, bool], list[tuple[int, dict[str, str], bool]]] = defaultdict(list)
        for item in raw_cover_rows:
            _, r, is_fn = item
            lkey = (
                r["filerIdent"].strip(),
                r["reportInfoIdent"].strip() if is_fn else (r.get("periodStartDt") or "").strip(),
                "" if is_fn else (r.get("periodEndDt") or "").strip(),
                (r.get("reportTypeCd1") or r.get("formTypeCd") or "").strip().upper(),
                is_fn,
            )
            grouped_for_cap[lkey].append(item)

        def _activity_rank(group: list[tuple[int, dict[str, str], bool]]) -> tuple[str, int]:
            max_rd = max((x[1].get("receivedDt") or "") for x in group)
            max_amt = max(
                (_parse_cents(x[1].get("totalContribAmount")) or 0)
                + (_parse_cents(x[1].get("totalExpendAmount")) or 0)
                for x in group
            )
            return (max_rd[:6], max_amt)

        chain_groups: list[list[tuple[int, dict[str, str], bool]]] = []
        orig_groups: list[list[tuple[int, dict[str, str], bool]]] = []
        notice_groups: list[list[tuple[int, dict[str, str], bool]]] = []
        for grp in grouped_for_cap.values():
            if grp[0][2]:
                notice_groups.append(grp)
            elif len(grp) > 1 and any((x[1].get("infoOnlyFlag") or "").strip().upper() == "Y" for x in grp):
                chain_groups.append(grp)
            else:
                orig_groups.append(grp)

        chain_groups.sort(key=_activity_rank, reverse=True)
        orig_groups.sort(key=_activity_rank, reverse=True)
        notice_groups.sort(key=_activity_rank, reverse=True)

        chain_budget = int(max_reports * 0.40)
        notice_budget = int(max_reports * 0.08)
        capped: list[tuple[int, dict[str, str], bool]] = []
        chosen_fids: set[str] = set()

        for grp in chain_groups:
            if len(capped) + len(grp) > chain_budget and capped:
                break
            capped.extend(grp)
            chosen_fids.add(grp[0][1]["filerIdent"].strip())

        orig_target = max_reports - notice_budget
        for grp in orig_groups:
            if len(capped) + len(grp) > orig_target and capped:
                break
            capped.extend(grp)
            chosen_fids.add(grp[0][1]["filerIdent"].strip())

        # Prefer fast notices belonging to already-selected filers so Notice Coverage Rule links them
        matching_notices = [g for g in notice_groups if g[0][1]["filerIdent"].strip() in chosen_fids]
        other_notices = [g for g in notice_groups if g[0][1]["filerIdent"].strip() not in chosen_fids]
        for grp in matching_notices + other_notices:
            if len(capped) + len(grp) > max_reports:
                break
            capped.extend(grp)

        # Fill any leftover slack with remaining original or chain groups
        if len(capped) < max_reports:
            selected_rids = {x[1]["reportInfoIdent"].strip() for x in capped}
            for grp in orig_groups + chain_groups:
                if grp[0][1]["reportInfoIdent"].strip() in selected_rids:
                    continue
                if len(capped) + len(grp) > max_reports:
                    continue
                capped.extend(grp)
                selected_rids.update(x[1]["reportInfoIdent"].strip() for x in grp)
                if len(capped) >= max_reports:
                    break

        raw_cover_rows = capped

    if report_id_filter is not None:
        raw_cover_rows = [
            item for item in raw_cover_rows if item[1]["reportInfoIdent"].strip() in report_id_filter
        ]

    # 2. Load committees from filers.csv (only for filers active in cycle_year + newly organized in cycle_year)
    needed_filer_ids = {r["filerIdent"].strip() for _, r, _ in raw_cover_rows}
    committees_by_fid: dict[str, CommitteeDTO] = {}
    if filers_path and filers_path.exists():
        if include_cycle_filers:
            with filers_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
                for row in csv.DictReader(fh):
                    fid = _clean_str(row.get("filerIdent"))
                    if not fid:
                        continue
                    eff_start = (row.get("filerEffStartDt") or "").strip()
                    if fid in needed_filer_ids or eff_start.startswith(target_year_str):
                        needed_filer_ids.add(fid)
        committees_by_fid = parse_filers_csv(filers_path, filer_id_filter=needed_filer_ids)

    # Enrich committees with party / fallback info from cover rows
    for _, row, _ in raw_cover_rows:
        fid = row["filerIdent"].strip()
        if fid not in committees_by_fid:
            committees_by_fid[fid] = _build_cover_committee_fallback(row, fid)
        else:
            party = _clean_str(row.get("politicalPartyCd"))
            if party and not committees_by_fid[fid].party:
                committees_by_fid[fid] = committees_by_fid[fid].model_copy(update={"party": party})

    # 3. Build logical reports & chronologically ordered bitemporal versions
    groups: dict[tuple[str, str, str, str, bool], list[tuple[int, dict[str, str], bool]]] = defaultdict(list)
    for item in raw_cover_rows:
        _, row, is_fn = item
        fid = row["filerIdent"].strip()
        ps = (row.get("periodStartDt") or "").strip()
        pe = (row.get("periodEndDt") or "").strip()
        rt1 = (row.get("reportTypeCd1") or row.get("formTypeCd") or "OTHER").strip().upper()
        if is_fn:
            # Each fast notice is its own logical report
            lkey = (fid, row["reportInfoIdent"].strip(), "", rt1, True)
        else:
            lkey = (fid, ps, pe, rt1, False)
        groups[lkey].append(item)

    logical_reports: list[LogicalReportDTO] = []
    versions: list[ReportVersionDTO] = []
    version_by_report_id: dict[str, ReportVersionDTO] = {}
    logical_by_report_id: dict[str, LogicalReportDTO] = {}

    for lkey, grp in groups.items():
        # Sort chronologically: receivedDt ASC, infoOnlyFlag='Y' before 'N', numeric reportInfoIdent ASC
        def _ver_sort(item: tuple[int, dict[str, str], bool]) -> tuple[str, int, int]:
            _, r, _ = item
            rd = (r.get("receivedDt") or "99999999").strip()
            info_ord = 0 if (r.get("infoOnlyFlag") or "").strip().upper() == "Y" else 1
            rid_str = r["reportInfoIdent"].strip()
            rid_num = int(rid_str) if rid_str.isdigit() else 0
            return (rd, info_ord, rid_num)

        grp_sorted = sorted(grp, key=_ver_sort)
        first_row = grp_sorted[0][1]
        is_fn = grp_sorted[0][2]
        fid = first_row["filerIdent"].strip()
        first_rid = first_row["reportInfoIdent"].strip()
        rt1 = (_clean_str(first_row.get("reportTypeCd1")) or _clean_str(first_row.get("formTypeCd")) or "OTHER").upper()
        ft = (_clean_str(first_row.get("formTypeCd")) or "").upper()
        family = _map_report_family(rt1, ft, is_fn)
        rt_desc = TX_REPORT_TYPE_DESC.get(rt1, f"{ft} ({rt1})" if ft else rt1)
        p_start = _parse_yyyymmdd(first_row.get("periodStartDt"))
        p_end = _parse_yyyymmdd(first_row.get("periodEndDt"))
        lr_id = f"{TX_SOURCE_SYSTEM}:logical:{first_rid}"

        lr = LogicalReportDTO(
            logical_report_id=lr_id,
            source_system=TX_SOURCE_SYSTEM,
            committee_ns_id=f"{TX_SOURCE_SYSTEM}:filer:{fid}",
            filer_ns_id=f"{TX_SOURCE_SYSTEM}:filer:{fid}",
            report_family=family,
            agency_report_type_id=rt1,
            agency_report_type_desc=rt_desc,
            is_fast_notice=is_fn,
            filing_year=p_end.year if p_end else cycle_year,
            period_start=p_start,
            period_end=p_end,
        )
        logical_reports.append(lr)

        prev_rid: str | None = None
        for idx, (row_idx, row, _) in enumerate(grp_sorted):
            rid = row["reportInfoIdent"].strip()
            row_ft = (_clean_str(row.get("formTypeCd")) or "").upper()
            is_corr = idx > 0 or row_ft.startswith("COR")
            v_status: Literal["original", "full_replacement", "delta_amendment", "withdrawal", "unresolved"] = (
                "full_replacement" if is_corr else "original"
            )
            filed_ts = _parse_yyyymmdd_ts(row.get("filedDt")) or _parse_yyyymmdd_ts(row.get("receivedDt"))
            raised_c = _parse_cents(row.get("totalContribAmount")) or 0
            spent_c = _parse_cents(row.get("totalExpendAmount")) or 0
            unitem_r = _parse_cents(row.get("unitemizedContribAmount")) or 0
            unitem_s = _parse_cents(row.get("unitemizedExpendAmount")) or 0
            coh_c = _parse_cents(row.get("contribsMaintainedAmount"))
            loans_c = _parse_cents(row.get("loanBalanceAmount")) or 0

            amend_reason = None
            if row_ft.startswith("COR"):
                timely = (row.get("timelyCorrectionFlag") or "").strip().upper() == "Y"
                amend_reason = (
                    f"TEC Correction Affidavit ({row_ft}; timely={timely})"
                )
            elif idx > 0:
                amend_reason = f"Superseding TEC filing ({row_ft})"

            src_cat = (_clean_str(row.get("sourceCategoryCd")) or "").upper()
            excl_scheds: list[str] = []
            if src_cat == "KEYED":
                excl_scheds.append("paper_keyed_only")
            if row_ft in ("LEG", "CORLEG") or family == "caucus":
                excl_scheds.append("caucus_member_dues")

            version_id = f"{TX_SOURCE_SYSTEM}:report:{rid}"
            rv = ReportVersionDTO(
                version_id=version_id,
                logical_report_id=lr_id,
                source_system=TX_SOURCE_SYSTEM,
                agency_filing_id=rid,
                agency_amendment_id=str(idx) if idx > 0 else "",
                previous_agency_filing_id=prev_rid,
                version_status=v_status,
                amendment_reason=amend_reason,
                agency_filed_at=filed_ts,
                tier="verified",
                is_verified=True,
                beginning_balance_cents=None,
                raised_cents=raised_c,
                spent_cents=spent_c,
                cash_on_hand_cents=coh_c,
                loans_cents=loans_c,
                debts_cents=0,
                inkind_cents=0,
                unitemized_raised_cents=unitem_r,
                unitemized_spent_cents=unitem_s,
                excluded_schedules=excl_scheds,
                official_url=official_filing_url(rid),
                dataset_name="cover_ss" if is_fn and family == "special_session" else ("cover_t" if is_fn else "cover"),
                row_locator=f"{'cover_ss' if is_fn and family == 'special_session' else ('cover_t' if is_fn else 'cover')}.csv:{row_idx}",
            )
            versions.append(rv)
            version_by_report_id[rid] = rv
            logical_by_report_id[rid] = lr
            prev_rid = rid

    # 4. Parse itemized lines for loaded reportInfoIdent values
    lines: list[ReportedLineDTO] = []
    seen_line_keys: set[tuple[str, str, str]] = set()
    inkind_totals: dict[str, int] = defaultdict(int)
    itemized_raised_by_rid: dict[str, int] = defaultdict(int)
    itemized_spent_by_rid: dict[str, int] = defaultdict(int)
    fast_notice_raised_by_rid: dict[str, int] = defaultdict(int)
    fast_notice_spent_by_rid: dict[str, int] = defaultdict(int)

    def _append_line(dto: ReportedLineDTO) -> None:
        key = (dto.version_id, dto.agency_item_id, dto.schedule)
        if key in seen_line_keys:
            return
        seen_line_keys.add(key)
        lines.append(dto)

    # 4a. Contributions (contribs:*, cont_ss, cont_t)
    for role, fpath in file_paths.items():
        brole = base_role_name(role)
        if brole not in ("contribs", "cont_ss", "cont_t") or not fpath.exists():
            continue
        with fpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rid = _clean_str(row.get("reportInfoIdent"))
                if not rid or rid not in version_by_report_id:
                    continue
                rv = version_by_report_id[rid]
                amt = _parse_cents(row.get("contributionAmount"))
                if amt is None:
                    continue
                sched_cd = (_clean_str(row.get("schedFormTypeCd")) or "A1").upper()
                item_id = _clean_str(row.get("contributionInfoId")) or str(row_idx)
                is_excl_contrib = sched_cd not in TX_CONTRIB_SCHEDULES
                is_inkind = sched_cd in TX_INKIND_SCHEDULES
                schedule = (
                    "other_receipts"
                    if is_excl_contrib
                    else ("inkind" if is_inkind else "receipts")
                )
                name, kind, first, last = _compose_person_or_org(
                    row.get("contributorPersentTypeCd"),
                    row.get("contributorNameOrganization"),
                    row.get("contributorNameFirst"),
                    row.get("contributorNameLast"),
                    row.get("contributorNameSuffixCd"),
                )
                tx_dt = _parse_yyyymmdd(row.get("contributionDt"))
                city = _clean_str(row.get("contributorStreetCity"))
                state = _clean_str(row.get("contributorStreetStateCd"))
                zip_raw = _clean_str(row.get("contributorStreetPostalCode"))
                zip_code = zip_raw[:10] if zip_raw else None
                employer = _clean_str(row.get("contributorEmployer"))
                occupation = _clean_str(row.get("contributorOccupation")) or _clean_str(row.get("contributorJobTitle"))
                descr = _clean_str(row.get("contributionDescr"))

                fp = compute_row_fingerprint(
                    schedule=schedule,
                    tx_code=sched_cd,
                    tx_date=tx_dt,
                    amount_cents=amt,
                    direction="in",
                    participant_name=name,
                    city=city,
                    state=state,
                    zip_code=zip_code,
                    purpose_description=descr,
                )
                _append_line(
                    ReportedLineDTO(
                        version_id=rv.version_id,
                        source_system=TX_SOURCE_SYSTEM,
                        agency_item_id=item_id,
                        schedule=schedule,
                        tx_code=sched_cd,
                        tx_code_desc=f"TEC Schedule {sched_cd}",
                        tx_date=tx_dt,
                        amount_cents=amt,
                        direction="in",
                        is_subitem=False,
                        is_excluded_from_cover=is_excl_contrib,
                        participant_role="contributor",
                        entity_kind=kind,
                        participant_name=name,
                        participant_first_name=first,
                        participant_last_name=last,
                        reported_employer=employer,
                        reported_occupation=occupation,
                        city=city,
                        state=state[:2].upper() if state else None,
                        zip_code=zip_code,
                        raw_street_address=None,  # TEC omits contributor street addresses
                        purpose_description=descr,
                        row_fingerprint=fp,
                        dataset_name=fpath.name,
                        row_locator=f"{fpath.name}:{row_idx}",
                    )
                )
                if not is_excl_contrib:
                    if is_inkind:
                        inkind_totals[rid] += amt
                    itemized_raised_by_rid[rid] += amt
                    if brole in ("cont_ss", "cont_t"):
                        fast_notice_raised_by_rid[rid] += amt

    # 4b. Expenditures (expend:*, expn_t)
    for role, fpath in file_paths.items():
        brole = base_role_name(role)
        if brole not in ("expend", "expn_t") or not fpath.exists():
            continue
        with fpath.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rid = _clean_str(row.get("reportInfoIdent"))
                if not rid or rid not in version_by_report_id:
                    continue
                rv = version_by_report_id[rid]
                amt = _parse_cents(row.get("expendAmount"))
                if amt is None:
                    continue
                sched_cd = (_clean_str(row.get("schedFormTypeCd")) or "F1").upper()
                item_id = _clean_str(row.get("expendInfoId")) or str(row_idx)
                pol_cd = (_clean_str(row.get("politicalExpendCd")) or "").upper()
                is_nonpolitical = sched_cd == "I" or pol_cd == "N"
                is_excl = is_nonpolitical or (sched_cd not in TX_POLITICAL_EXPEND_SCHEDULES)
                schedule = (
                    "nonpolitical"
                    if is_nonpolitical
                    else ("investments" if sched_cd == "F3" else "expenditures")
                )

                name, kind, first, last = _compose_person_or_org(
                    row.get("payeePersentTypeCd"),
                    row.get("payeeNameOrganization"),
                    row.get("payeeNameFirst"),
                    row.get("payeeNameLast"),
                    row.get("payeeNameSuffixCd"),
                )
                tx_dt = _parse_yyyymmdd(row.get("expendDt"))
                city = _clean_str(row.get("payeeStreetCity"))
                state = _clean_str(row.get("payeeStreetStateCd"))
                zip_raw = _clean_str(row.get("payeeStreetPostalCode"))
                zip_code = zip_raw[:10] if zip_raw else None
                # Strictly isolate street address (never exposed in v_* views)
                raw_street = _join_street(row.get("payeeStreetAddr1"), row.get("payeeStreetAddr2"))
                cat = _clean_str(row.get("expendCatDescr")) or _clean_str(row.get("expendCatCd"))
                descr = _clean_str(row.get("expendDescr"))
                purpose = f"{cat}: {descr}" if cat and descr else (descr or cat)

                fp = compute_row_fingerprint(
                    schedule=schedule,
                    tx_code=sched_cd,
                    tx_date=tx_dt,
                    amount_cents=amt,
                    direction="out",
                    participant_name=name,
                    city=city,
                    state=state,
                    zip_code=zip_code,
                    purpose_description=purpose,
                )
                _append_line(
                    ReportedLineDTO(
                        version_id=rv.version_id,
                        source_system=TX_SOURCE_SYSTEM,
                        agency_item_id=item_id,
                        schedule=schedule,
                        tx_code=sched_cd,
                        tx_code_desc=f"TEC Schedule {sched_cd}",
                        tx_date=tx_dt,
                        amount_cents=amt,
                        direction="out",
                        is_subitem=False,
                        is_excluded_from_cover=is_excl,
                        participant_role="payee",
                        entity_kind=kind,
                        participant_name=name,
                        participant_first_name=first,
                        participant_last_name=last,
                        city=city,
                        state=state[:2].upper() if state else None,
                        zip_code=zip_code,
                        raw_street_address=raw_street,
                        purpose_description=purpose,
                        row_fingerprint=fp,
                        dataset_name=fpath.name,
                        row_locator=f"{fpath.name}:{row_idx}",
                    )
                )
                if not is_excl:
                    itemized_spent_by_rid[rid] += amt
                if brole == "expn_t":
                    fast_notice_spent_by_rid[rid] += amt

    # 4c. Direct Campaign Expenditures (cand.csv -> Targeted IEs, subitems so never double-counted)
    cand_path = file_paths.get("cand")
    if cand_path and cand_path.exists():
        with cand_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rid = _clean_str(row.get("reportInfoIdent"))
                if not rid or rid not in version_by_report_id:
                    continue
                rv = version_by_report_id[rid]
                amt = _parse_cents(row.get("expendAmount"))
                if amt is None:
                    continue
                exp_id = _clean_str(row.get("expendInfoId")) or str(row_idx)
                persent_id = _clean_str(row.get("expendPersentId")) or str(row_idx)
                item_id = f"{exp_id}:{persent_id}"
                sched_cd = (_clean_str(row.get("schedFormTypeCd")) or "DCE").upper()
                cand_name, cand_kind, first, last = _compose_person_or_org(
                    row.get("candidatePersentTypeCd"),
                    row.get("candidateNameOrganization"),
                    row.get("candidateNameFirst"),
                    row.get("candidateNameLast"),
                    row.get("candidateNameSuffixCd"),
                )
                office = _format_office(
                    row.get("candidateSeekOfficeCd") or row.get("candidateHoldOfficeCd"),
                    row.get("candidateSeekOfficeDescr") or row.get("candidateHoldOfficeDescr"),
                )
                descr = _clean_str(row.get("expendDescr"))
                purpose = f"{descr} (Office: {office})" if descr and office else (descr or office)
                tx_dt = _parse_yyyymmdd(row.get("expendDt"))

                fp = compute_row_fingerprint(
                    schedule="ie_direct",
                    tx_code=sched_cd,
                    tx_date=tx_dt,
                    amount_cents=amt,
                    direction="info",
                    participant_name=cand_name,
                    purpose_description=purpose,
                )
                _append_line(
                    ReportedLineDTO(
                        version_id=rv.version_id,
                        source_system=TX_SOURCE_SYSTEM,
                        agency_item_id=item_id,
                        schedule="ie_direct",
                        tx_code=sched_cd,
                        tx_code_desc="TEC Direct Campaign Expenditure (Candidate Benefiting)",
                        tx_date=tx_dt,
                        amount_cents=amt,
                        direction="info",
                        is_subitem=True,
                        is_excluded_from_cover=True,
                        participant_role="targeted_candidate",
                        entity_kind=cand_kind,
                        participant_name=cand_name,
                        participant_first_name=first,
                        participant_last_name=last,
                        targeted_candidate_name=cand_name,
                        is_supported=True,  # TEC cand.csv = candidate benefiting from DCE
                        purpose_description=purpose,
                        row_fingerprint=fp,
                        dataset_name="cand.csv",
                        row_locator=f"cand.csv:{row_idx}",
                    )
                )

    # 4d. Loans (loans.csv)
    loans_path = file_paths.get("loans")
    if loans_path and loans_path.exists():
        with loans_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row_idx, row in enumerate(csv.DictReader(fh), start=2):
                rid = _clean_str(row.get("reportInfoIdent"))
                if not rid or rid not in version_by_report_id:
                    continue
                rv = version_by_report_id[rid]
                amt = _parse_cents(row.get("loanAmount"))
                if amt is None:
                    continue
                item_id = _clean_str(row.get("loanInfoId")) or str(row_idx)
                sched_cd = (_clean_str(row.get("schedFormTypeCd")) or "E").upper()
                name, kind, first, last = _compose_person_or_org(
                    row.get("lenderPersentTypeCd"),
                    row.get("lenderNameOrganization"),
                    row.get("lenderNameFirst"),
                    row.get("lenderNameLast"),
                    row.get("lenderNameSuffixCd"),
                )
                tx_dt = _parse_yyyymmdd(row.get("loanDt"))
                city = _clean_str(row.get("lenderStreetCity"))
                state = _clean_str(row.get("lenderStreetStateCd"))
                zip_raw = _clean_str(row.get("lenderStreetPostalCode"))
                zip_code = zip_raw[:10] if zip_raw else None
                descr = _clean_str(row.get("loanDescr"))

                fp = compute_row_fingerprint(
                    schedule="loans",
                    tx_code=sched_cd,
                    tx_date=tx_dt,
                    amount_cents=amt,
                    direction="info",
                    participant_name=name,
                    city=city,
                    state=state,
                    zip_code=zip_code,
                    purpose_description=descr,
                )
                _append_line(
                    ReportedLineDTO(
                        version_id=rv.version_id,
                        source_system=TX_SOURCE_SYSTEM,
                        agency_item_id=item_id,
                        schedule="loans",
                        tx_code=sched_cd,
                        tx_code_desc=f"TEC Schedule {sched_cd} Loan",
                        tx_date=tx_dt,
                        amount_cents=amt,
                        direction="info",
                        is_subitem=False,
                        is_excluded_from_cover=True,
                        participant_role="lender",
                        entity_kind=kind,
                        participant_name=name,
                        participant_first_name=first,
                        participant_last_name=last,
                        reported_employer=_clean_str(row.get("lenderEmployer")),
                        reported_occupation=_clean_str(row.get("lenderOccupation")),
                        city=city,
                        state=state[:2].upper() if state else None,
                        zip_code=zip_code,
                        raw_street_address=None,
                        purpose_description=descr,
                        row_fingerprint=fp,
                        dataset_name="loans.csv",
                        row_locator=f"loans.csv:{row_idx}",
                    )
                )

    # 5. Populate in-kind totals, fast-notice sums (TEC cover_ss/cover_t omit cover totals),
    #    superseded filer-arithmetic proof (when a later correction in the same chain keeps identical
    #    itemized sums and fixes cover = itemized + unitemized), and audited upstream quarantines.
    versions_by_lr: dict[str, list[ReportVersionDTO]] = defaultdict(list)
    for rv in versions:
        versions_by_lr[rv.logical_report_id].append(rv)

    proven_superseded_raised: dict[str, int] = {}
    proven_superseded_spent: dict[str, int] = {}
    for lr_versions in versions_by_lr.values():
        if len(lr_versions) < 2:
            continue
        tip = lr_versions[-1]
        tip_r = itemized_raised_by_rid.get(tip.agency_filing_id, 0)
        tip_s = itemized_spent_by_rid.get(tip.agency_filing_id, 0)
        tip_r_clean = (tip_r + tip.unitemized_raised_cents) == tip.raised_cents
        tip_s_clean = (tip_s + tip.unitemized_spent_cents) == tip.spent_cents
        for prior in lr_versions[:-1]:
            prid = prior.agency_filing_id
            pr_r = itemized_raised_by_rid.get(prid, 0)
            pr_s = itemized_spent_by_rid.get(prid, 0)
            if tip_r_clean and pr_r == tip_r and (pr_r + prior.unitemized_raised_cents) != prior.raised_cents:
                proven_superseded_raised[prid] = pr_r
            if tip_s_clean and pr_s == tip_s and (pr_s + prior.unitemized_spent_cents) != prior.spent_cents:
                proven_superseded_spent[prid] = pr_s

    quarantined_filings: dict[str, str] = {}
    final_versions: list[ReportVersionDTO] = []
    for rv in versions:
        rid = rv.agency_filing_id
        lr = logical_by_report_id[rid]
        updates: dict[str, object] = {}
        if inkind_totals.get(rid):
            updates["inkind_cents"] = inkind_totals[rid]
        if lr.is_fast_notice:
            # TEC CFS-ReadMe explicitly documents that cover_ss / cover_t carry no cover totals
            if rv.raised_cents == 0 and fast_notice_raised_by_rid.get(rid, 0) > 0:
                updates["raised_cents"] = fast_notice_raised_by_rid[rid]
            if rv.spent_cents == 0 and fast_notice_spent_by_rid.get(rid, 0) > 0:
                updates["spent_cents"] = fast_notice_spent_by_rid[rid]
        if rid in proven_superseded_raised:
            updates["agency_itemized_raised_cents"] = proven_superseded_raised[rid]
        if rid in proven_superseded_spent:
            updates["agency_itemized_spent_cents"] = proven_superseded_spent[rid]

        if rid in TX_AUDITED_UPSTREAM_CONTRADICTIONS:
            exp_rc, exp_sc, exp_ir, exp_is, q_reason = TX_AUDITED_UPSTREAM_CONTRADICTIONS[rid]
            obs_ir = itemized_raised_by_rid.get(rid, 0)
            obs_is = itemized_spent_by_rid.get(rid, 0)
            if (
                rv.raised_cents == exp_rc
                and rv.spent_cents == exp_sc
                and obs_ir == exp_ir
                and obs_is == exp_is
            ):
                quarantined_filings[rid] = q_reason

        final_versions.append(rv.model_copy(update=updates) if updates else rv)

    latest_ts = max(
        (v.agency_filed_at for v in final_versions if v.agency_filed_at is not None),
        default=datetime.now(timezone.utc),
    )

    return ParsedBatch(
        source_system=TX_SOURCE_SYSTEM,
        batch_id=batch_id,
        parser_version=parser_version,
        mapping_version=mapping_version,
        source_data_through_at=latest_ts,
        committees=list(committees_by_fid.values()),
        logical_reports=logical_reports,
        versions=final_versions,
        lines=lines,
        quarantined_filings=quarantined_filings,
    )

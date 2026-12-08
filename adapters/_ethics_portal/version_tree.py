"""Deterministic amendment version tree builder and bulk-CSV join index."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone, tzinfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from adapters._ethics_portal.address import clean_str


def parse_ethics_cents(raw: Any) -> int:
    """Parse dollar strings like `'$1,000.00'`, `'($25.50)'`, or float amounts into exact integer cents."""
    if raw is None or raw == "":
        return 0
    if isinstance(raw, (int, float)):
        s = str(raw)
    else:
        s = str(raw).strip()
    if not s:
        return 0
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    s = s.replace(",", "").replace("$", "").strip()
    if not s:
        return 0
    try:
        val = int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        return -val if neg else val
    except InvalidOperation:
        return 0


def parse_ethics_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    s = str(raw).strip().upper()
    return s in ("Y", "YES", "TRUE", "1", "T")


def parse_ethics_date(raw: Any) -> date | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if len(s) >= 10 and s[4:5] == "-" and s[7:8] == "-":
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            pass
    for fmt in ("%m/%d/%Y", "%m/%d/%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    return None


def parse_ethics_datetime(raw: Any, *, default_tz: tzinfo = timezone.utc) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    except ValueError:
        d = parse_ethics_date(s)
        if d is None:
            return None
        return datetime(d.year, d.month, d.day, tzinfo=default_tz).astimezone(timezone.utc)


def normalize_report_name(raw: Any) -> str:
    if not raw:
        return ""
    return re.sub(r"\s+", " ", str(raw)).strip().lower()


@dataclass
class VersionNode:
    """Single filing version node inside an amendment chain (`filerFilingCalendarGuid`)."""

    filer_report_guid: str
    filer_filing_calendar_guid: str
    filer_entity_id: str
    filer_registration_guid: str
    filer_report_id: str | None
    version_num: int
    report_name: str
    report_type: str
    report_type_code: str
    report_status: str
    filing_cycle_year: int | None
    start_date: date | None
    end_date: date | None
    due_date: date | None
    filed_at: datetime | None
    filed_date_ymd: str
    is_amended: bool
    is_no_activity: bool
    is_paper_file: bool
    previous_filer_report_guid: str | None = None
    is_latest: bool = False
    raw_item: dict[str, Any] = field(default_factory=dict)


@dataclass
class VersionTreeIndex:
    """Deterministic amendment version chains and bulk-CSV join lookup tables."""

    chains: dict[str, list[VersionNode]]
    by_guid: dict[str, VersionNode]
    exact_4: dict[tuple[str, str, str, bool], VersionNode]
    by_3_amend: dict[tuple[str, str, bool], list[VersionNode]]
    by_3_date: dict[tuple[str, str, str], list[VersionNode]]
    by_2: dict[tuple[str, str], list[VersionNode]]

    def resolve_bulk_row(
        self,
        *,
        filer_entity_id: str,
        report_name: str,
        filed_date_raw: str | None,
        is_amended: bool,
    ) -> VersionNode | None:
        """
        Deterministically join a bulk CSV row (lacking `filerReportGuid`) onto a VersionNode.
        """
        eid = (filer_entity_id or "").strip()
        rname = normalize_report_name(report_name)
        if not eid or not rname:
            return None
        fd = parse_ethics_date(filed_date_raw)
        ymd = fd.isoformat() if fd else ""

        if ymd:
            hit = self.exact_4.get((eid, rname, ymd, is_amended))
            if hit is not None:
                return hit

            cands_date = self.by_3_date.get((eid, rname, ymd))
            if cands_date:
                for node in cands_date:
                    if node.is_amended == is_amended:
                        return node
                return cands_date[-1]

        cands_amend = self.by_3_amend.get((eid, rname, is_amended))
        if cands_amend:
            if len(cands_amend) == 1:
                return cands_amend[0]
            if fd:
                closest = min(
                    cands_amend,
                    key=lambda n: abs((parse_ethics_date(n.filed_date_ymd) - fd).days)
                    if n.filed_date_ymd
                    else 99999,
                )
                return closest
            return cands_amend[-1]

        cands_2 = self.by_2.get((eid, rname))
        if cands_2:
            for node in reversed(cands_2):
                if node.is_latest:
                    return node
            return cands_2[-1]

        return None


def _extract_version_num(item: dict[str, Any]) -> int:
    for key in ("filerReportVersionID", "filerReportVersionId", "reportVersionId", "versionNumber"):
        val = item.get(key)
        if isinstance(val, int) and val > 0:
            return val
        if isinstance(val, str) and val.strip().isdigit():
            return int(val.strip())
    return 1


def _extract_entity_id(item: dict[str, Any]) -> str:
    for key in ("filerEntityId", "filerEntityID", "filingEntityId", "filingEntityID"):
        val = item.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _infer_is_amended(item: dict[str, Any], version_num: int) -> bool:
    if item.get("isAmended") is True:
        return True
    status = (clean_str(item.get("reportStatus")) or "").lower()
    rver = (clean_str(item.get("reportVersion")) or "").lower()
    if "amend" in status or "amend" in rver:
        return True
    if version_num > 1:
        return True
    return False


def build_version_tree_from_catalog(
    items: list[dict[str, Any]],
    *,
    default_tz: tzinfo = timezone.utc,
    cycle_year: int | None = None,
) -> VersionTreeIndex:
    """
    Build deterministic amendment chains from GA `GetFilerReport` / AR `GetPublicFilingReport`
    items and any nested `childResults.items` or profile filing items.
    """
    nodes_by_guid: dict[str, VersionNode] = {}

    def _add_node(raw: dict[str, Any], parent: dict[str, Any] | None = None) -> None:
        merged = dict(parent) if parent else {}
        if parent:
            merged.pop("childResults", None)
        for k, v in raw.items():
            if v is not None or k not in merged:
                merged[k] = v

        guid = clean_str(merged.get("filerReportGuid"))
        if not guid:
            return

        entity_id = _extract_entity_id(merged)
        reg_guid = clean_str(merged.get("filerRegistrationGuid")) or ""
        cal_guid = clean_str(merged.get("filerFilingCalendarGuid")) or ""
        ver_num = _extract_version_num(raw) if raw is not merged else _extract_version_num(merged)

        rep_name = clean_str(merged.get("reportName")) or clean_str(merged.get("reportType")) or "Report"
        rep_type = clean_str(merged.get("reportType")) or rep_name
        rep_type_code = clean_str(merged.get("reportTypeCode")) or ""
        rep_status = clean_str(raw.get("reportStatus")) or clean_str(merged.get("reportStatus")) or "Original"

        raw_cy = merged.get("filingCycleYear")
        cy: int | None = None
        if raw_cy is not None and str(raw_cy).strip().isdigit():
            cy = int(str(raw_cy).strip())

        start_d = parse_ethics_date(merged.get("startDate"))
        end_d = parse_ethics_date(merged.get("endDate"))
        due_d = parse_ethics_date(merged.get("dueDate"))
        filed_raw = raw.get("filedDate") or merged.get("filedDate")
        filed_at = parse_ethics_datetime(filed_raw, default_tz=default_tz)
        filed_d = parse_ethics_date(filed_raw)
        filed_ymd = filed_d.isoformat() if filed_d else (filed_at.date().isoformat() if filed_at else "")

        if cycle_year is not None:
            # Filter out non-target cycles when filingCycleYear or dates clearly belong to another cycle
            if cy is not None and cy != cycle_year:
                return
            if cy is None:
                # AR does not always populate filingCycleYear; check reportName / dates
                years_present = {
                    d.year for d in (end_d, filed_d, due_d) if d is not None
                }
                m_year = re.match(r"^(20\d{2})\b", rep_name)
                if m_year:
                    years_present.add(int(m_year.group(1)))
                if years_present and cycle_year not in years_present:
                    # Also keep late-filed prior-year reports if filed in cycle_year, or Jan next-year
                    # year-end reports whose end_date is in cycle_year (already covered by end_d.year)
                    return

        if not cal_guid:
            cal_guid = f"fallback:{entity_id}:{normalize_report_name(rep_name)}:{start_d}:{end_d}"

        is_amended = _infer_is_amended(raw if raw is not merged else merged, ver_num)
        is_no_act = bool(merged.get("isNoActivityReport"))
        is_paper = bool(raw.get("isPaperFile") if "isPaperFile" in raw else merged.get("isPaperFile"))
        rep_id = clean_str(merged.get("filerReportId"))

        existing = nodes_by_guid.get(guid)
        if existing is not None:
            # Prefer real filerFilingCalendarGuid over synthesized fallback key
            if existing.filer_filing_calendar_guid.startswith("fallback:") and not cal_guid.startswith("fallback:"):
                existing.filer_filing_calendar_guid = cal_guid
            if not existing.filer_entity_id and entity_id:
                existing.filer_entity_id = entity_id
            if not existing.filer_registration_guid and reg_guid:
                existing.filer_registration_guid = reg_guid
            if existing.filed_at is None and filed_at is not None:
                existing.filed_at = filed_at
                existing.filed_date_ymd = filed_ymd
            if ver_num > existing.version_num:
                existing.version_num = ver_num
            return

        nodes_by_guid[guid] = VersionNode(
            filer_report_guid=guid,
            filer_filing_calendar_guid=cal_guid,
            filer_entity_id=entity_id,
            filer_registration_guid=reg_guid,
            filer_report_id=rep_id,
            version_num=ver_num,
            report_name=rep_name,
            report_type=rep_type,
            report_type_code=rep_type_code,
            report_status=rep_status,
            filing_cycle_year=cy,
            start_date=start_d,
            end_date=end_d,
            due_date=due_d,
            filed_at=filed_at,
            filed_date_ymd=filed_ymd,
            is_amended=is_amended,
            is_no_activity=is_no_act,
            is_paper_file=is_paper,
            raw_item=merged,
        )

    for item in items:
        if not isinstance(item, dict):
            continue
        _add_node(item, parent=None)
        child_res = item.get("childResults")
        if isinstance(child_res, dict) and isinstance(child_res.get("items"), list):
            for ch in child_res["items"]:
                if isinstance(ch, dict):
                    _add_node(ch, parent=item)

    chains: dict[str, list[VersionNode]] = defaultdict(list)
    for node in nodes_by_guid.values():
        chains[node.filer_filing_calendar_guid].append(node)

    min_dt = datetime.min.replace(tzinfo=timezone.utc)
    exact_4: dict[tuple[str, str, str, bool], VersionNode] = {}
    by_3_amend: dict[tuple[str, str, bool], list[VersionNode]] = defaultdict(list)
    by_3_date: dict[tuple[str, str, str], list[VersionNode]] = defaultdict(list)
    by_2: dict[tuple[str, str], list[VersionNode]] = defaultdict(list)

    for cal_guid, chain in chains.items():
        chain.sort(
            key=lambda n: (
                n.version_num,
                n.filed_at or min_dt,
                n.filer_report_guid,
            )
        )
        for idx, node in enumerate(chain):
            node.previous_filer_report_guid = (
                chain[idx - 1].filer_report_guid if idx > 0 else None
            )
            node.is_latest = idx == len(chain) - 1
            if idx > 0:
                node.is_amended = True

            norm_name = normalize_report_name(node.report_name)
            if node.filer_entity_id and norm_name:
                if node.filed_date_ymd:
                    exact_4[(node.filer_entity_id, norm_name, node.filed_date_ymd, node.is_amended)] = node
                    by_3_date[(node.filer_entity_id, norm_name, node.filed_date_ymd)].append(node)
                by_3_amend[(node.filer_entity_id, norm_name, node.is_amended)].append(node)
                by_2[(node.filer_entity_id, norm_name)].append(node)

    return VersionTreeIndex(
        chains=dict(chains),
        by_guid=nodes_by_guid,
        exact_4=exact_4,
        by_3_amend=dict(by_3_amend),
        by_3_date=dict(by_3_date),
        by_2=dict(by_2),
    )

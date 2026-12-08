"""Unit and Postgres integration tests for the Oregon ORESTAR (`or_orestar`) StateAdapter."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

from adapters.or_orestar import OR_SOURCE_SYSTEM, OrOrestarAdapter
from adapters.or_orestar.calendar import OR_TZ, build_or_expected_filing_calendar
from adapters.or_orestar.client import OrOrestarHttpClient, parse_orestar_record_count
from adapters.or_orestar.parser import (
    parse_or_cents,
    parse_or_recent_stubs,
    resolve_or_amendment_lineage,
)
from adapters.or_orestar.schemas import (
    OR_REQUIRED_COLUMNS,
    count_xlsx_data_rows,
    iter_xlsx_dicts,
    validate_or_xlsx_schema,
)
from odp.ingestion import ingest_verified_from_adapter
from odp.lineage import BulkLineageIndex
from odp.reconciliation import reconcile_report, verify_reconciliation_invariants

# All 45 official ORESTAR headers (matching live XcelCNESearch output)
OR_ALL_HEADERS: list[str] = [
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
    "Attest By Name",
    "Attest Date",
    "Review By Name",
    "Review Date",
    "Due Date",
    "Occptn Ltr Date",
    "Pymt Sched Txt",
    "Purp Desc",
    "Intrst Rate",
    "Check Nbr",
    "Tran Stsfd Ind",
    "Filed By Name",
    "Filed Date",
    "Addr book Agent Name",
    "Book Type",
    "Title Txt",
    "Occptn Txt",
    "Emp Name",
    "Emp City",
    "Emp State",
    "Employ Ind",
    "Self Employ Ind",
    "Addr Line1",
    "Addr Line2",
    "City",
    "State",
    "Zip",
    "Zip Plus Four",
    "County",
    "Country",
    "Foreign Postal Code",
    "Purpose Codes",
    "Exp Date",
]


def _col_letter(idx: int) -> str:
    """0-based index -> Excel column letters (0='A', 26='AA', 44='AS')."""
    out: list[str] = []
    n = idx + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(ord("A") + rem))
    return "".join(reversed(out))


def _write_ooxml_xlsx(
    path: Path,
    headers: list[str],
    rows: list[dict[str, str]],
    *,
    omit_empty_cells: bool = True,
) -> None:
    """
    Build a genuine OOXML .xlsx file using pure stdlib zipfile + XML.
    When `omit_empty_cells=True` (matching live ORESTAR XcelCNESearch), empty cells are
    omitted from <row> so column-reference (`r="AI2"`) parsing is rigorously exercised!
    """
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    shared: list[str] = []
    shared_idx: dict[str, int] = {}

    def intern(s: str) -> int:
        if s not in shared_idx:
            shared_idx[s] = len(shared)
            shared.append(s)
        return shared_idx[s]

    ws = ET.Element(f"{{{ns}}}worksheet")
    sd = ET.SubElement(ws, f"{{{ns}}}sheetData")

    all_rows = [headers] + [[row.get(h, "") for h in headers] for row in rows]
    for r_idx, vals in enumerate(all_rows, start=1):
        r_el = ET.SubElement(sd, f"{{{ns}}}row", {"r": str(r_idx)})
        for c_idx, val in enumerate(vals):
            if omit_empty_cells and val == "":
                continue
            ref = f"{_col_letter(c_idx)}{r_idx}"
            if r_idx > 1 and headers[c_idx] in ("Amount", "Aggregate Amount") and val:
                c_el = ET.SubElement(r_el, f"{{{ns}}}c", {"r": ref})
                v_el = ET.SubElement(c_el, f"{{{ns}}}v")
                v_el.text = val
            else:
                c_el = ET.SubElement(r_el, f"{{{ns}}}c", {"r": ref, "t": "s"})
                v_el = ET.SubElement(c_el, f"{{{ns}}}v")
                v_el.text = str(intern(val))

    sst = ET.Element(f"{{{ns}}}sst", {"count": str(len(shared)), "uniqueCount": str(len(shared))})
    for s in shared:
        si = ET.SubElement(sst, f"{{{ns}}}si")
        t = ET.SubElement(si, f"{{{ns}}}t")
        t.text = s

    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            "</Types>",
        )
        zf.writestr("xl/sharedStrings.xml", ET.tostring(sst, encoding="utf-8", xml_declaration=True))
        zf.writestr("xl/worksheets/sheet1.xml", ET.tostring(ws, encoding="utf-8", xml_declaration=True))


def _write_or_snapshot(snapshot_dir: Path) -> Path:
    chunks_dir = snapshot_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)

    # Chunk 1: Jan 2026 original transactions (includes sparse empty cells + original before amendment + loan + AP)
    chunk1_rows = [
        # Original contribution $125 (stays active)
        {
            "Tran Id": "5488315",
            "Original Id": "5488315",
            "Tran Date": "01/05/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Kori Rodley",
            "Sub Type": "Cash Contribution",
            "Amount": "125.0",
            "Aggregate Amount": "125.0",
            "Filer Id": "19036",
            "Filed Date": "01/05/2026",
            "Book Type": "Individual",
            "Occptn Txt": "Supervisor",
            "Emp Name": "Lane County Government",
            "Addr Line1": "1880 Secret F Street",
            "Addr Line2": "Unit 4",
            "City": "Springfield",
            "State": "OR",
            "Zip": "97477",
        },
        # Unitemized misc cash contributions $100 and under ($479)
        {
            "Tran Id": "5488324",
            "Original Id": "5488324",
            "Tran Date": "01/05/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Miscellaneous Cash Contributions $100 and under",
            "Sub Type": "Cash Contribution",
            "Amount": "479.0",
            "Filer Id": "19036",
            "Filed Date": "01/05/2026",
        },
        # In-Kind Contribution ($300)
        {
            "Tran Id": "5488330",
            "Original Id": "5488330",
            "Tran Date": "01/05/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Willamette Printing LLC",
            "Sub Type": "In-Kind Contribution",
            "Amount": "300.0",
            "Filer Id": "19036",
            "Filed Date": "01/05/2026",
            "Book Type": "Business Entity",
            "Addr Line1": "222 Hidden Oak Blvd",
            "City": "Eugene",
            "State": "OR",
            "Zip": "97401",
        },
        # Original transaction ($500) that will be SUPERSEDED by Amended Tran Id 5527627 in chunk 2!
        {
            "Tran Id": "5506124",
            "Original Id": "5506124",
            "Tran Date": "01/15/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Linda Baker",
            "Sub Type": "Cash Contribution",
            "Amount": "500.0",
            "Filer Id": "19036",
            "Filed Date": "01/15/2026",
            "Book Type": "Individual",
            "Addr Line1": "999 Private Birch Way",
            "City": "Portland",
            "State": "OR",
            "Zip": "97205",
        },
        # Deleted transaction (MUST be excluded from operating sums!)
        {
            "Tran Id": "5506199",
            "Original Id": "5506199",
            "Tran Date": "01/15/2026",
            "Tran Status": "Deleted",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Duplicate Entry",
            "Sub Type": "Cash Contribution",
            "Amount": "9999.0",
            "Filer Id": "19036",
            "Filed Date": "01/15/2026",
        },
        # Loan Received ($2,000 -> loans_cents, excluded from operating raised_cents)
        {
            "Tran Id": "5506201",
            "Original Id": "5506201",
            "Tran Date": "01/15/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "CM Hall",
            "Sub Type": "Loan Received (Non-Exempt)",
            "Amount": "2000.0",
            "Filer Id": "19036",
            "Filed Date": "01/15/2026",
            "Book Type": "Candidate & Immediate Family",
            "Addr Line1": "444 Secret Candidate Rd",
            "City": "Eugene",
            "State": "OR",
            "Zip": "97401",
        },
        # Regular Cash Expenditure ($23.89)
        {
            "Tran Id": "5488323",
            "Original Id": "5488323",
            "Tran Date": "01/05/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Miscellaneous Cash Expenditures $100 and under",
            "Sub Type": "Cash Expenditure",
            "Amount": "23.89",
            "Filer Id": "19036",
            "Filed Date": "01/05/2026",
        },
        # Agent subvendor expenditure (subitem -> MUST NOT double-count into spent_cents!)
        {
            "Tran Id": "5488399",
            "Original Id": "5488399",
            "Tran Date": "01/05/2026",
            "Tran Status": "Original",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Subvendor Radio Station",
            "Sub Type": "Expenditure Made by an Agent",
            "Amount": "150.0",
            "Filer Id": "19036",
            "Filed Date": "01/05/2026",
            "Book Type": "Business Entity",
            "Addr Line1": "333 Secret Subvendor Way",
            "City": "Salem",
            "State": "OR",
            "Zip": "97301",
        },
    ]

    # Chunk 2: Amended replacement ($200 replacing 5506124) + duplicate Tran Id 5488315 + IE expenditure!
    chunk2_rows = [
        # Duplicate Tran Id 5488315 across chunks (must collapse to 1 row!)
        chunk1_rows[0],
        # Amended replacement for Original Id 5506124 ($200 instead of $500)
        {
            "Tran Id": "5527627",
            "Original Id": "5506124",
            "Tran Date": "01/15/2026",
            "Tran Status": "Amended",
            "Filer": "Friends of CM Hall",
            "Contributor/Payee": "Linda Baker",
            "Sub Type": "Cash Contribution",
            "Amount": "200.0",
            "Filer Id": "19036",
            "Filed Date": "02/02/2026",
            "Book Type": "Individual",
            "Addr Line1": "999 Private Birch Way",
            "City": "Portland",
            "State": "OR",
            "Zip": "97205",
        },
        # PAC Independent Expenditure flagged in ie_2026.xlsx!
        {
            "Tran Id": "5958568",
            "Original Id": "5958568",
            "Tran Date": "11/09/2026",
            "Tran Status": "Original",
            "Filer": "MultCo for All PAC",
            "Contributor/Payee": "Movement Communications LLC",
            "Sub Type": "Cash Expenditure",
            "Amount": "16700.0",
            "Filer Id": "24026",
            "Filed Date": "11/10/2026",
            "Book Type": "Business Entity",
            "Purp Desc": "Digital media in support of Jane Doe",
            "Purpose Codes": "Online and Social Media Advertising",
            "Addr Line1": "777 Hidden Morrison St",
            "City": "Portland",
            "State": "OR",
            "Zip": "97204",
        },
        # Unpaid IE Account Payable -> debts_cents + v_targeted_ies, excluded from cash spent_cents!
        {
            "Tran Id": "5958599",
            "Original Id": "5958599",
            "Tran Date": "11/09/2026",
            "Tran Status": "Original",
            "Filer": "MultCo for All PAC",
            "Contributor/Payee": "Cascade Mailers Inc",
            "Sub Type": "Account Payable",
            "Amount": "4200.0",
            "Filer Id": "24026",
            "Filed Date": "11/10/2026",
            "Book Type": "Business Entity",
            "Purp Desc": "Direct mail opposing John Roe",
            "Purpose Codes": "Literature, Brochures, Printing",
            "Addr Line1": "888 Private Burnside St",
            "City": "Portland",
            "State": "OR",
            "Zip": "97209",
        },
    ]

    _write_ooxml_xlsx(chunks_dir / "or_2026-01-01_2026-01-31.xlsx", OR_ALL_HEADERS, chunk1_rows)
    _write_ooxml_xlsx(chunks_dir / "or_2026-02-01_2026-11-30.xlsx", OR_ALL_HEADERS, chunk2_rows)
    # Authoritative IE index matching cneSearchIndependentInd=I
    _write_ooxml_xlsx(
        snapshot_dir / "ie_2026.xlsx",
        OR_ALL_HEADERS,
        [chunk2_rows[2], chunk2_rows[3]],
    )
    return snapshot_dir


def test_or_ooxml_sparse_column_alignment_and_schema_fail_closed(tmp_path: Path) -> None:
    snap = _write_or_snapshot(tmp_path / "or_sparse")
    chunk1 = snap / "chunks" / "or_2026-01-01_2026-01-31.xlsx"

    # Verify sparse OOXML cells (empty intermediate columns omitted) map to EXACT headers!
    rows = list(iter_xlsx_dicts(chunk1))
    assert len(rows) == 8
    assert count_xlsx_data_rows(chunk1) == 8
    assert rows[0]["Tran Id"] == "5488315"
    assert rows[0]["Occptn Txt"] == "Supervisor"
    assert rows[0]["Emp Name"] == "Lane County Government"
    assert rows[0]["Addr Line1"] == "1880 Secret F Street"
    assert rows[0]["Addr Line2"] == "Unit 4"
    assert rows[0]["City"] == "Springfield"
    assert rows[0]["State"] == "OR"
    assert rows[0]["Zip"] == "97477"

    # Fail-closed schema validation: valid dir, corrupt zip, missing required column, empty
    res_ok = validate_or_xlsx_schema("transactions", snap / "chunks")
    assert res_ok.is_valid and res_ok.row_count == 12

    bad_zip = tmp_path / "corrupt.xlsx"
    bad_zip.write_text("<html>Not an XLSX</html>", encoding="utf-8")
    assert not validate_or_xlsx_schema("transactions", bad_zip).is_valid

    bad_cols = tmp_path / "missing_cols.xlsx"
    _write_ooxml_xlsx(bad_cols, ["Tran Id", "Amount"], [{"Tran Id": "1", "Amount": "10.0"}])
    res_bad = validate_or_xlsx_schema("transactions", bad_cols)
    assert not res_bad.is_valid
    assert any("Original Id" in e for e in res_bad.errors)
    assert all(col in OR_ALL_HEADERS for col in OR_REQUIRED_COLUMNS)


def test_or_adaptive_binary_splitting_unit(tmp_path: Path) -> None:
    """Verify adaptive binary splitter halves any window >= row_cap and caches completed chunks."""
    calls: list[tuple[str, str]] = []

    class FakeOrClient(OrOrestarHttpClient):
        def __init__(self) -> None:
            # Avoid network I/O and pacing delays in pure unit test
            self.base_url = "https://example.invalid/orestar"
            self.user_agent = "TestAgent/1.0"
            self.min_interval = 0.0
            self.max_retries = 1
            self.row_cap = 5  # Tiny cap to trigger binary splits!
            self.refresh_tail_days = 2
            self._last_req_ts = 0.0
            self._session_ready = True
            self._counts_by_day = {
                "01/01/2026": 3,
                "01/02/2026": 3,
                "01/03/2026": 2,
                "01/04/2026": 0,
            }

        def close(self) -> None:
            pass

        def _range_total(self, params: dict[str, str]) -> int:
            s = datetime.strptime(params["cneSearchTranStartDate"], "%m/%d/%Y").date()
            e = datetime.strptime(params["cneSearchTranEndDate"], "%m/%d/%Y").date()
            tot = 0
            cur = s
            while cur <= e:
                tot += self._counts_by_day.get(cur.strftime("%m/%d/%Y"), 0)
                cur = date.fromordinal(cur.toordinal() + 1)
            return tot

        def execute_search(self, params: dict[str, str]) -> int | None:
            calls.append((params["cneSearchTranStartDate"], params["cneSearchTranEndDate"]))
            return self._range_total(params)

        def download_current_xlsx(self, dest_path: Path, search_params: dict[str, str]) -> int:
            n = self._range_total(search_params)
            rows = [
                {
                    "Tran Id": f"{search_params['cneSearchTranStartDate']}_{i}",
                    "Original Id": f"{search_params['cneSearchTranStartDate']}_{i}",
                    "Tran Date": search_params["cneSearchTranStartDate"],
                    "Tran Status": "Original",
                    "Filer": "Test Committee",
                    "Contributor/Payee": "Donor",
                    "Sub Type": "Cash Contribution",
                    "Amount": "10.0",
                    "Filer Id": "100",
                    "Filed Date": search_params["cneSearchTranStartDate"],
                }
                for i in range(n)
            ]
            _write_ooxml_xlsx(dest_path, OR_ALL_HEADERS, rows)
            return n

    client = FakeOrClient()
    chunks_dir = tmp_path / "chunks"
    chunks_dir.mkdir()
    index_windows: dict[str, list[str]] = {}

    # 4-day window total = 8 >= cap(5) -> splits into [Jan 1..2] (6 >= 5 -> splits into Jan 1 & Jan 2) + [Jan 3..4] (2 < 5)!
    files = client._fetch_adaptive_window(
        date(2026, 1, 1),
        date(2026, 1, 4),
        chunks_dir,
        cache_cutoff=date(2026, 1, 10),
        index_windows=index_windows,
    )
    assert sorted(p.name for p in files) == [
        "or_2026-01-01_2026-01-01.xlsx",
        "or_2026-01-02_2026-01-02.xlsx",
        "or_2026-01-03_2026-01-04.xlsx",
    ]
    assert len(calls) == 5  # [1..4], [1..2], [1..1], [2..2], [3..4]

    # Second run MUST hit disk cache cleanly with ZERO new HTTP searches!
    calls.clear()
    files2 = client._fetch_adaptive_window(
        date(2026, 1, 1),
        date(2026, 1, 4),
        chunks_dir,
        cache_cutoff=date(2026, 1, 10),
        index_windows=index_windows,
    )
    assert calls == []
    assert [p.name for p in files2] == [p.name for p in files]

    # HTML count parser sanity check
    assert parse_orestar_record_count("Results : 36305 records found for the above search criteria.") == 36305
    assert parse_orestar_record_count("No records found for search criteria.") == 0


def test_or_parser_amendments_ie_reconciliation_and_privacy_unit(tmp_path: Path) -> None:
    snap = _write_or_snapshot(tmp_path / "or_unit")
    adapter = OrOrestarAdapter(local_dir_override=snap)
    try:
        manifest = adapter.fetch_bulk_manifest(2026)
        dl = adapter.download_bulk_archive(manifest.archives[0], tmp_path / "data")
        assert dl.deduplicated is True
        batch = adapter.parse_reports_and_lines(dl.extracted_files, "batch-or-unit")
    finally:
        adapter.close()

    assert len(batch.committees) == 2
    by_comm = {c.agency_filer_id: c for c in batch.committees}
    assert by_comm["19036"].committee_type == "candidate"
    assert by_comm["24026"].committee_type == "ie_pac"

    by_fid = {v.agency_filing_id: v for v in batch.versions}
    lr_by_id = {lr.logical_report_id: lr for lr in batch.logical_reports}

    # 19036:2026-01-05 -> $125 (deduped!) + $479 unitemized + $300 in-kind = $904 raised;
    # $23.89 spent (subvendor $150 excluded from spent_cents!)
    v_jan5 = by_fid["19036:2026-01-05"]
    assert v_jan5.raised_cents == 90400
    assert v_jan5.unitemized_raised_cents == 47900
    assert v_jan5.inkind_cents == 30000
    assert v_jan5.spent_cents == 2389
    assert v_jan5.unitemized_spent_cents == 2389

    # 19036:2026-01-15 -> Original 5506124 ($500) superseded by 5527627, Deleted 5506199 excluded,
    # Loan 5506201 ($2,000) in loans_cents ONLY -> operating raised_cents == 0!
    v_jan15 = by_fid["19036:2026-01-15"]
    assert v_jan15.raised_cents == 0
    assert v_jan15.loans_cents == 200000

    # 19036:2026-02-02 -> Amended replacement 5527627 ($200), version_status='delta_amendment'
    v_feb2 = by_fid["19036:2026-02-02"]
    assert v_feb2.raised_cents == 20000
    assert v_feb2.version_status == "delta_amendment"

    # 24026:2026-11-10 -> Cash IE $16,700 in spent_cents, unpaid AP IE $4,200 in debts_cents!
    v_ie = by_fid["24026:2026-11-10"]
    assert v_ie.spent_cents == 1670000
    assert v_ie.debts_cents == 420000

    # In-memory reconciliation & BulkLineageIndex check: our_bug=0, unresolved=0
    lineage_idx = BulkLineageIndex(OR_SOURCE_SYSTEM)
    now_ts = datetime.now(timezone.utc)
    for v in batch.versions:
        lr = lr_by_id[v.logical_report_id]
        vlines = [ln for ln in batch.lines if ln.version_id == v.version_id]
        _, _, _, _, lres = lineage_idx.resolve_new_version(
            logical_report=lr,
            version=v,
            release_id=1,
            observed_at=now_ts,
        )
        assert lres.version_status != "unresolved"
        recon = reconcile_report(v, vlines, logical_report=lr)
        assert recon.reconciliation_status == "matched", f"{v.agency_filing_id}: {recon}"
        assert recon.reconciliation_gap_class == "none"

    # IE attribution check
    ie_lines = [ln for ln in batch.lines if ln.schedule == "ie_misc"]
    assert len(ie_lines) == 2
    by_item = {ln.agency_item_id: ln for ln in ie_lines}
    assert by_item["or:t:5958568"].is_supported is True
    assert by_item["or:t:5958568"].targeted_candidate_name == "Jane Doe"
    assert by_item["or:t:5958599"].is_supported is False
    assert by_item["or:t:5958599"].targeted_candidate_name == "John Roe"

    # CRITICAL PRIVACY CHECK: zero street addresses leak into any public column!
    forbidden = (
        "1880 Secret F Street",
        "222 Hidden Oak Blvd",
        "999 Private Birch Way",
        "444 Secret Candidate Rd",
        "333 Secret Subvendor Way",
        "777 Hidden Morrison St",
        "888 Private Burnside St",
    )
    for ln in batch.lines:
        pub = " ".join(
            str(x)
            for x in (
                ln.participant_name,
                ln.city,
                ln.state,
                ln.zip_code,
                ln.purpose_description,
                ln.reported_employer,
                ln.reported_occupation,
            )
            if x
        )
        for s in forbidden:
            assert s not in pub


def test_or_fast_tier_stubs_calendar_and_helpers() -> None:
    stubs, rows_map = parse_or_recent_stubs(
        [
            {
                "Tran Id": "5960001",
                "Original Id": "5960001",
                "Tran Date": "12/05/2026",
                "Tran Status": "Original",
                "Filer": "Friends of CM Hall",
                "Contributor/Payee": "Donor A",
                "Sub Type": "Cash Contribution",
                "Amount": "350.25",
                "Filer Id": "19036",
                "Filed Date": "12/06/2026",
            }
        ],
        cycle_year=2026,
    )
    assert len(stubs) == 1
    assert stubs[0].agency_filing_id == "19036:2026-12-06"
    assert stubs[0].raised_cents == 35025
    assert "19036:2026-12-06" in rows_map

    deduped, sup = resolve_or_amendment_lineage(
        [
            {"Tran Id": "10", "Original Id": "10", "Tran Status": "Original", "Filed Date": "01/01/2026"},
            {"Tran Id": "20", "Original Id": "10", "Tran Status": "Amended", "Filed Date": "01/10/2026"},
            {"Tran Id": "30", "Original Id": "30", "Tran Status": "Expired", "Filed Date": "01/02/2026"},
        ]
    )
    assert len(deduped) == 3
    assert sup == {"10", "30"}
    assert parse_or_cents("($42.50)") == -4250

    rules = build_or_expected_filing_calendar(
        2026, active_committee_ns_ids=["or_orestar:committee:19036"]
    )
    assert len(rules) == 8
    # Oregon 2026 Primary is 3rd Tuesday in May = May 19, 2026
    prim_due = [r for r in rules if "Primary Election 7-Day" in (r.source_note or "")][0]
    assert prim_due.due_at.astimezone(OR_TZ).date() == date(2026, 5, 19)
    assert prim_due.due_at.tzinfo == timezone.utc
    assert ZoneInfo("America/Los_Angeles") == OR_TZ


def test_or_orestar_end_to_end_reconciliation_amendments_ie_privacy(
    tmp_path: Path,
    db_conn: psycopg.Connection,
    portal_conn: psycopg.Connection,
) -> None:
    snap = _write_or_snapshot(tmp_path / "or_e2e")
    adapter = OrOrestarAdapter(local_dir_override=snap)
    try:
        res = ingest_verified_from_adapter(
            db_conn,
            adapter,
            cycle_year=2026,
            data_dir=tmp_path / "data",
            backfill_amendments=0,
        )
        db_conn.commit()
    finally:
        adapter.close()

    assert res.source_system == "or_orestar"
    assert res.status == "committed"
    assert res.committees_upserted == 2
    assert res.reports_ingested == 4
    assert res.unresolved_count == 0

    summary = verify_reconciliation_invariants(db_conn, source_system="or_orestar")
    assert summary.our_bug_count == 0
    assert summary.total_active_versions == 4

    with portal_conn.cursor() as cur:
        cur.execute(
            """
            SELECT targeted_candidate_name, is_supported, amount_cents
            FROM v_targeted_ies
            WHERE source_system = 'or_orestar'
            ORDER BY amount_cents DESC;
            """
        )
        ie_rows = cur.fetchall()
        cur.execute("SELECT * FROM v_committee_profiles WHERE source_system = 'or_orestar';")
        comm_dump = json.dumps(cur.fetchall(), default=str)
        cur.execute("SELECT * FROM v_allowlisted_lines_all WHERE source_system = 'or_orestar';")
        line_dump = json.dumps(cur.fetchall(), default=str)

    assert len(ie_rows) == 2
    assert ie_rows[0]["targeted_candidate_name"] == "Jane Doe"
    assert ie_rows[0]["is_supported"] is True
    assert ie_rows[0]["amount_cents"] == 1670000
    assert ie_rows[1]["targeted_candidate_name"] == "John Roe"
    assert ie_rows[1]["is_supported"] is False
    assert ie_rows[1]["amount_cents"] == 420000

    # CRITICAL PRIVACY CHECK: zero street addresses leak into odp_portal_ro views!
    for forbidden in (
        "1880 Secret F Street",
        "222 Hidden Oak Blvd",
        "999 Private Birch Way",
        "444 Secret Candidate Rd",
        "333 Secret Subvendor Way",
        "777 Hidden Morrison St",
        "888 Private Burnside St",
    ):
        assert forbidden not in comm_dump
        assert forbidden not in line_dump

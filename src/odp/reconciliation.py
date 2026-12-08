"""Cover-sheet-primary reconciliation engine, gap classification, and Notice Coverage Rule."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg

from adapters.base import LogicalReportDTO, ReportedLineDTO, ReportVersionDTO
from odp.models import (
    GapClass,
    ReconciliationAuditSummary,
    ReconciliationResult,
    ReconciliationStatus,
    SideReconciliation,
)

GAP_PRECEDENCE: dict[GapClass, int] = {
    "our_bug": 4,
    "filer_arithmetic": 3,
    "out_of_scope_schedule": 2,
    "unitemized": 1,
    "none": 0,
}

# MA OCPF & general out-of-scope / sub-item / carried-loan transaction codes
SUBITEM_TX_CODES = frozenset({"351", "352", "354", "951", "952", "954", "955", "956"})
DEPOSIT_REFUND_EXCLUDED_TX_CODES = frozenset({"212", "305"})
AGGREGATED_UNITEMIZED_TX_CODES = frozenset({"220", "320"})
CARRIED_OVER_LOAN_TX_CODES = frozenset({"517", "518", "519", "520"})
DISSOLUTION_LOAN_PAYOFF_TX_CODES = frozenset({"310"})

# Periodic report families eligible to cover fast-tier notices
PERIODIC_COVERING_FAMILIES = (
    "year_end",
    "pre_primary",
    "pre_election",
    "post_election",
    "bank_report",
    "semiannual",
    "monthly",
    "quarterly",
    "periodic",
    "runoff",
    "final",
)

OUT_OF_SCOPE_REPORT_FAMILIES = frozenset(
    {
        "subvendor",
        "dissolution",
        "credit_card",
        "reimbursement",
        "bank_report",
        "ie_misc",
        "special_session",
        "unexpended",
        "caucus",
    }
)

# Max integer-cent drift allowed when agency exports 4-decimal sub-cent amounts (e.g. DECIMAL(19,4))
# and multiple lines round per-row before summing.
SUBCENT_ROUNDING_MAX_CENTS = 5


def apply_line_classification_rules(
    lines: Sequence[ReportedLineDTO],
    *,
    source_system: str = "",
    agency_report_type_id: str = "",
    report_family: str = "",
) -> list[ReportedLineDTO]:
    """Return normalized copies of lines with sub-item & cover-exclusion flags enforced."""
    tx_codes_present = {line.tx_code for line in lines}
    has_carried_loan_519 = bool(tx_codes_present & CARRIED_OVER_LOAN_TX_CODES)

    normalized: list[ReportedLineDTO] = []
    for line in lines:
        eff_source = source_system or line.source_system
        is_subitem = line.is_subitem
        is_excluded = line.is_excluded_from_cover

        # MA OCPF-specific numeric Record_Type_ID / Report_Type_ID accounting rules
        if eff_source == "ma_ocpf":
            if line.tx_code in SUBITEM_TX_CODES:
                is_subitem = True

            # Deposit Report (60): 212 (Refunded Merchant Fee) & 305 (Refunded CC Contrib) excluded from cover
            if agency_report_type_id == "60" and line.tx_code in DEPOSIT_REFUND_EXCLUDED_TX_CODES:
                is_excluded = True

            # Carried-over / previously reported loans (517-520) are out-of-scope for current cash totals
            if line.tx_code in CARRIED_OVER_LOAN_TX_CODES:
                is_excluded = True

            # Dissolution / carried-over loan payoff (310 paired with 517-520 on dissolution or loan reports)
            if (
                line.tx_code in DISSOLUTION_LOAN_PAYOFF_TX_CODES
                and (has_carried_loan_519 or report_family == "dissolution")
            ):
                is_excluded = True

        # Texas TEC schedule accounting rules:
        # - Direct campaign expenditure beneficiary rows (ie_direct / cand.csv) attach to an EXPN row -> subitem
        # - Non-political expenditures (I), investments (F3), unexpended (COHUC2/SPKUCFS), loans (E/EJ/EL/ES/L),
        #   pledges (B/BJ/BJSS/BSS/D), credits (K), and travel (T) are excluded from political cover sums
        # - Schedule F2/F4 rows flagged politicalExpendCd='N' are already marked is_excluded_from_cover=True by parser
        if eff_source == "tx_tec":
            if line.schedule == "ie_direct":
                is_subitem = True
                is_excluded = True
            if line.tx_code in (
                "I",
                "F3",
                "COHUC2",
                "SPKUCFS",
                "E",
                "EJ",
                "EL",
                "ES",
                "L",
                "B",
                "BJ",
                "BJSS",
                "BSS",
                "D",
                "K",
                "T",
            ):
                is_excluded = True

        # Washington PDC Socrata schedule accounting rules:
        # - Form C-6 identified entity target splits (ie_direct / C6.3) are subitems of C6.2 expenditures
        # - Schedule L.2/C.1/C.2/C.3 loan-repayment/correction offset rows and C6.5 funding sources sit outside
        #   current-period Line 2/3/11/12/C6 expenditure cover totals
        if eff_source == "wa_pdc":
            if line.schedule == "ie_direct":
                is_subitem = True
                is_excluded = True
            if line.tx_code in ("L.2", "C.1", "C.2", "C.3", "C6.5"):
                is_excluded = True

        # California SOS CAL-ACCESS schedule accounting rules:
        # - Schedule D (support/oppose detail) and Schedule G (agent/subvendor payments) are subitems of Schedule E
        # - Form 496 (tx_code='F496') lines are standalone 24-hr IE lines that reconcile directly to cover spent_cents
        if eff_source == "ca_calaccess":
            if line.tx_code in ("D", "G"):
                is_subitem = True
                is_excluded = True

        # New York NYSBOE schedule accounting rules:
        # - Schedule O (LLC/Partnership/Subcontractor attribution) & Schedule R (Candidate Expense Allocation)
        #   are subitems of parent receipts/expenditures so cover sums never double-count
        # - Schedules I/J/K/N (loans received, loan repayments, forgiven liabilities, outstanding liabilities)
        #   are tracked in loans_cents/debts_cents outside operating receipts/expenditures
        if eff_source == "ny_nysboe":
            if line.tx_code in ("O", "R") or line.schedule in ("subvendor", "ie_direct"):
                is_subitem = True
                is_excluded = True
            if line.tx_code in ("I", "J", "K", "N"):
                is_excluded = True

        # Colorado TRACER schedule accounting rules:
        # - Loans (LOAN, LOAN_PAYMENT) and superseded amended/reversal pairs (AMENDED_SUPERSEDED)
        #   are excluded from operating raised_cents / spent_cents (CO inkind stays included in raised_cents)
        if eff_source == "co_tracer":
            if line.schedule == "ie_direct":
                is_subitem = True
                is_excluded = True
            if line.tx_code in ("LOAN", "LOAN_PAYMENT", "AMENDED_SUPERSEDED") or line.schedule in (
                "loans",
                "loan_payments",
            ):
                is_excluded = True

        # Pennsylvania DOS schedule accounting rules:
        # - Schedule II In-Kind (IIF/IIG -> schedule='inkind') and Debts (PA_DEBT -> schedule='debts')
        #   are tracked outside cash MONETARY raised_cents / spent_cents
        if eff_source == "pa_dos":
            if line.schedule in ("debts", "inkind"):
                is_excluded = True

        # Illinois ISBE schedule accounting rules:
        # - D2Part 5A In-Kind (TotalInKind), 10A/10B Debts (TotalDebts), and Investments (TotalInvest)
        #   sit outside TotalReceipts / TotalExpend (note 3A LoanRcvI IS included in TotalReceipts)
        if eff_source == "il_isbe":
            if line.tx_code in ("5A", "10A", "10B", "INV") or line.schedule in (
                "inkind",
                "debts",
                "investments",
            ):
                is_excluded = True

        # Georgia PeachFile schedule accounting rules:
        # - End Recipient subitems (subvendor / TSUBV) & IE candidate splits (ie_direct / TIE_SPLIT)
        #   are subitems of parent expenditure rows
        # - Loans, returned contributions/expenditures, in-kind offsets, and investments sit outside operating totals
        if eff_source == "ga_peachfile":
            if line.schedule in ("subvendor", "ie_direct"):
                is_subitem = True
                is_excluded = True
            if line.tx_code in (
                "TLOAN",
                "TLPAY",
                "TLFORG",
                "TRCON",
                "TREXP",
                "TINK",
                "TINKE",
                "TINVT",
            ) or line.schedule in ("loans", "inkind", "investments"):
                is_excluded = True

        # Arkansas SOS schedule accounting rules:
        # - Loans, debts, returned contributions/expenditures, and nonmoney/in-kind offsets
        #   are excluded from operating raised_cents / spent_cents
        if eff_source == "ar_sos":
            if line.tx_code in (
                "TLOAN",
                "TLPAY",
                "TDEBT",
                "TDPAY",
                "TRCON",
                "TREXP",
                "TINK",
                "TINKE",
            ) or line.schedule in ("loans", "debts", "inkind"):
                is_excluded = True

        # New Mexico CFIS schedule accounting rules:
        # - Loans (LOAN / schedule='loans') are tracked in loans_cents outside operating raised_cents
        #   (CON_INKIND remains included in schedule-derived raised_cents per NM CFIS parser)
        if eff_source == "nm_cfis":
            if line.tx_code == "LOAN" or line.schedule == "loans":
                is_excluded = True

        # Connecticut SEEC eCRIS schedule accounting rules:
        # - Loans (LOAN), in-kind contributions (INKIND), and expenses paid by candidate (CAND_EXP)
        #   sit outside operating raised_cents / spent_cents
        if eff_source == "ct_seec":
            if line.tx_code in ("LOAN", "INKIND", "CAND_EXP") or line.schedule in (
                "loans",
                "inkind",
                "candidate_expenses",
            ):
                is_excluded = True

        # Idaho SOS Sunshine schedule accounting rules:
        # - Multi-candidate IE allocation splits (ie_direct / TIE_SPLIT) are subitems of parent IE rows
        # - Loans, forgiven loans, loan payments, debts, debt payments, returned transactions, and in-kind
        #   offsets sit outside cash operating raised_cents / spent_cents
        if eff_source == "id_sos":
            if line.schedule == "ie_direct":
                is_subitem = True
                is_excluded = True
            if line.tx_code in (
                "TLOAN",
                "TLFORG",
                "TLPAY",
                "TDEBT",
                "TDPAY",
                "TRCON",
                "TREXP",
                "TINK",
                "TINKE",
            ) or line.schedule in ("loans", "debts", "inkind"):
                is_excluded = True

        # Indiana Election Division schedule accounting rules:
        # - Loans, loan payments, debts, debt payments, returned contributions, and in-kind contributions/
        #   expenditures sit outside cash operating raised_cents / spent_cents
        if eff_source == "in_ied":
            if line.tx_code in (
                "LOAN",
                "LOAN_PAYMENT",
                "DEBT_OWED",
                "DEBT_RECEIVABLE",
                "DEBT_PAYMENT",
                "RETURNED_CONTRIB",
                "CONTRIB_INKIND",
                "EXPEND_INKIND",
            ) or line.schedule in ("loans", "debts", "inkind"):
                is_excluded = True

        # Oregon SOS ORESTAR schedule accounting rules:
        # - Agent subvendor rows (SUBVENDOR / schedule='subvendor') are subitems of parent agent payments
        # - Loans, debts/AP, balance adjustments, and superseded/deleted revisions (AMENDED_SUPERSEDED)
        #   sit outside operating raised_cents / spent_cents (in-kind stays included in raised_cents)
        if eff_source == "or_orestar":
            if line.tx_code == "SUBVENDOR" or line.schedule == "subvendor":
                is_subitem = True
                is_excluded = True
            if line.tx_code in (
                "LOAN",
                "LOAN_PAYMENT",
                "DEBT_AP",
                "DEBT_RESCINDED",
                "EXPEND_IE_AP",
                "BALANCE_ADJ",
                "AMENDED_SUPERSEDED",
            ) or line.schedule in ("loans", "loan_payments", "debts", "adjustments"):
                is_excluded = True

        # Hawaii CSC schedule accounting rules:
        # - Loans (LOAN) and loan repayments (LOAN_PAYMENT) sit outside operating raised_cents / spent_cents
        # - Standalone noncandidate IE rows (schedule='ie_direct' from riiu-7d4b) remain included in spent_cents
        if eff_source == "hi_csc":
            if line.tx_code in ("LOAN", "LOAN_PAYMENT") or line.schedule in (
                "loans",
                "loan_payments",
            ):
                is_excluded = True

        # North Dakota SOS CFRS schedule accounting rules:
        # - Deleted amendment transactions (transactionStatus='D' -> tx_code='ND_DELETED',
        #   schedule='deleted') are preserved for auditability outside active operating totals
        if eff_source == "nd_sos":
            if line.tx_code == "ND_DELETED" or line.schedule == "deleted":
                is_excluded = True

        # South Carolina Ethics (`sc_ethics`) schedule accounting rules:
        # - Commercial/personal loans, loan payments, and repaid/forgiven loan rows (`schedule='loans'`)
        #   are tracked in loans_cents / debts_cents outside operating raised_cents / spent_cents
        if eff_source == "sc_ethics":
            if line.tx_code in ("LOAN_COMM", "LOAN_PERS", "LOAN_PAY", "LOAN_REPAID") or line.schedule == "loans":
                is_excluded = True

        # Oklahoma Ethics Commission The Guardian (`ok_guardian`) schedule accounting rules:
        # - Loans, loan forgiveness/offset pairs, loan payments, in-kind contributions/expenditures,
        #   and non-cash asset transfers sit outside cash operating raised_cents / spent_cents
        if eff_source == "ok_guardian":
            if line.tx_code in (
                "LOAN",
                "LOAN_FORGIVEN",
                "LOAN_FORGIVEN_OFFSET",
                "LOAN_PAYMENT",
                "CONTRIB_INKIND",
                "EXPEND_INKIND",
                "ASSET_TRANSFER_IN",
                "ASSET_TRANSFER_OUT",
            ) or line.schedule in ("loans", "inkind"):
                is_excluded = True

        # Nebraska NADC (`ne_nadc`) schedule accounting rules:
        # - Third Party Expenditure subvendor rows (SUBVENDOR) and Ind. Expend. Contributor Source
        #   funding rows (IE_SOURCE) are subitems of parent expenditures
        # - Loans, loan/debt payments & forgiveness, pledges, in-kind contributions/expenditures,
        #   investments, and cash adjustments sit outside cash operating raised_cents / spent_cents
        if eff_source == "ne_nadc":
            if line.tx_code in ("SUBVENDOR", "IE_SOURCE") or line.schedule in (
                "subvendor",
                "ie_funding",
            ):
                is_subitem = True
                is_excluded = True
            if line.tx_code in (
                "LOAN",
                "LOAN_FORGIVEN",
                "LOAN_REPAYMENT_RCVD",
                "LOAN_PAYMENT",
                "LOAN_MADE",
                "DEBT_FORGIVEN",
                "DEBT_PAYMENT",
                "PLEDGE",
                "PLEDGE_MADE",
                "PLEDGE_FORGIVEN",
                "CONTRIB_INKIND",
                "EXPEND_INKIND",
                "CASH_ADJ_IN",
                "CASH_ADJ_OUT",
                "INVESTMENT_IN",
                "INVESTMENT_OUT",
            ) or line.schedule in (
                "loans",
                "debts",
                "pledges",
                "inkind",
                "adjustments",
                "investments",
            ):
                is_excluded = True

        # Wisconsin Ethics Commission (`wi_ethics`) schedule accounting rules:
        # - Loans, loan payments, incurred obligations/debt payments, in-kind offsets, returned contributions,
        #   and unpaid incurred independent expenditures (WI_IE_INCURRED) sit outside cash operating totals
        # - Paid Independent Expenditures (WI_IE / schedule='ie_direct') reconcile directly to spent_cents
        if eff_source == "wi_ethics":
            if line.tx_code in (
                "WI_CON_INKIND",
                "WI_EXP_INKIND",
                "WI_LOAN",
                "WI_LOAN_FORGIVEN",
                "WI_LOAN_PAY",
                "WI_DEBT",
                "WI_DEBT_PAID",
                "WI_IE_INCURRED",
                "WI_IE_INCURRED_PAID",
                "WI_RETURNED_CON",
                "WI_RETURNED_EXP",
            ) or line.schedule in ("loans", "loan_payments", "debts", "inkind", "adjustments"):
                is_excluded = True

        # Iowa IECDB (`ia_iecdb`) schedule accounting rules:
        # - Schedule F loans received (LOANREC), loan repayments (LOANREP), and Schedule E in-kind
        #   contributions (INK) sit outside cash operating raised_cents / spent_cents
        # - Standalone Independent Expenditure rows (schedule='ie_direct' from dataset 966) reconcile directly to IE spent_cents
        if eff_source == "ia_iecdb":
            if line.tx_code in ("LOANREC", "LOANREP", "INK") or line.schedule in (
                "loans",
                "loan_payments",
                "inkind",
            ):
                is_excluded = True

        # Alabama FCPA (`al_fcpa`) schedule accounting rules:
        # - In-kind contributions, loans, loan repayments, returned contributions/receipts, and
        #   refunds sit outside operating cash raised_cents / spent_cents
        if eff_source == "al_fcpa":
            if line.tx_code in (
                "INKIND_ITEM",
                "INKIND_NONITEM",
                "LOAN",
                "LOAN_REPAYMENT",
                "RETURNED_CONTRIB",
                "RETURNED_RECEIPT",
                "REFUND_RECEIPT",
                "REFUND_EXPEND",
            ) or line.schedule in ("inkind", "loans", "loan_payments", "returned", "refunds"):
                is_excluded = True

        # Louisiana Board of Ethics (`la_ethics`) schedule accounting rules:
        # - Loans (`LOAN` / `schedule='loans'`) and in-kind contributions (`CONTRIB_INKIND` / `schedule='inkind'`)
        #   are tracked in loans_cents / inkind_cents outside operating cash raised_cents / spent_cents
        if eff_source == "la_ethics":
            if line.tx_code in ("LOAN", "CONTRIB_INKIND") or line.schedule in ("loans", "inkind"):
                is_excluded = True

        # Kentucky KREF (`ky_kref`) schedule accounting rules:
        # - Loans, debt assumptions, in-kind offsets, and periodic `Export` IE rows duplicated in
        #   `ExportIndependentExpenditures` (`EXPEND_IE_DUP`) sit outside cash operating totals
        if eff_source == "ky_kref":
            if line.tx_code in (
                "LOAN",
                "LOAN_OFFSET",
                "LOAN_REPAYMENT",
                "DEBT_ASSUMPTION",
                "CONTRIB_INKIND",
                "EXPEND_INKIND",
                "EXPEND_IE_DUP",
            ) or line.schedule in ("loans", "debts", "inkind"):
                is_excluded = True

        if is_subitem != line.is_subitem or is_excluded != line.is_excluded_from_cover:
            normalized.append(
                line.model_copy(
                    update={"is_subitem": is_subitem, "is_excluded_from_cover": is_excluded}
                )
            )
        else:
            normalized.append(line)
    return normalized


def _classify_side(
    *,
    side: str,
    cover_total_cents: int,
    regular_itemized_sum_cents: int,
    agg_unitemized_line_cents: int,
    unitemized_cover_cents: int,
    excluded_sum_cents: int,
    subitem_sum_cents: int,
    inkind_offset_cents: int,
    agency_itemized_total_cents: int | None,
    cover_equation_broken: bool,
    report_family: str,
    excluded_schedules: Sequence[str],
    has_quarantined_schedule: bool,
    side_line_count: int = 0,
) -> SideReconciliation:
    """Classify a single side ('raised' or 'spent') using deterministic precedence."""
    assert side in ("raised", "spent")

    # Determine effective itemized sum (excluding aggregated 220/320 rows if unitemized_cover_cents already captures them)
    if unitemized_cover_cents == 0 and agg_unitemized_line_cents > 0:
        # Some reports emit 220/320 itemized summary rows without duplicating *_Unitemized_Total
        effective_itemized_sum = regular_itemized_sum_cents
        effective_unitemized = agg_unitemized_line_cents
    else:
        effective_itemized_sum = regular_itemized_sum_cents
        effective_unitemized = unitemized_cover_cents

    raw_gap = cover_total_cents - effective_itemized_sum

    # 1. Exact match (or exact match when 220/320 is part of itemized without cover unitemized)
    if effective_itemized_sum == cover_total_cents:
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=effective_unitemized,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=0,
            gap_class="none",
            reason=f"{side}: itemized sum equals cover total",
        )

    # 2. Unitemized match (avoiding double-counting 220/320 against *_Unitemized_Total)
    if effective_unitemized != 0 and (effective_itemized_sum + effective_unitemized == cover_total_cents):
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=effective_unitemized,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=raw_gap,
            gap_class="unitemized",
            reason=f"{side}: itemized + unitemized ({effective_unitemized}) equals cover total",
        )

    if (
        agg_unitemized_line_cents != 0
        and effective_itemized_sum + agg_unitemized_line_cents == cover_total_cents
    ):
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=agg_unitemized_line_cents,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=raw_gap,
            gap_class="unitemized",
            reason=f"{side}: itemized + aggregated unitemized lines (220/320) equals cover total",
        )

    # 2b. Sub-cent rounding tolerance for multi-decimal agency exports (e.g. OCPF DECIMAL(19,4))
    # Bounded mathematically by half-cent-per-line drift (2 * abs(drift) <= side_line_count)
    # and capped at SUBCENT_ROUNDING_MAX_CENTS (5c).
    agency_drift = (
        abs(effective_itemized_sum - agency_itemized_total_cents)
        if agency_itemized_total_cents is not None
        else 0
    )
    subcent_agency_match = (
        agency_itemized_total_cents is not None
        and side_line_count >= 2
        and agency_drift <= SUBCENT_ROUNDING_MAX_CENTS
        and (2 * agency_drift) <= side_line_count
        and (agency_itemized_total_cents + effective_unitemized == cover_total_cents)
    )
    deposit_drift = abs(effective_itemized_sum + effective_unitemized - cover_total_cents)
    subcent_deposit_match = (
        report_family == "deposit_notice"
        and side_line_count >= 2
        and deposit_drift <= SUBCENT_ROUNDING_MAX_CENTS
        and (2 * deposit_drift) <= side_line_count
    )
    if subcent_agency_match or subcent_deposit_match:
        if effective_unitemized == 0:
            return SideReconciliation(
                side=side,
                cover_total_cents=cover_total_cents,
                itemized_sum_cents=effective_itemized_sum,
                unitemized_total_cents=effective_unitemized,
                excluded_sum_cents=excluded_sum_cents,
                agency_itemized_total_cents=agency_itemized_total_cents,
                gap_cents=raw_gap,
                gap_class="none",
                reason=(
                    f"{side}: matches within sub-cent rounding tolerance "
                    f"(diff={raw_gap}c across {side_line_count} lines)"
                ),
            )
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=effective_unitemized,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=raw_gap,
            gap_class="unitemized",
            reason=(
                f"{side}: itemized + unitemized matches within sub-cent rounding tolerance "
                f"(diff={cover_total_cents - effective_itemized_sum - effective_unitemized}c)"
            ),
        )

    # 3. Out-of-scope schedule / sub-item / deposit refund / carried loan / in-kind offset
    possible_excluded_offsets = {
        excluded_sum_cents,
        -excluded_sum_cents,
        subitem_sum_cents,
        excluded_sum_cents + subitem_sum_cents,
        inkind_offset_cents,
        -inkind_offset_cents,
    }
    delta_after_unitemized = cover_total_cents - (effective_itemized_sum + effective_unitemized)
    paper_keyed_only = "paper_keyed_only" in excluded_schedules
    caucus_member_dues = side == "raised" and "caucus_member_dues" in excluded_schedules
    wa_superseded_no_lines = "wa_superseded_lines_omitted_by_socrata" in excluded_schedules
    superseded_bulk_no_lines = "superseded_lines_omitted_in_bulk_export" in excluded_schedules
    wa_c3_cash_deposits = side == "raised" and "wa_c3_cash_deposits" in excluded_schedules
    wa_credit_expenditures = side == "spent" and "wa_credit_expenditures" in excluded_schedules
    wa_debt_payments = side == "spent" and "wa_debt_payments_omitted_by_socrata" in excluded_schedules
    wa_c6_excluded = side == "spent" and (
        "wa_c6_no_itemized_export" in excluded_schedules
        or "wa_c6_multi_period_summary" in excluded_schedules
    )
    ca_federal_pac_lump = "ca_federal_pac_lump_sum" in excluded_schedules
    if (
        has_quarantined_schedule
        or paper_keyed_only
        or caucus_member_dues
        or wa_superseded_no_lines
        or superseded_bulk_no_lines
        or wa_c3_cash_deposits
        or wa_credit_expenditures
        or wa_debt_payments
        or wa_c6_excluded
        or ca_federal_pac_lump
        or (delta_after_unitemized != 0 and delta_after_unitemized in possible_excluded_offsets)
        or (raw_gap != 0 and raw_gap in possible_excluded_offsets)
        or (
            report_family in OUT_OF_SCOPE_REPORT_FAMILIES
            and (excluded_sum_cents != 0 or subitem_sum_cents != 0 or cover_total_cents == 0)
        )
    ):
        if paper_keyed_only:
            excl_reason = (
                f"{side}: paper-filed report (sourceCategoryCd=KEYED); agency bulk export contains "
                "cover-sheet totals only without electronic line-item schedules"
            )
        elif caucus_member_dues:
            excl_reason = (
                f"{side}: legislative caucus Schedule AL itemizes non-caucus contributions only; "
                "caucus-member dues are excluded from itemized schedule export"
            )
        elif wa_superseded_no_lines:
            excl_reason = (
                f"{side}: superseded WA PDC report; Socrata omits historical itemized lines "
                "while preserving official original cover-sheet totals"
            )
        elif superseded_bulk_no_lines:
            excl_reason = (
                f"{side}: superseded historical report version; agency bulk CSV export omits "
                "historical lines while preserving version lineage metadata"
            )
        elif wa_c3_cash_deposits:
            excl_reason = (
                f"{side}: WA C-4 cash receipts (Line 2) are itemized on separate Form C-3 deposit notices "
                "(linked via covered_by_report_id); C-4 in-kind receipts (Schedule B.1) verified exact"
            )
        elif wa_credit_expenditures:
            excl_reason = (
                f"{side}: WA C-4 credit expenditures (Line 11.1) exported in tijg-9zyp exactly explain "
                "offset against Line 13 cash+in-kind total"
            )
        elif wa_debt_payments:
            excl_reason = (
                f"{side}: WA C-4 Schedule B debt payments (D-PYMT) are included in Line 11 cash_expenditures "
                "but intentionally omitted from Socrata tijg-9zyp to avoid double-counting Schedule B debt"
            )
        elif wa_c6_excluded:
            excl_reason = (
                f"{side}: WA Form C-6 independent expenditure summary differs from single-period C6.2 lines"
            )
        elif ca_federal_pac_lump:
            excl_reason = (
                f"{side}: California Reg 18421.8 federal PAC lump-sum filing reports non-CA totals on "
                "Line 2 while itemizing California-specific transactions"
            )
        else:
            excl_reason = f"{side}: delta explained by excluded/sub-item/out-of-scope schedule lines"
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=effective_unitemized,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=raw_gap,
            gap_class="out_of_scope_schedule",
            reason=excl_reason,
        )

    # 4. Filer arithmetic check:
    # MUST verify our_itemized_sum == agency_itemized_total (when agency_itemized_total is present)
    # BEFORE classifying as filer_arithmetic!
    our_matches_agency_itemized = True
    if agency_itemized_total_cents is not None:
        our_matches_agency_itemized = (
            effective_itemized_sum == agency_itemized_total_cents
            or (effective_itemized_sum + agg_unitemized_line_cents == agency_itemized_total_cents)
            or (
                side_line_count >= 2
                and abs(effective_itemized_sum - agency_itemized_total_cents)
                <= SUBCENT_ROUNDING_MAX_CENTS
                and (2 * abs(effective_itemized_sum - agency_itemized_total_cents))
                <= side_line_count
            )
        )

    agency_side_equation_broken = (
        agency_itemized_total_cents is not None
        and (agency_itemized_total_cents + unitemized_cover_cents != cover_total_cents)
    )

    if our_matches_agency_itemized and (agency_side_equation_broken or cover_equation_broken):
        return SideReconciliation(
            side=side,
            cover_total_cents=cover_total_cents,
            itemized_sum_cents=effective_itemized_sum,
            unitemized_total_cents=effective_unitemized,
            excluded_sum_cents=excluded_sum_cents,
            agency_itemized_total_cents=agency_itemized_total_cents,
            gap_cents=raw_gap,
            gap_class="filer_arithmetic",
            reason=f"{side}: parsed items match agency itemized subtotal, but filer cover-sheet arithmetic disagrees",
        )

    # 5. Unexplained discrepancy -> our_bug
    return SideReconciliation(
        side=side,
        cover_total_cents=cover_total_cents,
        itemized_sum_cents=effective_itemized_sum,
        unitemized_total_cents=effective_unitemized,
        excluded_sum_cents=excluded_sum_cents,
        agency_itemized_total_cents=agency_itemized_total_cents,
        gap_cents=raw_gap,
        gap_class="our_bug",
        reason=(
            f"{side}: unexplained discrepancy (cover={cover_total_cents}, "
            f"itemized={effective_itemized_sum}, agency_itemized={agency_itemized_total_cents})"
        ),
    )


def reconcile_report(
    version: ReportVersionDTO,
    lines: Sequence[ReportedLineDTO],
    *,
    logical_report: LogicalReportDTO | None = None,
    quarantined_schedules: set[str] | None = None,
    is_itemized_quarantined: bool = False,
    is_filing_quarantined: bool = False,
) -> ReconciliationResult:
    """Reconcile cover-sheet totals against parsed itemized lines using exact integer cents."""
    source_system = logical_report.source_system if logical_report else version.source_system
    report_family = logical_report.report_family if logical_report else ""
    agency_report_type_id = logical_report.agency_report_type_id if logical_report else ""
    normalized_lines = apply_line_classification_rules(
        lines,
        source_system=source_system,
        agency_report_type_id=agency_report_type_id,
        report_family=report_family,
    )
    agg_tx_codes = AGGREGATED_UNITEMIZED_TX_CODES if source_system == "ma_ocpf" else frozenset()

    # Sum itemized amounts excluding subitems, cover-excluded rows, and MA aggregated 220/320 rows
    regular_raised = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "in"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code not in agg_tx_codes
    )
    regular_spent = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "out"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code not in agg_tx_codes
    )

    if is_filing_quarantined:
        return ReconciliationResult(
            itemized_raised_sum_cents=regular_raised,
            itemized_spent_sum_cents=regular_spent,
            reconciliation_status="quarantined",
            reconciliation_gap_cents=0,
            reconciliation_gap_class=None,
            reconciliation_notes="Filing is quarantined pending schema/content resolution.",
            excluded_schedules=sorted(set(version.excluded_schedules)),
        )

    if is_itemized_quarantined or version.tier == "fast" or not version.is_verified:
        note = (
            "Itemized schedule quarantined; cover sheet preserved pending verification."
            if is_itemized_quarantined
            else "Fast-tier filing; line-item verification pending."
        )
        return ReconciliationResult(
            itemized_raised_sum_cents=regular_raised,
            itemized_spent_sum_cents=regular_spent,
            reconciliation_status="pending_verification",
            reconciliation_gap_cents=0,
            reconciliation_gap_class=None,
            reconciliation_notes=note,
            excluded_schedules=sorted(
                set(version.excluded_schedules) | (quarantined_schedules or set())
            ),
        )

    agg_in = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "in"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code in agg_tx_codes
    )
    agg_out = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "out"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code in agg_tx_codes
    )

    excluded_in = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "in" and line.is_excluded_from_cover
    )
    excluded_out = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "out" and line.is_excluded_from_cover
    )
    subitem_in = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "in" and line.is_subitem
    )
    subitem_out = sum(
        line.amount_cents
        for line in normalized_lines
        if line.direction == "out" and line.is_subitem
    )
    inkind_line_sum = sum(
        line.amount_cents
        for line in normalized_lines
        if line.schedule == "inkind" and not line.is_subitem
    )

    excluded_schedules = set(version.excluded_schedules)
    for line in normalized_lines:
        if line.is_subitem or line.is_excluded_from_cover:
            excluded_schedules.add(line.schedule)

    q_schedules = quarantined_schedules or set()
    line_schedules = {line.schedule for line in normalized_lines}
    has_quarantined_sched = bool(q_schedules & line_schedules) or bool(q_schedules)

    # Check overall cash-balance equation when both start and end balances are present
    # (skip credit_card statements, where Payments_Made reduces Start_Balance to End_Balance with spent_cents=0)
    cover_equation_broken = False
    if (
        report_family != "credit_card"
        and version.beginning_balance_cents is not None
        and version.cash_on_hand_cents is not None
    ):
        expected_end = (
            version.beginning_balance_cents + version.raised_cents - version.spent_cents
        )
        if expected_end != version.cash_on_hand_cents:
            cover_equation_broken = True

    raised_line_count = sum(
        1
        for line in normalized_lines
        if line.direction == "in"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code not in agg_tx_codes
    )
    spent_line_count = sum(
        1
        for line in normalized_lines
        if line.direction == "out"
        and not line.is_subitem
        and not line.is_excluded_from_cover
        and line.tx_code not in agg_tx_codes
    )

    raised_detail = _classify_side(
        side="raised",
        cover_total_cents=version.raised_cents,
        regular_itemized_sum_cents=regular_raised,
        agg_unitemized_line_cents=agg_in,
        unitemized_cover_cents=version.unitemized_raised_cents,
        excluded_sum_cents=excluded_in,
        subitem_sum_cents=subitem_in,
        inkind_offset_cents=inkind_line_sum or version.inkind_cents,
        agency_itemized_total_cents=version.agency_itemized_raised_cents,
        cover_equation_broken=cover_equation_broken,
        report_family=report_family,
        excluded_schedules=sorted(excluded_schedules),
        has_quarantined_schedule=has_quarantined_sched,
        side_line_count=raised_line_count,
    )

    spent_detail = _classify_side(
        side="spent",
        cover_total_cents=version.spent_cents,
        regular_itemized_sum_cents=regular_spent,
        agg_unitemized_line_cents=agg_out,
        unitemized_cover_cents=version.unitemized_spent_cents,
        excluded_sum_cents=excluded_out,
        subitem_sum_cents=subitem_out,
        inkind_offset_cents=inkind_line_sum or version.inkind_cents,
        agency_itemized_total_cents=version.agency_itemized_spent_cents,
        cover_equation_broken=cover_equation_broken,
        report_family=report_family,
        excluded_schedules=sorted(excluded_schedules),
        has_quarantined_schedule=has_quarantined_sched,
        side_line_count=spent_line_count,
    )

    # Worst-case precedence: our_bug > filer_arithmetic > out_of_scope_schedule > unitemized > none
    if GAP_PRECEDENCE[raised_detail.gap_class] >= GAP_PRECEDENCE[spent_detail.gap_class]:
        overall_gap_class: GapClass = raised_detail.gap_class
    else:
        overall_gap_class = spent_detail.gap_class

    # If cover equation itself is broken even when itemized matched (rare edge case)
    if overall_gap_class == "none" and cover_equation_broken and not normalized_lines:
        overall_gap_class = "filer_arithmetic"

    if raised_detail.gap_cents != 0 and spent_detail.gap_cents == 0:
        overall_gap_cents = raised_detail.gap_cents
    elif spent_detail.gap_cents != 0 and raised_detail.gap_cents == 0:
        overall_gap_cents = spent_detail.gap_cents
    elif raised_detail.gap_cents == 0 and spent_detail.gap_cents == 0:
        overall_gap_cents = 0
    else:
        overall_gap_cents = abs(raised_detail.gap_cents) + abs(spent_detail.gap_cents)

    if version.version_status == "unresolved":
        status: ReconciliationStatus = "unresolved_withheld"
    elif overall_gap_class == "none":
        status = "matched"
    else:
        status = "classified_gap"

    notes = f"{raised_detail.reason}; {spent_detail.reason}"
    if version.version_status == "unresolved":
        notes = f"Unresolved lineage (totals withheld). {notes}"

    return ReconciliationResult(
        itemized_raised_sum_cents=regular_raised,
        itemized_spent_sum_cents=regular_spent,
        reconciliation_status=status,
        reconciliation_gap_cents=overall_gap_cents,
        reconciliation_gap_class=overall_gap_class,
        reconciliation_notes=notes,
        excluded_schedules=sorted(excluded_schedules | q_schedules),
        raised_detail=raised_detail,
        spent_detail=spent_detail,
    )


def apply_notice_coverage(
    conn: psycopg.Connection[Any],
    *,
    source_system: str,
) -> int:
    """
    Apply the Notice Coverage Rule in SQL without fuzzy row deduplication.

    Links fast-tier notices (is_fast_notice = TRUE) to an active, verified periodic
    report for the same committee_ns_id where:
      COALESCE(notice.period_end, notice.period_start, notice_version.agency_filed_at::date)
      falls within [periodic.period_start, periodic.period_end].
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            WITH candidate_notices AS (
              SELECT
                lr.logical_report_id AS notice_logical_id,
                lr.committee_ns_id,
                COALESCE(
                  lr.period_end,
                  lr.period_start,
                  MAX(rv.agency_filed_at::date)
                ) AS effective_date
              FROM logical_reports lr
              INNER JOIN report_versions rv
                ON rv.logical_report_id = lr.logical_report_id
              INNER JOIN release_watermarks rw
                ON rw.release_id = rv.release_id
              WHERE lr.source_system = %s
                AND lr.is_fast_notice = TRUE
                AND lr.covered_by_report_id IS NULL
                AND rw.status = 'published'
                AND NOT rv.is_rolled_back
                AND rv.superseded_at IS NULL
              GROUP BY lr.logical_report_id, lr.committee_ns_id, lr.period_end, lr.period_start
            ),
            matching_periodic AS (
              SELECT DISTINCT ON (cn.notice_logical_id)
                cn.notice_logical_id,
                plr.logical_report_id AS periodic_logical_id
              FROM candidate_notices cn
              INNER JOIN logical_reports plr
                ON plr.source_system = %s
               AND plr.committee_ns_id = cn.committee_ns_id
               AND plr.is_fast_notice = FALSE
               AND plr.report_family = ANY(%s)
               AND plr.period_start IS NOT NULL
               AND plr.period_end IS NOT NULL
               AND cn.effective_date IS NOT NULL
               AND plr.period_start <= cn.effective_date
               AND cn.effective_date <= plr.period_end
              INNER JOIN report_versions prv
                ON prv.logical_report_id = plr.logical_report_id
              INNER JOIN release_watermarks prw
                ON prw.release_id = prv.release_id
              WHERE prw.status = 'published'
                AND NOT prv.is_rolled_back
                AND prv.superseded_at IS NULL
                AND prv.is_verified = TRUE
                AND prv.version_status <> 'unresolved'
              ORDER BY
                cn.notice_logical_id,
                (plr.period_end - plr.period_start) ASC,
                prv.agency_filed_at DESC NULLS LAST,
                prv.first_seen_at DESC
            )
            UPDATE logical_reports target
            SET
              covered_by_report_id = mp.periodic_logical_id,
              coverage_marked_at = now()
            FROM matching_periodic mp
            WHERE target.logical_report_id = mp.notice_logical_id
              AND target.covered_by_report_id IS NULL;
            """,
            (source_system, source_system, list(PERIODIC_COVERING_FAMILIES)),
        )
        return cur.rowcount or 0


def verify_reconciliation_invariants(
    conn: psycopg.Connection[Any],
    *,
    source_system: str | None = None,
) -> ReconciliationAuditSummary:
    """
    Audit ALL published, non-rolled-back report_versions (active and superseded/backfilled)
    for reconciliation status and our_bug = 0 invariant.
    """
    params: tuple[Any, ...] = ()
    where_clause = """
      WHERE rw.status = 'published'
        AND NOT rv.is_rolled_back
    """
    if source_system:
        where_clause += " AND rv.source_system = %s"
        params = (source_system,)

    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT
              rv.reconciliation_status,
              COALESCE(rv.reconciliation_gap_class, 'none_null') AS gap_class,
              count(*)::BIGINT AS cnt,
              count(*) FILTER (WHERE rv.superseded_at IS NULL)::BIGINT AS active_cnt
            FROM report_versions rv
            INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
            {where_clause}
            GROUP BY rv.reconciliation_status, COALESCE(rv.reconciliation_gap_class, 'none_null');
            """,
            params,
        )
        rows = cur.fetchall()

        by_status: dict[str, int] = {}
        by_gap_class: dict[str, int] = {}
        total_published = 0
        total_active = 0
        for row in rows:
            cnt = int(row["cnt"])
            active_cnt = int(row["active_cnt"])
            total_published += cnt
            total_active += active_cnt
            st = row["reconciliation_status"]
            gc = row["gap_class"]
            by_status[st] = by_status.get(st, 0) + cnt
            by_gap_class[gc] = by_gap_class.get(gc, 0) + cnt

        cur.execute(
            f"""
            SELECT rv.version_id
            FROM report_versions rv
            INNER JOIN release_watermarks rw ON rw.release_id = rv.release_id
            {where_clause}
              AND rv.reconciliation_gap_class = 'our_bug'
            ORDER BY rv.version_id
            LIMIT 100;
            """,
            params,
        )
        bug_ids = [row["version_id"] for row in cur.fetchall()]

    return ReconciliationAuditSummary(
        source_system=source_system,
        total_active_versions=total_active,
        total_published_versions=total_published,
        by_status=by_status,
        by_gap_class=by_gap_class,
        our_bug_count=by_gap_class.get("our_bug", 0),
        our_bug_version_ids=bug_ids,
    )

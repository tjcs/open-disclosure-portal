import Link from "next/link";
import { getPortalStatus } from "@/lib/db";
import { StatusBar } from "@/components/StatusBar";

export const dynamic = "force-dynamic";

export default async function DisclosureAboutPage() {
  const { statuses, quarantines } = await getPortalStatus();

  return (
    <div>
      <h1>Operator, Funding &amp; Conflict-of-Interest Disclosure</h1>

      <StatusBar statuses={statuses} quarantines={quarantines} />

      <section className="card" aria-label="Operator and governance">
        <h2>Operator &amp; Public Interest Mission</h2>
        <p>
          <strong>Open Disclosure Portal (v3.0 Reference MVP)</strong> is an
          open-source civic reference portal and newsroom filing tracker
          designed to present official campaign finance filings clearly,
          neutrally, and reproducibly while preserving original agency provenance.
        </p>
        <ul>
          <li>
            <strong>Operator Status:</strong> Civic Engineering Reference Pilot
            (prepared for partner newsroom desks and state disclosure agency
            evaluation).
          </li>
          <li>
            <strong>Funding Horizon:</strong> Built and operated as a
            time-bounded public-interest pilot with transparent cost and
            maintenance disclosures prior to multi-year institutional adoption.
          </li>
          <li>
            <strong>Open-Source &amp; 60-Day Sunset Plan:</strong> All
            migration schemas, reconciliation rules, adapters, and portal code
            are released under an open-source license. If pilot hosting is
            wound down or transferred to a public agency or newsroom partner, a
            minimum <strong>60-day advance sunset notice</strong> will be posted
            on this page and in digest headers alongside reproducible database
            export instructions.
          </li>
        </ul>
      </section>

      <section className="card" aria-label="Conflict of interest and editorial neutrality">
        <h2>Conflict-of-Interest &amp; Editorial Neutrality Policy</h2>
        <ul>
          <li>
            <strong>No Editorializing or Rankings:</strong> This portal never
            ranks candidates, assigns partisan or integrity scores, or uses
            accusatory language. Every financial figure is labeled{" "}
            <em>&ldquo;as reported by the filer&rdquo;</em> with a direct link
            to the official agency record.
          </li>
          <li>
            <strong>Symmetric Treatment:</strong> All committees, PACs,
            independent expenditure committees, local party committees, and
            ballot question committees are processed through identical
            deterministic parsing and reconciliation rules.
          </li>
          <li>
            <strong>Conflict-of-Interest Clearance:</strong> Before commercial
            or institutional deployment, operator and legal counsel conflict
            clearances are recorded in the project decision sheet so no
            contributor or agency client receives preferential presentation or
            suppression.
          </li>
        </ul>
      </section>

      <section className="card" aria-label="Privacy and coverage exclusions">
        <h2>Privacy Allowlist &amp; Multi-State Coverage Exclusions</h2>
        <ul>
          <li>
            <strong>Zero Residential Street Addresses:</strong> Street-level
            residential addresses are excluded from search indexes, web pages,
            newsroom digests, and CSV exports (city, state, and ZIP only).
            Portal database access uses a least-privilege read-only role (
            <code>odp_portal_ro</code>) restricted to allowlisted SQL views.
          </li>
          <li>
            <strong>Notice Coverage Rule:</strong> Fast-tier notices (MA
            deposit/late notices; TX Special Session and Daily Pre-Election
            telegram notices; WA Form C-3 bank deposit notices; CA Form 497
            24-hour contribution notices; IL Schedule A-1/B-1 notices; GA
            Two-Day Reports; AR and CT supplemental notices; ID 48-hour Timed
            Contribution / First $500 / IE notices; ND 48-hour Form 204 notices)
            are linked to covering periodic filings via{" "}
            <code>covered_by_report_id</code> and are never merged into periodic
            totals using fuzzy row matching.
          </li>
          <li>
            <strong>Unresolved Amendment Lineage:</strong> When conflicting or
            unlinked filings overlap a reporting period, headline totals are
            withheld and automated reporter emails are suppressed until lineage
            is verified.
          </li>
          <li>
            <strong>Massachusetts OCPF Coverage Exclusions:</strong> Nightly
            bulk files exclude previously amended originals (recovered via OCPF
            API backfill). Federal FEC committees and local town-clerk filers
            outside OCPF depository jurisdiction are excluded.
          </li>
          <li>
            <strong>Texas Ethics Commission (TEC) Coverage Exclusions:</strong>{" "}
            Nightly <code>TEC_CF_CSV.zip</code> exports cover electronic TEC
            filers only (municipal/county/school-board filers and exempt
            paper-only reports are excluded). Special Session and Daily
            Pre-Election notice cover sheets omit summary totals; Schedule I
            non-political expenditures, F3 investments, loans, and{" "}
            <code>cand.csv</code> DCE beneficiary rows are excluded from
            political expenditure sums so totals are never double-counted.
          </li>
          <li>
            <strong>Washington PDC Coverage Exclusions:</strong> Mini-reporting
            committees (raising/spending &le; $7,000 under RCW 29B.25.020,
            formerly RCW 42.17A.205), out-of-state Form C-5 filers, and federal
            FEC committees are outside the C-3/C-4/C-6 datasets. Form C-4 cash
            receipts are itemized on separate Form C-3 deposit notices (linked
            via <code>covered_by_report_id</code>) and C-3 cash loans are merged
            from <code>d2ig-r3q4</code>. Because Socrata{" "}
            <code>kv7h-kjye</code> and <code>tijg-9zyp</code> remove line items
            once a report is amended and omit <code>D-PYMT</code> debt payments,
            superseded and discrepancy C-3/C-4 line items are restored from{" "}
            <code>my.pdc.wa.gov/public/service/reports/&#123;id&#125;/userdata</code>{" "}
            (&le; 1 req/s). Form C-6.3 targeted-entity rows are marked as
            subitems so expenditure totals are never double-counted.{" "}
            <em>
              PDC Condition of Release: lists of individuals may not be used for
              commercial purposes (RCW 42.56.070(9); AGO 1975 No. 15).
            </em>
          </li>
          <li>
            <strong>California SOS CAL-ACCESS Coverage Exclusions:</strong>{" "}
            Daily <code>dbwebexport.zip</code> exports cover state electronic
            filers crossing the $25,000 threshold (Cal. Gov. Code &sect; 84605);
            local municipal/county ethics systems and federal FEC committees are
            excluded. Form 460 Schedule D (candidate/measure support/oppose),
            Schedule G (subvendor payments), and <code>MEMO_CODE=&apos;X&apos;</code>{" "}
            entries are excluded from cover sums to prevent double counting while
            preserving Schedule D and Form 496 24-hour independent expenditures.
          </li>
          <li>
            <strong>New York NYSBOE Coverage Exclusions:</strong> Official NY
            State Open Data (<code>data.ny.gov</code> datasets{" "}
            <code>7x2g-h32p</code> &amp; <code>e9ss-239a</code>) publishes all
            itemized and unitemized (<code>r_itemized=&apos;N&apos;</code>)
            Schedules A&ndash;U without a separate cover-sheet totals file;
            period raised and spent totals are deterministically derived from
            Schedules A&ndash;U (excluding Schedule O LLC/subcontractor
            attributions, Schedule R candidate allocations, and I/J/K/N
            loan/liability balance schedules), and <code>cash_on_hand</code> is
            omitted rather than estimated. State PCFB public matching funds
            (Schedules S/T/U) are included; NYC Campaign Finance Board local
            filings and federal FEC committees are tracked separately.
          </li>
          <li>
            <strong>Colorado SOS TRACER Coverage Exclusions:</strong> Bulk
            TRACER zipped CSV exports (<code>ContributionData</code>,{" "}
            <code>ExpenditureData</code>, <code>LoanData</code>) publish
            without a separate cover-sheet summary file; period raised and spent
            totals are deterministically derived from active non-superseded
            transactions, loans are tracked separately from operating totals, and{" "}
            <code>cash_on_hand</code> is omitted rather than estimated.
            Superseded rows replaced via <code>AmendedRecordID</code> are
            excluded from active sums while preserving replacement versions.
            Federal FEC committees and local filers outside TRACER are excluded.
          </li>
          <li>
            <strong>Pennsylvania DOS Coverage Exclusions:</strong> Annual{" "}
            <code>2026.zip</code> exports cover filers reporting to the
            Pennsylvania Department of State (county-only filers and federal
            FEC committees are excluded). Because <code>filer_2026.txt</code>{" "}
            publishes Beginning Balance, Monetary Contributions, and In-Kind
            totals without cover-sheet Expense or Ending Balance fields, period
            spent is schedule-derived from <code>expense_2026.txt</code> and{" "}
            <code>cash_on_hand</code> is omitted; debts (
            <code>debt_2026.txt</code>) and in-kind/other-receipt schedules
            follow DSEB-502 separation rules. Note that Pennsylvania&apos;s
            interactive query site uses an Incapsula WAF while bulk data ZIPs are
            published directly on <code>pa.gov</code>.
          </li>
          <li>
            <strong>Illinois ISBE Coverage Exclusions:</strong> Daily IDIS TSV
            exports cover committees registered with the Illinois State Board of
            Elections (local-only committees outside ISBE and federal FEC
            committees are excluded). <code>D2Totals.txt</code> cover sheets
            track In-Kind receipts (<code>5A</code>) and Investments/Debts
            separately from <code>TotalReceipts</code> and{" "}
            <code>TotalExpend</code>; Schedule A-1 and B-1 notices link to
            covering quarterly D-2 filings via{" "}
            <code>covered_by_report_id</code>. Rows marked{" "}
            <code>RedactionRequested=True</code> have protected personal
            residential identifiers redacted prior to indexing or display.
          </li>
          <li>
            <strong>Georgia Ethics Commission (PeachFile) Coverage Exclusions:</strong>{" "}
            Tracks electronic filings published via the PeachFile public API and
            bulk CSV exports (<code>TCON</code>, <code>TEXP</code>,{" "}
            <code>TINVT</code>). Paper-filed reports (
            <code>isPaperFile=True</code>) are labeled as paper-keyed without
            itemized bulk lines, historical superseded versions omitted from
            latest-state bulk CSVs are preserved with version lineage, Two-Day
            and IE notices link via <code>covered_by_report_id</code>, and
            federal FEC committees are excluded.
          </li>
          <li>
            <strong>Arkansas SOS Coverage Exclusions:</strong> Tracks state,
            county, and local electronic filings published via the Arkansas
            Secretary of State Ethics Disclosures API and bulk CSV exports (
            <code>TCON</code>, <code>TEXP</code>). Paper-keyed reports,
            historical superseded versions omitted from latest-state bulk CSVs,
            supplemental notices (linked via <code>covered_by_report_id</code>),
            and federal FEC committees follow identical deterministic scope rules.
          </li>
          <li>
            <strong>New Mexico SOS CFIS Coverage Exclusions:</strong> Tracks
            2026 electronic filings published via{" "}
            <code>login.cfis.sos.state.nm.us</code> (<code>CON_2026.csv</code>{" "}
            and <code>EXP_2026.csv</code>) using schedule-derived period totals
            with loans separated and <code>cash_on_hand</code> omitted; federal
            FEC committees are excluded.{" "}
            <strong>Scheduled March 2027 ZiaFile Migration Notice:</strong>{" "}
            New Mexico SOS is scheduled to transition from legacy CFIS to{" "}
            <strong>ZiaFile</strong> in <strong>March 2027</strong>; strict
            fail-closed schema checks will quarantine ingestion cleanly if
            upstream endpoints or CSV headers change at cutover.
          </li>
          <li>
            <strong>Connecticut SEEC (eCRIS) Coverage Exclusions:</strong>{" "}
            Tracks 2026 electronic candidate/exploratory and party/PAC filings
            published via SEEC eCRIS bulk CSV exports (merged by{" "}
            <code>Committee ID</code> and <code>Report ID</code>) with
            schedule-derived operating totals, separate tracking of non-cash
            offsets, and supplemental/IE notice separation. Federal FEC
            committees and legacy paper-only municipal filings outside eCRIS are
            excluded.
          </li>
          <li>
            <strong>Idaho Secretary of State (Sunshine) Coverage Exclusions:</strong>{" "}
            Bulk <code>TCON</code>/<code>TEXP</code> exports publish
            transaction-level data without a separate cover-sheet summary;
            operating raised/spent totals are schedule-derived (excluding loans,
            forgiven loans, debts, debt/loan payments, returned transactions, and
            in-kind offsets, with <code>cash_on_hand</code> omitted).
            Multi-candidate Independent Expenditure allocation rows (
            <code>Amount Applied</code>) are modeled as <code>ie_direct</code>{" "}
            subitems (<code>TIE_SPLIT</code>) under parent IE rows (
            <code>ie_misc</code>/<code>TIE</code>) so spending is never
            double-counted. Amended filings with <code>hasChild=True</code>{" "}
            retain prior version nodes marked{" "}
            <code>superseded_lines_omitted_in_bulk_export</code>. Federal FEC
            committees are excluded.
          </li>
          <li>
            <strong>Indiana Election Division (IED) Coverage Exclusions:</strong>{" "}
            Bulk <code>ContributionData</code> and <code>ExpenditureData</code>{" "}
            ZIP exports cover statewide, legislative, judicial, regular party,
            legislative caucus, and statewide PAC filers without a separate
            cover-sheet table or report ID (county/municipal candidates file with
            county election boards; federal committees file with the FEC).
            Transactions are grouped into quarterly ledgers (
            <code>FileNumber</code>, year, Q1&ndash;Q4) where ledger-offset{" "}
            <code>Amended=&apos;1&apos;</code> negative reversals net cleanly
            within each period; loans, debts, debt/loan payments, returned
            contributions, and in-kind transactions are tracked separately outside
            cash operating totals, and <code>cash_on_hand</code> is omitted.
          </li>
          <li>
            <strong>Oregon SOS (ORESTAR) Coverage Exclusions:</strong> Tracks
            2026 continuous electronic transactions (ORS 260.057) from{" "}
            <code>secure.sos.state.or.us/orestar</code> via adaptive binary
            date-range <code>XcelCNESearch</code> exports deduplicated by{" "}
            <code>Tran Id</code> and grouped by <code>(Filer Id, Filed Date)</code>.
            Superseded revisions sharing an <code>Original Id</code> and
            deleted/expired transactions are excluded as{" "}
            <code>AMENDED_SUPERSEDED</code>; loans, accounts payable, agent
            subvendor rows, and balance adjustments sit outside operating totals;{" "}
            <code>cash_on_hand</code> is omitted rather than estimated.
            Independent expenditures are attributed via ORESTAR&apos;s official{" "}
            <code>cneSearchIndependentInd=I</code> index. Filers under the $3,500
            Certificate of Limited Activity exemption (ORS 260.112) and federal
            FEC committees are excluded.
          </li>
          <li>
            <strong>Hawaii Campaign Spending Commission (CSC) Coverage Exclusions:</strong>{" "}
            Tracks 2026 state and county candidate and noncandidate committee
            disclosures from official Socrata Open Data (
            <code>hicscdata.hawaii.gov</code> datasets <code>jexd-xbcg</code>,{" "}
            <code>3maa-4fgr</code>, <code>rajm-32md</code>, <code>riiu-7d4b</code>,{" "}
            <code>yf4f-x3r4</code>, <code>ue3d-efjr</code>) grouped by{" "}
            <code>(reg_no, election_period)</code>. Candidate loans and loan
            repayments are tracked separately from operating totals,{" "}
            <code>cash_on_hand</code> is omitted, and noncandidate independent
            expenditures (<code>independent_expenditure=&apos;Y&apos;</code>)
            carry explicit Support/Oppose attribution. $1,000 affidavit-exempt
            candidates (HRS &sect; 11-339) and federal FEC committees are
            excluded.
          </li>
          <li>
            <strong>North Dakota SOS CFRS Coverage Exclusions:</strong> Public
            CFRS APIs (<code>cfrs.sos.nd.gov/api/Public-Service</code>) and
            nightly S3 CSV exports publish itemized, lump-sum (&le; $200 / &le;
            $100), in-kind, reimbursement, and year-end categorical transactions
            without a structured cash-balance table; legislative, judicial,
            multi-candidate, and district committees are exempt from balance
            reporting under N.D.C.C. ch. 16.1-08.1, so{" "}
            <code>beginning_balance</code> and <code>cash_on_hand</code> are
            omitted. Campaign Financial Statements use cumulative YTD periods (ND
            CFRS re-attaches YTD transactions to the newest statement&apos;s
            barcode so each transaction is counted once), deleted amendment rows
            (<code>transactionStatus=&apos;D&apos;</code>) are excluded from
            operating totals and <code>v_targeted_ies</code>, 48-hour Form 204
            notices link via <code>covered_by_report_id</code>, and superseded
            historical versions recovered via{" "}
            <code>getOrgFiledReportAmendHistory</code> preserve amendment lineage.
            Federal FEC committees and local filers outside ND SOS CFRS are
            excluded.
          </li>
          <li>
            <strong>South Carolina State Ethics Commission Coverage Exclusions:</strong>{" "}
            Tracks 2026 state and local electronic Candidate Campaign Disclosure
            Reports published via the SC Ethics API (
            <code>ethicsfiling.sc.gov</code>) with full authoritative cover-sheet
            reconciliation and chronological amendment version histories (excluding
            unsubmitted in-progress draft amendments with blank{" "}
            <code>submittedDate</code>). Commercial and personal loans/repayments
            are tracked separately from operating raised and spent totals in{" "}
            <code>loans_cents</code> and <code>debts_cents</code>. Non-candidate
            committees (PACs, political parties, ballot measure committees, and
            independent expenditure committees) file on the separate legacy portal (
            <code>apps.sc.gov/PublicReporting/IndividualCommittee/Committee.aspx</code>
            ) and federal FEC committees are excluded.
          </li>
          <li>
            <strong>Virginia SBE (Access-Gated / Currently Paused):</strong>{" "}
            Virginia Department of Elections CSV endpoints (
            <code>apps.elections.virginia.gov</code>) are currently excluded
            because upstream Akamai edge filtering returns{" "}
            <code>HTTP 403 Access Denied</code> to polite, unauthenticated
            automated clients. Per portal policy, we never circumvent WAFs or
            access gates.
          </li>
          <li>
            <strong>West Virginia SOS (TLS Chain Misconfiguration / Currently Paused):</strong>{" "}
            West Virginia Secretary of State CFRS (<code>cfrs.wvsos.gov</code>)
            is currently paused because the upstream server omits its issuing
            Entrust intermediate CA certificate (failing strict TLS verification
            with <code>unable to get local issuer certificate</code>). Per
            security policy, we never disable TLS verification; Hawaii (
            <code>hi_csc</code>) is ingested in its place.
          </li>
        </ul>
        <p className="small" style={{ marginBottom: 0 }}>
          See the{" "}
          <Link href="/corrections">Public Corrections Log</Link> for our
          24-hour correction SLA and retraction procedures.
        </p>
      </section>
    </div>
  );
}

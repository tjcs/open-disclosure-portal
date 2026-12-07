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
            24-hour contribution notices) are linked to covering periodic filings
            via <code>covered_by_report_id</code> and are never merged into
            periodic totals using fuzzy row matching.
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
            committees (raising/spending &le; $7,000 under RCW 42.17A.205),
            out-of-state Form C-5 filers, and federal FEC committees are outside
            the C-3/C-4/C-6 datasets. Form C-4 cash receipts are itemized on
            separate Form C-3 deposit notices (linked via{" "}
            <code>covered_by_report_id</code>); Socrata omits Schedule B debt
            payment rows (<code>D-PYMT</code>) from <code>tijg-9zyp</code> and
            omits line items on superseded versions while preserving exact
            original cover totals. Form C-6.3 targeted-entity rows are marked as
            subitems so expenditure totals are never double-counted.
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

import type { Metadata } from "next";
import "./globals.css";
import { SiteShell } from "@/components/SiteShell";
import { getJurisdiction, SUPPORTED_SOURCES } from "@/lib/jurisdictions";

const JURISDICTIONS_LIST = SUPPORTED_SOURCES.map((src) => getJurisdiction(src));
const STATE_CODES = JURISDICTIONS_LIST.map((j) => j.stateCode).join(", ");
const AGENCY_LIST = JURISDICTIONS_LIST.map(
  (j) => `${j.stateName} ${j.agencyShort}`
).join(", ");

export const metadata: Metadata = {
  title: `Open Disclosure Portal v3.0 — Multi-State Public Reference (${STATE_CODES})`,
  description: `Neutral ${JURISDICTIONS_LIST.length}-state public campaign finance disclosure portal and newsroom filing tracker backed by official ${AGENCY_LIST} filings.`,
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>
        <SiteShell>{children}</SiteShell>
      </body>
    </html>
  );
}

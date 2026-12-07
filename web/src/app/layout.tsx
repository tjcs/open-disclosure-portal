import type { Metadata } from "next";
import "./globals.css";
import { SiteShell } from "@/components/SiteShell";

export const metadata: Metadata = {
  title: "Open Disclosure Portal v3.0 — Multi-State Public Reference (MA, TX, WA, CA)",
  description:
    "Neutral multi-state public campaign finance disclosure portal and newsroom filing tracker backed by official Massachusetts OCPF, Texas TEC, Washington PDC, and California SOS CAL-ACCESS filings.",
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

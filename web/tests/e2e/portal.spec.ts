import { expect, test, type Page } from "@playwright/test";
import { getJurisdiction, SUPPORTED_SOURCES } from "../../src/lib/jurisdictions";

async function assertWcagBaseline(page: Page) {
  // Skip-to-content link exists and points to #main-content
  const skipLink = page.locator('a.skip-link[href="#main-content"]');
  await expect(skipLink).toHaveCount(1);

  // Semantic landmarks
  await expect(page.locator("header")).toHaveCount(1);
  await expect(page.locator('nav[aria-label="Primary navigation"]')).toHaveCount(1);
  await expect(page.locator("main#main-content")).toHaveCount(1);
  await expect(page.locator("footer")).toHaveCount(1);

  // Single <h1> per page
  await expect(page.locator("h1")).toHaveCount(1);

  // Every visible table has a <caption> and <th scope="col">
  const tableCheck = await page.evaluate(() => {
    const tables = Array.from(document.querySelectorAll("table"));
    const issues: string[] = [];
    tables.forEach((t, idx) => {
      if (!t.querySelector("caption")) {
        issues.push(`Table #${idx} missing <caption>`);
      }
      const ths = Array.from(t.querySelectorAll("thead th"));
      if (ths.length === 0) {
        issues.push(`Table #${idx} missing <thead> <th>`);
      }
      for (const th of ths) {
        if (th.getAttribute("scope") !== "col") {
          issues.push(`Table #${idx} th "${th.textContent?.trim()}" missing scope="col"`);
        }
      }
    });
    return issues;
  });
  expect(tableCheck).toEqual([]);

  // No horizontal overflow at desktop viewport
  const overflowDesktop = await page.evaluate(() => {
    return document.documentElement.scrollWidth > window.innerWidth;
  });
  expect(overflowDesktop).toBe(false);
}

test.describe("Open Disclosure Portal — Strictly Headless E2E & WCAG 2.1 AA", () => {
  test("health endpoint reports database connectivity", async ({ request }) => {
    const res = await request.get("/api/health");
    expect(res.status()).toBe(200);
    const body = await res.json();
    expect(body.ok).toBe(true);
    expect(Array.isArray(body.statuses)).toBe(true);
  });

  test("home page renders StatusBar aggregate drawer, 25 jurisdiction chips, search, coverage exclusions, and live feed", async ({
    page,
  }) => {
    const res = await page.goto("/");
    expect(res?.status()).toBe(200);

    await assertWcagBaseline(page);

    await expect(page.locator('[role="status"]').first()).toBeVisible();
    await expect(page.getByText(/as reported by the filer/i).first()).toBeVisible();
    await expect(page.getByRole("heading", { name: /Live Filings Feed/i })).toBeVisible();

    // Verify JurisdictionTabs renders All (25) + all 25 state chips
    const nav = page.locator('nav[aria-label="Jurisdiction filter"]');
    await expect(
      nav.getByRole("link", { name: new RegExp(`All ${SUPPORTED_SOURCES.length} states`, "i") })
    ).toBeVisible();
    for (const src of SUPPORTED_SOURCES) {
      const j = getJurisdiction(src);
      await expect(
        nav.getByRole("link", { name: `${j.stateName} (${j.agencyShort})` })
      ).toBeVisible();
    }

    // Verify StatusBar aggregate summary + <details> toggle when >1 jurisdiction is live
    const statusDetails = page.locator("details.status-details");
    if ((await statusDetails.count()) > 0) {
      await expect(page.locator(".status-summary-row")).toContainText(
        /jurisdictions live/i
      );
      await expect(statusDetails).not.toHaveAttribute("open", "");
      await statusDetails.locator("summary").click();
      await expect(statusDetails).toHaveAttribute("open", "");
      await expect(
        statusDetails.locator(".status-details-list dl.status-metrics").first()
      ).toBeVisible();
      await statusDetails.locator("summary").click();
      await expect(statusDetails).not.toHaveAttribute("open", "");
    }

    // Check mobile viewport (375x812) has zero horizontal page overflow
    await page.setViewportSize({ width: 375, height: 812 });
    const overflowMobile = await page.evaluate(() => {
      return document.documentElement.scrollWidth > window.innerWidth;
    });
    expect(overflowMobile).toBe(false);
  });

  test("global search returns matching results and never exposes street addresses", async ({
    page,
    request,
  }) => {
    await page.goto("/");
    const firstCommitteeLink = page
      .locator('section[aria-label="Live filings feed"] tbody a[href^="/committees/"]')
      .first();

    let searchTerm = "Hanover";
    if ((await firstCommitteeLink.count()) > 0) {
      const text = (await firstCommitteeLink.innerText()).trim();
      if (text.length >= 3) {
        searchTerm = text.split(/\s+/)[0];
      }
    }

    const searchInput = page.getByLabel(/Search committees, candidates, filings/i);
    await searchInput.fill(searchTerm);
    await page.getByRole("button", { name: /Search Records/i }).click();
    await page.waitForLoadState("networkidle");

    await assertWcagBaseline(page);
    await expect(page.getByText(/Showing results for/i)).toBeVisible();

    const apiRes = await request.get(`/api/search?q=${encodeURIComponent(searchTerm)}`);
    expect(apiRes.status()).toBe(200);
    const payload = await apiRes.json();
    expect(JSON.stringify(payload)).not.toContain("raw_street_address");
  });

  test("committee profile shows cover-sheet-first summary, watchlist toggle, official agency link, and CSV export", async ({
    page,
    request,
  }) => {
    await page.goto("/");
    const committeeLink = page
      .locator('section[aria-label="Live filings feed"] tbody a[href^="/committees/"]')
      .first();

    if ((await committeeLink.count()) === 0) {
      test.skip(true, "No committees ingested yet in database");
      return;
    }

    const href = await committeeLink.getAttribute("href");
    expect(href).toBeTruthy();

    const res = await page.goto(href!);
    expect(res?.status()).toBe(200);
    await assertWcagBaseline(page);

    await expect(
      page.getByRole("heading", { name: /Cover-Sheet Summary/i })
    ).toBeVisible();
    await expect(
      page
        .locator(
          [
            'a[href*="ocpf.us"]',
            'a[href*="ethics.texas.gov"]',
            'a[href*="pdc.wa.gov"]',
            'a[href*="cal-access.sos.ca.gov"]',
            'a[href*="elections.ny.gov"]',
            'a[href*="data.ny.gov"]',
            'a[href*="tracer.sos.colorado.gov"]',
            'a[href*="pa.gov"]',
            'a[href*="campaignfinanceonline.pa.gov"]',
            'a[href*="elections.il.gov"]',
            'a[href*="peachfile.ethics.ga.gov"]',
            'a[href*="sos.arkansas.gov"]',
            'a[href*="sos.state.nm.us"]',
            'a[href*="seec.ct.gov"]',
            'a[href*="voteidaho.gov"]',
            'a[href*="campaignfinance.in.gov"]',
            'a[href*="sos.state.or.us"]',
            'a[href*="hicscdata.hawaii.gov"]',
            'a[href*="cfrs.sos.nd.gov"]',
            'a[href*="ethicsfiling.sc.gov"]',
            'a[href*="guardian.ok.gov"]',
            'a[href*="nadc-e.nebraska.gov"]',
            'a[href*="campaignfinance.wi.gov"]',
            'a[href*="iecdb.iowa.gov"]',
            'a[href*="data.iowa.gov"]',
            'a[href*="fcpa.alabamavotes.gov"]',
            'a[href*="ethics.la.gov"]',
            'a[href*="secure.kentucky.gov"]',
          ].join(", ")
        )
        .first()
    ).toBeVisible();

    // Watchlist button aria-pressed toggle round-trip
    const watchBtn = page.locator("button[aria-pressed]").first();
    const initialPressed = await watchBtn.getAttribute("aria-pressed");
    await watchBtn.click();
    await expect(watchBtn).toHaveAttribute(
      "aria-pressed",
      initialPressed === "true" ? "false" : "true"
    );
    // Toggle back so test leaves watchlist state clean
    await watchBtn.click();
    await expect(watchBtn).toHaveAttribute("aria-pressed", initialPressed!);

    // CSV export check
    const exportLink = page.getByRole("link", { name: /Export Allowlisted CSV/i });
    const exportHref = await exportLink.getAttribute("href");
    expect(exportHref).toBeTruthy();

    const csvRes = await request.get(exportHref!);
    expect(csvRes.status()).toBe(200);
    expect(csvRes.headers()["content-type"]).toContain("text/csv");
    const csvText = await csvRes.text();
    const headerLine = csvText.split(/\r?\n/)[0];
    expect(headerLine).toContain("city,state,zip_code");
    expect(headerLine).not.toContain("raw_street_address");
    expect(headerLine).not.toContain("street_address");

    // Point-in-time as_of parameter check
    const asOfRes = await page.goto(`${href}?as_of=2030-01-01T00:00:00Z`);
    expect(asOfRes?.status()).toBe(200);
    await expect(page.getByText(/Historical Point-in-Time View/i)).toBeVisible();
  });

  test("filing diff view renders authoritative cover-sheet delta and heuristic pairing labels", async ({
    page,
  }) => {
    await page.goto("/");
    const amendLink = page
      .locator('a[href^="/filings/"]:has-text("Amendment Diff")')
      .first();
    const anyDiffLink = page.locator('a[href^="/filings/"]').first();

    const targetLink =
      (await amendLink.count()) > 0 ? amendLink : anyDiffLink;

    if ((await targetLink.count()) === 0) {
      test.skip(true, "No filings ingested yet in database");
      return;
    }

    const href = await targetLink.getAttribute("href");
    const res = await page.goto(href!);
    expect(res?.status()).toBe(200);
    await assertWcagBaseline(page);

    await expect(
      page.getByRole("heading", { name: /Authoritative Cover-Sheet Summary/i })
    ).toBeVisible();

    const heuristicHeading = page.getByRole("heading", {
      name: /Likely-Revised Line Items/i,
    });
    if ((await heuristicHeading.count()) > 0) {
      await expect(
        page.getByText(/Heuristic Pairing \(row IDs regenerated on full-replacement amendment\)/i).first()
      ).toBeVisible();
    }
  });

  test("watchlist, digests, disclosure, and corrections routes render cleanly", async ({
    page,
  }) => {
    const routes = [
      { path: "/watchlist", heading: /Newsroom Watchlist & Filing Trackers/i },
      { path: "/digests", heading: /Newsroom Filing Digests/i },
      {
        path: "/about/disclosure",
        heading: /Operator, Funding & Conflict-of-Interest Disclosure/i,
      },
      {
        path: "/corrections",
        heading: /Public Corrections Log & Retraction Policy/i,
      },
    ];

    for (const r of routes) {
      const res = await page.goto(r.path);
      expect(res?.status()).toBe(200);
      await assertWcagBaseline(page);
      await expect(page.getByRole("heading", { name: r.heading })).toBeVisible();
    }

    // If digests exist, verify HTML <-> Plain-Text toggle
    await page.goto("/digests");
    const plainBtn = page
      .getByRole("button", { name: /Plain-Text Preview/i })
      .first();
    if ((await plainBtn.count()) > 0) {
      await plainBtn.click();
      await expect(plainBtn).toHaveAttribute("aria-pressed", "true");
    }
  });

  test("multi-state jurisdiction filter tabs work across all 25 supported states", async ({
    page,
    request,
  }) => {
    expect(SUPPORTED_SOURCES.length).toBe(25);
    for (const src of SUPPORTED_SOURCES) {
      await page.setViewportSize({ width: 1280, height: 800 });
      const res = await page.goto(`/?source=${src}`);
      expect(res?.status()).toBe(200);
      await assertWcagBaseline(page);

      await page.setViewportSize({ width: 375, height: 812 });
      const overflowMobile = await page.evaluate(() => {
        return document.documentElement.scrollWidth > window.innerWidth;
      });
      expect(overflowMobile).toBe(false);

      const apiRes = await request.get(`/api/search?q=committee&source=${src}`);
      expect(apiRes.status()).toBe(200);
      const body = await apiRes.json();
      expect(body.source).toBe(src);
      expect(JSON.stringify(body)).not.toContain("raw_street_address");
    }
  });
});

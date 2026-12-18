import test from "node:test";
import assert from "node:assert/strict";
import { chromium } from "playwright";

const baseUrl = process.env.DASHBOARD_URL || "http://127.0.0.1:8765/";
const day = (offset) => new Date(Date.now() + offset * 86_400_000).toISOString().slice(0, 10);
const fixture = {
  generated_at: `${day(0)}T06:00:00+00:00`,
  sources: [
    { source: "ted", label: "TED · EU", status: "ok", count: 3, message: null },
    { source: "find_tender", label: "Find a Tender · UK", status: "error", count: 0, message: "HTTP 429" },
    { source: "sam_gov", label: "SAM.gov · US", status: "skipped", count: 0, message: "SAM_GOV_API_KEY is not set" },
  ],
  items: [
    { id: "later", source: "ted", source_label: "TED · EU", title: "EFB licences", buyer: "Polish Air Force", country: "POL", region: "Europe", published: day(-3), deadline: day(20), status: "open", focus: "efb", value: { amount: 343389, currency: "EUR" }, matched_terms: ["EFB"], competitors: [], url: "https://ted.europa.eu/en/notice/-/detail/1-2026" },
    { id: "soon", source: "find_tender", source_label: "Find a Tender · UK", title: "Flight planning system <img src=x onerror=alert(1)>", buyer: "Civil Aviation Authority", country: "GBR", region: "Europe", published: day(-10), deadline: day(5), status: "open", focus: "planning", value: null, matched_terms: ["Flight planning"], competitors: ["Jeppesen"], url: "javascript:alert(1)" },
    { id: "eff", source: "ted", source_label: "TED · EU", title: "Electronic flight folder for regional fleet", buyer: "State airline", country: "ROU", region: "Europe", published: day(-2), deadline: day(40), status: "open", focus: "eff", value: null, matched_terms: ["Electronic flight folder"], competitors: [], url: "https://ted.europa.eu/en/notice/-/detail/2-2026" },
    { id: "award", source: "canadabuys", source_label: "CanadaBuys · Canada", title: "Aeronautical charts subscription", buyer: "DND", country: "CAN", region: "North America", published: day(-40), deadline: null, status: "awarded", focus: "adjacent", value: null, matched_terms: ["Aeronautical charts"], competitors: ["ForeFlight"], url: "https://canadabuys.canada.ca/x" },
  ],
};

test("RFP radar lists open notices by deadline, filters safely and stays responsive", async () => {
  const browser = await chromium.launch({ headless: true, executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH });
  try {
    for (const width of [1440, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 900 } });
      const errors = [];
      const dialogs = [];
      page.on("pageerror", (error) => errors.push(error.message));
      page.on("dialog", (dialog) => { dialogs.push(dialog.message()); dialog.dismiss(); });
      await page.route("**/data/rfps.json", (route) => route.fulfill({ json: fixture }));
      await page.goto(new URL("rfps.html", baseUrl).href);
      const rows = page.locator("#rfpRows .rfp-row");
      await rows.first().waitFor();
      assert.deepEqual(await rows.locator(".rfp-title").allTextContents(), ["Electronic flight folder for regional fleet", "Flight planning system <img src=x onerror=alert(1)>", "EFB licences", "Aeronautical charts subscription"]);
      assert.deepEqual(await rows.locator(".rfp-focus").allTextContents(), ["EFF", "Flight planning", "EFB", "Adjacent"]);
      const planning = rows.nth(1);
      const efb = rows.nth(2);
      assert.equal(await planning.locator("a").count(), 0);
      assert.equal(await efb.locator("a").getAttribute("rel"), "noopener noreferrer");
      assert.match(await planning.locator(".rfp-deadline").textContent(), /In 5 days/);
      assert.equal(await planning.locator(".rfp-deadline.is-urgent").count(), 1);
      assert.match(await efb.locator(".rfp-value").textContent(), /€343\.4k/i);
      await page.waitForFunction(() => document.querySelector("#rfpMetric0")?.textContent === "3");
      assert.deepEqual(await page.locator(".metric .value").allTextContents(), ["3", "2", "1", "1", "1"]);
      assert.match(await page.locator("#rfpSources").textContent(), /TED · EU · 3.*Find a Tender · UK · unavailable.*SAM\.gov · US · not configured/);
      await page.locator("[data-metric-focus=eff]").click();
      assert.deepEqual(await rows.locator(".rfp-title").allTextContents(), ["Electronic flight folder for regional fleet"]);
      await page.selectOption("#rfpFocus", "planning");
      assert.deepEqual(await rows.locator(".rfp-title").allTextContents(), ["Flight planning system <img src=x onerror=alert(1)>"]);
      await page.selectOption("#rfpFocus", "all");
      await page.locator("#rfpCompetitorOnly").check();
      assert.equal(await rows.count(), 2);
      await page.locator("#rfpCompetitorOnly").uncheck();
      await page.locator("[data-metric-status=awarded]").click();
      assert.deepEqual(await rows.locator(".rfp-title").allTextContents(), ["Aeronautical charts subscription"]);
      await page.selectOption("#rfpStatus", "all");
      await page.selectOption("#rfpRegion", "North America");
      assert.equal(await rows.count(), 1);
      await page.selectOption("#rfpRegion", "all");
      await page.fill("#rfpSearch", "civil aviation");
      assert.equal(await rows.count(), 1);
      await page.fill("#rfpSearch", "nothing matches");
      assert.match(await page.locator(".rfp-empty").textContent(), /No notices match/);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
      assert.deepEqual(dialogs, []);
      assert.deepEqual(errors, []);
      await page.close();
    }
    const empty = await browser.newPage();
    await empty.route("**/data/rfps.json", (route) => route.fulfill({ status: 404, body: "" }));
    await empty.goto(new URL("rfps.html", baseUrl).href);
    await empty.locator(".rfp-empty").waitFor();
    assert.match(await empty.locator(".rfp-empty").textContent(), /No procurement notices captured yet/);
    await empty.close();
  } finally {
    await browser.close();
  }
});

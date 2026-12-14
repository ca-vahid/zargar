// Offline Scout UI contract. All API data is synthetic. No engine or browser profile is used.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, devices } from "playwright";
import { checkLab } from "./scout-lab-check.mjs";

const root = fileURLToPath(new URL("../", import.meta.url));
const dist = path.join(root, "dist");
const out = path.join(root, ".mobile-shots", "scout-states");
fs.mkdirSync(out, { recursive: true });
const base = "https://scout.invalid";
const names = [
  ["desktop", { viewport: { width: 1440, height: 1050 } }],
  ["phone", devices["iPhone 14"]],
  ["compact", devices["iPhone SE"]],
  ["tablet", devices["iPad Mini"]],
];
const registry = [
  { id: "tip", label: "Tips", page: "inbox" },
  { id: "flow", label: "Flow", page: "flow", retired: true },
  { id: "scout", label: "Scout", page: "scout" },
];
const fake = (state) => {
  const cleared = state === "cleared";
  const lane = {
    lane: "paper", open: 0, pending: 1, closed: 8, skipped: 14, realizedNet: 34.25,
    totalNet: cleared ? 34.25 : null, openNet: cleared ? 0 : null, openTrades: [], closedTrades: [],
    unresolved: cleared ? 0 : 2,
    unresolvedTrades: cleared ? [] : [
      { ticker: "ALFA", entryDate: "2026-11-12", qty: 2, reason: "released", brokerQty: 2,
        observedStops: [{ price: 42.15, remaining: 2, status: "PreSubmitted", tif: "GTC", localStatus: "CANCELLED" }] },
      { ticker: "BRVO", entryDate: "2026-11-18", qty: 1, reason: "released", brokerQty: 0, observedStops: [] },
    ],
    brokerResults: {
      matched: 8, closedNet: 34.18, commissions: 16.07, wins: 5, closedDrawdown: 22.97,
      lastFill: "2026-12-09T15:45:00Z", firstSession: "2026-10-29", sessions: 21,
      sources: { agent_screen: { plans: 15, filled: 7 }, agent_claude: { plans: 10, filled: 3 } },
      skipCounts: { capacity: 9, window: 3, spread: 2 },
    },
  };
  const sim = { closed: 16, netPnl: 78.21, meanR: 0.15, hitRate: 0.5625, meanExcessVsSpy: 0.016, open: 2, pending: 0 };
  const agent = {
    enabled: true, paired: true, alertsEnabled: false, paperMode: "on",
    lastPaperSync: "2026-12-11T21:12:00Z", schedule: [], lanes: [], lessons: [], limitEnd: "15:30",
    runs: [{ id: "example", lane: "claude", day: "2026-12-11", status: "no_trade", proposals: [], costUsd: 0.14, toolCalls: 3 }],
    paper: { lane, routeWarning: null },
    scorecard: { sampleStart: "2026-10-29", lanes: { agent_claude: sim,
      agent_screen: { ...sim, closed: 34, netPnl: -48.11, meanR: -0.11, meanExcessVsSpy: -0.005, hitRate: 0.41 } },
      vsScreen: {}, gptVsRandom: {}, gate: { verdict: "no proven edge yet", agentVsRandom: {}, checks: [] } },
  };
  if (state === "old") { delete agent.paper; delete agent.paperMode; }
  return agent;
};

const browser = await chromium.launch(process.env.MOBILE_AUDIT_CHANNEL ? { channel: process.env.MOBILE_AUDIT_CHANNEL } : {});
try {
  for (const [name, device] of names) {
    const ctx = await browser.newContext({ ...device, serviceWorkers: "block", timezoneId: "America/New_York" });
    const writes = [], errors = [];
    let state = "review";
    await ctx.addInitScript(() => sessionStorage.setItem("zargar_splashed", "1"));
    await ctx.routeWebSocket("**/*", () => {});
    await ctx.route("**/*", async (route) => {
      const request = route.request();
      const { origin, pathname } = new URL(request.url());
      if (origin !== base) return route.abort();
      if (request.method() !== "GET") {
        writes.push(pathname);
        return route.fulfill({ status: 403, json: { detail: "No writes in a fixture" } });
      }
      if (pathname.startsWith("/api/")) {
        if (pathname === "/api/scout/agent" && state === "unavailable") {
          return route.fulfill({ status: 503, json: { detail: "Temporary test outage" } });
        }
        const fixtures = {
          "/api/auth/config": { required: false, providers: [] },
          "/api/auth/me": { user: { name: "Example", provider: "google" } },
          "/api/scout/agent": fake(state), "/api/techniques": registry,
          "/api/tip/intake/liveness": state === "late" ?
            { ok: true, state: "delayed", warnings: ["A delivery was 20 minutes late"], reasons: [], gateway: {} } :
            { ok: false, state: "stalled", warnings: [],
            reasons: ["Delivery backlog detected"], gateway: { ledger: { pending: 2 }, frameAgeS: 12 } },
        };
        return route.fulfill({ json: fixtures[pathname] ?? [] });
      }
      if (pathname.startsWith("/art/") || pathname.startsWith("/assets/")) {
        return route.fulfill({ path: path.join(dist, pathname) });
      }
      if (request.resourceType() === "document") return route.fulfill({ path: path.join(dist, "index.html") });
      return route.abort();
    });
    const page = await ctx.newPage();
    page.setDefaultTimeout(6000);
    page.on("pageerror", (error) => errors.push(String(error)));
    const expectText = (pattern) => page.getByText(pattern).first().waitFor({ state: "visible" });
    const refresh = () => page.getByRole("button", { name: "Refresh", exact: true }).first().click();
    const screenshot = async (suffix) => {
      await page.evaluate(() => Promise.all(document.getAnimations().filter(a => a.effect?.getTiming().iterations === 1).map(a => a.finished.catch(() => {}))));
      const dim = await page.evaluate(() => [innerWidth, document.documentElement.scrollWidth]);
      assert.ok(dim[1] <= dim[0] + 1, name + " horizontal overflow");
      await page.screenshot({ path: path.join(out, name + "-" + suffix + ".png") });
    };
    await page.goto(base + "/techniques/scout/agent");
    await expectText(/New paper entries blocked/);
    await expectText(/Matching order in Zargar · CANCELLED/);
    await expectText(/No shares reported/);
    await expectText(/Total unavailable/);
    assert.equal(await page.getByText("Authorize real money").count(), 0);
    if (name === "desktop") {
      const labels = await page.locator("aside .nav-sub").allTextContents();
      assert.deepEqual(labels.map(s => s.trim()), ["Scout", "Tips"]);
    }
    if (name === "phone" || name === "compact") await page.locator("nav.tabbar").getByText("Scout",{exact:true}).waitFor();
    await screenshot("review");
    await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; });
    await screenshot("dark");
    await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });
    state = "cleared";
    await refresh();
    await expectText(/Estimated total/);
    assert.equal(await page.getByText(/New paper entries blocked/).count(), 0);
    await screenshot("cleared");
    if (name === "desktop") {
      const view = page.locator("select.mode-select");
      await view.selectOption("live");
      await page.reload();
      await expectText(/Estimated total/);
      assert.equal(await view.inputValue(), "live");
      await page.getByText("Review one live authorization").click();
      assert.ok(await page.getByText("Authorize real money", { exact: true }).isDisabled());
      await view.selectOption("practice");
      await page.reload();
      await expectText(/Estimated total/);
      assert.equal(await view.inputValue(), "practice");
      assert.equal(await page.getByText("Authorize real money").count(), 0);
    }
    state = "old";
    await refresh();
    await expectText(/Paper status unavailable/);
    state = "unavailable";
    await refresh();
    await expectText(/Temporary test outage/);
    await checkLab({ page, base, screenshot });
    await page.goto(base + "/techniques/tips");
    await expectText("Stalled");
    await expectText(/Delivery backlog detected/);
    await screenshot("tips");
    state = "late";
    await page.reload();
    await expectText("Delayed");
    await expectText("A delivery was 20 minutes late");
    assert.equal(await page.getByText("Connected", { exact: true }).count(), 0);
    state = "unavailable";
    await page.goto(base + "/flow/brief");
    await page.getByRole("region", { name: "Archived technique" }).waitFor();
    await expectText("No recent records.");
    await page.reload();
    await expectText("No recent records.");
    assert.equal(await page.locator(".flow-page, .team2-page, .tq-page, .cartel-page").count(), 0);
    await page.getByRole("button", { name: "Open Tips", exact: true }).click();
    await expectText("Stalled");
    await ctx.route(base + "/api/techniques", route => route.fulfill({ status: 503, json: {} }));
    await page.goto(base + "/technique");
    await expectText(/EM Options · Archive/);
    await page.reload();
    await expectText(/EM Options · Archive/);
    assert.equal(await page.locator(".tq-page").count(), 0);
    assert.equal(await page.locator("aside .nav-sub").getByText("EM", {exact: true}).count(), 0);
    await page.goto(base + "/journal");
    await page.getByText(/Retired techniques · Recent records/).click();
    await expectText("No archived techniques.");
    assert.deepEqual(errors, []);
    assert.deepEqual(writes, []);
    console.log(name + ": paper evidence, lab replay and comparisons, themes, recovery, compatibility, archived links, API failure and Discord health passed");
    await ctx.close();
  }
} finally {
  await browser.close();
}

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
      skipCounts: { capacity: 8, gateway: 1, window: 3, spread: 2 },
    },
  };
  const sim = { closed: 16, netPnl: 78.21, meanR: 0.15, hitRate: 0.5625, meanExcessVsSpy: 0.016, open: 2, pending: 0 };
  const agent = {
    enabled: true, paired: true, alertsEnabled: false, paperMode: "on",
    lastPaperSync: "2026-12-11T21:12:00Z", schedule: [], lanes: [], lessons: [], limitEnd: "15:30",
    runs: [{ id: "example", lane: "claude", day: "2026-12-11", status: "no_trade", proposals: [], costUsd: 0.14, toolCalls: 3 }],
    paper: { lane, routeWarning: null },
    protection: state === "cleared" ? {issue: null, observedAt: "2026-12-11T21:12:00Z",
      positions: [{ticker:"ALFA",manager:"released",brokerQty:4,verified:true,mark:75,brokerStop:45,
        targets:[60,70],aboveTargets:2,sessions:22,horizon:10,due:true,review:"Broker stop only. Review overdue exit",distanceUsd:120}]} : null,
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
    let syncSocket;
    const sendSystem = d => syncSocket.send(JSON.stringify({ t: "system", d }));
    const gatewayUpdate = stamp => sendSystem({ kind: "broker", broker: {
      feed: "Fixture", feedConnected: true, snaptradeConnected: true, ibkrConnected: true,
      ibkr: { syncedAt: new Date().toISOString(), portfolioId: "primary", cashByCurrency: {} },
      paperGateway: { configured: true, connected: true, syncedAt: stamp },
    } });
    const brokerUpdate = disabled => sendSystem({ kind: "brokerage", enabled: true,
      lastSyncAt: new Date().toISOString(), providers: [
        { connectionId: "example", broker: "Example Brokerage", type: "read", disabled,
          accounts: [{ id: "sample", portfolioId: "one", name: "Example Savings", number: "",
            currency: "USD", cash: 50, equity: 50, positions: [], stale: disabled,
            syncedAt: disabled ? null : new Date().toISOString() }] },
      ] });
    await ctx.routeWebSocket("**/*", ws => {
      if (state !== "research-settings" && state !== "broker-status") return;
      syncSocket = ws;
      gatewayUpdate(new Date(Date.now() - 180_000).toISOString());
      brokerUpdate(true);
      if (state !== "research-settings") return;
      // The app receives these settings from its socket.
      for (const [suffix, value] of [["paper_selection", "independent"], ["discovery_enabled", true]]) {
        ws.send(JSON.stringify({ t: "system", d: { kind: "setting", key: "techniques.scout." + suffix, value } }));
      }
      for (const [suffix, value] of [["at", "08:15"], ["budget_usd_day", 2], ["enabled", false]]) {
        ws.send(JSON.stringify({ t: "system", d: { kind: "setting", key: "techniques.scout.independent_research_" + suffix, value } }));
      }
    });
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
          "/api/desk/morning": null,
          "/api/auth/config": { required: false, providers: [] },
          "/api/auth/me": { user: { name: "Example", provider: "google" } },
          "/api/scout/agent": fake(state), "/api/techniques": registry,
          "/api/tip/intake/liveness": state === "refused" ?
            {ok:false,state:"stalled",warnings:[],reasons:["Discord rejected the session."],gateway:{state:"auth-failed"}} :
            state === "late" ?
            { ok: true, state: "delayed", warnings: ["A delivery was 20 minutes late"], reasons: [], gateway: {} } :
            { ok: false, state: "stalled", warnings: [],
            reasons: ["Delivery backlog detected"], gateway: { ledger: { pending: 2 }, frameAgeS: 12 } },
        };
        return route.fulfill({ json: Object.hasOwn(fixtures, pathname) ? fixtures[pathname] : [] });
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
    const protection = page.getByRole("region", {name:"Paper exit protection"});
    await protection.getByText("Stop verified").waitFor();
    await protection.getByText(/Review overdue exit/).waitFor();
    await protection.evaluate(node=>node.scrollIntoView({block:"center"}));
    await screenshot("paper-exit-protection");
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
    state = "research-settings";
    await page.goto(base + "/settings");
    const independent = page.getByRole("region", { name: "Independent research" });
    await independent.getByText(/Review the paper shortlist with Claude and GPT/).waitFor();
    assert.equal(await independent.getByRole("switch", {name: "Daily independent research"}).getAttribute("aria-checked"), "false");
    assert.equal(await independent.getByRole("spinbutton").inputValue(), "2");
    assert.equal(await independent.getByRole("switch", {name: "Independent stock discovery"}).getAttribute("aria-checked"), "true");
    assert.equal(await page.getByRole("combobox", { name: "Paper candidate list" }).inputValue(), "independent");
    await independent.scrollIntoViewIfNeeded();
    await screenshot("research-settings");

    const panel = page.locator(".settings-grid .panel").filter({hasText: "Data & connections"}).first();
    if (await panel.evaluate(el => el.classList.contains("panel--folded"))) {
      await panel.locator(".panel-head").first().click();
    }
    const gatewayRow = kind => panel.locator(".setting-row").filter({hasText: "IBKR " + kind + " Gateway"});
    await gatewayRow("live").getByText("synced", {exact: true}).waitFor();
    await gatewayRow("paper").getByText("stale", {exact: true}).waitFor();
    await panel.getByText("partial", {exact: true}).waitFor();
    await gatewayRow("paper").scrollIntoViewIfNeeded();
    await screenshot("gateway-status");
    gatewayUpdate(null);
    await gatewayRow("paper").getByText("awaiting sync", {exact: true}).waitFor();
    gatewayUpdate(new Date().toISOString());
    await gatewayRow("paper").getByText("synced", {exact: true}).waitFor();

    state = "broker-status";
    await page.evaluate(() => localStorage.setItem("zargar_workspace_view", "live"));
    await page.goto(base + "/portfolios");
    const sampleProvider = page.locator("#provider-example");
    await sampleProvider.getByText("Saved data", {exact:true}).waitFor();
    assert.doesNotMatch(await sampleProvider.innerText(), /synced \d/i);
    await expectText("No verified holdings available");
    await screenshot("saved-holdings");
    brokerUpdate(false);
    await sampleProvider.getByText("read-only", {exact:true}).waitFor();
    assert.equal(await sampleProvider.getByText("Saved data", {exact:true}).count(), 0);
    await page.goto(base + "/dashboard");
    await expectText("Saved balances · Example Brokerage");
    brokerUpdate(false);
    await page.getByText("Saved balances · Example Brokerage").waitFor({state: "detached"});
    await page.evaluate(() => localStorage.setItem("zargar_workspace_view", "practice"));
    state = "unavailable";
    await page.goto(base + "/techniques/tips");
    await expectText("Stalled");
    await expectText(/Delivery backlog detected/);
    await screenshot("tips");
    state = "refused";
    await page.reload();
    await expectText("Login refused");
    await screenshot("refused");
    await page.getByRole("button",{name:"Open Manual tip"}).click();
    await page.getByRole("tab",{name:"Manual tip",selected:true}).waitFor();
    state = "late";
    await page.goto(base + "/techniques/tips");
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

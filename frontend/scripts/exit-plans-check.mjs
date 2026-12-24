// Offline smoke test of the production bundle. All data stays inside Playwright.
import { chromium, devices } from "playwright";
import assert from "node:assert/strict";
import path from "node:path";
import fs from "node:fs";
import { fileURLToPath } from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const out = path.join(root, ".mobile-shots", "exits");
fs.mkdirSync(out, { recursive: true });
const base = "https://exits.invalid";
const browser = await chromium.launch(
  process.env.MOBILE_AUDIT_CHANNEL ? { channel: process.env.MOBILE_AUDIT_CHANNEL } : {},
);
try {
  for (const [name, device] of [
    ["offline", devices["iPhone 14"]],
    ["convert", { viewport: { width: 1440, height: 1000 } }],
    ["landscape", { ...devices["iPhone 14"], viewport: { width: 844, height: 390 } }],
    ["compact", devices["iPhone SE"]],
    ["phone", devices["iPhone 14"]],
    ["desktop", { viewport: { width: 1440, height: 1000 } }],
  ]) {
    const ctx = await browser.newContext({
      ...device,
      locale: "en-US",
      timezoneId: "America/Whitehorse",
      serviceWorkers: "block",
    });
    const writes = [],
      errors = [];
    const snapshot = {
      settings: { "trading.mode": "practice" },
      halt: { engaged: false, reason: "", ts: 0, books: {} },
      broker: { feedConnected: true, mode: "practice", feed: "sim" },
      watchlists: [],
      proposals: [],
      openOrders: [],
      positions: [
        {
          portfolioId: "sim",
          symbol: "AAPL",
          secType: "STK",
          qty: 100,
          avgCost: 145,
          last: 150.71,
          marketValue: 15071,
          unrealizedPnl: 571,
          realizedPnl: 0,
        },
      ],
      portfolios: [
        { id: "sim", name: "Simulator", kind: "sim", cash: 2000, equity: 17071, startingCash: 16500 },
      ],
      quotes: {
        AAPL: {
          symbol: "AAPL",
          bid: 150.71,
          ask: 150.72,
          last: 150.71,
          ts: Date.now(),
          prevClose: 150,
          volume: 30000,
        },
      },
    };
    let plan, previous;
    if (name === "offline")
      plan = {
        id: "plan",
        symbol: "AAPL",
        portfolioId: "sim",
        status: "active",
        version: 1,
        coverage: "Not protected",
        message: "Waiting for a fresh bid and ask.",
        remaining: 100,
        sold: 0,
        cost: 145,
        protection: { kind: "floor", price: 148 },
        floor: 148,
        targets: [],
        ends: "today",
        timedExit: null,
      };
    await ctx.routeWebSocket("**/*", (ws) => ws.send(JSON.stringify({ t: "snapshot", d: snapshot })));
    await ctx.route("**/*", async (route) => {
      const req = route.request(),
        { origin, pathname: p } = new URL(req.url());
      if (origin !== base) return route.abort();
      const respond = (json) => route.fulfill({ json });
      if (p.startsWith("/api/exit-plans")) {
        if (req.method() === "GET") return respond(plan ? [plan] : []);
        const b = req.postDataJSON();
        if (p.endsWith("/preview")) {
          const instant = b.targets?.[0]?.price === "150.71";
          return respond({
            ...b,
            bid: name === "landscape" ? null : 150.71,
            summary: "Two targets and a floor.",
            managedBy: [],
            standing: [],
            profitAtFloor: b.protection?.kind === "none" ? null : 300,
            profitAtTargets: 1200,
            immediateQty: instant ? 50 : 0,
            effectiveTime: b.timedExit ? "15:56" : null,
          });
        }
        writes.push({ p, b });
        const common = {
          remaining: 100,
          coverage: "PC only",
          cost: 145,
          sold: 0,
          id: "example",
          status: "active",
          message: "",
          version: 1,
        };
        if (!plan)
          plan = {
            ...common,
            ...b,
            targets: b.targets.map((r) => ({ qty: 50, price: +r.price, status: "pending", filledQty: 0 })),
          };
        else {
          const state = p.split("/").at(-1);
          const next = { pause: "paused", resume: "active", stop: "stopped" }[state] ?? plan.status;
          const copy = state === "undo" ? previous : plan;
          previous = plan;
          plan = {
            ...copy,
            ...b,
            version: plan.version + 1,
            status: state === "undo" ? copy.status : next,
            undoUntil: new Date(Date.now() + 10000).toISOString(),
          };
        }
        return respond(plan);
      }
      if (req.method() !== "GET") return route.abort();
      if (p.startsWith("/api/")) {
        const facts = {
          "/api/technique/armed/summary": {
            attention: [],
            inTrade: [],
            watching: [],
            timeline: [],
            stoppedToday: [],
            counts: { armed: 0, inTrade: 0, paused: 0 },
            pnl: { realized: 0, unrealized: 0 },
            window: "midday",
            asOf: Date.now(),
          },
          "/api/auth/config": { required: false },
          "/api/auth/me": { user: { name: "QA" } },
          "/api/standing": {
            allowLive: false,
            delegations: [],
            orders: [
              { id: "take", side: "SELL", qty: 50, minPrice: 154, trigger: "price" },
              { id: "time", side: "SELL", qty: 100, notBefore: "15:56", trigger: "at" },
            ].map((o) => ({
              ...o,
              portfolioId: "sim",
              status: "armed",
              symbol: "AAPL",
              expiresOn: "2026-12-24",
              attempts: [],
              filledQty: 0,
            })),
          },
          "/api/desk/morning": null,
          "/api/chart/AAPL": {
            bars: Array.from({ length: 40 }, (_, i) => [
              Date.now() - (40 - i) * 60000,
              150,
              152,
              148,
              150 + Math.sin(i * 0.5),
              100,
            ]),
          },
        };
        return respond(Object.hasOwn(facts, p) ? facts[p] : []);
      }
      if (p.startsWith("/assets/") || p.startsWith("/art/"))
        return route.fulfill({ path: path.join(root, "dist", p) });
      if (req.resourceType() === "document")
        return route.fulfill({ path: path.join(root, "dist", "index.html") });
      return route.abort();
    });
    const page = await ctx.newPage();
    page.setDefaultTimeout(6000);
    page.on("pageerror", (e) => errors.push(String(e)));
    const btn = (name) => page.getByRole("button", { name, exact: true });
    const shot = (key) => page.screenshot({ path: path.join(out, name + "-" + key + ".png") });
    try {
      await page.goto(
        base +
          (name === "convert" ? "/standing" : ["desktop", "landscape"].includes(name) ? "/trade" : "/armed"),
      );
      if (name === "offline") {
        await page.locator(".xp-fault").first().waitFor();
        await shot("home");
        await page.getByRole("tab", { name: /Needs review.*1/ }).click();
        await page.locator(".xp-review .xp-fault").filter({ hasText: "Waiting for a fresh bid" }).click();
        await page.getByRole("dialog").waitFor();
        assert.equal(writes.length, 0);
        console.log("Offline protection visible under Needs review");
        continue;
      }
      if (name === "convert") {
        await page.getByRole("button", { name: "Convert to plan" }).first().click();
        assert.equal(await page.getByLabel("Target 1", { exact: true }).inputValue(), "154");
        assert.equal(await page.getByLabel("Time ET", { exact: true }).inputValue(), "15:56");
        assert.equal(await page.getByLabel("Shares 1", { exact: true }).inputValue(), "50");
        assert.equal(await page.getByLabel("Target 2", { exact: true }).count(), 0);
        assert.equal(writes.length, 0);
        console.log("Converted timed sale separately from price target");
        continue;
      }
      await page.locator(".xp-open").first().click();
      const start = Date.now();
      assert.equal(await page.getByRole("checkbox", { name: /near the close/ }).isChecked(), false);
      await btn("Half now, half later").click();
      if (name === "landscape") {
        await page.getByText(/No fresh bid and ask/).waitFor();
        await btn("Start without a floor").waitFor();
        await page.getByText(/No floor. A price drop/).waitFor();
        await shot("editor");
        const dist = await page
          .locator("dialog.xp")
          .evaluate((el) => [
            el.querySelector("header").getBoundingClientRect().top,
            el.querySelector(".xp-start").getBoundingClientRect().bottom,
            innerHeight,
          ]);
        assert.ok(dist[0] >= 0 && dist[1] <= dist[2] + 1);
        console.log("Landscape controls and missing bid and floor warnings visible");
        continue;
      }
      await page.getByRole("button", { name: /Sell 50 now/ }).waitFor();
      await page.getByLabel("Target 1", { exact: true }).fill("154");
      await page.getByLabel("Target 2", { exact: true }).fill("160");
      await page.getByLabel("Floor", { exact: true }).fill("148");
      await page.getByRole("checkbox", { name: /near the close/ }).check();
      await page
        .getByText(/15:56 ET/)
        .first()
        .waitFor();
      await page.locator(".xp-body").evaluate((e) => (e.scrollTop = e.scrollHeight));
      await shot("duration");
      await page.locator(".xp-body").evaluate((e) => (e.scrollTop = 0));
      await shot("targets");
      const issues = await page.locator("dialog.xp").evaluate((el) => [
        el.clientWidth,
        el.scrollWidth,
        el.querySelector(".xp-body").scrollWidth,
        ...[...el.querySelectorAll("button,input,select")]
          .filter((e) => {
            const r = e.getBoundingClientRect();
            return r.width < 44 || r.height < 44 || r.x < 0 || r.right > innerWidth + 1;
          })
          .map((e) => e.outerHTML.slice(0, 90)),
      ]);
      assert.ok(issues[0] >= issues[1] - 1 && issues[0] >= issues[2] - 1, JSON.stringify(issues));
      if (name !== "desktop") assert.deepEqual(issues.slice(3), []);
      const handle = page.getByRole("button", { name: "Drag target 1", exact: true });
      const box = await handle.locator("b").boundingBox();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.down();
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2 - 10, { steps: 5 });
      await page.mouse.up();
      assert.ok(
        Number(await page.getByLabel("Target 1", { exact: true }).inputValue()) > 154,
        "Dragging must update the target form",
      );
      await page.getByLabel("Target 1", { exact: true }).fill("154");
      await page.getByRole("button", { name: "Drag target 1", exact: true }).press("ArrowUp");
      assert.equal(await page.getByLabel("Target 1", { exact: true }).inputValue(), "154.01");
      await page.getByLabel("Target 1", { exact: true }).fill("154");
      await btn("Start plan").click();
      await btn("Pause").waitFor();
      const elapsed = Date.now() - start;
      assert.equal(writes.length, 1);
      assert.ok(writes[0].b.idempotencyKey);
      assert.deepEqual(writes[0].b.timedExit, { minutesBeforeClose: 4 });
      assert.equal(writes[0].b.ends, "today");
      await page.getByLabel("Floor", { exact: true }).fill("149");
      await btn("Save changes").click();
      await page.getByRole("button", { name: /Undo/ }).waitFor();
      assert.deepEqual(Object.keys(writes[1].b).sort(), ["protection", "version"]);
      await btn("Until I stop it").click();
      await btn("Save changes").click();
      await btn("Save changes").waitFor({ state: "hidden" });
      assert.equal(writes.at(-1).b.ends, "until_stopped");
      assert.equal(writes.at(-1).b.timedExit, undefined);
      await btn("Pause").click();
      await btn("Resume").click();
      await btn("Pause").waitFor();
      await btn("Stop plan").click();
      await btn("Pause").waitFor({ state: "hidden" });
      await page.getByRole("button", { name: /Undo/ }).click();
      await btn("Pause").waitFor();
      await page.getByLabel("Sell quantity").fill("half");
      await Promise.all([page.waitForResponse((r) => r.url().endsWith("sell-now")), btn("Sell now").click()]);
      assert.equal(writes.at(-1).b.qty, "half");
      assert.ok(writes.at(-1).b.idempotencyKey);
      assert.deepEqual(errors, []);
      console.log(
        name,
        "create, edit, pause/resume, stop/undo, manual sale passed.",
        elapsed,
        "ms scripted create",
      );
    } catch (e) {
      await shot("error");
      console.log(errors.slice(0, 3), (await page.locator("body").innerText()).slice(0, 700));
      throw e;
    } finally {
      await ctx.close();
    }
  }
} finally {
  await browser.close();
}

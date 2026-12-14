// Synthetic session and outcomes for the offline Scout desk fixture.
import assert from "node:assert/strict";

function report(url) {
  const sessions = ["2026-12-11", "2026-12-10"];
  const day = url.searchParams.get("day") || sessions[0];
  const days = Number(url.searchParams.get("days"));
  const start = days === 14 ? "2026-11-28" : "2026-10-13";
  const end = sessions[0];
  const candidate = {
    id: "alpha", ticker: "ALFA", lane: "claude", original: "accepted", verdict: "review",
    summary: "Earnings on 2026-12-14 overlap the planned holding window.",
    thesis: "Volume expanded after a break above the prior range. The next close held that level.",
    invalidation: "A close back inside the prior range would invalidate the breakout.",
    reasons: ["Earnings on 2026-12-14 overlap the planned holding window."],
    citations: [{ id: "T7", tool: "chart", quote: "Volume ratio 1.2x" },
      { id: "T14", tool: "events", quote: "Earnings 2026-12-14" },
      { id: "T2", tool: "fundamentals", quote: "Reported sales increased" }],
    evidenceCount: 3, plan: { kind: "limit", reference: 50, stop: 48, targets: [54, 56], horizon: 5 },
    skills: [
      ["scan", "Screen and chart", "ok", "Screen rank 3. Chart through 2026-12-10. Trend is uptrend.", ["Screen", "T7"]],
      ["facts", "Company fundamentals", "skipped", "No issuer-matched fact sheet in this run.", []],
      ["calendar", "Calendar and news", "warning", "Earnings fall inside the holding window. No usable headline snapshot.", ["T14"]],
      ["entry", "Entry", "ok", "Limit at 50. Distance to stop 4.0%.", ["Plan"]],
      ["exit", "Exit geometry", "ok", "Targets at 2.00R and 3.00R over 5 sessions.", ["Plan"]],
      ["trade-check", "Trade Check", "missing", "No comparable simulations recorded.", []],
      ["replay", "Daily replay", "ok", "The stop was hit in 18.0% of 100 historical windows. Overlapping windows are possible.", ["History"]],
      ["review", "Independent review", "warning", "Earnings overlap the planned holding window.", ["T7", "T14", "T2"]],
    ].map(([name, title, state, detail, sources]) => ({ name, title, state, detail, sources })),
  };
  const other = { ...candidate, id: "bravo", ticker: "BRVO", lane: "gpt", original: "rejected", verdict: "incomplete",
    summary: "No matching chart.", reasons: ["No matching chart.", "The original proposal failed its checks."],
    thesis: null, invalidation: null, plan: null, evidenceCount: 0, citations: [], skills: [
      { name: "scan", title: "Screen and chart", state: "missing", detail: "No prior-session chart.", sources: [] },
    ] };
  const lane = { plans: 10, filled: 7, open: 1, closed: 6, pending: 0, ordering: 0, skipped: 3, unfilled: 0,
    validR: 6, missingR: 0, missingNet: 0, closedNet: 24.12, meanR: 0.12, fillRate: 0.7,
    skipCounts: { capacity: 2, expired: 1 } };
  const paper = { ...lane, closedNet: null, meanR: null, missingNet: 6, missingR: 6, validR: 0 };
  return { days, day, start, end, sessions, modelSessions: [sessions[0]], research: { version: "lab-1", notes: ["Historical inputs only."],
    runs: [{ lane: "claude", status: "ok", model: "Example", promptVersion: "demo", costUsd: 0.09, toolCalls: 5 }],
    candidates: day === sessions[0] ? [candidate, other] : [] },
    metrics: { start, end, lanes: {
      agent_claude: lane, agent_random: { ...lane, meanR: -0.06, closedNet: -10.16 },
      agent_gpt: { ...lane, meanR: 0.09, closedNet: 18.22 }, agent_screen: { ...lane, meanR: 0.05, closedNet: 13.59 } },
      matched: days === 14 ? { assigned: 10, validClosed: 0, validClosedMeanDiffR: null, pairs: 0, sessions: 0,
        meanDiffR: null, naiveDiffR: 0.18, excluded: { notBothClosed: 10 } }
        : { assigned: 10, validClosed: 6, validClosedMeanDiffR: 0.16, pairs: 4, sessions: 3,
        meanDiffR: 0.23, naiveDiffR: 0.18, excluded: { dateMismatch: 2, incomplete: 4 } },
      paper, paperBySource: { agent_screen: paper }, notes: ["The comparison uses only saved outcomes."] },
  };
}

export async function checkLab({ page, base, screenshot }) {
  const requests = [];
  let unavailable = false;
  await page.route(base + "/api/scout/**", async route => {
    const req = route.request();
    const url = new URL(req.url());
    requests.push([req.method(), url.pathname, url.search]);
    if (req.method() !== "GET" || url.pathname !== "/api/scout/lab") return route.abort();
    if (unavailable) return route.fulfill({ status: 503, json: { detail: "Lab temporarily unavailable" } });
    return route.fulfill({ json: report(url) });
  });
  await page.goto(base + "/techniques/scout/lab");
  const lab = page.getByRole("region", { name: "Scout research lab" });
  const action = name => lab.getByRole("button", { name, exact: true }).click();
  const entry = lab.getByLabel("Hypothetical entry");
  await lab.getByText("2.00R", { exact: true }).waitFor();
  await lab.locator(".lab-sources").getByText("T14", { exact: true }).first().waitFor();
  const shot = async suffix => {
    assert.ok(await lab.evaluate(node => node.scrollWidth <= node.clientWidth + 1), "Lab overflows");
    await screenshot(suffix);
  };
  assert.equal(await lab.locator(".lab-skill").count(), 8);
  await shot("lab");
  await lab.getByText("Matched evidence · 3").click();
  await lab.getByText(/Volume ratio 1.2x/).waitFor();
  await entry.fill("51");
  await lab.getByText("1.00R", { exact: true }).waitFor();
  for (const invalid of ["48", "54", ""]) {
    await entry.fill(invalid);
    await lab.getByText(/Enter a price above the stop/).waitFor();
  }
  await action("Reset");
  assert.equal(await entry.inputValue(), "50");
  const select = lab.locator(".lab-select select");
  if (await select.isVisible()) await select.selectOption("bravo");
  else await lab.getByRole("button", { name: /BRVO/ }).click();
  await lab.getByText("The original proposal failed its checks.").waitFor();
  assert.equal(await entry.count(), 0);
  await action("Compare lanes");
  await lab.getByText("+0.23R", { exact: true }).waitFor();
  await lab.getByText("+0.18R", { exact: true }).waitFor();
  assert.match(await lab.locator("summary").filter({ hasText: "All sources" }).innerText(), /Closed net\s*—/i);
  const columns = await lab.locator(".lab-lane summary").evaluateAll(rows => rows.map(row => {
    const [net, mean] = Array.from(row.querySelectorAll("span")).slice(-2).map(node => node.getBoundingClientRect());
    return { net: net.left, mean: mean.left, gap: mean.left - net.right };
  }));
  for (const column of columns) {
    assert.ok(column.gap >= 12, "Keep closed net and mean R separate");
    assert.equal(column.net, columns[0].net);
    assert.equal(column.mean, columns[0].mean);
  }
  await shot("lab-comparison");
  await lab.locator("summary").first().click();
  await lab.getByText("capacity · 2", { exact: true }).first().waitFor();
  assert.deepEqual(requests, [["GET", "/api/scout/lab", "?days=60"]]);
  await action("Session replay");
  await lab.getByLabel("Session (ET)").selectOption("2026-12-10");
  await lab.getByText("No candidates to replay").waitFor();
  assert.equal(requests.at(-1)[2], "?days=60&day=2026-12-10");
  await action("Latest model proposals");
  await entry.waitFor();
  await lab.getByRole("combobox", { name: "Window" }).selectOption("14");
  await entry.waitFor();
  assert.equal(requests.at(-1)[2], "?days=14");
  await action("Compare lanes");
  await lab.getByText(/No eligible same-session pairs/).waitFor();
  assert.equal(await lab.getByText("+0.23R", { exact: true }).count(), 0);
  await action("Session replay");
  unavailable = true;
  await action("Rerun checks");
  await lab.getByText("Lab temporarily unavailable").waitFor();
  assert.equal(await entry.count(), 0);
  unavailable = false;
  await action("retry");
  await entry.waitFor();
  assert.ok(requests.every(([method, url]) => method === "GET" && url === "/api/scout/lab"));
  await page.unroute(base + "/api/scout/**");
}

// Synthetic session and outcomes for the offline Scout desk fixture.
import assert from "node:assert/strict";

function independentReport(day, start, end) {
  const empty = day !== end;
  const stats = { plans: 4, reviewed: 3, take: 1, pass: 1, uncertain: 1, missing: 1, coverage: 0.75,
    matched: 2, matchedTake: 1, matchedPass: 1, unresolved: 0, ineligible: 0, matchedDays: 2,
    baselineMeanR: -0.30, policyMeanR: 0.32, policyDeltaR: 0.62, selectedMeanR: 0.64, deltaR: 0.94 };
  const sources = lane => [
    { id: "S1", ticker: "ALFA", kind: "filings", title: "Quarterly results", publisher: "Issuer filings",
      format: "quarterly", opened: true, comparison: {end:"2026-09-30",prior:"2025-09-30",revenueGrowthPct:12.0,grossMarginChangePp:-0.75},
      publishedAt: "2026-12-10T14:00:00Z", url: "https://" + lane + ".invalid/filing" },
    { id: "S2", ticker: "ALFA", kind: "reporting", title: "Industry demand update", publisher: "Example News",
      publishedAt: "2026-12-10T15:30:00Z", url: "https://" + lane + ".invalid/story" },
    { id: "S1", ticker: "BRVO", kind: "reporting", title: "Different issuer", publisher: "Example News",
      publishedAt: "2026-12-10T16:00:00Z", url: "https://brvo.invalid/story" },
    { id: "S3", ticker: "CRWN", kind: "reporting", title: "Unusable saved link", publisher: "Archive",
      publishedAt: "2026-12-10T15:30:00Z", url: "data:text/plain,invalid" },
  ];
  const reviews = {
    claude: { verdict: "take", match: "matched", thesis: "Renewals lifted quarterly revenue.",
      counterevidence: "New orders slowed in the final month.", changeOfView: "Two more months of slowing orders.",
      citations: ["S1", "S2"], quotes: { S1: "Renewals grew by twelve percent", S2: "Orders slowed in April" } },
    gpt: { verdict: "pass", match: "matched", thesis: "Incoming orders lag the industry recovery.",
      counterevidence: "Renewal revenue is holding up.", changeOfView: "A return to growth in new contracts.",
      citations: ["S1", "S2"], quotes: { S1: "Renewals grew by twelve percent", S2: "Orders slowed in April" } },
  };
  const pick = { candidateId: "alpha-1", ticker: "ALFA", source: "agent_claude", rank: 1, reference: 50,
    stop: 48, targets: [54, 56], horizon: 5, origin: "saved", reviews, outcome: { status: "closed", netR: 0.64 } };
  const second = { ...pick, candidateId: "bravo-2", ticker: "BRVO", source: "agent_screen", rank: 2,
    outcome: { status: "pending", netR: null }, reviews: { claude: null, gpt: { ...reviews.gpt, verdict: "uncertain",
      match: "abstained", thesis: "Industry evidence is mixed.", citations: ["S3"] } } };
  const third = { ...pick, candidateId: "crown-3", ticker: "CRWN", source: "agent_screen", rank: 3,
    outcome: { status: "skipped", netR: null }, reviews: { claude: { ...reviews.claude, verdict: "uncertain",
      match: "abstained", citations: ["S3"] }, gpt: null } };
  if (start === "2026-11-12") {
    const blank = { plans: 1, reviewed: 0, take: 0, pass: 0, uncertain: 0, missing: 1, coverage: 0,
      matched: 0, matchedTake: 0, matchedPass: 0, unresolved: 0, ineligible: 0, matchedDays: 0,
      baselineMeanR: null, policyMeanR: null, policyDeltaR: null, selectedMeanR: null, deltaR: null };
    return { enabled: false, day, sessions: [end], runs: [], shortlist: [
      { ...pick, origin: "paperMirror", reviews: { claude: null, gpt: null } },
    ], window: { start, end, plans: 1, daysWithShortlist: 1, lanes: { claude: blank, gpt: blank } }, notes: [] };
  }
  return { enabled: false, day, sessions: [end, "2026-12-09"], discoveryEnabled: true, paperSelection: "independent",
    followups: empty ? [] : [{lane:"claude discovery",ticker:"ALFA",verdict:"uncertain",timely:true,
      openingPct:0.62,marketPct:-0.14,returns:[1,2.5,null],benchmark:[0.5,0.85,null]}],
    exitStudy: {matched:3,unresolved:2,excluded:1,baseline:4.5,trailing:5.6,
      details: empty ? [] : [{ticker:"ECHO",status:"excluded",reason:"Standard skipped",
        paper:{status:"skipped",issue:"Paper connection unavailable",attempts:7,qty:null,entry:null},
        standard:{status:"skipped",issue:"Already held",attempts:1,qty:null,entry:null},
        trailing:{status:"entered",issue:null,attempts:1,qty:1,entry:169.25}}]},
    tipSources: [{source:"Fictional research feed for long term growth",book:"immediate",closed:8,days:5,meanPct:0.2,score:null}],
    discovery: {
      claude: { nominated: 1, supported: 1, filled: 1, closed: 1, meanR: 0.64,
        ideas: empty ? [] : [{ ...pick, question: "Will renewals persist?", overlap: true }] },
      gpt: { nominated: 1, supported: 0, filled: 0, closed: 0, meanR: null,
        ideas: empty ? [] : [{ ...second, question: "Did gross margin change?", overlap: false }] },
    },
    runs: empty ? [] : ["claude", "gpt"].map(lane => ({
      lane, version: "independent-v1", model: lane + "-example", status: "complete",
      startedAt: end + "T13:15:00Z", completedAt: end + "T13:16:00Z", toolCalls: 2,
      costUsd: lane === "gpt" ? 0.085 : 0.104, sources: sources(lane),
      searches: [{ ticker: "ALFA", kind: "filings", status: "ok", count: 1 },
        { ticker: "ALFA", kind: "reporting", status: "ok", count: 1 }],
    })),
    shortlist: empty ? [] : [pick, second, third],
    window: { start, end, plans: 4, daysWithShortlist: 2, lanes: { claude: stats, gpt: {
      ...stats, policyMeanR: -0.62, policyDeltaR: -0.32, selectedMeanR: -1.24, deltaR: -0.94 } } },
    notes: ["The outcomes shown here are simulated."],
  };
}

function report(url) {
  const sessions = ["2026-12-11", "2026-12-10"];
  const day = url.searchParams.get("day") || sessions[0];
  const days = Number(url.searchParams.get("days"));
  const start = days === 14 ? "2026-11-28" : days === 30 ? "2026-11-12" : "2026-10-13";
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
  return { days, day, start, end, sessions, modelSessions: [sessions[0]],
    independent: days === 14 ? undefined : independentReport(day, start, end), research: { version: "lab-1", notes: ["Historical inputs only."],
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
  await action("Independent research");
  const claude = lab.getByRole("region", { name: "Claude independent review" });
  const gpt = lab.getByRole("region", { name: "GPT independent review" });
  const shortlist = lab.getByRole("combobox", { name: "Paper shortlist" });
  await claude.getByText("Take", { exact: true }).waitFor();
  await gpt.getByText("Pass", { exact: true }).waitFor();
  await claude.getByText("New orders slowed in the final month.").waitFor();
  await gpt.getByText("A return to growth in new contracts.").waitFor();
  await gpt.getByText(/Matched simulation · 0.000R · difference -0.640R/).waitFor();
  await lab.getByText("Session cost US$0.085").waitFor();
  for (const [card, lane] of [[claude, "claude"], [gpt, "gpt"]]) {
    await card.getByText(/Renewals grew by twelve percent/).waitFor();
    assert.equal(await card.getByRole("link").count(), 2);
    const source = card.getByRole("link", { name: /Quarterly results/ });
    assert.equal(await source.getAttribute("href"), "https://" + lane + ".invalid/filing");
    assert.match(await source.getAttribute("rel"), /noreferrer/);
    await card.getByText(/Issuer filings · Dec 10, 2026/).waitFor();
  }
  assert.equal(await lab.locator("input").count(), 0);
  await shot("lab-independent");
  const discovered = lab.getByRole("region", { name: "Claude discoveries" });
  const other = lab.getByRole("region", { name: "GPT discoveries" });
  await other.locator("summary").filter({ hasText: "BRVO" }).waitFor();
  await discovered.locator("summary").filter({ hasText: /^ALFA/ }).click();
  await discovered.getByText(/Will renewals persist/).waitFor();
  await discovered.getByText(/Also on the paper shortlist/).waitFor();
  assert.equal(await discovered.getByRole("link").count(), 2);
  await discovered.evaluate(node => node.scrollIntoView({ block: "start" }));
  await shot("lab-discovery");
  await discovered.locator("summary").filter({ hasText: /^ALFA/ }).click();
  if (page.viewportSize().width <= 820) {
    await claude.evaluate(node => node.scrollIntoView({ block: "start" }));
    await shot("lab-independent-evidence");
  }
  const outcomes = lab.getByRole("region", { name: "Idea follow-up" });
  await outcomes.getByLabel("Follow-up period").selectOption("1");
  await outcomes.getByText("+2.50%", { exact:true }).waitFor();
  await outcomes.evaluate(node=>node.scrollIntoView({block:"start"}));
  await shot("followups");
  await lab.getByRole("region",{name:"Exit comparison"}).getByText("$5.60").waitFor();
  const pair = lab.getByRole("region",{name:"Orders and simulations"});
  await pair.getByText("7 entry checks").waitFor();
  await pair.getByText("Excluded · Standard skipped").waitFor();
  await pair.getByText(/169.25/).waitFor();
  await pair.getByText("Already held").waitFor();
  await pair.evaluate(node=>node.scrollIntoView({block:"center"}));
  await shot("paired-exits");
  await claude.getByText("Revenue +12.00%").waitFor();
  await claude.getByText("Gross margin -0.75 pp").waitFor();
  const tipsPanel = lab.getByRole("region",{name:"Tips source comparison"});
  await tipsPanel.getByText(/Fictional research/).waitFor();
  await tipsPanel.evaluate(node=>node.scrollIntoView({block:"center"}));
  await shot("tip-sources");
  const cohort = lab.getByRole("region", { name: "Claude matched outcomes" });
  await cohort.getByText("+0.620R", { exact: true }).waitFor();
  await cohort.getByText("+0.320R", { exact: true }).waitFor();
  await cohort.getByText("Take-only results").click();
  await cohort.getByText(/Mean \+0.640R/).waitFor();
  await cohort.scrollIntoViewIfNeeded();
  await shot("lab-independent-outcomes");
  await shortlist.selectOption("bravo-2");
  await claude.getByText("No saved Claude review for BRVO.").waitFor();
  await gpt.getByText("Source unavailable").waitFor();
  assert.equal(await gpt.getByRole("link").count(), 0);
  await shortlist.selectOption("crown-3");
  await claude.getByText("Unusable saved link").waitFor();
  assert.equal(await claude.getByRole("link").count(), 0);
  await lab.getByText("How to enable daily research").click();
  await lab.getByText("Settings → Independent research").waitFor();
  assert.equal(requests.length, 1, "Reviewing evidence should make no new requests");
  await lab.getByLabel("Session (ET)").selectOption("2026-12-10");
  await lab.getByText("No paper shortlist for this session").waitFor();
  await lab.getByText("No independent runs saved for this session.").waitFor();
  assert.equal(await claude.count(), 0);
  await shot("lab-no-coverage");
  await action("Latest research session");
  await shortlist.waitFor();
  await lab.getByRole("combobox", { name: "Window" }).selectOption("30");
  await lab.getByText("From paper records").waitFor();
  await claude.getByText("No saved Claude review for ALFA.").waitFor();
  await gpt.getByText("No saved GPT review for ALFA.").waitFor();
  assert.equal(await lab.getByText("No matched outcomes in this window.").count(), 2);
  assert.equal(await lab.getByText("Take", { exact: true }).count(), 0);
  assert.equal(await lab.getByText("Pass", { exact: true }).count(), 0);
  await shot("lab-legacy-paper");
  await lab.getByRole("combobox", { name: "Window" }).selectOption("60");
  await claude.getByText("Take", { exact: true }).waitFor();
  await action("Session replay");
  await lab.getByLabel("Session (ET)").selectOption("2026-12-10");
  await lab.getByText("No candidates to replay").waitFor();
  assert.equal(requests.at(-1)[2], "?days=60&day=2026-12-10");
  await action("Latest model proposals");
  await entry.waitFor();
  await lab.getByRole("combobox", { name: "Window" }).selectOption("14");
  await entry.waitFor();
  assert.equal(requests.at(-1)[2], "?days=14");
  await action("Independent research");
  await lab.getByText("Independent research unavailable").waitFor();
  assert.equal(await shortlist.count(), 0);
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

import { useState } from "react";
import { EmptyState } from "../components/ui";
import { fmtCcy } from "../lib/format";
import type { IndependentResearch, IndependentRun, ResearchLane, ResearchPick, ResearchStats, StudyLeg } from "../lib/scoutLab";

const models = { claude: "Claude", gpt: "GPT" };
const lanes = ["claude", "gpt"] as const;
const sourceNames: Record<string, string> = {
  paper_screen: "Independent paper screen", agent_claude: "Claude", agent_gpt: "GPT", agent_screen: "Screen", agent_random: "Random", unknown: "Unknown source",
};
const runLabels = {
  running: "In progress", complete: "Complete", error: "Run failed", budget: "Budget limit",
  incomplete: "Incomplete", skipped: "Skipped",
};
const decisions = { take: "Take", pass: "Pass", uncertain: "Uncertain" };
const matchLabels = {
  matched: "Included in matched results", ineligible: "Excluded from matched results",
  unresolved: "Outcome unresolved", abstained: "No decision to score",
};
const multiple = (v: number | null) => v == null ? "—" : (v > 0 ? "+" : "") + v.toFixed(3) + "R";
const label = (p: ResearchPick) => p.ticker + " · " + (sourceNames[p.source] ?? p.source);

function dateET(date: string | null) {
  if (!date || !Number.isFinite(Date.parse(date))) return "Date unavailable";
  if (/^\d{4}-\d\d-\d\d$/.test(date)) return date;
  return new Date(date).toLocaleString("en-US", {
    timeZone: "America/New_York", month: "short", day: "numeric", year: "numeric",
    hour: "numeric", minute: "2-digit", timeZoneName: "short",
  });
}

function SourceLink({ source }: { source: IndependentRun["sources"][number] }) {
  let link: URL | undefined;
  try {
    const url = new URL(source.url ?? "");
    if (url.protocol === "https:" && !url.username && !url.password && source.publishedAt && Number.isFinite(Date.parse(source.publishedAt))) link = url;
  } catch { /* An invalid saved link still has a displayable date and title. */ }
  return <>
    {link ? <a href={link.href} target="_blank" rel="noopener noreferrer">{source.title} ↗</a> : <span>{source.title}</span>}
    <p>{source.publisher} · {dateET(source.publishedAt)} · {source.kind}
      {source.format === "article" ? " · Article excerpt" : source.format === "quarterly" ? " · SEC quarterly series"
        : source.kind === "reporting" ? " · Headline only" : source.opened ? " · Filing excerpt" : ""}
      {link ? " · " + link.hostname : " · Link unavailable"}</p>
  </>;
}

function QuarterComparison({ run, ticker }: { run?: IndependentRun; ticker: string }) {
  const facts = run?.sources.find(s => s.ticker === ticker && s.format === "quarterly" && s.opened);
  if (!facts) return null;
  const comp = facts.comparison;
  if (!comp) return <p className="lab-caution">No verified year-over-year comparison saved for this review.</p>;
  const signed = (v: number) => (v > 0 ? "+" : "") + v.toFixed(2);
  return <div className="lab-quarter">
    <strong>Reported quarter · {comp.end} vs {comp.prior}</strong>
    <div className="lab-run">
      <span>Revenue {signed(comp.revenueGrowthPct)}%</span>
      {comp.grossMarginChangePp != null && <span>Gross margin {signed(comp.grossMarginChangePp)} pp</span>}
      {comp.operatingMarginChangePp != null && <span>Operating margin {signed(comp.operatingMarginChangePp)} pp</span>}
    </div>
    <p>Calculated from the same SEC series. Margin changes use percentage points.</p>
  </div>;
}

function ModelReview({ pick, lane, run, discovery }: { pick: ResearchPick; lane: ResearchLane; run?: IndependentRun; discovery?: boolean }) {
  const review = pick.reviews[lane];
  const searches = run?.searches.filter(s => s.ticker === pick.ticker) ?? [];
  const name = models[lane];
  const original = pick.outcome.netR;
  const result = review?.match === "matched" && original != null
    ? review.verdict === "take" ? original : review.verdict === "pass" ? 0 : null
    : null;
  return (
    <section className="panel panel-body lab-review" aria-label={name + (discovery ? " discovery evidence" : " independent review")}>
      <div className="lab-row">
        <h3>{name}</h3>
        {review && <b className="scout-sig">{decisions[review.verdict]}</b>}
      </div>
      {review ? <>
        {discovery ? null : result != null && original != null
          ? <p className="lab-result">Matched simulation · {multiple(result)} · difference {multiple(result - original)}</p>
          : <p>{matchLabels[review.match]}</p>}
        <dl>
          <dt>Thesis</dt><dd>{review.thesis || "Unavailable"}</dd>
          <dt>Opposing evidence</dt><dd>{review.counterevidence || "Unavailable"}</dd>
          <dt>What would change this view</dt><dd>{review.changeOfView || "Unavailable"}</dd>
        </dl>
        <QuarterComparison run={run} ticker={pick.ticker} />
        <h4>Cited evidence</h4>
        {review.citations.length ? <ul>
          {review.citations.map((id, index) => {
            // A provider's source IDs are local to this run and ticker. Never borrow a link from another review.
            const matches = run?.sources.filter(s => s.id === id && s.ticker === pick.ticker);
            return <li key={index}>{matches?.length === 1 ? <>
              <SourceLink source={matches[0]} />
              {review.quotes?.[id] && <p>“{review.quotes[id]}”</p>}
            </> : "Source unavailable"}</li>;
          })}
        </ul> : <p>No citations saved.</p>}
      </> : <p>No saved {name} review for {pick.ticker}.</p>}
      {!!searches.length && <details>
        <summary>Searches for {pick.ticker} · {searches.length}</summary>
        <ul>{searches.map((s, i) => <li key={i}>{s.kind} · {s.status.replaceAll("_", " ")} · {s.count} {s.count === 1 ? "result" : "results"}</li>)}</ul>
      </details>}
    </section>
  );
}

function RunDetails({ run }: { run: IndependentRun }) {
  return (
    <div className="lab-run">
      <b>{models[run.lane]}</b><span>{runLabels[run.status]}{run.reason && " · " + run.reason.replaceAll("_", " ")}</span><span>{run.model}</span><span>{run.version}</span>
      <span>{run.completedAt ? "Finished " + dateET(run.completedAt) : "Started " + dateET(run.startedAt)}</span>
      <span>{run.toolCalls} tool calls</span>
      <span>{run.costUsd == null ? "Cost unavailable" : "Session cost " + fmtCcy(run.costUsd, "USD", 3)}</span>
    </div>
  );
}

function DiscoveryPanel({ research }: { research: IndependentResearch }) {
  if (!research.discovery) return null;
  return (
    <section className="lab-discoveries">
      <div className="lab-row">
        <h3>Model discoveries · simulation only</h3>
        <span className="scout-sig">{research.discoveryEnabled ? "Enabled" : "Off"}</span>
      </div>
      <p>Each model nominates its own stocks before seeing the paper list. Only supported takes are tracked in that model’s simulator. These picks never create broker orders.</p>
      <div className="lab-review-grid">
        {lanes.map(lane => {
          const group = research.discovery![lane];
          const run = research.runs.find(r => r.lane === lane);
          return (
            <section key={lane} className="panel panel-body" aria-label={models[lane] + " discoveries"}>
              <div className="lab-row">
                <h3>{models[lane]}</h3>
                <span>{group.ideas.length} nominated this session</span>
              </div>
              <p className="lab-run">{group.nominated} in window · {group.supported} supported · {group.filled} simulated fills · {group.closed} closed · mean {multiple(group.meanR)}</p>
              {group.ideas.length === 0 && <p>{run?.status === "complete" ? "No independent ideas recorded." : "No completed discovery run for this session."}</p>}
              {group.ideas.map(idea => (
                <details key={idea.ticker}>
                  <summary>{idea.ticker} · {idea.reviews[lane] ? decisions[idea.reviews[lane]!.verdict] : "No decision"} · {idea.outcome.status.replaceAll("_", " ")}</summary>
                  <p><strong>Research question</strong> · {idea.question}</p>
                  {idea.overlap && <p>Also on the paper shortlist.</p>}
                  {idea.reference != null && <p>Reference {idea.reference} · Stop {idea.stop} · Targets {idea.targets.join(" / ")}</p>}
                  {idea.outcome.netR != null && <p>Simulated outcome {multiple(idea.outcome.netR)}</p>}
                  {idea.reviews[lane] && <ModelReview pick={idea} lane={lane} run={run} discovery />}
                </details>
              ))}
            </section>
          );
        })}
      </div>
    </section>
  );
}

function PaperPlan({ research }: { research: IndependentResearch }) {
  const { shortlist, runs } = research;
  const [selected, setSelected] = useState(shortlist[0]?.candidateId);
  const pick = shortlist.find(p => p.candidateId === selected) ?? shortlist[0];
  if (!pick) return <div className="panel">
    <EmptyState art={false} title="No paper shortlist for this session"
      hint="Choose a date marked study or extend the window to find saved plans." />
  </div>;
  return (
    <>
      <div className="panel panel-body lab-plan">
        <div className="lab-row">
          <label>Paper shortlist · {shortlist.length} {shortlist.length === 1 ? "plan" : "plans"}
            <select aria-label="Paper shortlist" value={pick.candidateId} onChange={e => setSelected(e.target.value)}>
              {shortlist.map(p => <option key={p.candidateId} value={p.candidateId}>{label(p)}</option>)}
            </select>
          </label>
          <div><p>Original source · simulated outcome</p>
            <strong>{pick.outcome.status.replaceAll("_", " ")} · {multiple(pick.outcome.netR)}</strong>
          </div>
        </div>
        <div className="lab-run">
          <b>{pick.origin === "saved" ? "Original plan" : "From paper records"}</b>
          {pick.rank != null && <span>Rank {pick.rank}</span>}
          <span>Reference {pick.reference ?? "—"}</span><span>Stop {pick.stop ?? "—"}</span>
          <span>Targets {pick.targets.join(" · ") || "—"}</span>
          {pick.horizon != null && <span>Hold {pick.horizon} {pick.horizon === 1 ? "session" : "sessions"}</span>}
        </div>
      </div>
      <div className="lab-review-grid" key={pick.candidateId}>
        {lanes.map(lane => <ModelReview key={lane} lane={lane} pick={pick} run={runs.find(r => r.lane === lane)} />)}
      </div>
    </>
  );
}

function PolicyResult({ lane, stats: s }: { lane: ResearchLane; stats: ResearchStats }) {

  return (
    <section className="panel panel-body" aria-label={models[lane] + " matched outcomes"}>
      <div className="lab-row"><h3>{models[lane]}</h3>
        <p>{s.reviewed} of {s.plans} reviewed{s.coverage == null ? "" : " · " + (100 * s.coverage).toFixed(1) + "%"}</p>
      </div>
      <div className="lab-run">
        <span>{s.take} take</span><span>{s.pass} pass</span><span>{s.uncertain} uncertain</span><span>{s.missing} missing</span>
      </div>
      {s.matched ? <>
        <dl className="lab-pairs">
          <div><dt>Original mean</dt><dd>{multiple(s.baselineMeanR)}</dd></div>
          <div><dt>Review mean</dt><dd>{multiple(s.policyMeanR)}</dd></div>
          <div><dt>Difference</dt><dd>{multiple(s.policyDeltaR)}</dd></div>
        </dl>
        <p>{s.matched} matched across {s.matchedDays} {s.matchedDays === 1 ? "trading day" : "trading days"} · {s.matchedTake} take · {s.matchedPass} pass</p>
        <details>
          <summary>Take-only results</summary>
          {s.matchedTake ? (
            <p>Mean {multiple(s.selectedMeanR)} for {s.matchedTake} {s.matchedTake === 1 ? "take" : "takes"}.
              {s.deltaR != null ? " Difference from all " + s.matched + " original outcomes " + multiple(s.deltaR) + ". This excludes passes from the reviewed group."
                : " There are no matched passes for comparison."}</p>
          ) : <p>No matched takes in this window.</p>}
        </details>
      </> : <p className="lab-caution">No matched outcomes in this window.</p>}
      <div className="lab-run"><span>{s.unresolved} unresolved</span><span>{s.ineligible} ineligible</span></div>
    </section>
  );
}

function StudyFill({ label, leg }: { label: string; leg: StudyLeg | null }) {
  if (!leg) return <div><strong>{label}</strong><p>Unavailable</p></div>;
  const execution = leg.qty != null && leg.entry != null && ["entered","closed"].includes(leg.status);
  return <div>
    <strong>{label}</strong>
    <p>{leg.status === "entered" ? "Open" : leg.status.replaceAll("_", " ")}
      {execution && <> · {leg.qty} × {fmtCcy(leg.entry!, "USD", 2)}</>}</p>
    {leg.issue && <p>{leg.issue}</p>}
    {leg.attempts > 1 && <p>{leg.attempts} entry checks</p>}
  </div>;
}

function StudyResults({ data }: { data: IndependentResearch }) {
  const [period, setPeriod] = useState(0);
  const exits = data.exitStudy;
  const pct = (n: number | null | undefined) => n == null ? "—" : (n > 0 ? "+" : "") + n.toFixed(2) + "%";
  const dollars = (n: number | null) => n == null ? "—" : (n < 0 ? "−$" : "$") + Math.abs(n).toFixed(2);
  return <>
    {!!data.followups?.length && <section className="panel panel-body" aria-label="Idea follow-up">
      <div className="lab-row">
        <h3>What happened after the decision?</h3>
        <label>Measure through <select aria-label="Follow-up period" value={period} onChange={e => setPeriod(Number(e.target.value))}>
          <option value={0}>Session 1</option><option value={1}>Session 5</option><option value={2}>Session 10</option>
        </select></label>
      </div>
      <p>Price moves from 10 AM ET to the last minute of the selected session, before costs. Includes ideas the models declined. Missing bars or late decisions show a dash.</p>
      {data.followups.map(f => <div className="lab-row" key={f.lane + f.ticker}>
        <div><b>{f.ticker}</b> · {f.lane.replace("claude", "Claude").replace("gpt", "GPT")} · {f.verdict}
          <p>First 30 minutes · {pct(f.openingPct)} · SPY {pct(f.marketPct)}</p></div>
        <div><b>{pct(f.returns[period])}</b> · SPY {pct(f.benchmark[period])}</div>
      </div>)}
    </section>}
    {exits && <section className="panel panel-body" aria-label="Exit comparison">
      <h3>Trailing stop experiment · simulation</h3>
      <p>After a gain of one initial risk unit, the alternative tracks the high by that distance. One-share positions exit at the first target. Both versions keep the original time limit.</p>
      <dl className="lab-pairs">
        <div><dt>Standard net</dt><dd>{dollars(exits.baseline)}</dd></div>
        <div><dt>Trailing net</dt><dd>{dollars(exits.trailing)}</dd></div>
        <div><dt>Matched exits</dt><dd>{exits.matched}</dd></div>
      </dl>
      <p>{exits.unresolved} unresolved · {exits.excluded} excluded · Only closed pairs with equal shares and same-session entries count.</p>
      {!!exits.details?.length && <section aria-label="Orders and simulations">
        <h4>Paper and simulations · {data.day}</h4>
        {exits.details.map(row => <div key={row.ticker} className="lab-exit-row">
          <div className="lab-row"><b>{row.ticker}</b>
            <span>{row.status === "excluded" ? "Excluded · " + row.reason :
              row.status === "matched" ? "Matched" : "Awaiting results"}</span></div>
          <div className="lab-exit-grid">
            <StudyFill label="IBKR Paper" leg={row.paper} />
            <StudyFill label="Standard sim" leg={row.standard} />
            <StudyFill label="Trailing sim" leg={row.trailing} />
          </div>
        </div>)}
      </section>}
    </section>}
    {!!data.tipSources?.length && <section className="panel panel-body" aria-label="Tips source comparison">
      <h3>Tips sources · simulated stocks</h3>
      <p>Complete long stock trades, with $1 per filled order. Score divides average entry-day return by its daily variation. At least 10 trades across 5 entry days are required. Options and incomplete trades are excluded.</p>
      {data.tipSources.map((t,i) => <div className="lab-row" key={i}>
        <div style={{overflowWrap:"anywhere",minWidth:0}}><b>{t.source}</b> · {t.book}
          <p>{t.closed} closed · {t.days} entry days</p></div>
        <div>Mean {pct(t.meanPct)} · Score {t.score == null ? "—" : t.score.toFixed(2)}</div>
      </div>)}
    </section>}
  </>;
}

export function IndependentTab({ research }: { research?: IndependentResearch }) {
  if (!research) return <div className="panel">
    <EmptyState art={false} title="Independent research unavailable" hint="This server returned no independent research data." />
  </div>;
  const cohort = research.window;
  return (
    <div className="lab-independent">
      <section className="panel panel-body">
        <div className="lab-row">
          <h3>Independent reviews · {research.day ?? "No session"}</h3>
          <span className="scout-sig">Daily schedule · {research.enabled ? "On" : "Off"}</span>
        </div>
        <p>{research.paperSelection === "independent" ? "Paper ranks its own opportunities, excluding paper holdings and reservations. " : ""}
          Both models review the same paper plans. Their verdicts do not change the orders. Results use separate simulated trades.</p>
        {research.runs.map(run => <RunDetails key={run.lane} run={run} />)}
        {!research.runs.length && <p className="lab-caution">No independent runs saved for this session.</p>}
        <details>
          <summary>How to enable daily research</summary>
          <p>Open <b>Settings → Independent research</b> to review the budget and enable daily research. The default schedule is 08:15 ET. Discovery shares the daily model allowance. Refreshing this page only reads saved results.</p>
        </details>
      </section>
      <DiscoveryPanel research={research} />
      <h3>Paper shortlist · reviewer comparison</h3>
      <PaperPlan research={research} />
      <section>
        <h3>Matched simulated results · {cohort.start} to {cohort.end}</h3>
        <p>{cohort.plans} {cohort.plans === 1 ? "plan" : "plans"} across {cohort.daysWithShortlist} {cohort.daysWithShortlist === 1 ? "shortlist day" : "shortlist days"}. Each model uses its own eligible closed trades.
          The original mean includes every matched trade. The review mean counts passes as 0R. R measures net results relative to initial risk.</p>
      </section>
      <div className="lab-review-grid">
        {lanes.map(lane => <PolicyResult key={lane} lane={lane} stats={cohort.lanes[lane]} />)}
      </div>
      <StudyResults data={research} />
      {!!research.notes.length && <div className="panel panel-body">
        <h3>Coverage and limitations</h3>
        <ul>{research.notes.map((note, i) => <li key={i}>{note}</li>)}</ul>
      </div>}
    </div>
  );
}

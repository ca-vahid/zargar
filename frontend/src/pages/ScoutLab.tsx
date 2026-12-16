import { useState } from "react";
import { EmptyState, ErrorState, Spinner } from "../components/ui";
import { api } from "../lib/api";
import type { ScoutLab, ScoutLabCandidate, ScoutLabLane, ScoutLabSkill } from "../lib/scoutLab";
import { fmtCcy } from "../lib/format";
import { useAsync } from "../lib/useAsync";
import { IndependentTab } from "./ScoutIndependent";
import "./scout-lab.css";

type Plan = NonNullable<ScoutLabCandidate["plan"]>;
const verdict = { supported: "Supported", review: "Needs review", incomplete: "Incomplete" };
const original = { accepted: "Accepted", rejected: "Rejected", screen: "Screen only" };
const markLabel = { ...verdict, ok: "Available", warning: "Caution", missing: "Missing", skipped: "Skipped" };
const laneNames: Record<string, string> = { claude: "Claude", gpt: "GPT", screen: "Screen", paper_screen: "Independent paper screen", random: "Random twin" };

function laneName(key: string) {
  return laneNames[key.replace(/^agent_/, "")] ?? key.replaceAll("_", " ");
}
function price(value: number) {
  return value.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 6 });
}
function risk(value: number | null) {
  return value == null ? "—" : (value > 0 ? "+" : "") + value.toFixed(2) + "R";
}

export function ScoutLabTab() {
  const [days, setDays] = useState(60);
  const [day, setDay] = useState<string>();
  const [view, setView] = useState<"session" | "comparison" | "independent">("session");
  const compare = view === "comparison";
  const independent = view === "independent";
  const { data, loading, error, reload } = useAsync(() => api.scoutLab(days, day), [days, day]);
  const current = data && data.days === days && (!day || day === data.day) ? data : null;
  const researchDays = data?.independent?.sessions ?? [];
  const sessions = independent && data
    ? [...new Set([...researchDays, ...data.sessions])].sort().reverse()
    : data?.sessions ?? [];
  const latest = independent ? researchDays[0] : data?.modelSessions?.[0];
  return (
    <section className="scout-lab" aria-label="Scout research lab">
      <header className="lab-row">
        <div>
          <h2>Research lab <span className="scout-sig">Read only</span></h2>
          <p>Review saved evidence without paid calls, broker access or orders.</p>
        </div>
        <div className="seg" role="group" aria-label="Research view">
          <button type="button" className={view === "session" ? "on" : ""} aria-pressed={view === "session"} onClick={() => setView("session")}>Session replay</button>
          <button type="button" className={compare ? "on" : ""} aria-pressed={compare} onClick={() => setView("comparison")}>Compare lanes</button>
          <button type="button" className={independent ? "on" : ""} aria-pressed={independent} onClick={() => setView("independent")}>Independent research</button>
        </div>
      </header>
      <div className="lab-controls">
        <label>Window
          <select value={days} onChange={e => { setDays(Number(e.target.value)); setDay(undefined); }}>
            {[14, 30, 60, 90, 180, 365].map(n => <option key={n} value={n}>{n} days</option>)}
          </select>
        </label>
        {!compare && <label>Session (ET)
          <select disabled={!sessions.length || loading} value={day ?? data?.day ?? ""}
            onChange={e => setDay(e.target.value)}>
            {!sessions.length && <option value="">—</option>}
            {sessions.map(date => <option key={date} value={date}>{date}
              {independent ? (researchDays.includes(date) ? " · study" : "") : (data?.modelSessions?.includes(date) ? " · model picks" : "")}
            </option>)}
          </select>
        </label>}
        {!compare && current && latest && current.day !== latest ?
          <button type="button" className="ghost-btn" disabled={loading} onClick={() => setDay(latest)}>
            {independent ? "Latest research session" : "Latest model proposals"}
          </button> : null}
        {compare && current && <p>Planned entry dates from {current.start} to {current.end} ET</p>}
        <button type="button" className="ghost-btn" disabled={loading} onClick={reload}>
          {compare ? "Refresh comparison" : independent ? "Refresh saved research" : "Rerun checks"}
        </button>
      </div>
      {error ? <ErrorState message={error} onRetry={reload} />
        : loading || !current ? <Spinner label="Reading saved Scout evidence…" />
        : compare ? <Comparison metrics={current.metrics} />
        : independent ? <IndependentTab key={current.day} research={current.independent} />
        : <Session key={current.day} research={current.research} />}
    </section>
  );
}

function Session({ research }: { research: ScoutLab["research"] }) {
  const { candidates, runs, notes, version } = research;
  const [id, setId] = useState(candidates[0]?.id);
  const selected = candidates.find(c => c.id === id) ?? candidates[0];
  return (
    <>
      {selected ? (
        <div className="lab-session">
          <div className="panel lab-list">
            <div className="panel-head">Candidates <span className="sub">{candidates.length}</span></div>
            <div className="lab-picks" role="group" aria-label="Saved candidates">
              {candidates.map(c => (
                <button type="button" key={c.id} aria-pressed={c === selected} onClick={() => setId(c.id)}>
                  <span className="lab-row"><b>{c.ticker}</b> {laneName(c.lane)}</span>
                  <span className="lab-row">{original[c.original]}<Mark state={c.verdict} /></span>
                </button>
              ))}
            </div>
            <label className="lab-select">Candidate · {candidates.length} saved
              <select value={selected.id} onChange={e => setId(e.target.value)}>
                {candidates.map(c => <option key={c.id} value={c.id}>{c.ticker} · {laneName(c.lane)} · {original[c.original]}</option>)}
              </select>
            </label>
          </div>
          <article key={selected.id} className="lab-candidate" aria-label={selected.ticker + " evidence"}>
            <div className="panel">
              <div className="panel-body">
                <div className="lab-row">
                  <h3><strong>{selected.ticker}</strong> · {laneName(selected.lane)}</h3>
                  <div className="lab-flow">Proposal · {original[selected.original]} <span aria-hidden="true">→</span>
                    Replay <Mark state={selected.verdict} />
                  </div>
                </div>
                <p className="lab-summary">{selected.summary}</p>
                <Notes lines={selected.reasons.filter(reason => reason !== selected.summary)} />
                {(selected.thesis || selected.invalidation) && (
                  <dl className="lab-thesis">
                    <div><dt>Original thesis</dt><dd>{selected.thesis || "No thesis saved"}</dd></div>
                    <div><dt>What would invalidate it</dt><dd>{selected.invalidation || "No condition saved"}</dd></div>
                  </dl>
                )}
              </div>
              {!!selected.citations?.length && <details className="panel-body">
                <summary>Matched evidence · {selected.citations.length}</summary>
                <ul>{selected.citations.map(c => <li key={c.id}>
                  <code>{c.id}</code> {c.tool} · {c.quote}
                </li>)}</ul>
              </details>}
              <div className="panel-head">Specialist checks
                <span className="sub">{selected.evidenceCount} matched {selected.evidenceCount === 1 ? "citation" : "citations"}</span>
              </div>
              {selected.skills.map(skill => (
                <div className="lab-skill" key={skill.name}>
                  <div><Mark state={skill.state} /><b>{skill.title}</b></div>
                  <div><p>{skill.detail}</p>
                    {!!skill.sources.length && <div className="lab-sources">Sources
                      {skill.sources.map((s, i) => <code key={i}>{s}</code>)}
                    </div>}
                  </div>
                </div>
              ))}
            </div>
            {selected.plan && <WhatIf plan={selected.plan} />}
          </article>
        </div>
      ) : (
        <div className="panel"><EmptyState art={false} title="No candidates to replay"
          hint="Try a different session or a longer window. Lane comparisons use the full window." /></div>
      )}
      <div className="panel panel-body">
        <h3>Session record <span className="muted">· {version}</span></h3>
        {runs.map((run, i) => (
          <div key={i} className="lab-run">
            <b>{laneName(run.lane)}</b><span>{run.status.replaceAll("_", " ")}</span>
            {run.model && <span>{run.model}</span>}
            {run.promptVersion && <span>Prompt {run.promptVersion}</span>}
            <span>{run.toolCalls} tool calls</span>
            {run.costUsd != null && <span>Original cost {fmtCcy(run.costUsd, "USD", 3)}</span>}
          </div>
        ))}
        <Notes lines={notes} />
      </div>
    </>
  );
}

function Notes({ lines }: { lines: string[] }) {
  return lines.length ? <ul>{lines.map((s, i) => <li key={i}>{s}</li>)}</ul> : null;
}
function Mark({ state }: { state: ScoutLabCandidate["verdict"] | ScoutLabSkill["state"] }) {
  return <span className="lab-mark" data-state={state}>{markLabel[state]}</span>;
}

/** Local arithmetic only. Never change the saved reference or send hypothetical prices to the server. */
function WhatIf({ plan }: { plan: Plan }) {
  const { reference, stop, targets, horizon, kind } = plan;
  const [raw, setRaw] = useState(String(reference));
  const entry = Number(raw);
  const target = targets[0];
  if (!Number.isFinite(target) || target <= stop) {
    return <div className="panel panel-body">The saved plan has no first target above the stop. A comparison is unavailable.</div>;
  }
  const valid = raw !== "" && Number.isFinite(entry) && entry > stop && entry < target;
  const ratio = valid ? (target - entry) / (entry - stop) : null;
  return (
    <section className="panel panel-body" aria-label="What-if calculator">
      <div className="lab-row"><h3>What if the entry changed?</h3>
        <p>{kind.replaceAll("_", " ")} · {horizon} {horizon === 1 ? "session" : "sessions"} · reference {price(reference)}</p>
      </div>
      <div className="lab-whatif">
        <label>Hypothetical entry
          <input type="number" inputMode="decimal" step="any" value={raw} aria-invalid={!valid}
            onChange={e => setRaw(e.target.value)} />
        </label>
        <button type="button" className="ghost-btn" onClick={() => setRaw(String(reference))}>Reset</button>
        <div className="lab-range">
          <div className="lab-row"><span>Stop {price(stop)}</span><span>First target {price(target)}</span></div>
          <div className="lab-track" aria-hidden="true">{valid &&
            <i style={{ left: ((entry - stop) / (target - stop)) * 100 + "%" }} />}</div>
        </div>
        <output>{ratio == null ? "—" : ratio.toFixed(2) + "R"}</output>
      </div>
      {targets.length > 1 && <p>Other saved targets · {targets.slice(1).map(price).join(" · ")}</p>}
      {valid ? <p>R compares the distance to the first target with the distance to the stop, before costs. Changes stay on this screen.</p>
        : <p className="lab-caution" role="alert">Enter a price above the stop and below the first target.</p>}
    </section>
  );
}

function Comparison({ metrics }: { metrics: ScoutLab["metrics"] }) {
  const { matched: m, lanes, paper, paperBySource, notes } = metrics;
  return (
    <>
      <section className="panel panel-body">
        <h3>Claude minus its random twin</h3>
        <p>Pairs require two closed trades with known risk. The same-session mean also requires both entries on the same trading day. These comparisons alone cannot establish an edge.</p>
        <dl className="lab-pairs">
          <div><dt>Same-session mean</dt><dd>{risk(m.meanDiffR)}</dd><span>{m.pairs} {m.pairs === 1 ? "pair" : "pairs"} · {m.sessions} {m.sessions === 1 ? "session" : "sessions"}</span></div>
          <div><dt>All eligible pairs</dt><dd>{risk(m.validClosedMeanDiffR)}</dd><span>{m.validClosed} with known R · {m.assigned} assigned</span></div>
          <div><dt>Unpaired difference</dt><dd>{risk(m.naiveDiffR)}</dd><span>All valid returns in each lane</span></div>
        </dl>
        {!m.pairs && <p className="lab-caution">No eligible same-session pairs in this window.</p>}
        <Counts title="Excluded from same-session mean" counts={m.excluded} />
      </section>
      <section className="panel">
        <div className="panel-body">
          <h3>Simulated lanes</h3>
          <p>R measures the net result relative to initial risk. Expand a lane for missing results and skipped plans.</p>
        </div>
        {Object.entries(lanes).map(([key, lane]) => <Lane key={key} name={laneName(key)} lane={lane} />)}
      </section>
      <section className="panel">
        <div className="panel-body">
          <h3>Broker paper · saved results</h3>
          <p>Scout’s records only. These figures have no independent statement verification.</p>
        </div>
        <Lane name="All sources" lane={paper} />
        {Object.entries(paperBySource).map(([key, lane]) => <Lane key={key} name={laneName(key)} lane={lane} />)}
      </section>
      <div className="panel panel-body"><h3>How to read the figures</h3>
        <p>A dash means no measurement is available.</p>
        <Notes lines={notes} />
      </div>
    </>
  );
}

function Counts({ title, counts }: { title: string; counts: Record<string, number> }) {
  const entries = Object.entries(counts).filter(([, n]) => n > 0);
  return entries.length ? <div className="lab-run"><b>{title}</b>
    {entries.map(([key, n]) => <span key={key}>{key.replaceAll("_", " ").replace(/([A-Z])/g, " $1").toLowerCase()} · {n}</span>)}
  </div> : null;
}

function Lane({ name, lane }: { name: string; lane: ScoutLabLane }) {
  const fill = lane.fillRate == null ? "—" : Math.round(lane.fillRate * 100) + "%";
  return (
    <details className="lab-lane">
      <summary>
        <b>{name}</b>
        <span>Filled / planned<strong>{lane.filled} / {lane.plans} · {fill}</strong></span>
        <span>Closed<strong>{lane.closed}</strong></span>
        <span>Closed net<strong>{fmtCcy(lane.closedNet)}</strong></span>
        <span>Mean R · n={lane.validR}<strong>{risk(lane.meanR)}</strong></span>
      </summary>
      <div className="lab-run">
        <span>{lane.open} open</span><span>{lane.pending} pending</span><span>{lane.ordering} ordering</span>
        <span>{lane.skipped} skipped</span><span>{lane.unfilled} unfilled</span>
        <span>{lane.missingR} missing R</span><span>{lane.missingNet} missing net</span>
      </div>
      <Counts title="Skipped or unfilled" counts={lane.skipCounts} />
    </details>
  );
}

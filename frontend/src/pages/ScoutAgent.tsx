// Scout agent (2026-10-14, PLAN section 9): a tool-using research agent proposes up to three swing trades each
// morning; code checks and sizes them; simulated research books trade them beside a random twin and the screen.
// This tab shows the scoreboard, the graduation gate, each day's proposals with their cited evidence, and lessons.
import { useEffect, useState } from "react";
import { fmtDateTime, fmtMoney } from "../lib/format";
import type { PaperDiscrepancy } from "../types";
import { useViewport } from "../lib/viewport";
import { useWorkspace } from "../lib/workspace";
import { Collapse, DisclosureHead } from "../components/Collapse";
import { SymIcon } from "../components/SymIcon";
import { EmptyState, ErrorState, Spinner } from "../components/ui";
import { api } from "../lib/api";
import { useAsync } from "../lib/useAsync";
import { useStore } from "../store";
import type { ScoutAgentDiff, ScoutAgentProposal, ScoutAgentRun, ScoutAgentView, ScoutLane } from "../types";

const LANES: { key: string; label: string; note: string }[] = [
  { key: "agent_claude", label: "Agent · Claude", note: "the agent's picks" },
  { key: "agent_gpt", label: "Agent · GPT", note: "same tools, other model" },
  { key: "agent_random", label: "Random twin", note: "a random name per Claude pick, same plan shape" },
  { key: "agent_screen", label: "Screen only", note: "the screen's top names, fixed plan" },
];
const STATUS: Record<string, string> = {
  ok: "proposed", no_trade: "no trade", budget: "budget stop", error: "error", skipped: "skipped", running: "running",
};

function money(v: number | null | undefined) {
  if (v == null) return "—";
  const s = Math.abs(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `${v < 0 ? "−" : v > 0 ? "+" : ""}$${s}`;
}
function rr(v: number | null | undefined, d = 2) {
  if (v == null) return <span className="muted">—</span>;
  return <span className={v > 0 ? "pos" : v < 0 ? "neg" : ""}>{v > 0 ? "+" : v < 0 ? "−" : ""}{Math.abs(v).toFixed(d)}R</span>;
}
function shortDay(d: string | null | undefined) {
  if (!d) return "—";
  const [y, m, day] = d.slice(0, 10).split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, day)).toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" });
}
function diffText(x: ScoutAgentDiff) {
  if (x.diff == null) return <span className="muted">not enough closed trades on both sides</span>;
  return <>{rr(x.diff)} <span className="muted mono-num">95% {x.lo?.toFixed(2)} to {x.hi?.toFixed(2)} · {x.sessions} sessions</span></>;
}

export function AgentTab() {
  const st = useAsync(() => api.scoutAgent(), []);
  useEffect(() => {
    const refresh = () => { if (!document.hidden) st.reload(); };
    const id = window.setInterval(refresh, 120000);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [st.reload]);
  if (st.loading && !st.data) return <Spinner label="loading the agent…" />;
  if (st.error) return <ErrorState message={st.error} onRetry={st.reload} />;
  const v = st.data as ScoutAgentView;
  return (
    <>
      <PaperAccount v={v} onReload={st.reload} />
      {!v.readOnlyPreview && <Permissions v={v} onReload={st.reload} />}
      <Today v={v} onReload={st.reload} />
      <Scoreboard v={v} />
      <Gate v={v} />
      <Runs runs={v.runs.filter((r) => r.lane !== "review")} />
      <Positions lanes={v.lanes} />
      <Lessons v={v} />
    </>
  );
}

const sourceNames: Record<string, string> = {
  paper_screen: "Independent paper screen", agent_screen: "Screen", agent_claude: "Claude", agent_gpt: "GPT", unknown: "Unattributed",
};
const skipNames: Record<string, string> = {
  capacity: "At capacity", limit: "Limit expired", reconciliation: "Awaiting reconciliation", gateway: "Paper Gateway unavailable",
  window: "Window missed", spread: "Spread too wide", unfilled: "Unfilled", other: "Other skips",
};

function Discrepancy({ item }: { item: PaperDiscrepancy }) {
  const { brokerQty: qty, observedStops: stops } = item;
  return <div className="scout-lot">
    <div><strong>{item.ticker}</strong> · {item.entryDate} · {item.reason}</div>
    <div>Scout {item.qty ?? "—"} · Broker {qty ?? "unknown"}</div>
    <div>
      {stops == null ? "Stop status unavailable" : !stops.length
        ? "No stop seen in this session" : stops.map((s, i) => (
          <div key={i}>
            {s.remaining} × ${fmtMoney(s.price)} · {s.tif} · {s.status}
            <div className={s.localStatus === "CANCELLED" ? "neg" : "muted"}>
              {s.localStatus ? `Matching order in Zargar · ${s.localStatus}` : "No matching local reference"}
            </div>
          </div>
        ))}
    </div>
    {qty === 0 && <div className="scout-exit-note">No shares reported. Check the statement for the exit or adjustment.</div>}
  </div>;
}

function PaperAccount({ v, onReload }: { v: ScoutAgentView; onReload: () => void }) {
  const lane = v.paper?.lane;
  const priceLabel = (value: number | null) => value == null ? "—" : "$" + fmtMoney(value);
  const actual = lane?.brokerResults;
  const warning = v.paper ? v.paper.routeWarning : "Paper status unavailable";
  const blocked = !!lane?.unresolved;
  const net = actual?.closedNet;
  const reasons = Object.entries(actual?.skipCounts ?? {});
  return (
    <section className="panel mb scout-paper" aria-label="Scout broker paper account">
      <div className="panel-head">Broker paper account
        {v.paperSelection === "independent" && <span className="status-pill ok">Paper ranks independently</span>}
        {v.paperMode && <span className="status-pill dim">{v.paired ? "Separate gateways" : "Single gateway"}</span>}
        <span style={{flex:1}} />
        <button type="button" className="chip-btn" onClick={onReload}>Refresh</button>
      </div>
      <div className="panel-body">
        <div className="scout-paper-line">
          {warning && <strong className={v.readOnlyPreview ? "muted" : "neg"} role="status">{warning}</strong>}
          {v.paperMode && <span className="muted">Paper routing {v.paperMode === "follow"
            ? v.paired ? "off until selected" : "follows real routing" : v.paperMode} · Last sync {fmtDateTime(v.lastPaperSync)}</span>}
        </div>
        {v.paired && !v.readOnlyPreview && v.protection?.issue?.includes("sign-in") &&
          <p className="scout-exit-note">Open IB Gateway in Paper Trading mode. Wait for a fresh account sync before relying on holdings or stops. Missed entries stay skipped after the morning window.</p>}
        {lane && <>
          {blocked && <div role="alert" className="scout-review">
            <b>New paper entries blocked · {lane.unresolved} to reconcile</b>
            {lane.unresolvedTrades?.map((t, i) => <Discrepancy key={i} item={t} />)}
            <div className="muted">Check holdings and orders at the broker. These positions still count toward the cap.</div>
          </div>}
          <div className="scout-paper-grid">
            <div><span>Closed after fees · USD</span>
              <b className={net == null ? "" : net < 0 ? "neg" : net > 0 ? "pos" : ""}>{money(actual?.closedNet)}</b>
              <small>{actual?.matched ?? 0} of {lane.closed} closed trades matched</small></div>
            <div><span>Commissions</span>
              <b>{actual?.commissions != null ? "$" + fmtMoney(actual.commissions) : "—"}</b>
              <small>Matched round trips</small></div>
            <div><span>Closed-trade drawdown</span>
              <b>{actual?.closedDrawdown != null ? "$" + fmtMoney(actual.closedDrawdown) : "—"}</b>
              <small>From realized peak</small></div>
            <div><span>Profitable trades</span>
              <b>{actual?.matched ? `${actual.wins} / ${actual.matched}` : "—"}</b>
              <small>After fees</small></div>
          </div>
          <div className="scout-paper-line">
            <span>Last entry {fmtDateTime(actual?.lastFill)}</span>
            {actual?.sessions != null && <span>{actual.sessions} entry sessions since {actual.firstSession}</span>}
            <span>{lane.open} open · {lane.pending ?? 0} pending · {lane.skipped} skipped or unfilled</span>
          </div>
          {v.protection?.issue && <div className="scout-review" role="status">{v.protection.issue}</div>}
          {!!v.protection?.positions.length && <section aria-label="Paper exit protection">
            <h3>Exit protection</h3>
            <p className="muted">Paper broker observation · {fmtDateTime(v.protection.observedAt)}</p>
            {v.protection.positions.map(p => <div key={p.ticker} className="scout-review">
              <div className="scout-paper-line">
                <strong>{p.ticker}</strong>
                <span className={p.verified ? "pos" : "neg"}>{p.verified ? "Stop verified" : "Stop unconfirmed"}</span>
                <span>{p.manager === "released" ? "Broker stop only" : "Manager · " + p.manager}</span>
              </div>
              {p.review && <div className="scout-exit-note">{p.review}</div>}
              <div className="scout-paper-line">
                <span>Shares {p.brokerQty ?? "—"}</span><span>Mark {priceLabel(p.mark)}</span>
                <span>Stop {priceLabel(p.brokerStop)}</span>
                <span>Distance to stop {money(p.distanceUsd)}</span>
              </div>
              <div className="muted">Session {p.sessions ?? "—"} of {p.horizon}
                {p.targets.length > 0 && <> · Targets {p.targets.map(priceLabel).join(" / ")}
                  {p.mark != null && <> · Mark at or above {p.aboveTargets} of {p.targets.length}</>}</>}
              </div>
            </div>)}
            <p className="muted">Distances use the latest available mark. Stop fills can differ. Released holdings have no automatic profit-taking.</p>
          </section>}
          {!!lane.brokerHeld?.length && <div className="muted">
            Broker stops only · {lane.brokerHeld.map(x => x.ticker + " × " + x.qty + " at " + priceLabel(x.price)).join(" · ")}.
            These holdings count toward the position limit. Scout will not replace their stops.
          </div>}
          {actual && <div className="scout-source-summary">
            {Object.entries(actual.sources).map(([source, result]) => (
              <span key={source}><b>{sourceNames[source] ?? source}</b> {result.filled}/{result.plans} plans filled</span>
            ))}
          </div>}
          {reasons.length > 0 && <details><summary>Why plans did not fill</summary>
            <div className="scout-source-summary">
              {reasons.map(([k,n]) => <span key={k}>{skipNames[k] ?? k} <b>{n}</b></span>)}
            </div>
          </details>}
          <div className="muted">{lane.realizedEstimated === false ? "Recorded fees" : "Fee estimate"} · Closed {money(lane.realizedNet)}
            {" · "}{lane.totalNet == null ? "Total unavailable" : "Estimated total " + money(lane.totalNet)}</div>
          {lane.openTrades.map(t => <div key={t.id}>{t.ticker} · {t.qty} shares · {money(t.openNetPnl)} estimated</div>)}
        </>}
        {v.paper && !lane && <div className="muted">No paper plans recorded yet.</div>}
      </div>
    </section>
  );
}

function Permissions({ v, onReload }: { v: ScoutAgentView; onReload: () => void }) {
  const portfolios = useStore(s => s.portfolios);
  const user = useStore(s => s.auth.user);
  const { isDesktop } = useViewport();
  const ws = useWorkspace();
  const [pid, setPid] = useState("");
  const [lane, setLane] = useState("claude");
  const [cap, setCap] = useState("");
  const [risk, setRisk] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const change = async (fn: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await fn(); setConfirm(""); onReload(); }
    catch (e) { setError(String(e)); }
    finally { setBusy(false); }
  };
  const g = v.permission;
  if (!v.paperMode) return null;
  return <section className="panel mb">
    <div className="panel-head">Scout controls</div>
    <div className="panel-body">
      <div className="scout-paper-line">
        <button className="chip-btn" disabled={busy} onClick={() => change(() => api.patchSettings({"techniques.scout.alerts_enabled": !v.alertsEnabled}))}>
          {v.alertsEnabled ? "Turn off idea alerts" : "Enable idea alerts"}
        </button>
        {isDesktop && <label>Broker paper entries{" "}
          <select value={v.paperMode} disabled={busy} onChange={e => {
            const mode = e.target.value;
            if (mode === "off" || window.confirm("Change routing for all broker paper entries? Existing exits continue.")) {
              void change(() => api.patchSettings({"trading.paper_mode": mode}));
            }
          }}>
            <option value="follow">{v.paired ? "Off until selected" : "Follow real routing"}</option>
            <option value="off">Off</option>
            {v.paired && <option value="scout">Scout only</option>}
            <option value="on">Independent · All techniques</option>
          </select></label>}
      </div>
      <div className="muted">Alerts are informational. Changing the view never grants permission.</div>
      {g ? <div role="alert">
        <b>Live authorization · {g.lane} · {g.symbol ?? "waiting for a new idea"}</b>
        <div>{portfolios.find(p => p.id === g.portfolioId)?.name ?? "Account unavailable"} · One share · Max ${g.cap} · Planned risk ${g.risk} · Ends {new Date(g.expires).toLocaleString()}</div>
        <button className="danger-btn" disabled={busy} onClick={() => change(() => api.post("/api/scout/permission/revoke"))}>Revoke new entries</button>
        <div>Check Standing orders for any order already sent. Revocation leaves working orders and exits intact.</div>
      </div> : <div>Automatic real-money entries off</div>}
      {!g && isDesktop && ws === "live" && v.paired && user && v.paper && !v.paper.lane?.unresolved && (
        <details>
          <summary>Review one live authorization</summary>
          <p>Real money. The first eligible new limit idea from this model can buy one share today after 10:00 ET. Authorization ends by 15:30 ET or earlier on short days. Target and stop percentages use the first target and planned stop relative to the limit. Actual losses can exceed planned risk. Existing orders can remain working after expiry.</p>
          <div style={{display:"flex", flexWrap:"wrap", gap:12}}>
            <label>Account <select value={pid} onChange={e => {setPid(e.target.value);setConfirm("");}}>
              <option value="">Choose a USD real account</option>
              {portfolios.filter(p => p.kind === "live" && p.venue === "ibkr" && !p.archived && p.baseCurrency === "USD")
                .map(p => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select></label>
            <label>Model <select value={lane} onChange={e => {setLane(e.target.value);setConfirm("");}}>
              <option value="claude">Claude</option><option value="gpt">GPT</option>
            </select></label>
            <label>Max spend USD <input type="number" min="0" step="0.01" value={cap} onChange={e => {setCap(e.target.value);setConfirm("");}} /></label>
            <label>Planned risk USD <input type="number" min="0" step="0.01" value={risk} onChange={e => {setRisk(e.target.value);setConfirm("");}} /></label>
            <label>Type AUTHORIZE ONE LIVE SHARE <input autoComplete="off" value={confirm} onChange={e => setConfirm(e.target.value)} /></label>
            <button className="danger-btn" disabled={busy || !pid || !(+cap > +risk && +risk > 0) || confirm !== "AUTHORIZE ONE LIVE SHARE"}
              onClick={() => change(() => api.post("/api/scout/permission", {portfolioId:pid, lane, cap:+cap, risk:+risk, confirm}))}>Authorize real money</button>
          </div>
        </details>)}
      {error && <div className="neg" role="alert">{error}</div>}
    </div>
  </section>;
}

function Today({ v, onReload }: { v: ScoutAgentView; onReload: () => void }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const last = v.runs.find((r) => r.lane !== "review");
  const day = last?.day;
  const todays = v.runs.filter((r) => r.day === day && r.lane !== "review");
  const at = v.schedule.find((j) => j.name === "scout_agent")?.at ?? "07:30";
  const run = async () => {
    setBusy(true); setErr(null);
    try { await api.scoutAgentRunNow(); setTimeout(onReload, 4000); } catch (e) { setErr(String(e)); } finally { setBusy(false); }
  };
  return (
    <div className="panel mb">
      <div className="panel-head">Agent <span className="sub">{v.enabled ? `runs at ${at} ET${v.limitEnd ? " · limit checks through " + v.limitEnd + " ET on full sessions" : ""}` : "off (techniques.scout.agent_enabled)"}</span>
        <span style={{ flex: 1 }} />
        {!v.readOnlyPreview && v.enabled && <button className="chip-btn" disabled={busy} onClick={run}>{busy ? "starting…" : "Run now"}</button>}
      </div>
      <div className="panel-body">
        {err && <div className="neg">{err}</div>}
        {!todays.length ? <span className="muted">{v.enabled ? "No agent run recorded yet." : "Scheduled agent runs are off."}</span> : (
          <div className="scout-agent-today">
            <span className="muted">{shortDay(day)}</span>
            {todays.map((r) => {
              const picks = r.proposals.filter((p) => p.check.ok).map((p) => p.ticker);
              return (
                <span key={r.id} className="scout-agent-chip">
                  <b>{r.lane === "claude" ? "Claude" : "GPT"}</b> {STATUS[r.status] ?? r.status}
                  {picks.length ? `: ${picks.join(", ")}` : ""}
                  <span className="muted mono-num"> · {r.toolCalls} tools · ${r.costUsd.toFixed(2)}</span>
                </span>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}

function Scoreboard({ v }: { v: ScoutAgentView }) {
  const sc = v.scorecard;
  return (
    <div className="panel mb">
      <div className="panel-head">Simulation results <span className="sub">closed trades, after fees · R = result ÷ planned risk · sample from {shortDay(sc.sampleStart)}</span></div>
      <div className="scout-agent-scroll"><table className="tbl">
        <thead><tr><th>Book</th><th className="num">Closed</th><th className="num">Mean R</th><th className="num">Hit</th>
          <th className="num">vs SPY</th><th className="num">Net</th><th className="num">Open</th></tr></thead>
        <tbody>
          {LANES.map((l) => {
            const s = sc.lanes[l.key];
            if (!s) return null;
            return (
              <tr key={l.key}>
                <td><b>{l.label}</b> <span className="muted">{l.note}</span></td>
                <td className="num mono-num">{s.closed}</td>
                <td className="num mono-num">{rr(s.meanR)}</td>
                <td className="num mono-num">{s.hitRate == null ? "—" : `${Math.round(s.hitRate * 100)}%`}</td>
                <td className="num mono-num">{s.meanExcessVsSpy == null ? "—" : `${s.meanExcessVsSpy >= 0 ? "+" : "−"}${Math.abs(s.meanExcessVsSpy * 100).toFixed(1)}%`}</td>
                <td className={`num mono-num ${s.netPnl > 0 ? "pos" : s.netPnl < 0 ? "neg" : ""}`}>{s.closed ? money(s.netPnl) : "—"}</td>
                <td className="num mono-num muted">{s.open}{s.pending ? ` +${s.pending} pending` : ""}</td>
              </tr>
            );
          })}
        </tbody>
      </table></div>
      <div className="panel-body scout-agent-diffs">
        <div>Claude minus random: {diffText(sc.gate.agentVsRandom)}</div>
        <div>Claude minus screen: {diffText(sc.vsScreen)}</div>
        <div>GPT minus random: {diffText(sc.gptVsRandom)}</div>
      </div>
    </div>
  );
}

function Gate({ v }: { v: ScoutAgentView }) {
  const g = v.scorecard.gate;
  return (
    <div className="panel mb">
      <div className="panel-head">Graduation gate <span className="sub">{g.verdict} · passing it only allows the next step to be decided</span></div>
      <div className="panel-body">
        {g.checks.map((c) => (
          <div key={c.name} className="scout-agent-check">
            <span className={c.ok ? "pos" : "muted"} aria-label={c.ok ? "met" : "not met"}>{c.ok ? "✓" : "○"}</span>
            <span>{c.name}</span>
            <span className="muted mono-num">need {c.need} · have {c.have == null ? "—" : c.have}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function Runs({ runs }: { runs: ScoutAgentRun[] }) {
  const [open, setOpen] = useState<string | null>(runs[0]?.id ?? null);
  if (!runs.length) return <EmptyState title="No agent runs yet" hint="The agent runs each session morning before the open." art={false} />;
  return (
    <div className="panel mb">
      <div className="panel-head">Runs and proposals <span className="sub">every proposal with the code checks' verdict and the tool results it quoted</span></div>
      {runs.map((r) => (
        <div key={r.id} className="scout-agent-run">
          <DisclosureHead open={open === r.id} onToggle={() => setOpen(open === r.id ? null : r.id)}>
            <span>{shortDay(r.day)}</span> <b>{r.lane === "claude" ? "Claude" : "GPT"}</b>
            <span className="muted"> {STATUS[r.status] ?? r.status} · {r.proposals.filter((p) => p.check.ok).length} of {r.proposals.length} accepted · {r.toolCalls} tool calls · ${r.costUsd.toFixed(2)}</span>
          </DisclosureHead>
          <Collapse open={open === r.id}><RunBody r={r} /></Collapse>
        </div>
      ))}
    </div>
  );
}

function RunBody({ r }: { r: ScoutAgentRun }) {
  const [tx, setTx] = useState<ScoutAgentRun | null>(null);
  const [showTx, setShowTx] = useState(false);
  const loadTx = async () => { setShowTx(!showTx); if (!tx) setTx(await api.scoutAgentRun(r.id)); };
  return (
    <div className="scout-agent-body">
      {r.reason && <div className="muted mb">{r.reason}</div>}
      {r.proposals.map((p, i) => <ProposalCard key={i} p={p} />)}
      {!r.proposals.length && <div className="muted">No proposals.</div>}
      <button className="link-btn" onClick={loadTx}>{showTx ? "hide" : "show"} the tool calls</button>
      {showTx && tx?.transcript && (
        <div className="scout-agent-tx">
          {tx.transcript.map((t) => (
            <details key={t.id}><summary><b>{t.id}</b> {t.tool} {t.args?.ticker ? String(t.args.ticker) : ""}</summary><pre>{t.text}</pre></details>
          ))}
        </div>
      )}
    </div>
  );
}

function ProposalCard({ p }: { p: ScoutAgentProposal }) {
  const c = p.check;
  const plan = c.plan;
  return (
    <div className={`scout-agent-prop ${c.ok ? "" : "refused"}`}>
      <div className="scout-agent-prop-head">
        <SymIcon sym={p.ticker} size={18} /><b>{p.ticker}</b>
        <span className={c.ok ? "pos" : "neg"}>{c.ok ? "accepted" : "refused"}</span>
        {plan && <span className="muted mono-num">
          {plan.entry.kind === "limit" ? `limit ${plan.entry.limit?.toFixed(2)}` : `now ~${plan.entry.ref.toFixed(2)}`} · stop {plan.stop.toFixed(2)} ({plan.stopAtr.toFixed(1)} ATR)
          · targets {plan.targets.map((t, i) => `${t.toFixed(2)} (${plan.targetsR[i]?.toFixed(1)}R)`).join(", ")} · {plan.horizon} sessions · conviction {plan.conviction}
        </span>}
        {p.twin?.ticker && <span className="muted">· random twin {p.twin.ticker}</span>}
      </div>
      {plan?.thesis && <div>{plan.thesis}</div>}
      {c.ok && <div className="muted">Trade Check · {p.tradeCheck?.summary ?? "Unavailable at proposal time"}</div>}
      {plan?.invalidation && <div className="muted">Wrong if: {plan.invalidation}</div>}
      {!c.ok && <div className="neg">{c.reasons.join("; ")}</div>}
      {c.notes.length > 0 && <div className="muted">{c.notes.join("; ")}</div>}
      {c.evidence.length > 0 && (
        <ul className="scout-agent-ev">
          {c.evidence.map((e, i) => <li key={i}><span className="muted mono-num">{e.resultId}</span> “{e.quote}”{e.point ? <span className="muted"> — {e.point}</span> : null}</li>)}
        </ul>
      )}
      {c.droppedEvidence.length > 0 && <div className="muted">{c.droppedEvidence.length} evidence item(s) dropped: {c.droppedEvidence.map((d) => d.why).join("; ")}</div>}
    </div>
  );
}

function Positions({ lanes }: { lanes: ScoutLane[] }) {
  const openPortfolios = useStore((s) => s.openPortfolios);
  const rows = lanes.flatMap((l) => [...l.openTrades, ...l.closedTrades.slice(-10)].map((t) => ({ l, t })));
  if (!rows.length) return null;
  return (
    <div className="panel mb">
      <div className="panel-head">Trades <span className="sub">open, and the last closed per book</span></div>
      <div className="scout-agent-scroll"><table className="tbl"><tbody>
        {rows.map(({ l, t }) => (
          <tr key={t.id}>
            <td><b>{t.ticker}</b></td>
            <td className="muted">{LANES.find((x) => x.key === l.lane)?.label ?? l.label}</td>
            <td className="muted">{shortDay(t.entryDate)}</td>
            <td className="muted mono-num">{t.qty} @ {t.entryPrice?.toFixed(2)} · stop {t.stopPrice?.toFixed(2)}
              {t.exitPrice != null ? ` → ${t.exitPrice.toFixed(2)} (${t.exitReason ?? ""})` : t.mark != null ? ` · now ${t.mark.toFixed(2)}` : ""}</td>
            <td className="num mono-num">{money(t.netPnl ?? t.openNetPnl ?? null)}</td>
            <td>{l.portfolioId && <button className="link-btn" onClick={() => openPortfolios(l.portfolioId!)}>book</button>}</td>
          </tr>
        ))}
      </tbody></table></div>
    </div>
  );
}

function Lessons({ v }: { v: ScoutAgentView }) {
  return (
    <div className="panel mb">
      <div className="panel-head">Lessons <span className="sub">written by the weekly review from closed cases; supplied from the next week's first session</span></div>
      <div className="panel-body">
        {!v.lessons.length ? <span className="muted">None yet. The first review needs at least four closed picks.</span> :
          v.lessons.map((x) => (
            <div key={x.id} className={`scout-agent-lesson ${x.status}`}>
              <span>{x.text}</span>
              <span className="muted"> · {x.cases.length} cases · {x.status === "active" ? `from ${shortDay(x.effectiveFrom)}` : `retired ${shortDay(x.retiredFrom)}`}</span>
            </div>
          ))}
      </div>
    </div>
  );
}

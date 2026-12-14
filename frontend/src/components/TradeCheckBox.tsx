import { useState } from "react";
import { api } from "../lib/api";

/** Trade check (2026-12-06): the odds of a swing buy before it goes in - information only, never a gate.
 *  GET /api/trade-check/{symbol}: 10,000 simulated paths of the holding window from the stock's own days
 *  (full history and the last 60 sessions), the same stop replayed on every past day, headlines, next earnings. */

type MC = { stopFirst: number; targetFirst: number; neither: number; p10: number; median: number; p90: number };
export type TradeCheck = {
  summary?: string; symbol?: string; stopPct?: number; days?: number;
  snapshot?: { price: number; dayMovePct: number | null; m1Pct: number | null; vol20Pct: number | null; fromHigh1yPct: number };
  monteCarlo?: MC; monteCarloRecent?: MC | null;
  history?: { entries: number; stopFirst?: number; endedUp?: number; meanPct?: number };
  news?: { at: string; title: string; tags: string[]; link: string }[];
  nextEarnings?: string | null; earningsInHold?: string | null; error?: string;
};

const pct = (x?: number | null, d = 0) => (x == null ? "—" : `${(x * 100).toFixed(d)}%`);
const sp = (x?: number | null) => (x == null ? "—" : `${x > 0 ? "+" : ""}${x.toFixed(1)}%`);

export function TradeCheckResult({ c }: { c: TradeCheck }) {
  if (c.error) return <div className="so-err">{c.error}</div>;
  const mc = c.monteCarlo, rc = c.monteCarloRecent, s = c.snapshot, h = c.history;
  const worse = rc && mc && rc.stopFirst > mc.stopFirst;
  return (
    <div className="tc-result">
      <div className="tc-line"><b>{c.symbol}</b> {s && <span className="so-dim">${s.price.toFixed(2)} · day {sp(s.dayMovePct)} · 1m {sp(s.m1Pct)} · moves ~{s.vol20Pct?.toFixed(1)}%/day</span>}</div>
      {mc && (
        <table className="tbl tc-tbl">
          <thead><tr><th /><th>{c.stopPct}% stop hit in {c.days}d</th><th>median</th><th>bad (p10)</th><th>good (p90)</th></tr></thead>
          <tbody>
            <tr><td>full history</td><td>{pct(mc.stopFirst)}</td><td>{sp(mc.median)}</td><td>{sp(mc.p10)}</td><td>{sp(mc.p90)}</td></tr>
            {rc && <tr className={worse ? "tc-warn" : ""}><td>last 60 days</td><td>{pct(rc.stopFirst)}</td><td>{sp(rc.median)}</td><td>{sp(rc.p10)}</td><td>{sp(rc.p90)}</td></tr>}
          </tbody>
        </table>
      )}
      {h && h.entries > 0 && <div className="so-dim">Past entries ({h.entries}): stop hit {pct(h.stopFirst)}, ended up {pct(h.endedUp)}, average {sp(h.meanPct)}.</div>}
      <div className="so-dim">Next earnings: {c.nextEarnings ?? "unknown"}{c.earningsInHold ? " — inside the hold" : ""}</div>
      {(c.news ?? []).slice(0, 5).map((n) => (
        <div key={n.link || n.title} className="tc-news">
          <span className="so-dim">{n.at}</span> <a href={n.link} target="_blank" rel="noreferrer">{n.title}</a>
          {n.tags.length > 0 && <span className="so-dim"> · {n.tags.join(", ")}</span>}
        </div>
      ))}
      <div className="so-dim tc-note">Odds from the stock's own past days — not a forecast and not advice.</div>
    </div>
  );
}

export function TradeCheckBox() {
  const [sym, setSym] = useState("");
  const [stop, setStop] = useState("15");
  const [days, setDays] = useState("10");
  const [busy, setBusy] = useState(false);
  const [res, setRes] = useState<TradeCheck | null>(null);
  const run = async () => {
    if (!sym.trim()) return;
    setBusy(true);
    try {
      setRes(await api.get<TradeCheck>(`/api/trade-check/${encodeURIComponent(sym.trim().toUpperCase())}?stopPct=${Number(stop) || 15}&days=${Number(days) || 10}`));
    } catch (e) { setRes({ error: String((e as Error).message) }); }
    setBusy(false);
  };
  return (
    <div className="panel so-plan tc-box">
      <div className="so-plan-head"><div className="so-plan-title"><b>Trade check</b>
        <span className="so-dim">The odds of a buy before it goes in: stop-hit chance, likely outcome, past results, news.</span></div></div>
      <div className="tc-form">
        <input type="text" aria-label="Trade check symbol" autoCapitalize="characters" autoComplete="off" placeholder="Symbol" value={sym} onChange={(e) => setSym(e.target.value)} onKeyDown={(e) => e.key === "Enter" && run()} />
        <label>stop %<input type="number" min={1} max={60} value={stop} onChange={(e) => setStop(e.target.value)} /></label>
        <label>days<input type="number" min={1} max={40} value={days} onChange={(e) => setDays(e.target.value)} /></label>
        <button className="primary-btn" disabled={busy || !sym.trim()} onClick={run}>{busy ? "Checking…" : "Check"}</button>
      </div>
      {res && <TradeCheckResult c={res} />}
    </div>
  );
}

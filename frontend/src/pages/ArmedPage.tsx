import { ExitReview, HoldingExits, useExitReview } from "../components/ExitPlans";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../lib/api";
import { fmtDateTime } from "../lib/format";
import { useStore } from "../store";
import { useWorkspace, workspaceOf } from "../lib/workspace";
import { useDaySeries } from "../lib/useDaySeries";
import type { ArmedPlan } from "../types";
import { InfoTip } from "../components/InfoTip";
import {
  ArmedCard, fleetRank, fmt, nearestPct, pnlCls, WINDOW_SHORT,
} from "../components/technique/ArmedTab";
import { useViewport } from "../lib/viewport";
import { NowView } from "../components/armed/NowView";
import { SymIcon } from "../components/SymIcon";
import { AttentionReview } from "../components/armed/AttentionReview";

/* The Armed hub: every armed plan from every technique, its own page.
   Layout toggle: split (table left, detail pinned right) / strip (chip bar,
   detail full width). Table toggle: dense / rich. Live | History sub-tabs.

   Anti-jump rules learned the hard way: row ORDER is frozen between explicit
   sorts (data refreshes patch values in place), selection never auto-moves
   after first load, and detail updates never touch the scroll position. */

type SubTab = "live" | "history" | "attention";
type Layout = "split" | "strip";
type TableStyle = "dense" | "rich";

function lsGet(k: string, dflt: string): string {
  try { return localStorage.getItem(k) ?? dflt; } catch { return dflt; }
}
function lsSet(k: string, v: string) { try { localStorage.setItem(k, v); } catch { /* private mode */ } }


export function ArmedPage() {
  const allArmed = useStore((s) => s.techniqueArmed);
  const setArmed = useStore((s) => s.setTechniqueArmed);
  const halt = useStore((s) => s.halt);
  const settings = useStore((s) => s.settings);
  const toast = useStore((s) => s.toast);
  const ws = useWorkspace();
  const portfolios = useStore((s) => s.portfolios);
  const pmap = useMemo(() => Object.fromEntries(portfolios.map((p) => [p.id, p])), [portfolios]);
  // Live = plans that can still act (armed/paused). The runner keeps expired and
  // disarmed plans in its list for the day (summary/History) - 22 stale plans
  // that expired on arming showed as "Live 26" against a badge of 4 (2026-09-01).
  const armed = useMemo(() => allArmed.filter((a) => workspaceOf(a.portfolio?.kind) === ws
    && (a.status === "armed" || a.status === "paused")), [allArmed, ws]);
  const otherArmed = allArmed.length - armed.length;

  const pageTab = useStore(s=>s.pageTab);
  const setPageTab = useStore(s=>s.setPageTab);
  const sub: SubTab = pageTab === 'attention' || pageTab === 'history' ? pageTab : 'live';
  const setSub = (tab: SubTab) => setPageTab(tab);
  const exitReview = useExitReview();
  const attention = useMemo(()=>allArmed.filter(a=>a.needsAttention),[allArmed]);
  const [refreshError,setRefreshError] = useState('');
  const [refreshing,setRefreshing] = useState(true);
  const [layout, setLayoutRaw] = useState<Layout>(() => (lsGet("zargar_armed_layout", "split") as Layout));
  const [tstyle, setTstyleRaw] = useState<TableStyle>(() => (lsGet("zargar_armed_table", "dense") as TableStyle));
  const setLayout = (v: Layout) => { setLayoutRaw(v); lsSet("zargar_armed_layout", v); };
  const setTstyle = (v: TableStyle) => { setTstyleRaw(v); lsSet("zargar_armed_table", v); };

  // selection: pick the most interesting plan ONCE; after that only the user moves it
  const [selId, setSelId] = useState<string>("");
  const pickedOnce = useRef(false);
  const focusId = useStore((s) => s.armedFocusRunId);
  const clearFocus = useStore((s) => s.clearArmedFocus);
  useEffect(() => {
    // hand-off from elsewhere (e.g. the Trade chart's armed chip): honor it
    if (focusId) { setSelId(focusId); pickedOnce.current = true; clearFocus(); return; }
    if (pickedOnce.current || !armed.length) return;
    pickedOnce.current = true;
    setSelId(armed.slice().sort((x, y) => fleetRank(x) - fleetRank(y) || nearestPct(x) - nearestPct(y)
      || x.symbol.localeCompare(y.symbol))[0].runId);
  }, [armed, focusId, clearFocus]);
  const selArmed = useMemo(() => armed.find((a) => a.runId === selId)
    ?? (armed.length ? armed[0] : null), [armed, selId]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (sub !== "live") return;
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      const tag = (e.target as HTMLElement)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (armed.length < 2) return;
      const i = Math.max(0, armed.findIndex((a) => a.runId === (selArmed?.runId ?? "")));
      setSelId(armed[(i + (e.key === "ArrowRight" ? 1 : armed.length - 1)) % armed.length].runId);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [armed, selArmed, sub]);

  const { isPhone } = useViewport();
  const [history, setHistory] = useState<any[]>([]);
  const refresh = useCallback(() => {
    setRefreshing(true);
    api.techniqueArmed(isPhone && sub !== 'attention').then(rows=>{setArmed(rows);setRefreshError('');}).catch(e => setRefreshError(String(e.message || e))).finally(()=>setRefreshing(false));
    api.techniqueArmedHistory().then(setHistory).catch(() => undefined);
  }, [setArmed, isPhone, sub]);
  useEffect(() => { refresh(); const id = setInterval(refresh, 30_000); return () => clearInterval(id); }, [refresh]);

  const tradingMode = useWorkspace();   // the VIEW (W6.5)
  const openCount = useMemo(() => armed.reduce((n, a) => n + a.openPositions, 0), [armed]);
  const pnl = useMemo(() => armed.reduce((n, a) => n + (a.realizedPnl ?? 0), 0), [armed]);
  const stopAll = async (flatten: boolean) => {
    if (!confirm(flatten ? "Sell every open armed position at market and disarm all plans?" : "Disarm all armed plans? Open positions stay open.")) return;
    try { const r = await api.techniqueStopAll(flatten); toast("info", `Disarmed ${r.disarmed} plan(s)`); refresh(); }
    catch (e: any) { toast("error", e.message); }
  };

  if (isPhone) {
    return (
      <div className="armed-page armed-page--phone">
        <div className="armed-head">
          <div className="tabs armed-subtabs" role="tablist">
            <button role="tab" aria-selected={sub === "live"} className={sub === "live" ? "active" : ""}
              onClick={() => setSub("live")}>Live{armed.length ? <span className="tab-count">{armed.length}</span> : null}</button>
            <button role="tab" aria-selected={sub === "attention"} className={sub === "attention" ? "active" : ""} onClick={() => setSub("attention")}>Needs review <span className="tab-count">{attention.length + exitReview.length}</span></button>
            <button role="tab" aria-selected={sub === "history"} className={sub === "history" ? "active" : ""}
              onClick={() => setSub("history")}>History</button>
          </div>
        </div>
        {sub === "attention" && <><ExitReview />{(!exitReview.length || attention.length>0) && <AttentionReview plans={attention} refresh={refresh} error={refreshError} loading={refreshing}/>}</>}
        {sub === "live" && <><HoldingExits /><NowView /></>}
        {sub === "history" && <PhoneHistory history={history} pmap={pmap} />}
        {sub === "history" && <MissedByBugPanel />}
      </div>
    );
  }

  return (
    <div className="armed-page">
      <div className="armed-head">
        <div className="tabs armed-subtabs" role="tablist">
          <button role="tab" aria-selected={sub === "live"} className={sub === "live" ? "active" : ""}
            onClick={() => setSub("live")}>Live{armed.length ? <span className="tab-count">{armed.length}</span> : null}</button>
          <button role="tab" aria-selected={sub === "attention"} className={sub === "attention" ? "active" : ""} onClick={() => setSub("attention")}>Needs review <span className="tab-count">{attention.length + exitReview.length}</span></button>
            <button role="tab" aria-selected={sub === "history"} className={sub === "history" ? "active" : ""}
            onClick={() => setSub("history")}>History</button>
        </div>
        {sub === "live" && (
          <div className="armed-viewtoggles">
            {/* page-wide switch only; dense/rich lives on the fleet table it changes (2026-08-26) */}
            <div className="seg" role="group" aria-label="Layout">
              <button className={layout === "split" ? "on" : ""} title="Split view — table left, detail pinned right"
                onClick={() => setLayout("split")}>⫞ split</button>
              <button className={layout === "strip" ? "on" : ""} title="Strip view — symbol chips on top, full-width detail (laptop friendly)"
                onClick={() => setLayout("strip")}>☰ strip</button>
            </div>
          </div>
        )}
      </div>

      {sub === "live" && (
        <>
          <div className="panel mb tq-armed-top">
            <div className="panel-body tq-armed-topbar">
              <div className="tq-armed-kpi"><small>Armed</small><b>{armed.length}</b></div>
              <div className="tq-armed-kpi"><small>In trade</small><b className={openCount ? "pos" : ""}>{openCount}</b></div>
              <div className="tq-armed-kpi"><small>Realized today</small><b className={pnlCls(pnl)}>{fmt(pnl)}</b></div>
              <div className="tq-armed-kpi"><small>Workspace <InfoTip>Everything on this page belongs to the active workspace. PRACTICE = the simulator, fake money. LIVE = your real accounts. Switch it next to HALT in the top bar.</InfoTip></small><b className={tradingMode === "live" ? "neg" : ""}>{tradingMode.toUpperCase()}</b></div>
              <div className="tq-armed-kpi"><small>Kill switch <InfoTip>The big red HALT stops all new buys instantly. Stops and flatten can still sell so you're never trapped.</InfoTip></small><b className={halt.engaged ? "neg" : Object.keys(halt.books ?? {}).length ? "warn" : "pos"}>{halt.engaged ? "ENGAGED" : Object.keys(halt.books ?? {}).length ? `${Object.keys(halt.books ?? {}).length} book halted` : "off"}</b>
                {!halt.engaged && Object.entries(halt.books ?? {}).map(([pid, b]) => (
                  <div key={pid} className="small muted" title={b.reason}>{b.reason} · <button className="link-btn" onClick={() => api.resumeBook(pid).catch(() => undefined)}>release this book</button></div>
                ))}</div>
              <div className="tq-armed-topactions">
                {armed.length > 0 && (
                  <button className="ghost-btn" onClick={() => stopAll(false)}
                    title="Disarm every plan — open positions stay open">Stop all</button>
                )}
                {openCount > 0 && (
                  <button className="ghost-btn neg" onClick={() => stopAll(true)}
                    title="Sell everything the plans hold at market, then disarm every plan">Flatten &amp; stop all</button>
                )}
              </div>
            </div>
          </div>
          {otherArmed > 0 && (
            <div className="panel mb"><div className="panel-body tq-ws-note">
              <b>{otherArmed}</b> plan{otherArmed === 1 ? " is" : "s are"} armed in the <b>{ws === "live" ? "Practice" : "LIVE"}</b> workspace and stay{otherArmed === 1 ? "s" : ""} active —
              switch the workspace (next to HALT) to manage {otherArmed === 1 ? "it" : "them"}.
            </div></div>
          )}
          {armed.length === 0 && (
            <div className="panel mb"><div className="panel-body muted">
              Nothing armed in this workspace. Arm plans from Technique — the graded sheet
              (Check &amp; arm) or any run's <b>Arm for live triggers</b>. Armed plans watch live
              live bars (EM and tips on 1-minute closes, Team2 on 2-minute closes with a 15-minute confirmation) and, depending on mode, alert, propose, or trade.
            </div></div>
          )}

          {armed.length > 0 && layout === "split" && (
            <div className="armed-split">
              <div className="armed-fleet-pane">
                <FleetSortTable armed={armed} selId={selArmed?.runId ?? ""} onSel={setSelId}
                  rich={tstyle === "rich"} onRich={(v) => setTstyle(v ? "rich" : "dense")} />
              </div>
              <div className="armed-detail-pane">
                {selArmed && <ArmedCard key={selArmed.runId} a={selArmed} onChanged={refresh} />}
              </div>
            </div>
          )}
          {armed.length > 0 && layout === "strip" && (
            <>
              <FleetStrip armed={armed} selId={selArmed?.runId ?? ""} onSel={setSelId} />
              {selArmed && <ArmedCard key={selArmed.runId} a={selArmed} onChanged={refresh} />}
            </>
          )}
        </>
      )}

      {sub === "attention" && <><ExitReview />{(!exitReview.length || attention.length>0) && <AttentionReview plans={attention} refresh={refresh} error={refreshError} loading={refreshing}/>}</>}
      {sub === "history" && (
        <><HistoryTable history={history} pmap={pmap} ws={ws} /><MissedByBugPanel /></>
      )}
    </div>
  );
}

/* ------------------------------------------------------------------ strip */

function chipState(a: ArmedPlan): string {
  const inTrade = a.openPositions > 0 || (a.trades ?? []).some((t) => ["open", "working", "submitting"].includes(t.status));
  if (a.needsAttention) return "attn";
  if (inTrade) return "intrade";
  if ((a.trades ?? []).length) return "fired";
  if (a.status !== "armed") return "off";
  const anyLive = (a.triggers ?? []).some((t) => t.status === "waiting" || t.status === "observed");
  return anyLive ? "watching" : "void";
}

function FleetStrip({ armed, selId, onSel }: { armed: ArmedPlan[]; selId: string; onSel: (id: string) => void }) {
  return (
    <div className="armed-strip panel mb" role="tablist" aria-label="Armed plans">
      <div className="panel-body armed-strip-body">
        {armed.map((a) => (
          <button key={a.runId} role="tab" aria-selected={a.runId === selId}
            className={`armed-chip st-${chipState(a)} ${a.runId === selId ? "sel" : ""}`}
            title={`${a.symbol} · ${a.grade ?? "?"} · ${a.summary ?? a.status}`}
            onClick={() => onSel(a.runId)}>
            <SymIcon sym={a.symbol} size={16} /> <b>{a.symbol}</b>{a.grade ? <span className="g">{a.grade}</span> : null}
          </button>
        ))}
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ table */

type SortKey = "symbol" | "grade" | "mode" | "window" | "dist" | "status" | "pnl";
const SORTERS: Record<SortKey, (a: ArmedPlan, b: ArmedPlan) => number> = {
  symbol: (a, b) => a.symbol.localeCompare(b.symbol),
  grade: (a, b) => String(a.grade ?? "Z").localeCompare(String(b.grade ?? "Z")),
  mode: (a, b) => a.config.mode.localeCompare(b.config.mode),
  window: (a, b) => (a.sessionWindowNow ?? "").localeCompare(b.sessionWindowNow ?? ""),
  dist: (a, b) => nearestPct(a) - nearestPct(b),
  status: (a, b) => fleetRank(a) - fleetRank(b),
  pnl: (a, b) => (b.realizedPnl ?? 0) - (a.realizedPnl ?? 0),
};

function FleetSortTable({ armed, selId, onSel, rich, onRich }: {
  armed: ArmedPlan[]; selId: string; onSel: (id: string) => void; rich: boolean; onRich: (rich: boolean) => void;
}) {
  const [sort, setSort] = useState<{ key: SortKey; dir: 1 | -1 }>({ key: "dist", dir: 1 });
  const [q, setQ] = useState("");
  const needle = q.trim().toUpperCase();
  const shorts = armed.filter((a) => nearestTrigger(a) && isShortTrigger(nearestTrigger(a))).length;
  // FROZEN ORDER: recompute only when the sort or the membership changes —
  // never on a data heartbeat, so rows stop leaping around under the cursor
  const memberKey = armed.map((a) => a.runId).sort().join(",");
  const order = useMemo(() => {
    const cmp = SORTERS[sort.key];
    return armed.slice().sort((a, b) => (cmp(a, b) || a.symbol.localeCompare(b.symbol)) * sort.dir)
      .map((a) => a.runId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sort.key, sort.dir, memberKey]);
  const byId = useMemo(() => Object.fromEntries(armed.map((a) => [a.runId, a])), [armed]);
  // A column every row answers the same way is not information — it is noise
  // repeated N times. Those get hoisted into the one line above the table
  // (user 2026-09-04: "CLOSED" and "watching 1" sixteen times each).
  const windows = new Set(armed.map((a) => a.sessionWindowNow));
  const showWindow = windows.size > 1;
  const showGrade = armed.some((a) => a.grade);
  const showPnl = armed.some((a) => Math.abs(a.realizedPnl || 0) >= 0.005);
  const states = armed.map(chipState);
  const showState = states.some((st) => st !== "watching");
  const cols = 3 + (showWindow ? 1 : 0) + (showGrade ? 1 : 0) + (showPnl ? 1 : 0)
    + (showState ? 1 : 0) + (rich ? 1 : 0);
  const counts = states.reduce<Record<string, number>>((m, st) => ({ ...m, [st]: (m[st] ?? 0) + 1 }), {});
  const clickSort = (key: SortKey) =>
    setSort((s) => (s.key === key ? { key, dir: (s.dir * -1) as 1 | -1 } : { key, dir: 1 }));
  const arrow = (key: SortKey) => (sort.key === key ? (sort.dir === 1 ? " ▲" : " ▼") : "");
  const TH = ({ k, children, title }: { k: SortKey; children: any; title?: string }) => (
    <th className="sortable" title={title ?? "Click to sort"} onClick={() => clickSort(k)}>{children}{arrow(k)}</th>
  );
  const shown = needle ? order.filter((id) => byId[id]?.symbol.includes(needle)) : order;
  return (
    <div className="panel armed-fleet-panel">
      {/* the table's own toolbar: filter, what's in it, and the density switch (user's pick 2B) */}
      <div className="panel-head armed-fleet-toolbar">
        <input className="armed-filter" value={q} onChange={(e) => setQ(e.target.value)} placeholder="filter symbols…"
          aria-label="Filter armed plans by symbol" spellCheck={false} />
        <span className="sub">
          {needle ? `${shown.length} of ${armed.length}` : `${armed.length} plan${armed.length === 1 ? "" : "s"}`}
          {" · "}{armed.length - shorts} up · {shorts} down · ← → to move
        </span>
        <div className="seg sm armed-density" role="group" aria-label="Table style">
          <button className={rich ? "" : "on"} title="Compact rows" onClick={() => onRich(false)}>dense</button>
          <button className={rich ? "on" : ""} title="Adds today's price path and the live price" onClick={() => onRich(true)}>rich</button>
        </div>
      </div>
      {/* what every row would otherwise repeat, said once */}
      {!showWindow && (
        <div className="armed-fleet-state">
          <span className={`armed-mkt ${armed[0] ? (WINDOW_SHORT[armed[0].sessionWindowNow]?.[1] ?? "nosetup") : ""}`}>
            {armed[0] ? SESSION_LINE[armed[0].sessionWindowNow] ?? armed[0].sessionWindowNow : ""}
          </span>
          <span className="muted">
            {counts.watching ? `${counts.watching} waiting for their price` : ""}
            {counts.intrade ? ` · ${counts.intrade} in a trade` : ""}
            {counts.fired ? ` · ${counts.fired} already fired today` : ""}
            {counts.void ? ` · ${counts.void} can no longer fire today` : ""}
            {counts.off ? ` · ${counts.off} paused or stopped` : ""}
            {counts.attn ? ` · ${counts.attn} need attention` : ""}
          </span>
        </div>
      )}
      <div className="panel-body armed-fleet-body" style={{ padding: 0 }}>
        <table className={`tq-table tq-fleet armed-fleet ${rich ? "rich" : ""}`}>
          <thead><tr>
            <TH k="symbol">Symbol</TH>
            {showGrade && <TH k="grade" title="Deterministic plan grade — tracked against outcomes (TRADING-RULES 1.2)">Gr</TH>}
            <th title="What has to happen for this plan to buy, and who called it">The plan</th>
            {showWindow && <TH k="window">Window</TH>}
            {rich && <th title="Today's price path">Day</th>}
            <TH k="dist" title="How far the price still has to move before this fires">How close</TH>
            {showState && <TH k="status">State</TH>}
            {showPnl && <TH k="pnl">P&amp;L</TH>}
          </tr></thead>
          <tbody>
            {shown.map((id) => {
              const a = byId[id];
              if (!a) return null;
              return <FleetRow key={id} a={a} sel={id === selId} rich={rich} onSel={() => onSel(id)}
                showWindow={showWindow} showGrade={showGrade} showPnl={showPnl} showState={showState} />;
            })}
            {needle && !shown.length && (
              <tr><td colSpan={cols} className="muted small">No armed plan matches “{q.trim()}”.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** The session state, said once above the table instead of on every row.
    "closed" per row was read as "this plan is closed" (user 2026-09-04). */
const SESSION_LINE: Record<string, string> = {
  prime_open: "Opening window — plans can fire now",
  prime_close: "Closing window — plans can fire now",
  midday: "Mid-day — EM and tip plans watch only until 2:45 PM ET · Team2 plans fire all session (until 3:30 PM ET)",
  extended: "Market closed — resumes 9:30 AM ET",
};

type ArmedTrigger = ArmedPlan["triggers"][number];
const nearestTrigger = (a: ArmedPlan): ArmedTrigger | undefined =>
  (a.triggers ?? []).slice().sort((x, y) => Math.abs(x.distancePct ?? 99) - Math.abs(y.distancePct ?? 99))[0];
const isShortTrigger = (t?: ArmedTrigger) => !!t && (t.direction === "short" || t.kind === "reject" || t.kind === "breakdown");

/** What the plan is waiting for, in words a human uses: the action, the price,
    and who called it. The EM vocabulary (bounce / breakout / reject) became
    wrong the day tips joined this list — every row on 2026-09-04 was a tip
    wearing an EM badge — so the setup word is now a quiet sub-label and the
    headline says what will actually happen. */
const ACTION_AT: Record<string, string> = {
  breakout: "above", breakdown: "below", wedge_break: "above",
  // Team2 pseudo-triggers: a 15m body close beyond the level, then a 2m pullback
  "break PDH": "on a 15m close above", "break PDL": "on a 15m close below",
  scenario_1: "on pullbacks after the break of", scenario_4: "on pullbacks after the break of",
  scenario_2: "on pullbacks after the rejection at", scenario_3: "on pullbacks after the bounce off",
  pm_break_up: "on pullbacks to the pre-market high", pm_break_down: "on pullbacks to the pre-market low",
};
const SETUP_WORD: Record<string, string> = {
  bounce: "off support", breakout: "on a breakout", reject: "off resistance",
  breakdown: "on a breakdown", wedge_break: "on a wedge break", timed: "timed entry",
  "break PDH": "Team2 · calls", "break PDL": "Team2 · puts", scenario_1: "Team2 · calls", scenario_4: "Team2 · puts",
  scenario_2: "Team2 · puts", scenario_3: "Team2 · calls", pm_break_up: "Team2 · calls", pm_break_down: "Team2 · puts",
};
/** "🌟｜eva tip" → "eva"; keeps a branch marker like "1/2" when the tip was split. */
function sourceName(t?: ArmedTrigger, technique?: string): string {
  const raw = (t?.label ?? "").replace(/[\u2000-\u3300\uD83C-\uDBFF\uDC00-\uDFFF]/g, "").trim();
  const cleaned = raw.replace(/^[|｜]\s*/, "").replace(/\s*\btip\b/i, "").trim();
  if (technique === "team2") return "Team2 plan";           // its labels are whole sentences, not a source name
  if (cleaned) return cleaned;
  return technique === "enhanced_market" ? "EM plan" : technique === "team2" ? "Team2 plan" : technique ?? "plan";
}

function PlanCell({ a, t }: { a: ArmedPlan; t?: ArmedTrigger }) {
  if (!t) return <span className="muted small">—</span>;
  const short = isShortTrigger(t);
  const at = ACTION_AT[t.kind] ?? "at";
  return (
    <span className="armed-plan-cell">
      <span className={`armed-act ${short ? "dir-short" : "dir-long"}`}>
        {short ? "▼ Bet down" : "▲ Buy"} {at} <b>{t.entry?.toFixed(2)}</b>
      </span>
      <span className="armed-plan-sub">
        {sourceName(t, a.technique)}{SETUP_WORD[t.kind] ? ` · ${SETUP_WORD[t.kind]}` : ""}
      </span>
    </span>
  );
}

/** How far price still has to travel — as a sentence, not a signed number. */
function DistanceCell({ pct, rich }: { pct?: number; rich: boolean }) {
  if (pct == null) return <span className="muted small">—</span>;
  const word = pct > 0 ? "rise" : "fall";
  const near = Math.abs(pct) <= 0.5;
  // rich stacks the meter UNDER the sentence: side by side they fought for the
  // narrow split pane and the words got clipped (user 2026-09-04)
  return (
    <span className={`armed-dist-cell${rich ? " stacked" : ""}`}>
      <span className={near ? "armed-need near" : "armed-need"}>
        needs to {word} <b>{Math.abs(pct).toFixed(2)}%</b>
      </span>
      {rich && <DistMeter pct={pct} />}
    </span>
  );
}

function FleetRow({ a, sel, rich, onSel, showWindow, showGrade, showPnl, showState }: {
  a: ArmedPlan; sel: boolean; rich: boolean; onSel: () => void;
  showWindow: boolean; showGrade: boolean; showPnl: boolean; showState: boolean;
}) {
  const near = nearestTrigger(a);
  const [wTxt, wCls] = WINDOW_SHORT[a.sessionWindowNow] ?? [a.sessionWindowNow, "nosetup"];
  const st = chipState(a);
  const trigStatuses = (a.triggers ?? []).map((t) => t.status);
  // "void" = armed but every trigger is dead — say WHY, not just "done"
  const allExhausted = trigStatuses.length > 0 && trigStatuses.every((s) => s === "exhausted");
  const voidLabel = trigStatuses.every((s) => s === "gap_void") ? "gap-voided"
    : trigStatuses.every((s) => s === "gapped_past" || s === "gapped_through") ? "gapped past"
    : allExhausted ? "level exhausted"
    : "no triggers left";
  const voidTitle = a.technique === "team2"
    ? "Every setup of the day was invalidated by a later 15-minute close through its zone; the read is still watching for a new scenario (Team2 has no gap rule)."
    : allExhausted
    ? "Every level failed to hold a break twice today (R3.2: more than two false breakouts = poor price action). Nothing can fire today."
    : "Every trigger died at the open: the overnight gap either repriced the risk "
    + "(gap rule, TRADING-RULES 1.1 — these are the experiment's counterfactual samples) or "
    + "jumped past the level (chasing is forbidden). Nothing can fire today.";
  const stLabel = st === "attn" ? "⚠ needs you" : st === "intrade" ? "in a trade"
    : st === "fired" ? `fired ${(a.trades ?? []).length}×` : st === "off" ? a.status
    : st === "void" ? voidLabel : "";
  return (
    <tr className={`clickable ${sel ? "tq-fleet-sel" : ""}`} onClick={onSel}>
      <td className="nowrap"><SymIcon sym={a.symbol} size={18} /><b>{a.symbol}</b></td>
      {showGrade && <td>{a.grade ? <span className={`tq-grade g${a.grade}`}>{a.grade}</span> : <span className="muted small">—</span>}</td>}
      <td><PlanCell a={a} t={near} /></td>
      {showWindow && <td className="nowrap"><span className={`tq-badge ${wCls}`}>{wTxt}</span></td>}
      {rich && <td className="armed-spark-cell"><Spark symbol={a.symbol} /></td>}
      <td className="nowrap small"><DistanceCell pct={near?.distancePct} rich={rich} /></td>
      {showState && (
        <td className="nowrap">
          {st === "attn" ? <span className="tq-badge failed">{stLabel}</span>
            : st === "intrade" ? <span className="tq-badge setup">{stLabel}</span>
            : st === "fired" ? <span className="tq-badge plan">{stLabel}</span>
            : st === "off" ? <span className="tq-badge nosetup">{stLabel}</span>
            : st === "void" ? <span className="muted small" title={voidTitle} style={{ textDecoration: "underline dotted", textUnderlineOffset: 3 }}>{stLabel}</span>
            : null}
          {a.stale && <span className="tq-badge failed" title="no fresh bars">STALE</span>}
        </td>
      )}
      {showPnl && <td className={`nowrap ${pnlCls(a.realizedPnl)}`}>{fmt(a.realizedPnl)}</td>}
    </tr>
  );
}

/** Tiny day sparkline reusing the same cached series as the watch rows. */
function Spark({ symbol }: { symbol: string }) {
  const day = useDaySeries(symbol);
  const path = useMemo(() => {
    const ys = (day?.closes ?? []).filter((v) => Number.isFinite(v));
    if (ys.length < 2) return null;
    const w = 72, h = 18;
    const lo = Math.min(...ys), hi = Math.max(...ys), span = hi - lo || 1;
    const step = w / (ys.length - 1);
    const up = ys[ys.length - 1] >= ys[0];
    return { up, d: ys.map((v, i) =>
      `${i ? "L" : "M"}${(i * step).toFixed(1)} ${(h - 2 - ((v - lo) / span) * (h - 4)).toFixed(1)}`).join(" ") };
  }, [day]);
  if (!path) return <span className="muted small">—</span>;
  return (
    <svg width="72" height="18" aria-hidden="true">
      <path d={path.d} fill="none" strokeWidth="1.4"
        stroke={path.up ? "var(--up)" : "var(--down)"} />
    </svg>
  );
}

/** Distance-to-trigger meter: full bar = price at the trigger. */
function DistMeter({ pct }: { pct?: number }) {
  if (pct === undefined) return <span className="muted small">—</span>;
  const closeness = Math.max(0, Math.min(1, 1 - Math.abs(pct) / 3));
  return (
    <span className="armed-dist" title={`${pct > 0 ? "+" : ""}${pct.toFixed(2)}% from the nearest trigger`}>
      <span className="bar"><span className="fill" style={{ width: `${Math.round(closeness * 100)}%` }} /></span>
      <span className="muted">{pct > 0 ? "+" : ""}{pct.toFixed(2)}%</span>
    </span>
  );
}

/* ---------------------------------------------------------------- history */

function HistoryTable({ history, pmap, ws }: { history: any[]; pmap: Record<string, any>; ws: string }) {
  const rows = useMemo(
    () => history.filter((h) => workspaceOf(pmap[h.portfolioId]?.kind) === ws),
    [history, pmap, ws]);
  const byDay = useMemo(() => {
    const m = new Map<string, any[]>();
    for (const h of rows) {
      const k = h.planFor || "—";
      if (!m.has(k)) m.set(k, []);
      m.get(k)!.push(h);
    }
    return [...m.entries()].sort((a, b) => b[0].localeCompare(a[0]));
  }, [rows]);
  if (!rows.length) {
    return <div className="panel"><div className="panel-body muted">No armed history yet in this workspace.</div></div>;
  }
  return (
    <div className="armed-history">
      {byDay.map(([day, hs]) => {
        const pnl = hs.reduce((n, h) => n + (h.state?.realizedPnl ?? 0), 0);
        const fired = hs.reduce((n, h) => n + (h.state?.trades ?? []).length, 0);
        return (
          <div className="panel mb" key={day}>
            <div className="panel-head">{day}
              <span className="sub">{hs.length} plan(s) · {fired} fired · <span className={pnlCls(pnl)}>{fmt(pnl)}</span> realized</span></div>
            <div className="panel-body" style={{ padding: 0 }}>
              <table className="tq-table tq-wf">
                <thead><tr><th>Symbol</th><th>Grade</th><th>Mode</th><th>Account</th><th>Status</th><th>Fired</th><th>Realized</th><th>Armed at</th></tr></thead>
                <tbody>{hs.map((h) => (
                  <tr key={h.runId} className="clickable" onClick={() => useStore.getState().openTechniqueRun(h.runId)}>
                    <td><b>{h.symbol}</b></td>
                    <td>{h.state?.grade || h.grade
                      ? <span className={`tq-grade g${h.state?.grade ?? h.grade}`}>{h.state?.grade ?? h.grade}</span>
                      : <span className="muted small">—</span>}</td>
                    <td>{h.mode}</td>
                    <td className="muted">{pmap[h.portfolioId]?.name ?? h.portfolioId?.slice(0, 8)}{" "}
                      <span className={`status-pill ${workspaceOf(pmap[h.portfolioId]?.kind) === "live" ? "bad" : "dim"}`}>{workspaceOf(pmap[h.portfolioId]?.kind) === "live" ? "live" : "practice"}</span></td>
                    <td>{h.status}{(h.state?.sessionsUsed ?? 0) > 0 ? ` · ran ${h.state.sessionsUsed + 1} session(s)` : ""}</td><td>{(h.state?.trades ?? []).length}</td>
                    <td className={pnlCls(h.state?.realizedPnl)}>{fmt(h.state?.realizedPnl)}</td>
                    <td className="muted">{h.createdAt ? fmtDateTime(h.createdAt) : ""}</td></tr>))}</tbody>
              </table>
            </div>
          </div>
        );
      })}
    </div>
  );
}


/** Phone history: one card per day, rows inside. */
function PhoneHistory({ history, pmap }: { history: any[]; pmap: Record<string, any> }) {
  const days = useMemo(() => {
    const m = new Map<string, any[]>();
    for (const h of history) { const k = h.planFor || "?"; if (!m.has(k)) m.set(k, []); m.get(k)!.push(h); }
    return [...m.entries()].sort((a, b) => b[0].localeCompare(a[0]));
  }, [history]);
  if (!days.length) return <div className="now-empty">No armed history yet.</div>;
  return (
    <div className="now">
      {days.map(([day, rows]) => {
        const fired = rows.filter((r) => (r.state?.trades ?? []).length || (r.state?.fired ?? []).length).length;
        const realized = rows.reduce((n, r) => n + ((r.state?.trades ?? []) as any[]).reduce((m: number, t: any) => m + (t.realizedPnl ?? t.realized_pnl ?? 0), 0), 0);
        return (
          <div key={day} className="now-card">
            <div className="now-card-head">
              <span className="now-sym">{day}</span>
              <span className="now-acct">{rows.length} plan(s) · {fired} fired</span>
              <span className={`now-row-mode ${pnlCls(realized)}`}>{realized > 0 ? "+" : ""}{fmt(realized)}</span>
            </div>
            {rows.map((r) => (
              <div key={r.runId} className="now-hist-row">
                <span className="now-row-sym">{r.symbol}</span>
                <span className="now-row-txt">{r.mode} · {pmap[r.portfolioId]?.name ?? "?"} · {r.status}{r.state?.stopReason ? ` · ${r.state.stopReason}` : ""}</span>
              </div>
            ))}
          </div>
        );
      })}
    </div>
  );
}


/** Counterfactual ledger: trades the app missed through a bug, replayed after the
 *  fix through the desk's own exit rules on the real bars. Kept apart from the
 *  real results on purpose - Practice stays what actually happened. */
function MissedByBugPanel() {
  const [rows, setRows] = useState<import("../types").Counterfactual[]>([]);
  useEffect(() => {
    api.techniqueCounterfactuals(50).then(setRows).catch(() => setRows([]));
  }, []);
  if (!rows.length) return null;
  const total = rows.reduce((n, r) => n + (r.result?.pnl ?? 0), 0);
  const when = (ts?: number | null) => ts ? new Date(ts).toLocaleTimeString("en-US", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "America/New_York" }) : "-";
  return (
    <div className="panel mb">
      <div className="panel-head">Missed by a bug (counterfactual)
        <span className="sub">{rows.length} trade(s) · <span className={pnlCls(total)}>{fmt(total)}</span> the method would have earned · never booked to a portfolio</span></div>
      <div className="panel-body" style={{ padding: 0 }}>
        <table className="tq-table tq-wf">
          <thead><tr><th>Session</th><th>Symbol</th><th>Trigger</th><th>Contract</th><th>Fill</th><th>Exits</th><th>Result</th><th>R</th><th>Why it was missed</th></tr></thead>
          <tbody>{rows.map((r) => {
            const res = r.result || {};
            return (
              <tr key={r.id} className="clickable" onClick={() => useStore.getState().openTechniqueRun(r.runId)}>
                <td className="muted">{r.session}</td>
                <td><b>{r.symbol}</b></td>
                <td>{r.triggerId} <span className="muted small">{res.direction}</span></td>
                <td className="muted small">{res.orderSymbol && res.orderSymbol !== r.symbol ? res.orderSymbol : "shares"} x {res.qty ?? "-"}</td>
                <td>{res.fillPrice != null ? `${res.fillPrice} @ ${when(res.fillTs)}` : <span className="muted">{r.status.replace("_", " ")}</span>}</td>
                <td className="small">{(res.exits ?? []).map((e) => `${e.kind} ${e.qty}@${e.price} ${when(e.ts)}`).join(" · ") || "-"}</td>
                <td className={pnlCls(res.pnl)}>{fmt(res.pnl)} <span className="muted small">{r.status}</span></td>
                <td>{res.rUnderlying != null ? `${res.rUnderlying > 0 ? "+" : ""}${res.rUnderlying}R` : "-"}</td>
                <td className="muted small">{r.reason}</td>
              </tr>);
          })}</tbody>
        </table>
      </div>
    </div>
  );
}

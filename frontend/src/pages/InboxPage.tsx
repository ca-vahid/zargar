import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { CopyChip } from "../components/CopyChip";
import { SymIcon } from "../components/SymIcon";
import { IconCheck, IconClock, IconHalf, IconRefresh, IconWarn, IconX } from "../components/icons";
import { ErrorState, Spinner } from "../components/ui";
import { api } from "../lib/api";
import { fmtDateTime, fmtMoney, timeUntil } from "../lib/format";
import { useAsync } from "../lib/useAsync";
import { onAnalystStep } from "../lib/ws";
import { useQuote, useStore } from "../store";
import type { AnalystRun, AnalystStep, Proposal, RawContentItem, Signal, SourceScorecard } from "../types";
import { useViewport } from "../lib/viewport";
import { Sheet } from "../components/Sheet";
import { Modal } from "../components/Modal";
import { useWorkspace, workspaceOf } from "../lib/workspace";

/* The Tips page (redesigned 2026-08-28): the composer is the product — paste
   text or a screenshot, the app extracts the trade AND the source, verifies it
   against the live market and shows what both shadow books did with it.
   Tabs: New tip · Tips · Sources · Inbox; pending proposals ride above the
   tabs as an attention strip (they expire in minutes). */

type Tab = "compose" | "tips" | "approvals" | "knowledge" | "sources" | "analyst" | "inbox";
const TABS: Tab[] = ["tips", "approvals", "knowledge", "compose", "analyst", "inbox", "sources"];

function DeliveryStatus({ manual }: { manual: () => void }) {
  const { data, error, loading, reload } = useAsync(api.tipDelivery, []);
  useEffect(() => {
    const id = window.setInterval(() => { if (!document.hidden) reload(); }, 60000);
    return () => window.clearInterval(id);
  }, [reload]);
  const state = error ? "unknown" : data?.state;
  const delayed = state === "delayed";
  const refused = !error && data?.gateway?.state === "auth-failed";
  const label = refused ? "Login refused" : delayed ? "Delayed" : state === "live" ? "Connected" : state === "stalled" ? "Stalled"
    : loading && !data ? "Checking" : "Status unknown";
  const gw = error ? undefined : data?.gateway;
  const notes = error ? ["The latest delivery check failed."] : [...(data?.reasons ?? []), ...(data?.warnings ?? [])];
  return (
    <section className="delivery-strip mb" aria-label="Discord delivery">
      <div className="delivery-line">
        <strong>Discord</strong>
        <span className={`status-pill ${delayed ? "warn" : state === "live" ? "ok" : state === "stalled" ? "bad" : "dim"}`} role="status">{label}</span>
        {refused && <button type="button" className="chip-btn" onClick={manual}>Open Manual tip</button>}
        {!refused && gw?.frameAgeS != null && <span>Last frame {Math.max(0, Math.round(gw.frameAgeS))}s before check</span>}
        {gw?.lastMessageAt && <span>Last message {fmtDateTime(gw.lastMessageAt)}</span>}
        {gw?.ledger?.pending != null && <span>{gw.ledger.pending} pending</span>}
        <button className="chip-btn" type="button" onClick={reload} disabled={loading}>Check delivery</button>
      </div>
      {notes.length > 0 && <details open={delayed || state === "stalled"}>
        <summary>{delayed || state === "stalled" ? "Delivery needs attention" : data?.warnings?.length ? "Delivery warnings" : "Delivery details"}</summary>
        {notes.map((note, i) => <div key={i}>{note}</div>)}
      </details>}
    </section>
  );
}

export function InboxPage() {
  const pageTab = useStore((s) => s.pageTab);
  const setPageTab = useStore((s) => s.setPageTab);
  const tab: Tab = (TABS as string[]).includes(pageTab) ? (pageTab as Tab) : "tips";
  const setTab = (t: Tab) => setPageTab(t);
  const proposals = useStore((s) => s.proposals);
  const signals = useStore((s) => s.signals);
  return (
    <div className="tips-page">
      <div className="tips-head">
        <div className="tabs" role="tablist" style={{ flex: 1 }}>
          <button role="tab" aria-selected={tab === "tips"} className={tab === "tips" ? "active" : ""}
            onClick={() => setTab("tips")}>Tips{signals.length ? <span className="tab-count">{signals.length}</span> : null}</button>
          <button role="tab" aria-selected={tab === "analyst"} className={tab === "analyst" ? "active" : ""}
            onClick={() => setTab("analyst")}>Analyst</button>
          <button role="tab" aria-selected={tab === "approvals"}
            className={tab === "approvals" ? "active" : ""}
            onClick={() => setTab("approvals")}
            title="Proposals awaiting your decision, plus the decided history — with search and filters">
            Approvals{proposals.length ? <span className="tab-count">{proposals.length}</span> : null}
          </button>
          <button role="tab" aria-selected={tab === "knowledge"} className={tab === "knowledge" ? "active" : ""}
            onClick={() => setTab("knowledge")}
            title="The desk's shared knowledge — rules, per-ticker and per-source notes the analyst reads before every run">
            Knowledge</button>
          <button role="tab" aria-selected={tab === "inbox"} className={tab === "inbox" ? "active" : ""}
            onClick={() => setTab("inbox")}>Inbox</button>
          <button role="tab" aria-selected={tab === "compose"} className={tab === "compose" ? "active" : ""}
            onClick={() => setTab("compose")}
            title="Paste text or a screenshot and process it as a tip by hand">Manual tip</button>
          {/* configuration, not desk work — parked on the far right */}
          <button role="tab" aria-selected={tab === "sources"}
            className={`tab-config ${tab === "sources" ? "active" : ""}`}
            onClick={() => setTab("sources")}
            title="Configure where tips come from (Discord sources, scorecards)">
            ⚙<span className="tab-config-label"> Sources</span>
          </button>
        </div>
      </div>

      {(tab === "tips" || tab === "inbox") && <DeliveryStatus manual={() => setTab("compose")} />}

      {/* pending approvals live in their OWN tab (user, 2026-08-29) — elsewhere
          only a one-line pointer, never the full pile */}
      {proposals.length > 0 && tab !== "approvals" && (
        <button type="button" className="approvals-note mb" onClick={() => setTab("approvals")}>
          ⏳ {proposals.length} proposal{proposals.length === 1 ? "" : "s"} awaiting your decision
          — open <b>Approvals</b> (they expire on their TTL)
        </button>
      )}

      {tab === "compose" && <ComposeTab goTips={() => setTab("tips")} />}
      {tab === "tips" && <TipsTab />}
      {tab === "approvals" && <ApprovalsTab />}
      {tab === "knowledge" && <KnowledgeTab />}
      {tab === "sources" && <SourcesTab />}
      {tab === "analyst" && <AnalystTab />}
      {tab === "inbox" && <InboxTab />}
    </div>
  );
}

// Less is more (user, 2026-08-29): only the statuses that can still ACT keep a
// color; dead/informational rows read as quiet gray text, not alarm pills.
function statusPill(status: string): string {
  if (status === "verified" || status === "proposed") return "ok";
  return "dim";
}

const STATUS_LABEL: Record<string, string> = {
  verification_failed: "failed", verified: "verified", proposed: "proposed",
  parked: "parked", shadow: "shadow", expired: "expired", replayed: "replayed",
};
const statusLabel = (s: string) => STATUS_LABEL[s] ?? s.replace(/_/g, " ");

function contractLabel(s: Signal): string | null {
  if (s.instrument === "call" || s.instrument === "put") {
    const k = s.strike ? `${s.strike}${s.instrument === "call" ? "C" : "P"}` : s.instrument;
    const exp = s.expiry ? ` ${s.expiry.slice(5)}` : s.dteHintDays ? ` ~${s.dteHintDays}d` : "";
    return `${k}${exp}`;
  }
  if (s.instrument === "shares") return "shares";
  return null;
}

function vehicleChip(s: Signal) {
  const expr = (s as any).extraction?.shadowExpression;
  if (!expr) return null;
  if (expr.vehicle === "option") {
    return <span className="muted" title={`Immediate book bought ${expr.contracts ?? "?"}× ${expr.display ?? expr.contract}`}>
      {expr.display ?? "option"}{expr.contracts ? ` ×${expr.contracts}` : ""}</span>;
  }
  if (expr.fallback) {
    return <span className="muted" title={`Wanted the option but: ${expr.fallback}`}>shares (fallback)</span>;
  }
  return null;
}

function ArmButton({ s, icon = false }: { s: Signal; icon?: boolean }) {
  const toast = useStore((st) => st.toast);
  const [busy, setBusy] = useState(false);
  if (s.status !== "verified" && s.status !== "parked" && s.status !== "shadow") return null;
  const arm = async () => {
    setBusy(true);
    try {
      const snap = await api.armTipSignal(s.id, { mode: "alert" });
      toast("success", `Armed ${s.ticker} for ${snap.planFor} (alert mode) — see the Armed page`);
    } catch (e: any) {
      toast("error", e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <button className={`link-btn${icon ? " tip-arm-ico" : ""}`} disabled={busy} onClick={arm}
      aria-label={`arm ${s.ticker}`}
      title="Arm this tip as a level-touch plan (alert mode — watches the level, no orders). Switch modes on the Armed page.">
      {busy ? "…" : icon ? "⌖" : "arm"}
    </button>
  );
}

/** "analysis" link on a tip row → the tip's analyst run in the Analyst tab. */
function AnalystLink({ s }: { s: Signal }) {
  const openAnalystRun = useStore((st) => st.openAnalystRun);
  const runId = (s as any).extraction?.analyst?.runId;
  if (!runId) return null;
  return (
    <button className="link-btn" onClick={() => openAnalystRun(runId)}
      title="open this tip's analyst run — the full play-by-play">
      analysis
    </button>
  );
}

/* ---------------------------------------------------------------- compose */

function ComposeTab({ goTips }: { goTips: () => void }) {
  const toast = useStore((s) => s.toast);
  const [text, setText] = useState("");
  const [source, setSource] = useState("");          // empty = auto-detect
  const [image, setImage] = useState<string | null>(null);
  const [drag, setDrag] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<any | null>(null);
  const boxRef = useRef<HTMLTextAreaElement>(null);
  const namesState = useAsync(() => api.sourceNames(), []);
  const names = namesState.data ?? [];

  const readFile = (f: File) => {
    const reader = new FileReader();
    reader.onload = () => setImage(String(reader.result));
    reader.readAsDataURL(f);
  };

  const onPaste = (e: React.ClipboardEvent) => {
    for (const item of Array.from(e.clipboardData?.items ?? [])) {
      if (item.type.startsWith("image/")) {
        const f = item.getAsFile();
        if (f) { readFile(f); e.preventDefault(); return; }
      }
    }
  };

  const onDrop = (e: React.DragEvent) => {
    e.preventDefault();
    setDrag(false);
    const f = e.dataTransfer?.files?.[0];
    if (f && f.type.startsWith("image/")) readFile(f);
  };

  const run = async () => {
    setBusy(true);
    setResult(null);
    try {
      const out = await api.ingestManual(text, source.trim() || "auto", "manual paste", image ?? undefined);
      setResult(out);
      const n = out.signals?.length ?? 0;
      if (out.note) toast("info", out.note);
      else if (n === 0) toast("info", "No actionable tip found in that content");
      else {
        toast("success", `Extracted ${n} tip${n === 1 ? "" : "s"} from ${out.source ?? "content"}`);
        setText("");
        setImage(null);
      }
    } catch (e: any) {
      toast("error", e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="tips-compose">
      <div className="panel">
        <div className="panel-head">
          New tip
          <span className="sub">paste the message or a screenshot of your own chat client — nothing is scraped</span>
        </div>
        <div className="panel-body">
          <div className={`tips-drop ${drag ? "drag" : ""}`}
            onDragOver={(e) => { e.preventDefault(); setDrag(true); }}
            onDragLeave={() => setDrag(false)}
            onDrop={onDrop}>
            <textarea ref={boxRef} rows={7} value={text} onChange={(e) => setText(e.target.value)}
              onPaste={onPaste}
              placeholder={'"NVDA 180c 9/19" · "buying AAPL, entry $230, stop $220, target $260" · or just Ctrl+V a screenshot'} />
            {image && (
              <div className="tips-shot">
                <img src={image} alt="tip screenshot" />
                <button className="link-btn danger" onClick={() => setImage(null)}>remove</button>
              </div>
            )}
            <div className="tips-drop-hint">Ctrl+V pastes a screenshot straight from the clipboard · drag &amp; drop works too</div>
          </div>

          <div className="tips-compose-row">
            <label className="field" style={{ flex: 1, marginBottom: 0 }}>
              <span>Source — who said it (their track record depends on this)</span>
              <input list="tip-source-names" value={source} placeholder="Auto-detect from the content"
                onChange={(e) => setSource(e.target.value)} />
              <datalist id="tip-source-names">
                {names.map((n) => <option key={n} value={n} />)}
              </datalist>
            </label>
            <label className="link-btn" style={{ cursor: "pointer", paddingBottom: 9 }}>
              attach image…
              <input type="file" accept="image/*" style={{ display: "none" }}
                onChange={(e) => { const f = e.target.files?.[0]; if (f) readFile(f); e.target.value = ""; }} />
            </label>
            <button className="primary-btn" disabled={busy || (!text.trim() && !image)} onClick={run}>
              {busy ? "Reading…" : "Extract & verify"}
            </button>
          </div>
          {!source.trim() && (
            <div className="muted" style={{ fontSize: 11, marginTop: 6 }}>
              Left on auto: the channel name, poster's handle or newsletter masthead visible in the
              content becomes the source, matched against the {names.length || "known"} source{names.length === 1 ? "" : "s"} you already track.
            </div>
          )}
        </div>
      </div>

      {result && <ExtractionOutcome out={result} goTips={goTips} />}
    </div>
  );
}

function ExtractionOutcome({ out, goTips }: { out: any; goTips: () => void }) {
  if (out.note) {
    return (
      <div className="panel mb">
        <div className="panel-body muted">
          {out.note}
          {out.contentId && <> <CopyChip value={out.contentId}
            title={`extraction ${out.contentId} — click to copy; quote this id to review the run`} /></>}
        </div>
      </div>
    );
  }
  const sigs: any[] = out.signals ?? [];
  return (
    <div className="panel mb">
      <div className="panel-head">
        What the app read
        {out.contentId && <CopyChip value={out.contentId}
          title={`extraction ${out.contentId} — click to copy; quote this id to review how this content was read`} />}
        {out.source && (
          <span className="sub">
            source: <b>{out.source}</b>{out.sourceDetected ? " (detected from the content)" : ""}
          </span>
        )}
        <span style={{ flex: 1 }} />
        <button className="link-btn" onClick={goTips}>all tips →</button>
      </div>
      <div className="panel-body" style={{ display: "flex", flexDirection: "column", gap: 10 }}>
        {sigs.length === 0 && (
          <div className="muted">No actionable tip in that content — recaps, marketing and commentary
            are ignored on purpose.</div>
        )}
        {sigs.map((item, i) => <TipResultCard key={i} item={item} />)}
      </div>
    </div>
  );
}

function TipResultCard({ item }: { item: any }) {
  const s: Signal = item.signal;
  const failed = (s.verification?.checks ?? []).filter((c) => !c.passed);
  const contract = contractLabel(s);
  if (item.duplicateOf) {
    return (
      <div className="tip-card">
        <div className="tip-card-head">
          <span className="tip-sym">{s.ticker}</span>
          <span className="status-pill dim">seen ×{s.seenCount}</span>
          <CopyChip value={s.id} title={`tip ${s.id} — click to copy`} />
          <span className="muted">same tip already tracked — repeat mentions are counted, not re-traded</span>
        </div>
      </div>
    );
  }
  return (
    <div className="tip-card">
      <div className="tip-card-head">
        <span className="tip-sym">{s.ticker}</span>
        <span className={s.direction === "long" ? "pos" : "neg"}>{s.direction}</span>
        {contract && <span className="status-pill dim">{contract}</span>}
        <span className={`status-pill ${statusPill(s.status)}`}>{s.status.replace("_", " ")}</span>
        {vehicleChip(s)}
        <FlowChip sym={s.ticker} />
        <CopyChip value={s.id}
          title={`tip ${s.id} — click to copy; quote this id to review the extract & verify of this tip`} />
        <span style={{ flex: 1 }} />
        <ArmButton s={s} />
      </div>
      <div className="tip-prices">
        <span><b>entry</b> {s.entryPrice ? fmtMoney(s.entryPrice) : "—"}</span>
        <span><b>stop</b> {s.stopPrice ? fmtMoney(s.stopPrice) : "—"}</span>
        <span><b>target</b> {s.targetPrice ? fmtMoney(s.targetPrice) : "—"}</span>
        {s.horizonSessions ? <span><b>horizon</b> {s.horizonSessions} sessions</span> : null}
        {s.catalyst ? <span><b>catalyst</b> {s.catalyst}</span> : null}
      </div>
      {s.thesisSummary && <div className="muted" style={{ fontSize: 12 }}>{s.thesisSummary}</div>}
      {s.status === "parked" && (
        <div className="muted" style={{ fontSize: 12 }}>
          Parked: price has moved away from the stated entry — the app watches for it to come back
          (arm it, or the morning sweep arms it in shadow automatically).
        </div>
      )}
      {s.status === "shadow" && (
        <div className="muted" style={{ fontSize: 12 }}>
          Shadow only: a directional lean, not an explicit call — both shadow books trade it and
          the source's scorecard learns from it, but it never becomes a proposal.
        </div>
      )}
      {s.status === "replayed" && <ReplayBlock s={s} />}
      <AttachmentsBlock s={s} />
      <AnalystBlock s={s} />
      {s.verification?.flowContext && <div className="muted" style={{ fontSize: 12 }}>{s.verification.flowContext}</div>}
      {s.verification?.calendarContext && <div className="muted" style={{ fontSize: 12 }}>⚠ {s.verification.calendarContext}</div>}
      {failed.length > 0 && (
        <ul className="check-list">
          {failed.map((c) => (
            <li key={c.name} className="check-item fail">
              <b>{c.name.replace(/_/g, " ")}</b>{c.detail ? ` — ${c.detail}` : ""}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** A stale tip's history replay: what both books WOULD have done had it
    arrived on time (extraction.replay, built by techniques/tip/replay.py). */
function ReplayBlock({ s }: { s: Signal }) {
  const x = (s as any).extraction ?? {};
  const r = x.replay;
  const age = x.ageHours != null ? `${Math.round(x.ageHours / 24)} day(s) old` : "stale";
  if (!r?.ok) {
    return (
      <div className="muted" style={{ fontSize: 12 }}>
        This content is {age} — too old to trade{r?.note ? `, and the replay could not run (${r.note})` : ""}.
      </div>
    );
  }
  const a = r.armed ?? {};
  const im = r.immediate ?? {};
  return (
    <div style={{ fontSize: 12, display: "flex", flexDirection: "column", gap: 2 }}>
      <span className="muted">This content is {age} — replayed on history instead of traded
        (tip-time price {fmtMoney(r.referencePrice)}, now {fmtMoney(r.lastPrice)}):</span>
      <span>
        <b>Waiting for the level</b> ({a.entry ? fmtMoney(a.entry) : "—"}):{" "}
        {a.filled
          ? <span className={(a.rMultiple ?? 0) >= 0 ? "pos" : "neg"}>
              filled → {String(a.outcome)} at {a.rMultiple > 0 ? "+" : ""}{a.rMultiple}R
              {a.mfeR ? ` (best ${a.mfeR}R)` : ""}</span>
          : <span className="muted">never filled</span>}
      </span>
      <span>
        <b>Buying at tip time</b>:{" "}
        <span className={(im.pnlPct ?? 0) >= 0 ? "pos" : "neg"}>
          {im.pnlPct > 0 ? "+" : ""}{im.pnlPct}% ({im.reason})</span>
        {im.toTodayPct != null && <span className="muted"> · held to today {im.toTodayPct > 0 ? "+" : ""}{im.toTodayPct}%</span>}
      </span>
    </div>
  );
}

/** Attachment coverage + evidence attribution (KFIN-07, review follow-up
    2026-09-15): which images were processed / failed / skipped, and whether the
    extracted claims came from the caption or a specific attachment. Data lives on
    extraction.attachments and extraction.grounding.quoteSources. */
function AttachmentsBlock({ s }: { s: Signal }) {
  const x = (s as any).extraction ?? {};
  const atts: Array<{ id: string; n?: number; status?: string; chars?: number; error?: string | null }> = x.attachments ?? [];
  const g = x.grounding ?? {};
  const sources: Record<string, string> = g.quoteSources ?? {};
  const blocks: string[] = Array.from(new Set(Object.values(sources)));
  if (atts.length === 0 && blocks.length === 0) return null;
  const cls = (st?: string) => st === "processed" ? "ok" : st === "failed" || st === "unreadable" ? "bad" : "wait";
  return (
    <div style={{ fontSize: 12, display: "flex", flexDirection: "column", gap: 2 }}>
      {atts.length > 0 && (
        <span>
          <span className="muted">Attachments: </span>
          {atts.map((a) => (
            <span key={a.id} className={cls(a.status)} style={{ marginRight: 6 }}
                  title={`${a.id}${a.error ? ` — ${a.error}` : ""}${a.chars ? ` — ${a.chars} chars read` : ""}`}>
              {a.n ?? "?"}: {a.status ?? "unknown"}
            </span>
          ))}
        </span>
      )}
      {blocks.length > 0 && (
        <span className="muted">Evidence from: {blocks.join(", ")}</span>
      )}
    </div>
  );
}

/** The tips analyst's advisory opinion (extraction.analyst): verdict + the
    expression it would buy + rationale. Never a gate — a second pair of eyes. */
function AnalystBlock({ s }: { s: Signal }) {
  const a = (s as any).extraction?.analyst;
  if (!a) return null;
  const cls = a.verdict === "take" ? "ok" : a.verdict === "watch" ? "wait" : "bad";
  const suggest = a.contract_label || a.contract
    ? `${a.contract_label ?? a.contract}${a.limit_price ? ` @ ≤${a.limit_price}` : ""}${a.quantity ? ` ×${a.quantity}` : ""}`
    : a.instrument === "shares" && a.quantity ? `${a.quantity} shares${a.limit_price ? ` @ ≤${a.limit_price}` : ""}` : null;
  return (
    <div style={{ fontSize: 12, display: "flex", flexDirection: "column", gap: 2 }}>
      <span>
        <span className={`status-pill ${cls}`}
          title={`Analyst confidence ${Math.round((a.confidence ?? 0.5) * 100)}% · ${(a.toolsUsed ?? []).length} tool call(s)`}>
          analyst: {a.verdict}
        </span>
        {suggest && <> <b>{suggest}</b></>}
      </span>
      {a.rationale && <span className="muted">{a.rationale}</span>}
      {a.invalidation && <span className="muted">Invalid if: {a.invalidation}</span>}
    </div>
  );
}

/* ---------------------------------------------------------------- proposals */

function ApprovalsTab() {
  // pending = live via WS; the decided history is fetched (search/filter both)
  const pending = useStore((s) => s.proposals);
  const histState = useAsync(() => api.listProposals(true, 100), [pending.length]);
  const [q, setQ] = useState("");
  const [show, setShow] = useState<"pending" | "decided" | "all">("pending");
  const needle = q.trim().toUpperCase();
  const hit = (p: any) => !needle
    || [p.symbol, p.context?.sourceName, p.context?.vehicle?.display, p.rationale, p.status]
      .some((x) => String(x ?? "").toUpperCase().includes(needle));
  // W6.5: cards follow the workspace VIEW (Practice / LIVE); every book keeps trading in the background
  const ws = useWorkspace();
  const portfolios = useStore((s) => s.portfolios);
  const inView = (p: any) => {
    const kind = portfolios.find((x) => x.id === p.portfolioId)?.kind;
    return !kind || workspaceOf(kind) === ws;
  };
  const hist = ((histState.data ?? []) as any[]).filter((p) => p.status !== "pending" && inView(p));
  const pendingInView = pending.filter(inView);
  const otherPending = pending.length - pendingInView.length;
  const rows: any[] = show === "pending" ? pendingInView
    : show === "decided" ? hist : [...pendingInView, ...hist];
  const shown = rows.filter(hit);
  // an approval must never just VANISH: with nothing pending, the freshest
  // decided cards stay in view so "where did it go?" answers itself
  const recent = show === "pending" && pendingInView.length === 0 && !needle
    ? hist.slice(0, 5) : [];
  return (
    <div className="panel mb">
      <div className="panel-head">Approvals
        <span className="sub">nothing piles up — pending proposals expire on their TTL; the decided ones are history below
          {otherPending > 0 ? ` · ${otherPending} pending in the ${ws === "live" ? "Practice" : "LIVE"} view` : ""}</span>
        <div className="seg sm" role="group" aria-label="Show" style={{ marginLeft: "auto" }}>
          {(["pending", "decided", "all"] as const).map((k) => (
            <button key={k} className={show === k ? "on" : ""} onClick={() => setShow(k)}>
              {k}{k === "pending" && pendingInView.length ? ` · ${pendingInView.length}` : ""}
            </button>
          ))}
        </div>
        <input className="armed-filter" placeholder="search ticker / source / status…" value={q}
          onChange={(e) => setQ(e.target.value)} spellCheck={false}
          aria-label="Search proposals" style={{ marginLeft: 8, maxWidth: 220 }} />
      </div>
      <div className="panel-body">
        {shown.length === 0 && (
          <div className="empty">{show === "pending"
            ? "Nothing awaiting your decision."
            : needle ? `No proposals match “${q.trim()}”.` : "No decided proposals yet."}</div>
        )}
        {shown.map((p: any) => p.status === "pending"
          ? <ProposalCard key={p.id} p={p} />
          : <DecidedRow key={p.id} p={p} />)}
        {recent.length > 0 && (
          <>
            <div className="muted" style={{ fontSize: 12, margin: "10px 0 6px" }}>Recently decided</div>
            {recent.map((p: any) => <DecidedRow key={p.id} p={p} />)}
          </>
        )}
      </div>
    </div>
  );
}

/** One decided proposal, one line: when · what · how it ended · where it went
    (order fill → managed position). Columns line up across rows. */
function DecidedRow({ p }: { p: any }) {
  const setPage = useStore((s) => s.setPage);
  const oc = p.outcome;
  const good = p.status === "executed" || p.status === "approved";
  const outcomeBits: ReactNode[] = [];
  if (oc?.orderStatus === "FILLED") {
    outcomeBits.push(<span key="fill" className="pos">
      filled {oc.filledQty ?? p.qty}{oc.avgFillPrice ? ` @ ${fmtMoney(oc.avgFillPrice)}` : ""}</span>);
  } else if (oc?.orderStatus && ["REJECTED", "REJECTED_RISK", "CANCELLED"].includes(oc.orderStatus)) {
    outcomeBits.push(<span key="rej" className="neg" title={oc.rejectReason ?? undefined}>
      {oc.orderStatus.toLowerCase().replace("_", " ")}{oc.rejectReason ? ` — ${oc.rejectReason}` : ""}</span>);
  } else if (oc?.orderStatus) {
    outcomeBits.push(<span key="wk" className="muted">order {oc.orderStatus.toLowerCase()} — waiting for a fill</span>);
  } else if (p.context?.expiredReason) {
    outcomeBits.push(<span key="ex" className="muted" title={p.context.expiredReason}>{p.context.expiredReason}</span>);
  }
  if (oc?.positionId) {
    outcomeBits.push(
      <button key="pos" className="link-btn" onClick={() => setPage("portfolios")}
        title="The fill was adopted by the durable manager — its exit plan runs it. Opens Portfolios.">
        → {oc.positionStatus === "closed" ? "position closed" : `managed position (${oc.positionStatus ?? "open"})`}
      </button>);
  }
  const orderText = `${p.side} ${p.qty} × ${p.context?.vehicle?.display ?? p.symbol}`
    + (p.limitPrice ? ` @ ${p.limitPrice}` : "");
  return (
    <div className="appr-row">
      <span className="appr-date" title={fmtDateTime(p.createdAt)}>{fmtDateTime(p.createdAt)}</span>
      <span className="appr-sym">
        <SymIcon sym={p.context?.vehicle?.underlying ?? p.symbol} size={16} />
        {p.context?.vehicle?.underlying ?? p.symbol}
      </span>
      <span><span className={`status-pill ${good ? "ok" : p.status === "failed" ? "bad" : "dim"}`}>{p.status}</span></span>
      <span className="appr-order" title={orderText}>{orderText}</span>
      <span className="appr-outcome">{outcomeBits.length > 0 ? outcomeBits : <span className="muted">—</span>}</span>
      <span className="appr-src muted"
        title={`${p.context?.sourceName ?? "?"}${p.decidedVia ? ` · via ${p.decidedVia}` : ""}`}>
        {p.context?.sourceName ?? "?"}{p.decidedVia ? ` · ${p.decidedVia}` : ""}
      </span>
    </div>
  );
}

// v0.9 V6.4 (2026-10-05): the source's graded after-cost record, one compact line
function sourceGradeText(g: any): { text: string; title: string } | null {
  if (!g || g.n == null) return null;
  const k = g.kelly;
  const mode = k?.mode ?? "observe";
  const title = `Graded closed tip positions in the primary book, after commissions, in R (${g.basis ?? ""}). `
    + `Edge = mean R shrunk toward 0 by n/(n+${g.shrinkK ?? 20}); risk = min(book risk %, ${g.kellyFraction ?? 0.25} Kelly). `
    + `Mode ${mode}${k?.why ? ` - ${k.why}` : ""}.`;
  if (g.status === "ungraded") {
    return { text: `ungraded (${g.n}/${g.minTrades ?? 20} trades${g.meanR != null ? `, mean ${g.meanR > 0 ? "+" : ""}${g.meanR}R` : ""})`, title };
  }
  const sign = (x: number) => `${x > 0 ? "+" : ""}${x}`;
  const tail = g.status === "negative"
    ? (mode === "enforce" ? " · watch-only" : " · would be watch-only")
    : (g.fractionalKellyPct != null ? ` · ¼ Kelly ${Number(g.fractionalKellyPct).toFixed(2)}%${mode === "enforce" ? "" : " (observe)"}` : "");
  return {
    text: `${g.n} graded · hit ${Math.round((g.hitRate ?? 0) * 100)}% · mean ${sign(g.meanR)}R · edge ${sign(g.shrunkEdge)}R${tail}`,
    title,
  };
}

// v0.9 V6.1-V6.3 (2026-10-05): the deterministic decision-time read + what the guards would do
function entryContextText(ec: any, guards: any): string | null {
  if (!ec) return null;
  const pct = (x: any, sign = true) => (x == null ? null : `${sign && x > 0 ? "+" : ""}${x}%`);
  const rg = ec.regime ?? {};
  const bits = [
    ec.atrPct != null ? `ATR ${ec.atrPct}%` : null,
    ec.rvolAdj != null ? `RVOL ${ec.rvolAdj}x` : null,
    ec.distMa20Pct != null ? `MA20 ${pct(ec.distMa20Pct)}` : null,
    ec.changePct != null ? `vs close ${pct(ec.changePct)}` : null,
    ec.rs20 != null ? `RS20 ${ec.rs20 > 0 ? "+" : ""}${ec.rs20}` : null,
    ec.shortRatio != null ? `DTC ${ec.shortRatio}` : null,
    rg.spyAbove200 != null ? `SPY ${rg.spyAbove200 ? "above" : "below"} 200d` : null,
    rg.vix != null ? `VIX ${rg.vix}` : null,
  ].filter(Boolean);
  const g: string[] = [];
  if (guards?.regime?.would) g.push(`hostile regime: ${guards.regime.applied ? "halved" : "would halve"}`);
  if (guards?.chase?.would) g.push(`chased ${guards.chase.entryVsPrevClosePct}%: ${guards.chase.applied ? "half size, 3-session box" : "would halve + 3-session box"}`);
  if (!bits.length && !g.length) return ec.status === "offline" ? "context unavailable (offline feed)" : null;
  return bits.join(" · ") + (g.length ? ` · ${g.join(" · ")}` : "");
}

function ProposalCard({ p }: { p: Proposal }) {
  const toast = useStore((s) => s.toast);
  const [busy, setBusy] = useState(false);
  const [overrideOpen, setOverrideOpen] = useState<false | { half: boolean }>(false);
  const [, force] = useState(0);
  useEffect(() => {
    const t = setInterval(() => force((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, []);

  const act = async (fn: () => Promise<any>, label: string) => {
    setBusy(true);
    try {
      const r = await fn();
      if (r && r.refused) {
        toast("error", r.changed ? `Plan changed - review the refreshed card: ${r.refused}` : `Not approved: ${r.refused}`);
      } else if (r && r.readiness && !r.order) {
        const st = r.readiness.state;
        toast(st === "ready" ? "success" : "info",
          st === "ready" ? `${p.symbol}: revalidated - ready` : `${p.symbol}: revalidated - ${st.replace("_", " ")}`);
      } else {
        toast("success", label);
      }
    } catch (e: any) {
      toast("error", e.message);
    } finally {
      setBusy(false);
    }
  };

  const checks = p.context?.verification?.checks ?? [];
  const sizing = p.context?.sizing;
  const vehicle = p.context?.vehicle;
  const analyst = p.context?.analyst;
  const exitPlan = p.context?.exitPlan;
  const rp = p.context?.riskPlan;
  const rd = p.context?.readiness;
  const openAnalystRun = useStore((s) => s.openAnalystRun);
  const book = (p.context as any)?.book as { role?: string; primary?: boolean } | undefined;
  const bookName = useStore((s) => s.portfolios.find((x) => x.id === p.portfolioId)?.name);
  const isOpt = p.secType === "OPT";
  const mult = isOpt || p.secType === "SPREAD" ? 100 : 1;
  const cost = p.limitPrice ? p.limitPrice * p.qty * mult : null;
  const what = p.secType === "STK" ? `${p.symbol} shares` : (vehicle?.display ?? p.symbol);
  // "when was this suggested, and is it still the same market?" — the two
  // questions an old card must answer (LULU sat 9.5h with only a countdown)
  const liveQ = useQuote(p.symbol);
  const live = liveQ?.last && liveQ.last > 0 ? liveQ.last : null;
  const afterHours = (() => {
    const d = new Date(p.createdAt);
    const et = new Date(d.toLocaleString("en-US", { timeZone: "America/New_York" }));
    const m = et.getHours() * 60 + et.getMinutes();
    return et.getDay() === 0 || et.getDay() === 6 || m < 9 * 60 + 30 || m >= 16 * 60;
  })();
  const trims = exitPlan?.targets?.length
    ? exitPlan.targets.map((t: number, i: number) => {
        const fr = exitPlan.fractions?.[i];
        return fr != null ? `${Math.round(fr * 100)}% @ ${t}` : `@ ${t}`;
      }).join(", ")
    : null;

  // ---- execution readiness (readiness-v1): independent of the analyst's opinion
  const validUntil = rd?.validUntil ? new Date(rd.validUntil).getTime() : 0;
  const stale = !rd || (validUntil > 0 && Date.now() > validUntil);
  const state: "ready" | "blocked" | "needs_refresh" | "unverified" | "expired" =
    !rd ? "needs_refresh"
      : rd.state === "expired" ? "expired"
      : rd.state === "blocked" ? "blocked"
      : stale ? "needs_refresh"
      : rd.state === "ready" ? "ready" : "unverified";
  const blockers: any[] = rd?.blockers ?? [];
  const info: any[] = rd?.info ?? [];
  const plan = rd?.plan ?? null;
  const canApprove = !busy && (state === "ready" || state === "unverified");
  const canOverride = !busy && state === "blocked" && !!rd?.overridable;
  const budgetBlocked = blockers.some((b) => b.code === "risk_budget_exceeded");
  const stateLabel = state === "ready" ? "ready" : state === "blocked" ? "blocked"
    : state === "needs_refresh" ? "needs refresh" : state === "expired" ? "expired" : "unverified";
  const stateCls = state === "ready" ? "ok" : state === "blocked" || state === "expired" ? "bad"
    : state === "needs_refresh" ? "wait" : "dim";
  const stateTitle = state === "ready"
    ? `Every execution check passed at ${fmtDateTime(rd.computedAt)}: fresh quotes, final stop, size within the approved risk budget, no open incident. Approve submits exactly this plan.`
    : state === "blocked" ? "One or more execution checks fail - the reasons are listed below. Refresh to re-run them; an override must name each check and give a reason."
    : state === "needs_refresh" ? (rd ? `Last validated ${fmtDateTime(rd.computedAt)} - quotes and checks are older than the gate allows. Refresh before deciding.`
      : "This card has never been validated with the readiness checks - refresh before deciding.")
    : state === "expired" ? "This card expired - it cannot be approved."
    : "No enforced risk plan on this book (geometry gate shadow/off or a non-Practice book): the checks shown are advisory and Approve is your decision on the evidence.";

  const approve = (half: boolean) =>
    act(() => api.approveProposal(p.id, { half, expected: rd?.fingerprint ?? null }),
      `Approved ${p.symbol}${half ? " (half)" : ""}`);

  return (
    <div className="proposal-card">
      <div className="head">
        <SymIcon sym={vehicle?.underlying ?? p.symbol} size={26} />
        <span className="sym">{vehicle?.underlying ?? p.symbol}</span>
        {book && (
          <span className={`status-pill ${book.role === "live" ? "bad" : "dim"}`}
            title={`This card trades in ${bookName ?? p.portfolioId}. The same idea may have a card in each bound book (Settings - Tips books).`}>
            {book.role === "live" ? "LIVE" : "Practice"}{bookName ? ` · ${bookName}` : ""}
          </span>
        )}
        {isOpt && vehicle?.optionType && (
          <span className={`status-pill ${vehicle.optionType === "call" ? "ok" : "bad"}`}>
            {vehicle.optionType === "call" ? "call · bullish" : "put · bearish"}
          </span>
        )}
        {p.secType === "SPREAD" && <span className="status-pill dim">defined-risk spread</span>}
        {analyst?.verdict && (
          <span className={`status-pill ${analyst.verdict === "take" ? "ok" : analyst.verdict === "watch" ? "wait" : "bad"}`}
            title={`The analyst's OPINION (${analyst.verdict}) - it says nothing about whether the final quantity, price and risk checks passed. ${analyst.rationale ?? ""}`}>
            analyst: {analyst.verdict}
          </span>
        )}
        <span className={`status-pill ${stateCls}`} title={stateTitle}>
          execution: {stateLabel}
        </span>
        {vehicle?.substituted && (
          <span className="status-pill bad" title="The proposed contract differs from the one the tip/analyst named">
            substituted: {vehicle.substituted}
          </span>
        )}
        <span className="ttl"
          title={`Suggested ${fmtDateTime(p.createdAt)}${afterHours ? " — after the close, held so you can decide at the open" : ""}. Expires ${fmtDateTime(p.expiresAt)}. Approve re-runs every check at that moment and submits only the plan shown; if anything changed you are asked to look again.`}>
          <IconClock size={11} /> suggested {fmtDateTime(p.createdAt)}{afterHours ? " (after close)" : ""} · expires in {timeUntil(p.expiresAt)}
        </span>
        {p.signalId && <CopyChip value={p.signalId}
          title={`tip ${p.signalId} — click to copy; quote this id to review the tip behind this proposal`} />}
      </div>
      <div className="prop-suggest">
        <span className={p.side === "BUY" ? "pos" : "neg"}><b>{p.side} {plan?.qty ?? p.qty} × {what}</b></span>
        {p.limitPrice != null && <span>@ {fmtMoney(plan?.limit ?? p.limitPrice)} {p.orderType}</span>}
        {cost != null && <span className="cost">≈ <b>{fmtMoney(plan?.cost ?? cost, 0)}</b></span>}
        {p.limitPrice != null && live != null && (
          <span className={`muted ${Math.abs(live / p.limitPrice - 1) > 0.02 ? (live > p.limitPrice ? "neg" : "pos") : ""}`}
            title="the market since this card was suggested — a refresh re-prices at the live ask (never up)">
            now {fmtMoney(live)} ({live >= p.limitPrice ? "+" : ""}{((live / p.limitPrice - 1) * 100).toFixed(1)}% since)
          </span>
        )}
      </div>

      {(blockers.length > 0 || info.length > 0 || (!rd && p.context?.autoGate)) && (
        <ul className="blocker-list">
          {blockers.map((b) => (
            <li key={b.code} className="blocker fail" title={b.overridable
              ? "This check can be acknowledged by a labeled override with a reason (journaled). It is never bypassed by the plain Approve button."
              : "This check cannot be overridden - refresh once the evidence exists."}>
              <b>{b.label}</b>{b.detail ? ` — ${b.detail}` : ""}
              <span className="muted"> · {b.overridable ? "override possible" : "not overridable"}</span>
            </li>
          ))}
          {info.map((b) => (
            <li key={`i-${b.code}`} className="blocker info"
              title="Why this card was not approved automatically. It does not block your decision.">
              <b>waits for you</b> — {b.detail ?? b.label}
            </li>
          ))}
          {!rd && p.context?.autoGate && (
            <li className="blocker info" title="The last automatic check, before this card was ever validated with the readiness checks. Refresh to replace it with the current state.">
              <b>last automatic check</b> — {p.context.autoGate}
            </li>
          )}
        </ul>
      )}

      {(plan || rp) && (
        <div className="risk-grid" title="The FINAL plan Approve would submit - separate from the analyst's sizing narrative.">
          <span>purchase allocation limit</span><b>{sizing?.budget != null ? `$${fmtMoney(sizing.budget, 0)}` : "—"}</b>
          <span>approved planned-risk budget</span>
          <b title={plan?.riskBudgetSource ?? rp?.budgetSource ?? ""}>{(plan?.riskBudget ?? rp?.budget) != null ? `$${fmtMoney(plan?.riskBudget ?? rp?.budget, 2)}` : "—"}</b>
          <span>est. risk per {isOpt ? "contract" : "share"}</span>
          <b title={`basis: ${plan?.unitLossBasis ?? rp?.unitLossBasis ?? "none"} · estimator ${plan?.estimatorVersion ?? rp?.estimatorVersion ?? "?"}`}>
            {(plan?.unitLoss ?? rp?.unitLoss) != null ? `$${fmtMoney(plan?.unitLoss ?? rp?.unitLoss, 2)}` : "no estimate"}
          </b>
          <span>final quantity × risk</span>
          <b className={plan?.withinBudget === false ? "neg" : plan?.withinBudget ? "pos" : ""}>
            {plan ? `${plan.qty} × ${plan.unitLoss != null ? `$${fmtMoney(plan.unitLoss, 2)}` : "?"} = ${plan.plannedRisk != null ? `$${fmtMoney(plan.plannedRisk, 2)}` : "no estimate"}` : "—"}
            {plan?.withinBudget === false ? " · exceeds budget" : plan?.withinBudget ? " · within budget" : ""}
            {plan?.requestedQty != null && plan?.planQty != null && plan.requestedQty !== plan.qty ? ` (analyst asked ${plan.requestedQty})` : ""}
          </b>
          <span>final stop</span>
          <b>{(plan?.finalStop ?? rp?.finalStop) != null ? fmtMoney(plan?.finalStop ?? rp?.finalStop)
            : "—"}{(plan?.originalStop ?? rp?.originalStop) != null && (plan?.originalStop ?? rp?.originalStop) !== (plan?.finalStop ?? rp?.finalStop)
            ? ` (analyst: ${fmtMoney(plan?.originalStop ?? rp?.originalStop)})` : ""}</b>
          <span>quote</span>
          <b>{(plan?.quoteSource ?? rp?.quote?.source) ?? "none"}{(plan?.quoteAgeS ?? rp?.quote?.ageS) != null ? ` · ${Math.round(plan?.quoteAgeS ?? rp?.quote?.ageS)}s old` : ""}{(plan?.quoteDelayed ?? rp?.quote?.delayed) ? " · delayed" : ""}</b>
          {(() => {
            const ec = plan?.execCost ?? rp?.execCost;
            if (!ec) return null;
            const known = ec.status === "known";
            return (<>
              <span>round trip now</span>
              <b className={known ? "" : "muted"} title={known
                ? `buy at the ask, sell at the bid immediately, plus both sides' fees: spread $${fmtMoney(ec.spread, 2)} (${ec.spreadPerUnit} per unit) + entry fees $${fmtMoney(ec.entryFees, 2)} + exit fees $${fmtMoney(ec.exitFees, 2)} on ${ec.qty} × ${ec.multiplier}; ${ec.feeBasis}. Not expected profit; the spread is charged once here.`
                : `unknown: ${(ec.reasons ?? []).join("; ")}`}>
                {known
                  ? `$${fmtMoney(ec.roundTrip, 2)} (${(ec.costShareOfPurchase * 100).toFixed(1)}% of $${fmtMoney(ec.purchaseValue, 0)}) · bid ${ec.bid} / ask ${ec.ask}${ec.bidSize != null && ec.askSize != null ? ` · size ${ec.bidSize}×${ec.askSize}` : " · size unknown"}${ec.quoteAgeS != null ? ` · ${Math.round(ec.quoteAgeS)}s` : ""}`
                  : `unknown (${ec.quoteStatus ?? "no quote"})`}
              </b>
            </>);
          })()}
          {(plan?.eventContext ?? p.context?.eventContext) && (() => {
            const ev = plan?.eventContext ?? p.context?.eventContext;
            return (<>
              <span>event</span>
              <b className={ev.status === "event-day" ? "" : "muted"} title="Verified macro-event label (official calendar, verification time). Awareness only - not a gate, not a direction.">
                {ev.label}
              </b>
            </>);
          })()}
          {(plan?.payoff ?? rp?.payoff)?.scenarios && (() => {
            const po = plan?.payoff ?? rp?.payoff;
            const sc = po.scenarios;
            const fmtR = (x: any) => (x?.R != null ? ` (${x.R > 0 ? "+" : ""}${x.R}R)` : "");
            return (<>
              <span>payoff (estimate)</span>
              <b title="Arithmetic on the declared plan: every target hit / first target then the stop / the stop alone. An estimate (delta-linear for options), never a forecast.">
                all targets {sc.allTargets.net >= 0 ? "+" : ""}${fmtMoney(sc.allTargets.net, 0)}{fmtR(sc.allTargets)} · TP1 then stop ${fmtMoney(sc.tp1ThenStop.net, 0)}{fmtR(sc.tp1ThenStop)} · stop ${fmtMoney(sc.stopOnly.net, 0)}
              </b>
              <span>ladder</span>
              <b className={po.ladder?.executable ? "" : "neg"} title={po.ladder?.note ?? "units sold at each rung at this size"}>
                {po.ladder?.units?.join(" / ")}{po.ladder?.runner ? ` +${po.ladder.runner} runner` : ""}{po.ladder?.executable ? " · executable" : " · NOT executable as declared"}
                {po.oneLot ? ` · one-lot: ${po.oneLot.policy} ${po.oneLot.net >= 0 ? "+" : ""}$${fmtMoney(po.oneLot.net, 0)}` : ""}
              </b>
            </>);
          })()}
          {(plan?.adjustments ?? rp?.decisions ?? []).length > 0 && (<>
            <span>adjustments</span>
            <b className="muted">{(plan?.adjustments ?? rp?.decisions).join("; ")}</b>
          </>)}
          <span className="muted note" style={{ gridColumn: "1 / -1" }}>
            Planned stop risk is an estimate, not a guaranteed maximum loss
            {(plan?.stressRisk ?? rp?.stressRisk) ? ` (theoretical maximum ≈ $${fmtMoney(plan?.stressRisk ?? rp?.stressRisk, 0)})` : ""}.
            {rd?.computedAt ? ` Validated ${fmtDateTime(rd.computedAt)}.` : " Not yet validated."}
          </span>
        </div>
      )}

      <div className="prop-facts">
        <span className="prop-fact"><b>{p.context?.sourceName ?? "unknown source"}</b> · {p.context?.confidence ?? "?"}</span>
        {(() => {
          const sg = sourceGradeText(p.context?.sourceGrade);
          return sg ? <span className="prop-fact" title={sg.title}>record <b>{sg.text}</b></span> : null;
        })()}
        {(() => {
          const rf = p.context?.sizing?.riskFirst;
          return rf?.binding ? (
            <span className="prop-fact" title={`Risk-first sizing (${rf.sizedBy ?? ""}): candidates ${JSON.stringify(rf.caps)}; risk budget ${rf.riskBudget ?? "?"} (${rf.riskBudgetSource ?? ""}).`}>
              sized by <b>{rf.binding === "risk" ? "risk" : rf.binding === "notional" ? "budget" : rf.binding === "positionPct" ? "position cap" : rf.binding === "guard" ? "guard (reduced)" : "name cap"}</b>{rf.applied === false ? " (recorded only)" : ""}
            </span>
          ) : null;
        })()}
        {trims && <span className="prop-fact">trims <b>{trims}</b></span>}
        {exitPlan?.premiumStopPct != null && <span className="prop-fact">premium stop <b>{exitPlan.premiumStopPct}%</b></span>}
        {exitPlan?.maxHoldSessions != null && <span className="prop-fact">time box <b>{exitPlan.maxHoldSessions} sessions</b></span>}
        {!exitPlan && p.bracket?.take_profit && <span className="prop-fact">target <b>{fmtMoney(p.bracket.take_profit)}</b></span>}
        {!exitPlan && p.bracket?.stop_loss && <span className="prop-fact">stop <b>{fmtMoney(p.bracket.stop_loss)}</b></span>}
      </div>
      {(() => {
        const t = entryContextText(p.context?.entryContext, p.context?.guards);
        return t ? (
          <div className="muted" style={{ fontSize: 12, margin: "2px 0" }}
            title="Decision-time context computed deterministically from daily bars and quotes (ATR, relative volume time-adjusted, distance to the 20-day MA, move vs the prior close, 20-day relative strength vs SPY, days to cover, market regime). Guards in observe mode only record what they would do.">
            {t}
          </div>
        ) : null;
      })()}
      {analyst?.rationale && (
        <div className="muted" style={{ fontSize: 12, margin: "4px 0" }}
          title="The analyst's own reasoning and sizing narrative - an opinion, kept apart from the final approved plan above">
          <b>analyst's view{rp?.qtyRequested ? ` (asked for ${rp.qtyRequested})` : ""}:</b> {analyst.rationale}
          {p.context?.analystRunId && (
            <>{" "}
              <button className="link-btn" onClick={() => openAnalystRun(p.context.analystRunId)}
                title="open this proposal's analyst run — the full play-by-play">
                view the analysis
              </button>
            </>
          )}
        </div>
      )}
      {(p.rationale || p.context?.explain || analyst?.invalidation) && (
        <details className="prop-details">
          <summary>the full story</summary>
          {p.rationale && <div style={{ margin: "4px 0", fontStyle: "italic" }}>{p.rationale}</div>}
          {analyst?.invalidation && (
            <div className="muted" style={{ fontSize: 12 }}>Invalid if: {analyst.invalidation}</div>
          )}
          {p.context?.explain && <div className="prop-explain">{p.context.explain}</div>}
        </details>
      )}
      {p.context?.riskWarning && (
        <div className="neg" style={{ fontSize: 12, margin: "4px 0" }}
          title="Preflight check against the platform risk caps — align Settings → Risk with the tip budget, or approve half size">
          ⚠ {p.context.riskWarning}
        </div>
      )}
      {checks.some((c: any) => !c.passed) && (
        <ul className="check-list">
          {checks.filter((c: any) => !c.passed).map((c: any) => (
            <li key={c.name} className="check-item fail">
              <b>{c.name.replace(/_/g, " ")}</b>{c.detail ? ` — ${c.detail}` : ""}
            </li>
          ))}
        </ul>
      )}
      <div className="proposal-actions">
        <button className="half-btn" disabled={busy}
          title="Refresh the quotes this plan needs, recompute the stop and size, re-check incidents and every gate, and save the result. Places no order and never raises the entry limit."
          onClick={() => act(() => api.revalidateProposal(p.id), `Revalidated ${p.symbol}`)}>
          <IconRefresh size={12} /> Refresh & revalidate
        </button>
        <button className="approve-btn" disabled={!canApprove}
          title={canApprove ? "Submit exactly the validated plan shown (re-checked at this instant)"
            : state === "blocked" ? "Blocked - see the reasons above" : state === "expired" ? "Expired" : "Refresh and revalidate first"}
          onClick={() => approve(false)}>
          <IconCheck size={12} /> Approve
        </button>
        <button className="half-btn" disabled={!canApprove || budgetBlocked}
          title={budgetBlocked ? "Half size does not help: one unit already exceeds the risk budget"
            : "Half of the validated plan (same limit, same stop)"}
          onClick={() => approve(true)}>
          <IconHalf size={12} /> half size
        </button>
        {state === "blocked" && (
          <button className="half-btn" disabled={!canOverride}
            title={canOverride ? "Acknowledge each failed check by name, see the resulting exposure, and give a reason (journaled)"
              : "At least one failed check cannot be overridden"}
            onClick={() => setOverrideOpen({ half: false })}>
            <IconWarn size={12} /> Override…
          </button>
        )}
        <button className="reject-btn" disabled={busy}
          onClick={() => act(() => api.rejectProposal(p.id), `Rejected ${p.symbol}`)}>
          <IconX size={12} /> Reject
        </button>
      </div>
      {overrideOpen && rd && (
        <OverrideDialog p={p} rd={rd} busy={busy} onClose={() => setOverrideOpen(false)}
          onSubmit={(reason, half) => {
            setOverrideOpen(false);
            act(() => api.approveProposal(p.id, {
              half, expected: rd.fingerprint,
              override: { checks: blockers.map((b) => b.code), acknowledged: blockers.map((b) => b.identity).filter(Boolean), reason },
            }), `Approved ${p.symbol} with an override`);
          }} />
      )}
    </div>
  );
}

function OverrideDialog({ p, rd, busy, onClose, onSubmit }: {
  p: Proposal; rd: any; busy: boolean; onClose: () => void;
  onSubmit: (reason: string, half: boolean) => void;
}) {
  const [reason, setReason] = useState("");
  const [half, setHalf] = useState(false);
  const plan = rd.plan ?? {};
  const qty = half ? Math.max(1, Math.floor((plan.qty ?? p.qty) / 2)) : (plan.qty ?? p.qty);
  const unit = plan.unitLoss;
  const isOpt = p.secType === "OPT";
  return (
    <Modal title={`Override — ${p.symbol}`} onClose={onClose}
      footer={<>
        <button className="half-btn" onClick={onClose}>Cancel</button>
        <button className="approve-btn" disabled={busy || reason.trim().length < 20}
          title={reason.trim().length < 20 ? "A reason of at least 20 characters is required" : "Submit with this override (journaled)"}
          onClick={() => onSubmit(reason.trim(), half)}>
          Submit override
        </button>
      </>}>
      <p className="muted" style={{ marginTop: 0 }}>
        You are accepting the following failed checks by name. The platform protections that cannot be overridden
        (the risk gate, the kill switch, the loss halts, quote freshness at submission) still apply to the order.
      </p>
      <ul className="blocker-list">
        {(rd.blockers ?? []).map((b: any) => (
          <li key={b.code} className="blocker fail"><b>{b.label}</b>{b.detail ? ` — ${b.detail}` : ""}</li>
        ))}
      </ul>
      <div className="risk-grid">
        <span>resulting exposure</span>
        <b>{qty} × {unit != null ? `$${fmtMoney(unit, 2)}` : "no estimate"} = {unit != null ? `$${fmtMoney(unit * qty, 2)}` : "no estimate"} planned risk
          {plan.riskBudget != null ? ` vs $${fmtMoney(plan.riskBudget, 2)} budget` : ""}</b>
        <span>purchase</span>
        <b>{plan.limit != null ? `${qty} × $${fmtMoney(plan.limit)}${isOpt ? " × 100" : ""} ≈ $${fmtMoney(plan.limit * qty * (isOpt ? 100 : 1), 0)}` : "—"}</b>
        {plan.stressRisk != null && (<><span>theoretical maximum</span><b>≈ ${fmtMoney((plan.stressRisk / Math.max(1, plan.qty || 1)) * qty, 0)}</b></>)}
      </div>
      <label style={{ display: "flex", gap: 6, alignItems: "center", fontSize: 12, margin: "6px 0" }}>
        <input type="checkbox" checked={half} onChange={(e) => setHalf(e.target.checked)} /> half size ({Math.max(1, Math.floor((plan.qty ?? p.qty) / 2))})
      </label>
      <textarea value={reason} onChange={(e) => setReason(e.target.value)} rows={3} style={{ width: "100%" }}
        placeholder="Why the desk accepts this (at least 20 characters) — this is written to the journal with the checks and the exposure" />
    </Modal>
  );
}

/* ---------------------------------------------------------------- tips list */

function TipsTab() {
  const live = useStore((s) => s.signals);
  const toast = useStore((s) => s.toast);
  const openAnalystRun = useStore((s) => s.openAnalystRun);
  const loadedState = useAsync(
    () => api.get<Signal[]>("/api/signals?limit=50"), [live.length]);
  const merged = [...live];
  for (const s of loadedState.data ?? []) if (!merged.some((m) => m.id === s.id)) merged.push(s);
  // deleted tips leave the list immediately (the WS update flips them to dismissed)
  const visible = merged.filter((s) => s.status !== "dismissed");
  const { isPhone } = useViewport();
  const [sel, setSel] = useState<Record<string, boolean>>({});
  const selIds = Object.keys(sel).filter((k) => sel[k]);
  const toggleSel = (id: string) => setSel((p) => ({ ...p, [id]: !p[id] }));
  const bulkDelete = async () => {
    if (!selIds.length) return;
    if (!confirm(`Delete ${selIds.length} tip(s)? Waiting armed plans disarm and pending proposals expire.`)) return;
    try {
      const r = await api.dismissSignals(selIds);
      toast("info", `${r.dismissed} tip(s) deleted`);
      setSel({});
      loadedState.reload();
    } catch (e: any) { toast("error", e.message); }
  };

  if (isPhone) {
    return (
      <div className="panel mb">
        <div className="panel-head">Tips</div>
        <div className="bl-cards">
          {loadedState.loading && merged.length === 0 ? <Spinner />
            : merged.length === 0 ? <div className="empty">No tips yet. Add one in Manual tip.</div>
            : visible.slice(0, 30).map((s) => {
              const failed = (s.verification?.checks ?? []).filter((c) => !c.passed);
              const contract = contractLabel(s);
              return (
                <div key={s.id} className="bl-card bl-card--static">
                  <span className="bl-card-l">
                    <span className="bl-card-sym">{s.ticker} <span className={s.direction === "long" ? "pos" : "neg"}>{s.direction}</span>
                      {contract && <span className="muted"> {contract}</span>}
                      <span className={`status-pill ${statusPill(s.status)}`}>{statusLabel(s.status)}</span>
                      {(s.seenCount ?? 1) > 1 && <span className="status-pill dim">×{s.seenCount}</span>}
                      <FlowChip sym={s.ticker} />
                    </span>
                    <span className="bl-card-sub">entry {s.entryPrice ? fmtMoney(s.entryPrice) : "—"} · target {s.targetPrice ? fmtMoney(s.targetPrice) : "—"} · stop {s.stopPrice ? fmtMoney(s.stopPrice) : "—"} · {s.confidence.replace("_", " ")}</span>
                    {s.thesisSummary && <span className="bl-card-sub" style={{ whiteSpace: "normal" }}>{s.thesisSummary}</span>}
                    {s.verification?.flowContext && <span className="bl-card-sub" style={{ whiteSpace: "normal" }}>{s.verification.flowContext}</span>}
                    {s.verification?.calendarContext && <span className="bl-card-sub" style={{ whiteSpace: "normal" }}>⚠ {s.verification.calendarContext}</span>}
                    {failed.length > 0 && <span className="bl-card-sub neg" style={{ whiteSpace: "normal" }}>{failed.map((c) => c.detail || c.name).join("; ")}</span>}
                    <span className="bl-card-sub">{s.sourceName ?? "—"} · {fmtDateTime(s.createdAt)} <CopyChip value={s.id} title={`tip ${s.id} — click to copy`} /> <ArmButton s={s} /> <AnalystLink s={s} /> <ArmedChip s={s} /> <DeleteTipButton s={s} onDone={loadedState.reload} /></span>
                  </span>
                </div>
              );
            })}
        </div>
      </div>
    );
  }

  return (
    <div className="panel mb">
      <div className="panel-head">Tips <span className="sub">every tip the app has read, newest first</span>
        {selIds.length > 0 && (
          <button className="ghost-btn neg" style={{ marginLeft: "auto" }} onClick={bulkDelete}>
            Delete {selIds.length} selected
          </button>
        )}
      </div>
      <div className="scroll-x">
        {loadedState.loading && merged.length === 0 ? (
          <Spinner />
        ) : loadedState.error && merged.length === 0 ? (
          <ErrorState message={loadedState.error} onRetry={loadedState.reload} />
        ) : merged.length === 0 ? (
          <div className="empty">No tips yet. Add one in Manual tip.</div>
        ) : (
          <table className="tbl">
            <thead>
              <tr>
                <th style={{ width: 26 }}><input type="checkbox" className="tip-sel"
                  title="select all shown" aria-label="select all shown"
                  checked={visible.length > 0 && selIds.length === Math.min(visible.length, 50)}
                  onChange={(e) => setSel(e.target.checked
                    ? Object.fromEntries(visible.slice(0, 50).map((s) => [s.id, true])) : {})} /></th>
                <th>Ticker</th>
                <th title="options-flow read for the symbol — click a value to open its story">Flow</th>
                <th>Dir</th><th>Contract</th><th>Book vehicle</th><th>Conf</th><th className="num">Entry</th>
                <th className="num">Tgt/Stop</th><th>Status</th><th>Source</th><th>When</th>
                <th title="Quote a tip's id to review its extract & verify">Id</th>
              </tr>
            </thead>
            <tbody>
              {visible.slice(0, 50).map((s) => (
                <tr key={s.id}
                  title={[s.thesisSummary, s.verification?.flowContext,
                    s.verification?.calendarContext].filter(Boolean).join("\n")}>
                  <td><input type="checkbox" className="tip-sel" checked={!!sel[s.id]}
                    aria-label={`select ${s.ticker}`} onChange={() => toggleSel(s.id)} /></td>
                  <td>
                    <SymIcon sym={s.ticker} size={18} />
                    {(s as any).extraction?.analyst?.runId ? (
                      <button className="link-btn tip-tick"
                        onClick={() => openAnalystRun((s as any).extraction.analyst.runId)}
                        title="open this tip's analyst run — the full play-by-play">
                        <b>{s.ticker}</b>
                      </button>
                    ) : <b>{s.ticker}</b>}
                    {(s.seenCount ?? 1) > 1 && <span className="muted"> ×{s.seenCount}</span>}
                    {" "}<ArmButton s={s} icon />
                  </td>
                  <td><FlowChip sym={s.ticker} /></td>
                  <td className="muted">{s.direction === "short" ? <span className="neg">short ↓</span> : "long"}</td>
                  <td className="muted">{contractLabel(s) ?? "—"}</td>
                  <td>{vehicleChip(s) ?? <span className="muted">—</span>}</td>
                  <td className="muted">{s.confidence.replace("_", " ")}</td>
                  <td className="num">{s.entryPrice ? fmtMoney(s.entryPrice) : "—"}</td>
                  <td className="num muted">
                    {s.targetPrice ? fmtMoney(s.targetPrice) : "—"}/{s.stopPrice ? fmtMoney(s.stopPrice) : "—"}
                  </td>
                  <td>
                    <span className={`status-pill ${statusPill(s.status)}`}
                      title={(s.verification?.checks ?? [])
                        .filter((c) => !c.passed).map((c) => c.detail || c.name).join("; ")}>
                      {statusLabel(s.status)}
                    </span>
                  </td>
                  <td className="muted">{s.sourceName ?? "—"}</td>
                  <td className="muted">{fmtDateTime(s.createdAt)} <ArmedChip s={s} /></td>
                  <td><CopyChip value={s.id} title={`tip ${s.id} — click to copy`} /> <DeleteTipButton s={s} onDone={loadedState.reload} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

/* ---------------------------------------------------------------- sources */

function BookVal({ b }: { b?: { pnl?: number | null; pnlPct?: number | null } }) {
  const pnl = b?.pnl;
  if (pnl == null) return <span className="muted">—</span>;
  return (
    <span className={pnl > 0 ? "pos" : pnl < 0 ? "neg" : "muted"}>
      {fmtMoney(pnl)}{b?.pnlPct != null ? ` (${b.pnlPct.toFixed(1)}%)` : ""}
    </span>
  );
}

function BookCell({ b }: { b?: { pnl?: number | null; pnlPct?: number | null } }) {
  return <td className="num"><BookVal b={b} /></td>;
}

function timeAgo(iso?: string): string {
  if (!iso) return "";
  const m = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (m < 1) return "just now";
  if (m < 60) return `${m}m ago`;
  const h = Math.round(m / 60);
  if (h < 24) return `${h}h ago`;
  return `${Math.round(h / 24)}d ago`;
}

/** Digest now (KNOWLEDGE C3): distill today's chatter in a context channel into
    the knowledge base — opens the streaming digest run. */
function DigestNowButton({ channelId }: { channelId: string }) {
  const toast = useStore((s) => s.toast);
  const openAnalystRun = useStore((s) => s.openAnalystRun);
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    try {
      const out = await api.digestChannel(channelId);
      toast("success", `Digesting ${out.messages} message(s) — opening the run`);
      openAnalystRun(out.runId);
    } catch (e: any) {
      toast("error", e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <button className="link-btn" disabled={busy} onClick={go}
      title="Distill today's conversation into the knowledge base: one daily note (expires in 14d) + durable nuggets promoted to ticker/source scopes">
      {busy ? "digesting…" : "📝 digest now"}
    </button>
  );
}

function PeekButton({ channelId, label }: { channelId: string; label?: string }) {
  const [state, setState] = useState<"idle" | "loading" | "done">("idle");
  const [res, setRes] = useState<any>(null);
  const test = async () => {
    setState("loading"); setRes(null);
    try {
      await api.discordPeek(channelId);
      for (let i = 0; i < 12; i++) {
        await new Promise((r) => setTimeout(r, 1500));
        const out = await api.discordPeekResult(channelId);
        if (out.result) { setRes(out.result); setState("done"); return; }
      }
      setRes({ error: "no response — is the intake running?" }); setState("done");
    } catch (e: any) { setRes({ error: e.message }); setState("done"); }
  };
  const toast = useStore((s) => s.toast);
  const setPageTab = useStore((s) => s.setPageTab);
  const setTipProcess = useStore((s) => s.setTipProcess);
  const [processing, setProcessing] = useState(false);
  const process = async () => {
    setProcessing(true);
    try {
      await api.discordProcessLast(channelId);
      // take the user to the Analyst tab, which tracks this request until the
      // gateway reports what happened (a non-tip message must not look like silence)
      setTipProcess({ channelId, label: label ?? channelId, startedAt: Date.now() });
      setPageTab("analyst");
    } catch (e: any) { toast("error", e.message); }
    finally { setProcessing(false); }
  };
  return (
    <span className="disc-peek">
      <button className="disc-act" disabled={state === "loading"} onClick={test}
        title="Test the connection: fetch this channel's last message">
        {state === "loading" ? "…" : "⟳"}
      </button>
      <button className="disc-act" disabled={processing} onClick={process}
        title="Process this channel's last message as a tip (extraction + analyst)">
        {processing ? "…" : "▶"}
      </button>
      {state === "done" && res && (
        res.error
          ? <span className="neg" style={{ fontSize: 11 }}> {res.error}</span>
          : <span className="muted" style={{ fontSize: 11 }}>
              {" "}last: <b>{res.author}</b> {timeAgo(res.messageAt)} — {(res.text || "(no text)").slice(0, 80)}
            </span>
      )}
    </span>
  );
}

function DiscordSourcesPanel() {
  const toast = useStore((s) => s.toast);
  const catState = useAsync(() => api.discordCatalog(), []);
  const watchState = useAsync(() => api.discordWatch(), []);
  const [sel, setSel] = useState<Record<string, import("../types").DiscordWatch>>({});
  const [busy, setBusy] = useState(false);
  const [q, setQ] = useState("");
  const [monitoredOnly, setMonitoredOnly] = useState(false);
  const [open, setOpen] = useState<Record<string, boolean>>({});
  useEffect(() => {
    const w = watchState.data?.watch;
    if (w) setSel(Object.fromEntries(w.map((e) => [e.channelId, e])));
  }, [watchState.data]);

  const cat = catState.data;
  const toggle = (channelId: string, kind: "dm" | "channel", label: string,
                  guildName: string, defaultName: string) =>
    setSel((prev) => {
      const next = { ...prev };
      if (next[channelId]) delete next[channelId];
      else next[channelId] = {
        channelId, kind, label, guildName, sourceName: defaultName,
        botsOnly: kind === "channel", enabled: true, onboardDays: 7,
      };
      return next;
    });
  const setField = (channelId: string, patch: Partial<import("../types").DiscordWatch>) =>
    setSel((prev) => ({ ...prev, [channelId]: { ...prev[channelId], ...patch } }));

  const save = async () => {
    setBusy(true);
    try {
      await api.setDiscordWatch(Object.values(sel));
      toast("success", `Monitoring ${Object.keys(sel).length} Discord source(s)`);
    } catch (e: any) { toast("error", e.message); }
    finally { setBusy(false); }
  };

  const needle = q.trim().toLowerCase();
  const hit = (s: string) => !needle || s.toLowerCase().includes(needle);
  const ageMin = cat?.at ? Math.round((Date.now() - new Date(cat.at).getTime()) / 60000) : null;
  const selCount = Object.keys(sel).length;

  const Row = ({ channelId, name, kind, guildName, isBot }:
    { channelId: string; name: string; kind: "dm" | "channel"; guildName?: string; isBot?: boolean }) => {
    const on = !!sel[channelId];
    return (
      <div className="disc-row">
        <div className="disc-row-main">
          <label className="disc-toggle">
            <input type="checkbox" checked={on}
              onChange={() => toggle(channelId, kind, name, guildName ?? "", name)} />
            <span>{kind === "channel" ? "#" : ""}{name}{isBot ? <span className="muted"> · bot</span> : null}</span>
          </label>
          <PeekButton channelId={channelId} label={`${kind === "channel" ? "#" : ""}${name}`} />
        </div>
        {on && (
          <div className="disc-opts">
            <input className="disc-src" value={sel[channelId].sourceName}
              title="source name (its own scorecard)"
              onChange={(e) => setField(channelId, { sourceName: e.target.value })} />
            <label className="muted" title="ON: only bot posts become tips — right for alert-bot rooms. Turn it OFF when the tips come from a HUMAN posting as themselves (e.g. a trader's own channel), or that source can never auto-intake a tip.">
              <input type="checkbox" checked={!!sel[channelId].botsOnly}
                onChange={(e) => setField(channelId, { botsOnly: e.target.checked })} /> bots only
            </label>
            <label className="muted" title="Context channel (e.g. trading-floor): general conversation — mirrored for the analyst to search and for daily digests, but NEVER auto-processed as tips.">
              <input type="checkbox" checked={(sel[channelId].mode ?? "tips") === "context"}
                onChange={(e) => setField(channelId, { mode: e.target.checked ? "context" : "tips" })} /> context only
            </label>
            {(sel[channelId].mode ?? "tips") === "context" && (
              <DigestNowButton channelId={channelId} />
            )}
            <label className="muted" title="onboard: mirror this many days of the channel's history (max 90) so the analyst has the backstory — no re-downloads">
              onboard <input className="disc-days" type="number" min={0} max={90}
                value={sel[channelId].onboardDays ?? 0}
                onChange={(e) => setField(channelId, {
                  onboardDays: Math.max(0, Math.min(90, Number(e.target.value) || 0)) })} />d
            </label>
          </div>
        )}
      </div>
    );
  };

  const dms = (cat?.dms ?? []).filter((d) => hit(d.name) && (!monitoredOnly || sel[d.channelId]));
  const guilds = (cat?.guilds ?? []).map((g) => {
    const chans = g.channels.filter((c) => (hit(c.name) || hit(g.guildName) || hit(c.category ?? ""))
      && (!monitoredOnly || sel[c.channelId]));
    return { ...g, shown: chans };
  }).filter((g) => g.shown.length > 0);

  // Discord's folder structure: channels arrive sorted by category — group the
  // consecutive runs so each category renders as a collapsible folder
  const byCategory = (chans: import("../types").DiscordCatalogChannel[]) => {
    const groups: { category: string; chans: typeof chans }[] = [];
    for (const c of chans) {
      const catName = c.category ?? "";
      const last = groups[groups.length - 1];
      if (last && last.category === catName) last.chans.push(c);
      else groups.push({ category: catName, chans: [c] });
    }
    return groups;
  };

  return (
    <div className="panel mb">
      <div className="panel-head">
        Discord intake
        <span className="sub">
          {catState.loading ? "loading…"
            : !cat?.user ? "no catalog yet — start the intake (scripts\\start.ps1)"
            : `connected as ${cat.user.username} · ${selCount} monitored · catalog ${ageMin ?? "?"} min ago`}
        </span>
        <span style={{ flex: 1 }} />
        <button className="link-btn" onClick={() => catState.reload()}>refresh</button>
        <button className="primary-btn" disabled={busy} onClick={save}>Save</button>
      </div>
      <div className="panel-body">
        <div className="muted" style={{ fontSize: 12, marginBottom: 8 }}>
          Pick which DMs and channels feed the pipeline — nothing else is read. Use <b>test</b> to
          confirm a source is connected (shows its last message). Each enabled source keeps its own scorecard.
        </div>
        <div className="disc-controls">
          <input className="disc-search" placeholder="Filter by name (e.g. jon, alerts, OWLS)…"
            value={q} onChange={(e) => setQ(e.target.value)} />
          <label className="muted"><input type="checkbox" checked={monitoredOnly}
            onChange={(e) => setMonitoredOnly(e.target.checked)} /> monitored only</label>
        </div>
        {catState.loading ? <Spinner />
          : !cat?.user ? (
            <div className="empty">Start the intake (it launches with the app) — it reports the
              DMs and channels you can see here, then pick sources.</div>
          ) : (
            <div className="disc-cols">
              <div>
                <div className="disc-head">Servers {guilds.length ? `(${guilds.length})` : ""}</div>
                {guilds.length === 0 ? <div className="muted">none match</div>
                  : guilds.map((g) => {
                    const isOpen = !!open[g.guildId] || !!needle || monitoredOnly;
                    const enabledHere = g.shown.filter((c) => sel[c.channelId]).length;
                    return (
                      <div key={g.guildId} className="disc-guild">
                        <button className="disc-guild-name" onClick={() =>
                          setOpen((p) => ({ ...p, [g.guildId]: !isOpen }))}>
                          <span>{isOpen ? "▾" : "▸"} {g.guildName}</span>
                          <span className="muted"> {g.shown.length} ch{enabledHere ? ` · ${enabledHere} on` : ""}</span>
                        </button>
                        {isOpen && byCategory(g.shown).map(({ category, chans }) => {
                          const key = `${g.guildId}/${category}`;
                          const catOpen = open[key] !== false || !!needle || monitoredOnly;
                          const onHere = chans.filter((c) => sel[c.channelId]).length;
                          return (
                            <div key={key || "_"} className="disc-cat">
                              {category && (
                                <button className="disc-cat-name" onClick={() =>
                                  setOpen((p) => ({ ...p, [key]: !catOpen }))}>
                                  <span>{catOpen ? "▾" : "▸"} {category}</span>
                                  <span className="muted"> {chans.length}{onHere ? ` · ${onHere} on` : ""}</span>
                                </button>
                              )}
                              {catOpen && chans.map((c) => (
                                <Row key={c.channelId} channelId={c.channelId} name={c.name}
                                  kind="channel" guildName={g.guildName} />
                              ))}
                            </div>
                          );
                        })}
                      </div>
                    );
                  })}
              </div>
              <div>
                <div className="disc-head">Direct messages {dms.length ? `(${dms.length})` : ""}</div>
                {dms.length === 0 ? <div className="muted">none match</div>
                  : dms.map((d) => (
                    <Row key={d.channelId} channelId={d.channelId} name={d.name} kind="dm" isBot={d.isBot} />
                  ))}
              </div>
            </div>
          )}
      </div>
    </div>
  );
}

/** Discord-style read-only viewer over the mirror — proof the history the
    analyst reads is actually in OUR database. Newest at the bottom, "load
    older" prepends, search filters server-side. */
function MirrorViewer() {
  const toast = useStore((s) => s.toast);
  const setTipProcess = useStore((s) => s.setTipProcess);
  const setPageTab = useStore((s) => s.setPageTab);
  const analyze = async (m: import("../types").DiscordMirrorMessage) => {
    try {
      const { key } = await api.discordAnalyzeMessage(m.id);
      // same progress banner as "▶ tip" — it polls the key until the outcome lands
      setTipProcess({ channelId: key,
        label: `${m.author} · ${(m.postedAt ?? "").slice(0, 16)}`, startedAt: Date.now() });
      setPageTab("analyst");
    } catch (e: any) { toast("error", e.message); }
  };
  const watchState = useAsync(() => api.discordWatch(), []);
  const sources = [...new Set((watchState.data?.watch ?? [])
    .map((w) => w.sourceName).filter(Boolean))];
  const [source, setSource] = useState("");
  const [q, setQ] = useState("");
  const [msgs, setMsgs] = useState<import("../types").DiscordMirrorMessage[] | null>(null);
  const [exhausted, setExhausted] = useState(false);
  const scrollRef = useRef<HTMLDivElement>(null);
  const load = async (before?: string) => {
    const batch = await api.discordMessages({
      source: source || undefined, contains: q.trim() || undefined,
      before, limit: 80 });
    const asc = [...batch].reverse();               // API is newest-first; chat reads oldest→newest
    setExhausted(batch.length < 80);
    if (before) {
      const el = scrollRef.current;
      const keep = el ? el.scrollHeight - el.scrollTop : 0;
      setMsgs((prev) => [...asc, ...(prev ?? [])]);
      requestAnimationFrame(() => {                 // keep the reading position
        if (el) el.scrollTop = el.scrollHeight - keep;
      });
    } else {
      setMsgs(asc);
      requestAnimationFrame(() => {
        const el = scrollRef.current;
        if (el) el.scrollTop = el.scrollHeight;     // open at the newest, like Discord
      });
    }
  };
  useEffect(() => { load().catch(() => setMsgs([])); }, [source]);
  const search = () => load().catch(() => undefined);
  let lastDay = "";
  return (
    <div className="panel mb">
      <div className="panel-head">
        Mirror
        <span className="sub">the messages the analyst can search — cached in our database</span>
        <span style={{ flex: 1 }} />
        <select className="mir-src" value={source} onChange={(e) => setSource(e.target.value)}>
          <option value="">all sources</option>
          {sources.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <input className="mir-search" placeholder="search text…" value={q}
          onChange={(e) => setQ(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && search()} />
        <button className="link-btn" onClick={search}>search</button>
      </div>
      <div className="mir-scroll" ref={scrollRef}>
        {msgs == null ? <Spinner />
          : msgs.length === 0 ? (
            <div className="empty">Nothing mirrored{source ? ` for ${source}` : ""} yet — the
              intake mirrors watched channels while it runs; “onboard Nd” on a source backfills
              its history.</div>
          ) : (
            <>
              {!exhausted && (
                <div className="mir-older">
                  <button className="link-btn"
                    onClick={() => msgs[0]?.postedAt && load(msgs[0].postedAt!).catch(() => undefined)}>
                    ↑ load older
                  </button>
                </div>
              )}
              {msgs.map((m) => {
                const day = (m.postedAt ?? "").slice(0, 10);
                const divider = day && day !== lastDay;
                lastDay = day || lastDay;
                return (
                  <div key={m.id}>
                    {divider && <div className="mir-day">{day}</div>}
                    <div className="mir-msg">
                      <div className="mir-meta">
                        <b>{m.author}</b>
                        {m.isBot && <span className="status-pill dim">bot</span>}
                        {!source && m.source && <span className="mir-chan">{m.source}</span>}
                        <span className="muted">{(m.postedAt ?? "").slice(11, 16)}</span>
                        <button className="disc-act" onClick={() => analyze(m)}
                          title="Analyse THIS message as a tip (ad-hoc — extraction + analyst; stale messages replay on history)">
                          ▶
                        </button>
                      </div>
                      <div className="mir-text">{m.text || <span className="muted">(no text)</span>}</div>
                      {m.images.length > 0 && (
                        <div className="mir-imgs">
                          {(m.localImages?.length ?? 0) > 0
                            ? m.localImages!.map((_, i) => (
                              <a key={i} href={`/api/tip/discord/media/${m.id}/${i}`}
                                target="_blank" rel="noreferrer">
                                <img className="mir-thumb" loading="lazy" alt={`image ${i + 1}`}
                                  src={`/api/tip/discord/media/${m.id}/${i}`} />
                              </a>
                            ))
                            : m.images.map((u, i) => (
                              <a key={i} href={u} target="_blank" rel="noreferrer">image {i + 1} ↗</a>
                            ))}
                          {(m.localImages?.length ?? 0) === 0 && (
                            <span className="muted"> (not yet in our store — CDN links may expire)</span>
                          )}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </>
          )}
      </div>
    </div>
  );
}

function DeleteTipButton({ s, onDone }: { s: any; onDone: () => void }) {
  const toast = useStore((st) => st.toast);
  const del = async (e: any) => {
    e.stopPropagation();
    if (!confirm(`Delete the ${s.ticker} tip from ${s.sourceName ?? "?"}? Any waiting armed plan disarms and any pending proposal expires.`)) return;
    try { await api.dismissSignals([s.id]); toast("info", `${s.ticker} tip deleted`); onDone(); }
    catch (err: any) { toast("error", err.message); }
  };
  return <button className="an-note-del" title="delete this tip (waiting plans disarm, pending proposals expire)"
    onClick={del}>×</button>;
}

function ArmedChip({ s }: { s: any }) {
  // ARM-GAPS F2: the tip row says when a live armed plan is waiting for it
  const rid = s?.extraction?.analyst?.armedRunId;
  const armed = useStore((st) => st.techniqueArmed);
  const openArmedPlan = useStore((st) => st.openArmedPlan);
  const live = rid ? armed.find((a) => a.runId === rid && (a.status === "armed" || a.status === "paused")) : undefined;
  if (!live) return null;
  const waiting = (live.triggers ?? []).filter((t) => ["waiting", "observed"].includes(t.status)).map((t) => t.entry);
  return (
    <button className="link-btn" onClick={() => openArmedPlan(live.runId)}
      title="this tip has a LIVE armed plan waiting for its level — opens the Armed page">
      ⚡ armed{waiting.length ? ` @ ${waiting.map((x) => Number(x).toFixed(2)).join("/")}` : ""}
      {(live.horizonSessions ?? 1) > 1 ? ` · day ${live.sessionDay}/${live.horizonSessions}` : ""}
    </button>
  );
}

function SourcePoliciesPanel() {
  // ARM-GAPS E6: per-source policy editor — writes techniques.tip.sources
  // (the same overlay resolve_policy reads); blank = the platform default
  const toast = useStore((s) => s.toast);
  const settings = useStore((s) => s.settings);
  const defMode = String(settings["techniques.tip.mode"] ?? "proposal");
  const cardsState = useAsync(() => api.sourceScorecards(), []);
  const [overrides, setOverrides] = useState<Record<string, any>>({});
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setOverrides({ ...((settings["techniques.tip.sources"] as any) ?? {}) });
  }, [settings]);
  const names = Array.from(new Set([
    ...Object.keys(overrides),
    ...((cardsState.data ?? []).map((c) => c.source)),
  ])).sort();
  const setF = (name: string, key: string, val: any) =>
    setOverrides((prev) => ({ ...prev, [name]: { ...(prev[name] ?? {}), [key]: val } }));
  const save = async () => {
    setBusy(true);
    try {
      await api.patchSettings({ "techniques.tip.sources": overrides });
      toast("success", "Per-source policies saved");
    } catch (e: any) { toast("error", e.message); } finally { setBusy(false); }
  };
  if (!names.length) return null;
  return (
    <div className="panel mb">
      <div className="panel-head">Per-source policy
        <span className="sub">mode, entry doctrine and budget per source — tip-time entry is EARNED on the scorecard below</span>
        <button className="ghost-btn" style={{ marginLeft: "auto" }} disabled={busy} onClick={save}>Save policies</button>
      </div>
      <div className="scroll-x">
        <table className="tbl">
          <thead><tr><th>Source</th><th>Mode</th><th>Entry</th>
            <th className="num">Budget/tip ($)</th><th className="num">Horizon (sess)</th><th>Min conviction</th></tr></thead>
          <tbody>
            {names.map((n) => {
              const o = overrides[n] ?? {};
              return (
                <tr key={n}>
                  <td><b>{n}</b></td>
                  <td><select value={o.mode ?? ""} onChange={(e) => setF(n, "mode", e.target.value || undefined)}>
                    <option value="">default ({defMode})</option><option value="shadow">shadow</option>
                    <option value="alert">alert</option><option value="proposal">proposal</option>
                    <option value="auto">auto</option></select>
                    {(() => {   // earned-auto graduation state (POST-SOAK Phase 2)
                      const effMode = o.mode || defMode;
                      if (effMode !== "auto") return null;
                      if (o.mode === "auto") return (
                        <div className="muted" style={{ fontSize: 11, marginTop: 2 }}
                          title="an explicit per-source auto bypasses the graduation bar — you said so">
                          explicit — bypasses the bar</div>);
                      const c = (cardsState.data ?? []).find((x) => x.source === n) as any;
                      const g = c?.trust?.graded ?? 0;
                      const hits = c?.trust?.hits ?? 0;
                      const needN = Number(settings["techniques.tip.auto_min_graded"] ?? 5);
                      const needHit = Number(settings["techniques.tip.auto_min_hit"] ?? 0.4);
                      const earned = g >= needN && (g === 0 || hits / g >= needHit);
                      return (
                        <div className="muted" style={{ fontSize: 11, marginTop: 2 }}
                          title="the platform-default auto is EARNED on closed tip positions; until then takes land as pending proposals">
                          {earned ? `auto earned — ${g} graded, ${hits} hit`
                            : `auto pending — ${g}/${needN} graded${g >= needN ? `, hit ${(hits / Math.max(g, 1)).toFixed(2)} < ${needHit}` : ""}`}
                        </div>);
                    })()}</td>
                  <td><select value={o.entry ?? ""} onChange={(e) => setF(n, "entry", e.target.value || undefined)}>
                    <option value="">default (level_touch)</option>
                    <option value="level_touch">level_touch</option>
                    <option value="tip_time">tip_time (earned)</option></select></td>
                  <td className="num"><input type="number" style={{ width: 90 }} value={o.budget_per_tip ?? ""}
                    placeholder="1000" onChange={(e) => setF(n, "budget_per_tip", e.target.value === "" ? undefined : Number(e.target.value))} /></td>
                  <td className="num"><input type="number" style={{ width: 70 }} value={o.horizon_sessions ?? ""}
                    placeholder="15" onChange={(e) => setF(n, "horizon_sessions", e.target.value === "" ? undefined : Number(e.target.value))} /></td>
                  <td><select value={o.min_conviction ?? ""} onChange={(e) => setF(n, "min_conviction", e.target.value || undefined)}>
                    <option value="">default (implied)</option>
                    <option value="implied">implied</option>
                    <option value="explicit_call">explicit_call</option></select></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function SourcesTab() {
  const signalCount = useStore((s) => s.signals.length);
  const state = useAsync(() => api.sourceScorecards(), [signalCount]);
  const cards = state.data ?? [];
  return (
    <>
    <DiscordSourcesPanel />
    <SourcePoliciesPanel />
    <MirrorViewer />
    <div className="panel">
      <div className="panel-head">
        Source scorecards
        <span className="sub">a source earns trust here — tip-time entry and real money are both evidence-gated</span>
      </div>
      <div className="scroll-x">
        {state.loading && cards.length === 0 ? <Spinner />
          : cards.length === 0 ? (
            <div className="empty">No sources yet — every tip source gets two shadow books and a track record.</div>
          ) : (
            <table className="tbl">
              <thead>
                <tr>
                  <th>Source</th><th className="num">Tips</th>
                  <th className="num" title="verified / parked / failed / expired-unfilled">V/P/F/X</th>
                  <th className="num" title="Immediate book: buy the moment the tip verified — the source's raw quality">Tip-time P&amp;L</th>
                  <th className="num" title="Armed book: wait for the level, managed exits — what the app actually does">Level-touch P&amp;L</th>
                  <th>Policy</th><th>Trust</th>
                </tr>
              </thead>
              <tbody>
                {cards.map((c: SourceScorecard) => (
                  <tr key={c.source}>
                    <td><b>{c.source}</b>{(c.seenAgain ?? 0) > 0 && <span className="muted"> ·{c.seenAgain} repeats</span>}</td>
                    <td className="num">{c.signals}</td>
                    <td className="num muted">{c.verified}/{c.parked}/{c.failed}/{c.expiredUnfilled ?? 0}</td>
                    <BookCell b={c.books?.immediate ?? { pnl: c.shadowPnl, pnlPct: c.shadowPnlPct }} />
                    <td className="num">
                      <BookVal b={c.books?.armed} />
                      {c.books?.armed?.outcomes?.expectancyR != null && (
                        <div className={`mono ${(c.books.armed.outcomes.expectancyR ?? 0) > 0 ? "pos" : "neg"}`}
                          style={{ fontSize: 11 }}
                          title={`Per tip taken (unfilled = 0R): ${c.books.armed.outcomes.fired} fired, ${c.books.armed.outcomes.neverTriggered} never triggered, win rate ${c.books.armed.outcomes.winRate ?? "—"}`}>
                          E[R] {c.books.armed.outcomes.expectancyR > 0 ? "+" : ""}{c.books.armed.outcomes.expectancyR} · {c.books.armed.outcomes.scored} scored
                        </div>
                      )}
                    </td>
                    <td className="muted">{c.policy ? `${c.policy.entry.replace("_", " ")} · ${c.policy.mode}` : "—"}</td>
                    <td>
                      <span className={`status-pill ${c.barCleared ? "ok" : "dim"}`}
                        title="Bar: enough verified tips AND a positive ARMED book — required before real money">
                        {c.barCleared ? "cleared" : "shadow"}
                      </span>
                      {c.tipTimeEarned && (
                        <span className="status-pill wait" style={{ marginLeft: 4 }}
                          title="Buying immediately beats waiting for this source — their tips run away; consider tip_time entry in the source policy">
                          tip-time?
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </div>
    </div>
    </>
  );
}

/* ---------------------------------------------------------------- analyst */

/** Tiny inline markdown for the analyst's prose: **bold**, `code`, paragraphs
    and "- " bullets. Enough to read well without a markdown dependency. */
/** Markdown-lite renderer for model/analyst prose: #/##/### headings, ---,
    bullet + numbered lists, **bold**, *italic*, `code`. No dependency, no HTML
    injection (everything stays text nodes). */
function RichText({ text }: { text: string }) {
  const inline = (s: string): ReactNode[] =>
    s.split(/(\*\*[^*]+\*\*|`[^`]+`|\*[^*\s][^*\n]*\*)/g).map((p, i) =>
      p.startsWith("**") && p.endsWith("**") ? <b key={i}>{p.slice(2, -2)}</b>
        : p.startsWith("`") && p.endsWith("`") ? <code key={i}>{p.slice(1, -1)}</code>
        : p.startsWith("*") && p.endsWith("*") && p.length > 2 ? <i key={i}>{p.slice(1, -1)}</i>
        : p);
  const blocks: ReactNode[] = [];
  let key = 0;
  for (const para of text.split(/\n{2,}/)) {
    const ls = para.split("\n").filter((l) => l.trim());
    while (ls.length) {                    // headings / rules can lead a block
      const l = ls[0].trim();
      const h = /^(#{1,4})\s+(.*)$/.exec(l);
      if (h) {
        blocks.push(<div key={key++} className={`rt-h rt-h${h[1].length}`}>{inline(h[2])}</div>);
        ls.shift();
        continue;
      }
      if (/^[-—–_]{3,}$/.test(l)) {
        blocks.push(<hr key={key++} className="rt-hr" />);
        ls.shift();
        continue;
      }
      break;
    }
    if (!ls.length) continue;
    if (ls.every((l) => /^\s*[-•*]\s+/.test(l))) {
      blocks.push(<ul key={key++}>{ls.map((l, j) =>
        <li key={j}>{inline(l.replace(/^\s*[-•*]\s+/, ""))}</li>)}</ul>);
    } else if (ls.length > 1 && ls.every((l) => /^\s*\d+[.)]\s+/.test(l))) {
      blocks.push(<ol key={key++}>{ls.map((l, j) =>
        <li key={j}>{inline(l.replace(/^\s*\d+[.)]\s+/, ""))}</li>)}</ol>);
    } else {
      blocks.push(
        <p key={key++}>
          {ls.map((l, j) => <span key={j}>{inline(l)}{j < ls.length - 1 && <br />}</span>)}
        </p>);
    }
  }
  return <div className="an-rich">{blocks}</div>;
}

const STEP_ICON: Record<string, { path: JSX.Element; cls: string; label: string }> = {
  start: { cls: "dim", label: "start", path: <path d="M5 3l8 5-8 5z" fill="currentColor" stroke="none" /> },
  llm: { cls: "llm", label: "analyst", path: <path d="M8 1.5l1.6 4 4.4.4-3.3 2.9 1 4.3L8 10.8l-3.7 2.3 1-4.3L2 5.9l4.4-.4z" fill="currentColor" stroke="none" /> },
  tool_call: { cls: "call", label: "tool call", path: <path d="M2.5 8h9m0 0L8 4.5M11.5 8L8 11.5" /> },
  tool_result: { cls: "result", label: "result", path: <path d="M13.5 8h-9m0 0L8 4.5M4.5 8L8 11.5" /> },
  note: { cls: "dim", label: "note", path: <path d="M8 4.2v4.6m0 2.6v.1" /> },
  final: { cls: "final", label: "verdict", path: <path d="M3 8.5l3.2 3L13 4.5" /> },
  error: { cls: "error", label: "error", path: <path d="M4.5 4.5l7 7m0-7l-7 7" /> },
  extract: { cls: "llm", label: "extraction", path: <path d="M3 3.5h10M3 8h10M3 12.5h6" /> },
  signal: { cls: "call", label: "verification", path: <path d="M2.5 9.5l3-3 2.5 2.5L13.5 4" /> },
  handoff: { cls: "final", label: "hand-off", path: <path d="M2.5 8h8m0 0L7.5 4.5M10.5 8L7.5 11.5m4-7.5v7" /> },
};

function StepNode({ kind }: { kind: string }) {
  const m = STEP_ICON[kind] ?? STEP_ICON.note;
  return (
    <span className={`an-node an-node--${m.cls}`} title={m.label}>
      <svg viewBox="0 0 16 16" width="14" height="14" fill="none"
        stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
        {m.path}
      </svg>
    </span>
  );
}

/** One-line human summary of a tool result, so the JSON can stay folded. */
function resultSummary(s: AnalystStep): string {
  const r = s.result;
  if (r == null || typeof r !== "object") return "done";
  if (r.error) return String(r.error);
  if (r.note) return String(r.note);
  if (s.tool === "get_quote" && r.last != null) return `${r.symbol} last ${r.last} (bid ${r.bid} / ask ${r.ask})`;
  if (s.tool === "get_chain" && r.expiry) return `${r.underlying} ${r.expiry} · ${r.dte} DTE · spot ${r.spot} · ${(r.strikes ?? []).length} strikes`;
  if (s.tool === "get_expiries") return `${(r.expiries ?? []).length} expiries · spot ${r.spot ?? "?"}`;
  if (s.tool === "get_bars") return `${r.bars ?? "?"} bars · range ${r.low ?? "?"}–${r.high ?? "?"}`;
  if (s.tool === "get_flow") {
    if (r.score != null) {
      return `${r.lean ?? "?"} · score ${r.score} · ${(r.flags ?? []).length} flags · ` +
        `${(r.confirmedOvernight ?? []).length} OI-confirmed · story ${(r.story ?? []).length}d`;
    }
    return String(r.flow ?? "no read");
  }
  if (s.tool === "get_earnings") return r.daysToEarnings != null ? `earnings in ~${r.daysToEarnings}d` : "no date known";
  if (s.tool === "get_source_stats") return `${r.signals ?? 0} signals · ${r.verified ?? 0} verified`;
  if (s.tool === "save_note") return `note saved to ${r.scope}`;
  const keys = Object.keys(r).slice(0, 4);
  return keys.map((k) => `${k}: ${JSON.stringify(r[k])}`).join(" · ").slice(0, 120);
}

function ArgChips({ args }: { args: any }) {
  if (!args || typeof args !== "object") return null;
  return (
    <span className="an-args">
      {Object.entries(args).map(([k, v]) => (
        <span key={k} className="an-arg"><span className="an-arg-k">{k}</span>{String(v)}</span>
      ))}
    </span>
  );
}

function StepRow({ s, openRun }: { s: AnalystStep; openRun?: (id: string) => void }) {
  const m = STEP_ICON[s.kind] ?? STEP_ICON.note;
  const at = s.at ? new Date(s.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
  let body: JSX.Element;
  if (s.kind === "tool_call") {
    body = (
      <div className="an-card an-card--call">
        <span className="an-tool">{s.tool}</span>
        <ArgChips args={s.args} />
      </div>
    );
  } else if (s.kind === "tool_result") {
    body = (
      <div className="an-card an-card--result">
        <div className="an-result-line"><span className="an-tool an-tool--dim">{s.tool}</span> {resultSummary(s)}</div>
        {s.result != null && typeof s.result === "object" && (
          <details className="an-fold">
            <summary>data</summary>
            <pre className="an-json">{JSON.stringify(s.result, null, 2).slice(0, 4000)}</pre>
          </details>
        )}
      </div>
    );
  } else if (s.kind === "final" && (!(s.opinion ?? {}).verdict
      || ["digest", "review", "audit"].includes((s.opinion ?? {}).verdict))) {
    // non-appraisal finals (digests, batch reviews, audits) carry prose, not a
    // trade opinion — render the step's own text/summary instead of "?"
    const o = s.opinion ?? {};
    body = (
      <div className="an-card an-card--final an-final--none">
        {o.verdict && (
          <div className="an-final-head">
            <span className="status-pill dim">{String(o.verdict).toUpperCase()}</span>
          </div>
        )}
        <RichText text={String(o.summary ?? s.text ?? "")} />
      </div>
    );
  } else if (s.kind === "final") {
    const o = s.opinion ?? {};
    const cls = o.verdict === "take" ? "ok" : o.verdict === "watch" ? "wait"
      : o.verdict === "review" ? "dim" : "bad";
    body = (
      <div className={`an-card an-card--final an-final--${o.verdict ?? "none"}`}>
        <div className="an-final-head">
          <span className={`status-pill ${cls}`}>{(o.verdict ?? "?").toUpperCase()}</span>
          {(o.contract_label || o.contract) && <b>{o.contract_label ?? o.contract}</b>}
          {o.limit_price != null && <span>@ ≤{o.limit_price}</span>}
          {o.quantity != null && <span>×{o.quantity}</span>}
          {o.confidence != null && <span className="muted">{Math.round(o.confidence * 100)}% confident</span>}
        </div>
        {o.rationale && <RichText text={String(o.rationale)} />}
        {o.invalidation && <div className="an-invalid">Invalid if: {o.invalidation}</div>}
      </div>
    );
  } else if (s.kind === "llm") {
    const t = s.text.trim();
    // the model's last turn is often the raw JSON opinion — the verdict card
    // below renders it readably, so fold the blob instead of duplicating it
    body = t.startsWith("{") && t.endsWith("}")
      ? (
        <div className="an-card an-card--llm">
          <details className="an-fold">
            <summary>final answer as raw JSON — the verdict card below is the readable form</summary>
            <pre className="an-json">{t}</pre>
          </details>
        </div>
      )
      : <div className="an-card an-card--llm"><RichText text={s.text} /></div>;
  } else {
    body = (
      <div className={`an-card an-card--plain ${s.kind === "error" ? "neg" : ""}`}>
        {s.text}
        {s.runId && openRun && (
          <button className="link-btn" style={{ marginLeft: 8 }}
            onClick={() => openRun(s.runId!)}>open the appraisal run →</button>
        )}
      </div>
    );
  }
  return (
    <div className="an-ev">
      <StepNode kind={s.kind} />
      <div className="an-ev-body">
        <div className="an-ev-meta">{m.label}{at && <span> · {at}</span>}</div>
        {body}
      </div>
    </div>
  );
}

/** "So what happened?" — one plain sentence per verdict, because a WATCH chip
    alone doesn't say whether anything was asked of the user or ordered. */
function outcomeLine(run: AnalystRun): string | null {
  if (run.status === "running") return null;
  if (run.status === "failed") {
    // Codex audit finding 4: tools can act BEFORE the final answer validates —
    // a failed run is not necessarily free of side effects. Count receipts.
    const receipts = (run.trace ?? []).filter((s: any) => s.kind === "receipt");
    if (receipts.length > 0) {
      const what = receipts.map((s: any) => s.tool).join(", ");
      return `The run failed AFTER acting: ${receipts.length} side effect${receipts.length > 1 ? "s" : ""} (${what}) — see the play-by-play; the aftermath above reflects them.`;
    }
    return "The run failed — nothing was asked or ordered.";
  }
  const v = run.verdict ?? "";
  if (run.kind === "retro") {
    return "Retro — lessons went to Knowledge (and the rulebook if the grade earned it). No orders.";
  }
  if (run.kind === "intake") {
    if (v === "review") return "Bookkeeping review — nothing tradable, so the analyst reconciled the update against our notes/positions (see the play-by-play). No new tips, no orders.";
    if (v === "no signals") return "Nothing tradable in the message — no action anywhere.";
    return "Each tradable tip got its own appraisal run (linked above) — the verdicts and any proposals live there.";
  }
  if (v === "take") {
    if (run.opinion?.entry_mode === "at_level") {
      return `TAKE at the level — a plan was ARMED waiting for ${run.opinion?.entry_level ?? "the tip's entry"} on the underlying (see the Armed page). No market order now; if the level never comes, the plan expires with the tip's horizon.`;
    }
    return "TAKE — a proposal was created: approve/reject it in the strip at the top of this page (an auto-mode source self-approves through the risk gate). On the fill it becomes a managed position running the analyst's exit plan.";
  }
  if (v === "watch") return "WATCH — right idea, wrong moment: nothing was ordered and nothing needs your approval. The tip stays on the Tips tab (arm it there if you want the level watched); the shadow books still track the source's call.";
  if (v === "skip") return "SKIP — the analyst passed: nothing was ordered, nothing needs you. The shadow books may still record it for the source's scorecard.";
  return null;
}

/** "What happened next" — the verdict's paper trail: the proposal this run
    minted, your decision on it, the fill, and the position it became. */
function RunAftermath({ runId }: { runId: string }) {
  const setPage = useStore((s) => s.setPage);
  const setPageTab = useStore((s) => s.setPageTab);
  const st = useAsync(() => api.listProposals(true, 100), [runId]);
  const p = (st.data ?? []).find((x: any) => x.context?.analystRunId === runId);
  if (!p) return null;
  const oc = p.outcome;
  const what = p.context?.vehicle?.display ?? p.symbol;
  const cost = p.limitPrice != null
    ? p.limitPrice * p.qty * (p.secType === "OPT" || p.secType === "SPREAD" ? 100 : 1) : null;
  return (
    <div className="an-aftermath">
      <div className="an-aftermath-t">What happened next</div>
      <ul>
        <li>
          Proposal created {fmtDateTime(p.createdAt)} — {p.side} {p.qty} × {what}
          {p.limitPrice != null && <> @ {fmtMoney(p.limitPrice)} LMT</>}
          {cost != null && <> ≈ {fmtMoney(cost, 0)}</>}
        </li>
        {p.status === "pending" && (
          <li>
            Awaiting your decision —{" "}
            <button className="link-btn" onClick={() => setPageTab("approvals")}>open Approvals</button>
          </li>
        )}
        {(p.status === "executed" || p.status === "approved" || p.status === "failed") && p.decidedAt && (
          <li>Approved {fmtDateTime(p.decidedAt)}{p.decidedVia ? ` via ${p.decidedVia}` : ""} → order sent through the risk gate</li>
        )}
        {p.status === "rejected" && (
          <li>Rejected {p.decidedAt ? fmtDateTime(p.decidedAt) : ""}{p.decidedVia ? ` via ${p.decidedVia}` : ""} — nothing was ordered</li>
        )}
        {p.status === "expired" && (
          <li>Expired undecided{p.context?.expiredReason ? ` — ${p.context.expiredReason}` : " (TTL)"} — nothing was ordered</li>
        )}
        {oc?.orderStatus === "FILLED" && (
          <li className="pos">Filled {oc.filledQty ?? p.qty} @ {oc.avgFillPrice != null ? fmtMoney(oc.avgFillPrice) : "?"}</li>
        )}
        {oc?.orderStatus && oc.orderStatus !== "FILLED" && (
          <li className={["REJECTED", "REJECTED_RISK", "CANCELLED"].includes(oc.orderStatus) ? "neg" : undefined}>
            Order {oc.orderStatus.toLowerCase().replace("_", " ")}{oc.rejectReason ? ` — ${oc.rejectReason}` : " — waiting for a fill"}
          </li>
        )}
        {oc?.positionId && (
          <li>
            <button className="link-btn" onClick={() => setPage("portfolios")}
              title="The fill was adopted by the durable manager — its exit plan runs it. Opens Portfolios.">
              → managed position ({oc.positionStatus === "closed" ? "closed" : oc.positionStatus ?? "open"}) — open Portfolios
            </button>
          </li>
        )}
      </ul>
    </div>
  );
}

function AnalystRunDetail({ id }: { id: string }) {
  const setFocus = useStore((s) => s.setAnalystFocus);
  const [run, setRun] = useState<AnalystRun | null>(null);
  const [live, setLive] = useState<AnalystStep[]>([]);
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);          // follow the tail only while the user is at it
  useEffect(() => {
    setRun(null); setLive([]); stickRef.current = true;
    let dead = false;
    api.analystRun(id).then((r) => !dead && setRun(r)).catch(() => undefined);
    // live: append steps for THIS run as they stream in
    const off = onAnalystStep(({ runId, step }) => {
      if (runId === id) setLive((prev) => prev.some((p) => p.seq === step.seq) ? prev : [...prev, step]);
    });
    return () => { dead = true; off(); };
  }, [id]);
  // poll as a fallback while the run is live (a missed WS frame never strands the view)
  useEffect(() => {
    if (run && run.status === "running") {
      const t = setInterval(() => api.analystRun(id).then((r) => {
        setRun(r); if (r.status !== "running") clearInterval(t);
      }).catch(() => undefined), 2500);
      return () => clearInterval(t);
    }
  }, [run?.status, id]);

  // merge persisted trace with any live steps not yet persisted
  const bySeq = new Map<number, AnalystStep>();
  for (const s of run?.trace ?? []) bySeq.set(s.seq, s);
  for (const s of live) if (!bySeq.has(s.seq)) bySeq.set(s.seq, s);
  const steps = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
  const running = run?.status === "running";

  // auto-scroll to the newest step, but only when already reading the tail
  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [steps.length, running]);

  if (!run) return <div className="panel an-detail"><div className="panel-body"><Spinner /></div></div>;
  return (
    <div className="panel an-detail">
      <div className="panel-head">
        <b>{run.ticker}</b> <span className="muted">· {run.source ?? "?"}</span>
        {run.kind === "intake" && <span className="status-pill dim" title="the whole message's intake: extraction, verification, hand-offs, review">intake</span>}
        <span className={`status-pill ${running ? "wait" : run.verdict === "take" ? "ok" : run.verdict === "skip" ? "bad" : "dim"}`}>
          {running ? "running…" : run.verdict ?? run.status}
        </span>
        <CopyChip value={run.id} title={`analyst run ${run.id} — click to copy; quote it to review/tune`} />
        {run.parentId && (
          <button className="link-btn" onClick={() => useStore.getState().openAnalystRun(run.parentId!)}
            title="the message-level intake run that spawned this appraisal">
            ⇡ intake #{run.parentId.slice(0, 8)}
          </button>
        )}
        {(run.opinion as any)?.armedRunId && (
          <button className="link-btn" onClick={() => useStore.getState().openArmedPlan((run.opinion as any).armedRunId)}
            title="the armed plan this appraisal created — opens the Armed page">
            ⚡ armed #{String((run.opinion as any).armedRunId).slice(0, 8)}
          </button>
        )}
        <span style={{ flex: 1 }} />
        <span className="muted" style={{ fontSize: 11 }}
          title={`Tools available: ${run.tools.join(", ")}`}>
          {run.model} · {run.tools.length} tools
        </span>
      </div>
      {(run.children?.length ?? 0) > 0 && (
        <div className="an-kids">
          spawned appraisals:
          {run.children!.map((c) => (
            <button key={c.id} className="link-btn"
              onClick={() => useStore.getState().openAnalystRun(c.id)}>
              {c.ticker} → {(c.verdict ?? c.status).replace("_", " ")}
            </button>
          ))}
        </div>
      )}
      {outcomeLine(run) && <div className="an-outcome">{outcomeLine(run)}</div>}
      <div className="an-flow-wrap" ref={scrollRef}
        onScroll={() => {
          const el = scrollRef.current;
          if (el) stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
        }}>
        <div className="an-flow">
          {steps.map((s) => <StepRow key={s.seq} s={s} openRun={setFocus} />)}
          {running && (
            <div className="an-ev">
              <span className="an-node an-node--pulse"><span className="an-dot" /></span>
              <div className="an-ev-body"><div className="an-card an-card--plain muted">thinking…</div></div>
            </div>
          )}
        </div>
        {!running && <RunAftermath runId={run.id} />}
        {run.error && <div className="neg" style={{ fontSize: 12, margin: "8px 12px" }}>{run.error}</div>}
      </div>
    </div>
  );
}

const NOTE_SCOPES = ["general", "rule", "ticker:", "source:"];

/* ------------------------------------------------------------ knowledge base */

function KnowledgeComposer({ onSaved }: { onSaved: () => void }) {
  const toast = useStore((s) => s.toast);
  const [scope, setScope] = useState("general");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const add = async () => {
    if (!text.trim()) return;
    setBusy(true);
    try {
      await api.addTipNote(scope.trim() || "general", text.trim());
      setText("");
      toast("success", "Saved — the analyst reads it on every matching run");
      onSaved();
    } catch (e: any) { toast("error", e.message); } finally { setBusy(false); }
  };
  return (
    <div className="kb-compose">
      <input className="an-note-scope-in" list="note-scopes" value={scope}
        onChange={(e) => setScope(e.target.value)} aria-label="note scope"
        title='scope: "general", "rule" (rides on EVERY run), "ticker:SPY" or "source:name"' />
      <datalist id="note-scopes">{NOTE_SCOPES.map((s) => <option key={s} value={s} />)}</datalist>
      <textarea rows={2} value={text} onChange={(e) => setText(e.target.value)}
        placeholder="Teach the desk something durable — matching notes reach the analyst before every run (Ctrl+Enter saves)…"
        onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) add(); }} />
      <button className="primary-btn" disabled={busy || !text.trim()} onClick={add}>Save note</button>
    </div>
  );
}

function NoteCard({ n, onChanged, index }: {
  n: import("../types").TipNote; onChanged: () => void; index?: number;
}) {
  const toast = useStore((s) => s.toast);
  const openAnalystRun = useStore((s) => s.openAnalystRun);
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState(n.text);
  const [confirmDel, setConfirmDel] = useState(false);
  const [busy, setBusy] = useState(false);
  const act = async (fn: () => Promise<any>) => {
    setBusy(true);
    try { await fn(); onChanged(); } catch (e: any) { toast("error", e.message); }
    finally { setBusy(false); }
  };
  return (
    <div className={`kb-note${n.scope === "rule" ? " kb-note--rule" : ""}`
      + `${n.supersededBy ? " kb-note--old" : ""}${n.needsHuman ? " kb-note--attn" : ""}`}>
      <div className="kb-note-head">
        {index != null && <span className="kb-note-idx">{index}</span>}
        <span className="kb-note-scope">{n.scope === "rule" ? "⚖ rule" : n.scope}</span>
        {n.needsHuman && (
          <span className="status-pill bad"
            title="the weekly rule audit found rules pulling in opposite directions — keep one, delete the other, or keep both deliberately, then resolve">
            needs your call
          </span>
        )}
        {n.supersededBy && (
          <span className="status-pill dim"
            title={n.deletedAt ? `deleted ${timeAgo(n.deletedAt)} — kept as history${n.supersededBy.startsWith("deleted:") ? "" : `, earlier replaced by ${n.supersededBy}`}`
              : `superseded by ${n.supersededBy} — kept as history, no run reads it`}>
            {n.deletedAt ? "deleted" : "superseded"}
          </span>
        )}
        {(() => {
          if (!n.validUntil) return null;
          const days = Math.ceil((new Date(n.validUntil).getTime() - Date.now()) / 86_400_000);
          return (
            <span className={`status-pill ${days <= 0 ? "dim" : days <= 7 ? "wait" : "dim"}`}
              title={`Knowledge TTL: daily digests 14d, ticker/source notes 90d — a run that RELIES on it refreshes it. Supplied to runs ${n.suppliedCount ?? 0}× · relied on ${n.citedCount ?? 0}× (the model's own declaration, not proof it helped)${n.core ? " · CORE rule: always supplied" : ""}. Pin to keep forever${n.scope === "rule" ? " (pinning a rule makes it core)" : ""}.`}>
              {days <= 0 ? "expired" : `expires in ${days}d`}
            </span>
          );
        })()}
        <span className="muted">{n.author}{n.createdAt ? ` · ${timeAgo(n.createdAt)}` : ""}</span>
        {n.runId && <button className="link-btn" title="open the analyst run that saved this note"
          onClick={() => openAnalystRun(n.runId!)}>run</button>}
        <span className="kb-note-acts">
          {n.needsHuman && (
            <button className="link-btn" disabled={busy} title="I've decided — clear the flag (journaled)"
              onClick={() => act(() => api.resolveTipNote(n.id))}>✓ resolved</button>
          )}
          {!n.needsHuman && !n.supersededBy && (
            <button className="link-btn" disabled={busy}
              title="dispute: flag this note for your decision — no audit will merge or expire it while flagged (journaled)"
              onClick={() => act(() => api.disputeTipNote(n.id))}>⚑ dispute</button>
          )}
          {n.validUntil && !n.supersededBy && (
            <button className="link-btn" disabled={busy}
              title="pin: clear the expiry — this note is durable"
              onClick={() => act(() => api.pinTipNote(n.id))}>📌 pin</button>
          )}
          {!editing && (
            <button className="link-btn" title="edit this note in place"
              onClick={() => { setText(n.text); setEditing(true); }}>edit</button>
          )}
          {confirmDel ? (
            <>
              <button className="link-btn danger" disabled={busy}
                onClick={() => act(() => api.deleteTipNote(n.id))}>delete?</button>
              <button className="link-btn" onClick={() => setConfirmDel(false)}>keep</button>
            </>
          ) : (
            <button className="link-btn danger" title="delete this note"
              onClick={() => setConfirmDel(true)}>delete</button>
          )}
        </span>
      </div>
      {editing ? (
        <div className="kb-edit">
          <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} />
          <div style={{ display: "flex", gap: 10, alignItems: "center" }}>
            <button className="primary-btn" disabled={busy || !text.trim()}
              onClick={() => act(async () => { await api.updateTipNote(n.id, text.trim()); setEditing(false); })}>
              save
            </button>
            <button className="link-btn" onClick={() => setEditing(false)}>cancel</button>
          </div>
        </div>
      ) : (
        <div className="kb-note-text"><RichText text={n.text} /></div>
      )}
      <div className="muted" style={{ fontSize: 11, marginTop: 2 }}
        title="Supplied = injected into a run before its first model call. Relied on = the model's own declaration afterwards — not proof the note helped.">
        supplied {n.suppliedCount ?? 0}× · relied on {n.citedCount ?? 0}×
        {n.core ? " · core" : ""}{n.needsHuman ? " · DISPUTED" : ""}
        {n.revisionNo && n.revisionNo > 1 ? ` · rev ${n.revisionNo}` : ""}
      </div>
    </div>
  );
}

type KbView = "all" | "rule" | "ticker" | "source" | "general" | "flagged";

const KB_EMPTY_COUNTS: Record<import("../types").TipNoteCategory, number> = {
  all: 0, rule: 0, ticker: 0, source: 0, general: 0, flagged: 0, daily: 0, experiment: 0, other: 0,
};

function KnowledgeTab() {
  const [notes, setNotes] = useState<import("../types").TipNote[] | null>(null);
  const [total, setTotal] = useState(0);
  // GLOBAL per-category counts from the server (over the history/search filter) —
  // never derived from the loaded page, so "⚠ Needs you · 24" is true even when
  // 12 of those notes sit beyond the first 200
  const [counts, setCounts] = useState<Record<import("../types").TipNoteCategory, number>>(KB_EMPTY_COUNTS);
  const [q, setQ] = useState("");
  const [view, setView] = useState<KbView>("all");
  const [withHistory, setWithHistory] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  // KB-02: propose-only receipts — the audit's judgement waiting for a human
  const [batches, setBatches] = useState<import("../types").KnowledgeBatch[]>([]);
  const PAGE = 200;
  // KB-04: server-side search with a TOTAL — the tab used to filter a silent
  // newest-300 slice while 550 active notes stayed unfetched. 2026-09-16: the
  // CATEGORY filters on the server BEFORE pagination (an older rule or a flagged
  // note beyond the first 200 is reachable through its button), `total` is the
  // filtered total and the loaded count is shown apart from it.
  const load = (append = false) => {
    const offset = append ? (notes?.length ?? 0) : 0;
    if (append) setLoadingMore(true);
    return api.searchTipNotes(q.trim(), offset, PAGE, withHistory, view)
      .then((r) => {
        setTotal(r.total); setCounts(r.counts ?? KB_EMPTY_COUNTS);
        setNotes((prev) => (append && prev ? [...prev, ...r.items] : r.items));
      })
      .catch(() => undefined)
      .finally(() => setLoadingMore(false));
  };
  useEffect(() => {
    const t = setTimeout(() => { load(false); }, 250);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [withHistory, q, view]);
  useEffect(() => { api.knowledgeBatches("proposed").then(setBatches).catch(() => undefined); }, [notes]);
  const needle = q.trim().toUpperCase();
  const all = (notes ?? []).filter((n) =>
    // experiment artifacts are never injected into live runs — they only count
    // and show when the history toggle is on (or when searched for explicitly);
    // the server applies the same rule to `total`, so the two never disagree
    (withHistory || !!needle || !n.scope.startsWith("experiment:")));
  const fetched = notes?.length ?? 0;
  const partial = total > fetched;
  const rules = all.filter((n) => n.scope === "rule");
  const general = all.filter((n) => n.scope === "general");
  const daily = all.filter((n) => n.scope.startsWith("daily:"))
    .sort((a, b) => b.scope.localeCompare(a.scope));
  const flagged = all.filter((n) => n.needsHuman);
  const grouped = (prefix: string): Record<string, typeof all> => {
    const out: Record<string, typeof all> = {};
    for (const n of all) if (n.scope.startsWith(prefix)) (out[n.scope.slice(prefix.length)] ??= []).push(n);
    return out;
  };
  const byTicker = grouped("ticker:");
  const bySource = grouped("source:");
  const other = all.filter((n) => n.scope !== "rule" && n.scope !== "general"
    && !n.scope.startsWith("ticker:") && !n.scope.startsWith("source:")
    && !n.scope.startsWith("daily:") && !n.scope.startsWith("experiment:"));
  const experiments = all.filter((n) => n.scope.startsWith("experiment:"));
  const VIEWS: [KbView, string][] = [
    ["all", "All"], ["rule", "⚖ Rules"], ["ticker", "Tickers"],
    ["source", "Sources"], ["general", "General"], ["flagged", "⚠ Needs you"],
  ];
  const sec = (key: string, title: ReactNode, hint: string, items: typeof all, numbered = false) =>
    items.length === 0 ? null : (
      <div className="kb-sec" key={key}>
        <div className="kb-sec-t">{title} <span className="muted">· {items.length}{partial ? " loaded" : ""} — {hint}</span></div>
        {items.map((n, i) => (
          <NoteCard key={n.id} n={n} onChanged={load} index={numbered ? i + 1 : undefined} />
        ))}
      </div>
    );
  const viewLabel = VIEWS.find(([k]) => k === view)?.[1] ?? "All";
  return (
    <div className="panel mb">
      <div className="panel-head kb-head">Knowledge base
        <span className="sub">what the desk knows — matching notes reach the analyst before every run; ⚖ rules ride on EVERY run and retros refine them</span>
      </div>
      <div className="panel-body">
        <KnowledgeComposer onSaved={load} />
        <div className="kb-bar">
          <div className="seg sm" role="group" aria-label="Knowledge view">
            {VIEWS.map(([k, label]) => (
              <button key={k} className={view === k ? "on" : ""} onClick={() => setView(k)}
                title={`${counts[k]} matching note${counts[k] === 1 ? "" : "s"} in the whole store`}>
                {label}{counts[k] ? ` · ${counts[k]}` : ""}
              </button>
            ))}
          </div>
          <input className="armed-filter kb-search" placeholder="search notes…" value={q}
            onChange={(e) => setQ(e.target.value)} spellCheck={false} aria-label="Search knowledge" />
          <label className="muted kb-hist" title="superseded and TTL-expired notes are kept as history — no run reads them">
            <input type="checkbox" className="tip-sel" checked={withHistory}
              onChange={(e) => setWithHistory(e.target.checked)} /> show history (superseded + expired)
          </label>
        </div>
        {notes != null && (
          <div className="kb-coverage" role="status" aria-live="polite"
            title="the total counts every note matching the current view, history toggle and search — the server filters before paging; loaded = how many of them are on this page">
            <span className="kb-cov-total"><b>{total}</b> {total === 1 ? "note" : "notes"} match {view === "all" ? "" : `“${viewLabel.replace(/^[^A-Za-z]+\s/, "")}”`}{needle ? ` for “${q.trim()}”` : ""}{withHistory ? " incl. history" : ""}</span>
            <span className="kb-cov-loaded">· <b>{fetched}</b> loaded</span>
            {partial && (
              <button className="link-btn kb-more" onClick={() => load(true)} disabled={loadingMore}>
                {loadingMore ? "loading…" : `load ${Math.min(PAGE, total - fetched)} more`}
              </button>
            )}
            {!partial && total > 0 && <span className="muted kb-cov-all">· all loaded</span>}
          </div>
        )}
        {batches.length > 0 && (
          <div className="kb-sec">
            <div className="kb-sec-t">🗂 Audit proposals <span className="muted">· {batches.length} — knowledge
              maintenance is propose-only: merges and expiries the audit judged are recorded here and touch no live
              note until apply is switched on (techniques.tip.knowledge_apply_enabled); contradiction flags still land</span></div>
            {batches.map((b) => (
              <div key={b.id} className="kb-note">
                <div className="kb-note-head">
                  <span className="kb-note-scope">{b.scope}</span>
                  <span className="muted">
                    {b.createdAt ? timeAgo(b.createdAt) : ""} · {b.merges.length} merge{b.merges.length === 1 ? "" : "s"}
                    · {b.expires.length} expir{b.expires.length === 1 ? "y" : "ies"} · {b.flagged.length} flagged
                    · {b.rejected.length} rejected
                  </span>
                </div>
                {b.merges.map((m, i) => (
                  <div key={i} className="kb-note-text muted" style={{ fontSize: 12 }}>
                    merge {m.supersedes.length} → “{m.text}”
                  </div>
                ))}
                {b.expires.length > 0 && (
                  <div className="kb-note-text muted" style={{ fontSize: 12 }}>expire: {b.expires.join(", ")}</div>
                )}
              </div>
            ))}
          </div>
        )}
        {counts.flagged > 0 && view !== "flagged" && (
          <button type="button" className="approvals-note mb" onClick={() => setView("flagged")}>
            ⚠ {counts.flagged} note{counts.flagged === 1 ? "" : "s"} need your call — the weekly rule
            audit found rules pulling against each other{counts.flagged > flagged.length ? ` (${counts.flagged - flagged.length} beyond the loaded page — open the view)` : ""}
          </button>
        )}
        {notes == null ? <Spinner /> : all.length === 0 ? (
          <div className="empty">
            {needle ? `Nothing matches “${q.trim()}”${view === "all" ? "" : ` in ${viewLabel}`}.`
              : view !== "all" ? `No ${viewLabel.replace(/^[^A-Za-z]+\s/, "").toLowerCase()} notes${withHistory ? "" : " (history hidden)"}.`
              : "Empty so far — the analyst saves durable context here after runs and retros; teach it something above."}
          </div>
        ) : (
          <>
            {view === "flagged" && sec("flagged", "⚠ Needs your call",
              "contradictions the rule audit surfaced — resolve, edit or delete", flagged)}
            {view === "all" && sec("daily", "📅 Today & recent digests",
              "context-channel digests (trading-floor …) — they expire after 14d; durable nuggets get promoted", daily)}
            {(view === "all" || view === "rule") &&
              sec("rules", "⚖ Trading rules", "injected into every run, in this order", rules, true)}
            {(view === "all" || view === "ticker") &&
              Object.keys(byTicker).sort().map((t) =>
                sec(`t:${t}`, <><SymIcon sym={t} size={24} /> {t}</>,
                  "read on every run for this ticker", byTicker[t]))}
            {(view === "all" || view === "source") &&
              Object.keys(bySource).sort().map((s) =>
                sec(`s:${s}`, <>📡 {s}</>, "read on every tip from this source", bySource[s]))}
            {(view === "all" || view === "general") &&
              sec("general", "General desk knowledge", "read on every run", general)}
            {view === "all" && sec("other", "Other scopes", "tip-specific and misc notes", other)}
            {view === "all" && sec("exp", "🧪 Experiment artifacts",
              "batch reviews + quarantined historical saves — never injected into live runs", experiments)}
          </>
        )}
      </div>
    </div>
  );
}

/** Tracks a "▶ tip" request until the gateway reports what happened, so a
    message that extracts as no tip (or an intake that's down) never looks
    like silence. */
function ProcessBanner() {
  const pending = useStore((s) => s.tipProcess);
  const setTipProcess = useStore((s) => s.setTipProcess);
  const setFocus = useStore((s) => s.setAnalystFocus);
  const toast = useStore((s) => s.toast);
  const [outcome, setOutcome] = useState<{ cls: string; msg: string; detail?: string } | null>(null);
  useEffect(() => {
    if (!pending) return;
    setOutcome(null);
    let dead = false;
    const preview = (r: any) =>
      r?.author ? `Last message — ${r.author}: “${(r.text || "").slice(0, 140)}”` : undefined;
    const isAdhoc = pending.channelId.startsWith("msg:");   // app-side, no gateway involved
    const t = setInterval(async () => {
      try {
        const { result } = await api.discordProcessResult(pending.channelId);
        if (dead) return;
        if (result?.pending) return;                        // alive and working — keep pulsing
        if (!result) {
          if (Date.now() - pending.startedAt > 90_000) {
            setTipProcess(null);
            setOutcome(isAdhoc
              ? { cls: "", msg: "No progress reported — check the run list on the left; the analysis may still be streaming there." }
              : { cls: "neg", msg: "No response from the intake — is the Discord intake window running? (scripts\\start.ps1 launches it)" });
          }
          return;
        }
        setTipProcess(null);
        if (result.error) {
          setOutcome({ cls: "neg", msg: result.error, detail: preview(result) });
          return;
        }
        const sigs: any[] = result.signals ?? [];
        const withRun = sigs.find((s) => s.analystRunId);
        if (withRun) {
          toast("success", `Tip ${withRun.ticker} (${withRun.status}) — opening its analyst run`);
          setFocus(withRun.analystRunId);
          setOutcome(null);
        } else if (result.intakeRunId) {
          if (sigs.length > 0) {
            toast("success", "Nothing tradable — the analyst reviewed the update against your book");
            setOutcome({
              cls: "",
              msg: `Extracted ${sigs.map((s) => `${s.ticker} [${(s.status || "").replace("_", " ")}]`).join(", ")} — nothing tradable, so the analyst reviewed the update (open run below).`,
              detail: preview(result),
            });
          } else {
            setOutcome({ cls: "", msg: result.note || "The message did not extract as a trade tip — the intake run below shows why.", detail: preview(result) });
          }
          setFocus(result.intakeRunId);
        } else if (sigs.length > 0) {
          setOutcome({
            cls: "",
            msg: `Extracted ${sigs.map((s) => `${s.ticker} [${(s.status || "").replace("_", " ")}]`).join(", ")} — see the Tips tab.`,
            detail: preview(result),
          });
        } else {
          setOutcome({ cls: "", msg: result.note || "The message did not extract as a trade tip.", detail: preview(result) });
        }
      } catch { /* keep polling */ }
    }, 2000);
    return () => { dead = true; clearInterval(t); };
  }, [pending?.channelId, pending?.startedAt]);
  if (!pending && !outcome) return null;
  return (
    <div className="an-procbar">
      {pending ? (
        <>
          <span className="an-dot an-dot--bar" />
          <span>
            {pending.channelId.startsWith("msg:")
              ? <>Analysing the message from <b>{pending.label}</b>… a multi-signal message spawns one appraisal run per tip and can take a few minutes — watch them appear in the list.</>
              : <>Processing the last message from <b>{pending.label}</b>… extraction + appraisal can take ~30 s.</>}
          </span>
        </>
      ) : (
        <>
          <span className={outcome!.cls}>{outcome!.msg}</span>
          {outcome!.detail && <span className="muted">{outcome!.detail}</span>}
          <button className="an-note-del" title="dismiss" onClick={() => setOutcome(null)}>×</button>
        </>
      )}
    </div>
  );
}

type AnKind = "all" | "appraise" | "intake" | "retro" | "digest";
type AnVerdict = "any" | "take" | "watch" | "skip";

function AnalystTab() {
  const focus = useStore((s) => s.analystFocusRunId);
  const setFocus = useStore((s) => s.setAnalystFocus);
  const [runs, setRuns] = useState<import("../types").AnalystRunSummary[] | null>(null);
  const [q, setQ] = useState("");
  const [kind, setKind] = useState<AnKind>("all");
  const [verdict, setVerdict] = useState<AnVerdict>("any");
  const [withExp, setWithExp] = useState(false);
  useEffect(() => {
    let dead = false;
    const load = () => api.analystRuns(200).then((r) => !dead && setRuns(r)).catch(() => undefined);
    load();
    const t = setInterval(load, 4000);      // a run kicked off elsewhere shows within seconds
    // a fresh run streaming in auto-opens + refreshes the list immediately
    const off = onAnalystStep(({ runId, step }) => {
      if (step.kind === "start") setFocus(runId);
      load();
    });
    return () => { dead = true; clearInterval(t); off(); };
  }, [setFocus]);
  const { isPhone } = useViewport();
  const needle = q.trim().toUpperCase();
  const shown = useMemo(() => (runs ?? []).filter((r) =>
    // experiment (historical-batch) runs hide behind the toggle — searching shows them too
    (withExp || !!needle || !r.experiment)
    && (kind === "all" || (r.kind ?? "appraise") === kind)
    && (verdict === "any" || r.verdict === verdict)
    && (!needle || [r.ticker, r.source, r.id, r.verdict, r.kind, r.experiment]
      .some((x) => String(x ?? "").toUpperCase().includes(needle)))),
  [runs, needle, kind, verdict, withExp]);
  const sel = focus ?? shown[0]?.id ?? null;
  const KINDS: [AnKind, string][] = [
    ["all", "All"], ["appraise", "Appraisals"], ["intake", "Intake"],
    ["retro", "Retros"], ["digest", "Digests"],
  ];
  const VERDICTS: [AnVerdict, string][] = [["any", "Any"], ["take", "Take"], ["watch", "Watch"], ["skip", "Skip"]];
  const filtered = runs != null && shown.length !== runs.length;
  const list = (
    <div className="panel an-list">
      <div className="panel-head">Analyst runs
        <span className="sub">{filtered ? `${shown.length} of ${runs!.length}` : "the play-by-play of each run"}</span>
      </div>
      <div className="an-filters">
        <input className="armed-filter" placeholder="search ticker · source · run id…" value={q}
          onChange={(e) => setQ(e.target.value)} spellCheck={false} aria-label="Search analyst runs" />
        <div className="seg sm" role="group" aria-label="Run kind">
          {KINDS.map(([k, label]) => (
            <button key={k} className={kind === k ? "on" : ""} onClick={() => setKind(k)}>{label}</button>
          ))}
        </div>
        <div className="seg sm" role="group" aria-label="Verdict">
          {VERDICTS.map(([v, label]) => (
            <button key={v} className={verdict === v ? "on" : ""} onClick={() => setVerdict(v)}>{label}</button>
          ))}
        </div>
        <label className="muted an-exp" title="out-of-band historical experiment batches — never traded, hidden by default">
          <input type="checkbox" className="tip-sel" checked={withExp}
            onChange={(e) => setWithExp(e.target.checked)} /> experiments
        </label>
      </div>
      <div className="an-list-body">
        {runs == null ? <Spinner />
          : shown.length === 0 ? (
            <div className="empty">{filtered ? "Nothing matches these filters."
              : "No analyst runs yet — a tip triggers one. After “▶ tip” on a Discord source, the run appears here within a few seconds."}</div>
          )
          : shown.map((r) => (
            <button key={r.id} className={`an-run ${!isPhone && r.id === sel ? "active" : ""}`}
              onClick={() => setFocus(r.id)}>
              <span className="an-run-l">
                {(r.kind ?? "appraise") === "appraise" && <SymIcon sym={r.ticker} size={16} />}
                <b>{r.kind === "digest" ? "Digest" : r.ticker}</b>
                {r.kind === "intake" && <span className="status-pill dim">intake</span>}
                {r.kind === "retro" && <span className="status-pill dim">retro</span>}
                {r.experiment && <span className="status-pill dim" title="historical experiment batch — out-of-band, never traded">🧪 {r.experiment}</span>}
                {(() => {   // verdict pill — skipped when it would just repeat the kind
                  let v = r.status === "running" ? "running" : (r.verdict ?? r.status);
                  // the 🧪 pill already says "experiment" — keep only the tally
                  // (the verdict column truncates at 16 chars: "experiment · 1 t")
                  if (r.experiment) v = (v ?? "").replace(/^experiment\s*·\s*/i, "")
                    .replace(/^(\d+) t(ips?)?$/i, (_, n) => `${n} tip${n === "1" ? "" : "s"}`);
                  if (!v || v.toLowerCase() === (r.kind ?? "")) return null;
                  return (
                    <span className={`status-pill ${r.status === "running" ? "wait" : r.verdict === "take" ? "ok" : r.verdict === "skip" ? "bad" : "dim"}`}>
                      {v}
                    </span>
                  );
                })()}
              </span>
              <span className="an-run-sub">{r.source ?? "?"} · {r.traceSteps} steps · {r.createdAt ? fmtDateTime(r.createdAt) : ""}</span>
            </button>
          ))}
      </div>
    </div>
  );
  // phone: the two-column desk stacks the detail below the fold, so a tap looked
  // dead — the play-by-play opens as a full sheet instead (a live run pops it too)
  if (isPhone) {
    const focusRun = focus ? runs?.find((r) => r.id === focus) : null;
    return (
      <>
        <ProcessBanner />
        {list}
        {focus && (
          <Sheet title={`${focusRun?.ticker ?? "Analyst"} — play-by-play`} full className="an-sheet"
            onClose={() => setFocus(null)}>
            <AnalystRunDetail id={focus} />
          </Sheet>
        )}
      </>
    );
  }
  return (
    <>
    <ProcessBanner />
    <div className="an-layout">
      <div className="an-side">
        {list}
      </div>
      <div className="an-main">
        {sel ? <AnalystRunDetail id={sel} />
          : <div className="panel"><div className="panel-body empty">Select a run to see its play-by-play.</div></div>}
      </div>
    </div>
    </>
  );
}

/* ---------------------------------------------------------------- inbox */

// the latest scan's per-symbol flow reads, fetched once per page load
type FlowMap = Record<string, { score: number; lean: string }>;
let _flowCache: FlowMap | null = null;
let _flowFetch: Promise<FlowMap> | null = null;

export function useFlowMap(): FlowMap {
  const [flow, setFlow] = useState<FlowMap>(_flowCache ?? {});
  useEffect(() => {
    if (_flowCache) return;
    _flowFetch ??= api.flowDays(1)
      .then((d) => (d.length ? api.flowReads(d[0].day) : Promise.resolve([])))
      .then((reads) => (_flowCache = Object.fromEntries(
        reads.filter((r) => r.score > 0).map((r) => [r.symbol, { score: r.score, lean: r.lean }]))));
    _flowFetch.then((m) => setFlow(m ?? {})).catch(() => undefined);
  }, []);
  return flow;
}

/** "flow 7" chip when the options tape has something to say about a ticker —
    clicking opens the symbol's Flow story. */
export function FlowChip({ sym }: { sym: string }) {
  const setPage = useStore((s) => s.setPage);
  const setFlowFocus = useStore((s) => s.setFlowFocus);
  const flow = useFlowMap();
  const f = flow[sym];
  if (!f) return null;
  // quiet by design (less is more): a plain mono link, not a boxy chip
  const glyph = f.lean === "bull" ? "↑" : f.lean === "bear" ? "↓" : "·";
  return (
    <button className="flow-lnk"
      title={`options flow: ${f.lean}, score ${f.score} — open the story`}
      onClick={(e) => { e.stopPropagation(); setFlowFocus(sym); setPage("flow"); }}>
      {f.score}{glyph}
    </button>
  );
}

function InboxTab() {
  const signalCount = useStore((s) => s.signals.length);
  const itemsState = useAsync(
    () => api.get<RawContentItem[]>("/api/content?limit=25"), [signalCount]);
  const items = itemsState.data ?? [];
  const { isPhone } = useViewport();
  if (isPhone) {
    return (
      <div className="panel">
        <div className="panel-head">Inbound content</div>
        <div className="bl-cards">
          {items.length === 0 ? <div className="empty">Nothing received yet — email ingestion and pastes land here.</div>
            : items.map((c) => (
              <div key={c.id} className="bl-card bl-card--static">
                <span className="bl-card-l">
                  <span className="bl-card-sym">{c.subject || <span className="muted">(no subject)</span>}
                    <span className={`status-pill ${c.status === "extracted" ? "ok" : c.status === "error" ? "bad" : "dim"}`}>{c.status}</span></span>
                  <span className="bl-card-sub">{c.sourceName ?? c.sender ?? "—"} · {c.sourceType} · {fmtDateTime(c.receivedAt)} <CopyChip value={c.id} title={`extraction ${c.id} — click to copy`} /></span>
                  {c.preview && <span className="bl-card-sub" style={{ whiteSpace: "normal" }}>{c.preview}</span>}
                </span>
              </div>
            ))}
        </div>
      </div>
    );
  }
  return (
    <div className="panel">
      <div className="panel-head">Inbound content <span className="sub">the raw material every tip was read from</span></div>
      <div className="scroll-x">
        {itemsState.loading && items.length === 0 ? (
          <Spinner />
        ) : itemsState.error ? (
          <ErrorState message={itemsState.error} onRetry={itemsState.reload} />
        ) : items.length === 0 ? (
          <div className="empty">Nothing received yet — email ingestion and pastes land here.</div>
        ) : (
          <table className="tbl">
            <thead>
              <tr><th>Source</th><th>Subject</th><th>Type</th><th>Status</th><th>Received</th>
                <th title="Quote an extraction's id to review how the content was read">Id</th></tr>
            </thead>
            <tbody>
              {items.map((c) => (
                <tr key={c.id} title={c.preview}>
                  <td>{c.sourceName ?? c.sender ?? "—"}</td>
                  <td>{c.subject || <span className="muted">(no subject)</span>}</td>
                  <td className="muted">{c.sourceType}</td>
                  <td><span className={`status-pill ${c.status === "extracted" ? "ok" : c.status === "error" ? "bad" : "dim"}`}>{c.status}</span></td>
                  <td className="muted">{fmtDateTime(c.receivedAt)}</td>
                  <td><CopyChip value={c.id} title={`extraction ${c.id} — click to copy`} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

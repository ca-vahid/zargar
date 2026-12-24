import { useEffect, useRef, useState } from "react";
import { create } from "zustand";
import { api } from "../lib/api";
import { useRealBookFilter } from "../lib/workspace";
import { useStore, useQuote } from "../store";
import "./ExitPlans.css";

const url = "/api/exit-plans";
type Row = { price: string; qty: string };
type Draft = {
  rows: Row[];
  kind: "floor" | "trailing" | "none";
  floor: string;
  limit: string;
  trail: string;
  unit: "percent" | "dollars";
  timed: boolean;
  offset: boolean;
  minutes: string;
  at: string;
  ends: "today" | "until_stopped";
};
type Plan = {
  id: string;
  portfolioId: string;
  symbol: string;
  status: string;
  version: number;
  targets: { qty: number; price: number; filledQty: number; status: string }[];
  protection: { kind: Draft["kind"]; price?: number; value?: number; unit?: Draft["unit"]; limit?: number };
  timedExit: { time?: string; minutesBeforeClose?: number } | null;
  ends: Draft["ends"];
  expiresOn: string | null;
  effectiveTime: string | null;
  remaining: number;
  cost: number;
  floor: number | null;
  highWater: number | null;
  undoUntil: string | null;
  extra: number;
  sold: number;
  coverage: string;
  working: boolean;
  message: string;
};
type Preview = Pick<Plan, "effectiveTime" | "targets" | "protection"> & {
  bid: number | null;
  issue: string | null;
  managedBy: string[];
  standing: string[];
  summary: string;
  immediateQty: number;
  profitAtFloor: number | null;
  profitAtTargets: number;
};
type Picked = { pid: string; symbol: string; convert?: (Row & { at?: string })[] };
const useExits = create<{ plans: Plan[]; picked?: Picked }>(() => ({ plans: [] }));
const final = (p: Plan) => ["stopped", "finished"].includes(p.status) && !p.working;
function receive(plan: Plan) {
  useExits.setState(({ plans }) => {
    if (plans.some((p) => p.id === plan.id && p.version > plan.version)) return {};
    return { plans: [plan, ...plans.filter((p) => p.id !== plan.id)] };
  });
}
const find = (plans: Plan[], pid: string, symbol: string) =>
  plans.find((p) => p.portfolioId === pid && p.symbol === symbol && !final(p));

export function ExitHost() {
  const picked = useExits((s) => s.picked);
  const current = useExits((s) => picked && find(s.plans, picked.pid, picked.symbol));
  useEffect(() => {
    let alive = true,
      serial = 0;
    const refresh = async () => {
      const ticket = ++serial;
      try {
        const rows = await api.get<Plan[]>(url);
        if (!alive || ticket !== serial || !Array.isArray(rows)) return;
        useExits.setState((s) => ({
          plans: [...rows, ...s.plans.filter((p) => final(p) && !rows.some((r) => r.id === p.id))],
        }));
      } catch {
        /* Keep the last known plan during a reconnect. */
      }
    };
    const update = (e: Event) => {
      ++serial;
      receive((e as CustomEvent<Plan>).detail);
    };
    window.addEventListener("exit-refresh", refresh);
    window.addEventListener("exit-update", update);
    void refresh();
    const timer = window.setInterval(refresh, 15000);
    return () => {
      alive = false;
      clearInterval(timer);
      window.removeEventListener("exit-refresh", refresh);
      window.removeEventListener("exit-update", update);
    };
  }, []);
  return picked ? <Editor picked={picked} current={current} /> : null;
}

const cash = (n: number) =>
  (n < 0 ? "−" : "") + "$" + Math.abs(n).toFixed(Math.abs(n) > 0 && Math.abs(n) < 1 ? 4 : 2);
const gain = (n: number) => (
  <span className={n >= 0 ? "pos" : "neg"}>
    {n >= 0 ? "+" : ""}
    {cash(n)}
  </span>
);
function clocks(at: string | null) {
  if (!at) return "";
  const date = new Date();
  const fmt = new Intl.DateTimeFormat("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: "America/New_York",
  });
  const minutes = (s: string) => Number(s.slice(0, 2)) * 60 + Number(s.slice(3, 5));
  date.setMinutes(date.getMinutes() + minutes(at) - minutes(fmt.format(date)));
  const local = date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return at + " ET · " + local + " local";
}
function needsReview(p: Plan) {
  return (
    !final(p) &&
    (p.status === "needs_attention" ||
      p.status === "paused" ||
      (p.coverage === "Not protected" &&
        (p.protection.kind !== "none" || (!!p.message && !p.message.startsWith("Waiting:")))))
  );
}
export function useExitReview() {
  const filter = useRealBookFilter();
  const books = useStore((s) => s.portfolios);
  const plans = useExits((s) => s.plans);
  return plans.filter(
    (p) => needsReview(p) && filter(books.find((b) => b.id === p.portfolioId && !b.archived)?.kind),
  );
}
export function ExitReview() {
  const review = useExitReview();
  const books = useStore((s) => s.portfolios);
  if (!review.length) return null;
  return (
    <div className="xp-review">
      {review.map((p) => (
        <ProtectSell
          key={p.id}
          pid={p.portfolioId}
          symbol={p.symbol}
          label={p.symbol + " · " + books.find((b) => b.id === p.portfolioId)?.name}
        />
      ))}
    </div>
  );
}
function line(p: Plan) {
  const above = p.targets
    .filter((t) => t.status === "pending")
    .map((t) => t.price)
    .join(" · ");
  return [
    above && above + " ↑",
    p.floor && p.floor + " ↓",
    clocks(p.effectiveTime),
    p.status.replace("_", " "),
    p.coverage,
  ]
    .filter(Boolean)
    .join("  ");
}
export function ProtectSell({ pid, symbol, convert, label }: Picked & { label?: string }) {
  const plan = useExits((s) => find(s.plans, pid, symbol));
  const filter = useRealBookFilter();
  const book = useStore((s) => s.portfolios.find((b) => b.id === pid));
  const pos = useStore((s) =>
    Object.values(s.positions).find(
      (p) => p.portfolioId === pid && p.symbol === symbol && p.secType === "STK" && p.qty >= 1,
    ),
  );
  if (!filter(book?.kind) || book?.archived || (!pos && !plan)) return null;
  return (
    <button
      type="button"
      className={plan && needsReview(plan) ? "xp-open xp-fault" : "xp-open"}
      onClick={(e) => {
        e.stopPropagation();
        useExits.setState({ picked: { pid, symbol, convert } });
      }}
    >
      {label && <b>{label} · </b>}
      {plan && needsReview(plan) ? (
        <>
          <strong>Not protected</strong>
          <span>{plan.message || "Check the connection and current prices."}</span>
          <b>Review plan →</b>
        </>
      ) : (
        <>
          {convert ? "Convert to plan" : "Protect / Sell"}
          {plan && <span>{line(plan)}</span>}
        </>
      )}
    </button>
  );
}
export function HoldingExits({ symbol, board = false }: { symbol?: string; board?: boolean }) {
  const filter = useRealBookFilter();
  const books = useStore((s) => s.portfolios);
  const positions = useStore((s) => s.positions);
  const plans = useExits((s) => s.plans);
  const entries = new Map<string, Picked>();
  for (const p of [
    ...plans.filter((p) => !final(p)).sort((a, b) => Number(needsReview(b)) - Number(needsReview(a))),
    ...Object.values(positions).filter((p) => p.secType === "STK" && p.qty >= 1),
  ]) {
    if (
      (!symbol || symbol === p.symbol) &&
      filter(books.find((b) => b.id === p.portfolioId && !b.archived)?.kind)
    )
      entries.set(p.portfolioId + ":" + p.symbol, { pid: p.portfolioId, symbol: p.symbol });
  }
  if (!entries.size) return null;
  return (
    <div className="xp-list">
      {board && <strong>Exit plans</strong>}
      {[...entries].map(([key, p]) => (
        <ProtectSell key={key} {...p} label={p.symbol + " · " + books.find((b) => b.id === p.pid)?.name} />
      ))}
    </div>
  );
}

function defaults(p?: Plan): Draft {
  return {
    rows:
      p?.targets
        .filter((t) => t.status === "pending")
        .map((t) => ({ qty: String(t.qty - t.filledQty), price: String(t.price) })) ?? [],
    kind: p?.protection.kind ?? "floor",
    floor: String(p?.protection.price ?? ""),
    limit: String(p?.protection.limit ?? ""),
    trail: String(p?.protection.value ?? 3),
    unit: p?.protection.unit ?? "percent",
    timed: !!p?.timedExit,
    offset: !p?.timedExit?.time,
    minutes: String(p?.timedExit?.minutesBeforeClose ?? 4),
    at: p?.timedExit?.time ?? "15:56",
    ends: p?.ends ?? "today",
  };
}
function request(d: Draft) {
  return {
    targets: d.rows,
    ends: d.ends,
    protection: {
      kind: d.kind,
      ...(d.kind === "floor"
        ? { price: d.floor }
        : d.kind === "trailing"
          ? { value: d.trail, unit: d.unit }
          : {}),
      ...(d.kind !== "none" && d.limit ? { limit: d.limit } : {}),
    },
    timedExit: d.timed ? (d.offset ? { minutesBeforeClose: Number(d.minutes) } : { time: d.at }) : null,
  };
}
function numeric(s: string, bid: number) {
  return s.endsWith("%") ? bid * (1 + Number(s.slice(0, -1)) / 100) : Number(s.replace("$", ""));
}
function LevelChart({
  symbol,
  bid,
  d,
  high,
  change,
}: {
  symbol: string;
  bid: number;
  d: Draft;
  high: number;
  change: (v: Partial<Draft>) => void;
}) {
  const [bars, setBars] = useState<number[]>([]);
  useEffect(() => {
    api
      .get<{ bars: number[][] }>(`/api/chart/${encodeURIComponent(symbol)}?tf=1m&limit=80`)
      .then((v) => setBars(v.bars.map((b) => b[4]).filter((n) => n > 0)))
      .catch(() => setBars([]));
  }, [symbol]);
  const [drag, setDrag] = useState<{ i: number; lo: number; hi: number } | null>(null);
  const levels = d.rows.map((row) => numeric(row.price, bid));
  const trailing = d.kind === "trailing";
  if (d.kind === "trailing" || (d.kind === "floor" && !!d.floor)) {
    levels.push(
      trailing ? high - (d.unit === "percent" ? high / 100 : 1) * Number(d.trail) : numeric(d.floor, bid),
    );
    if (d.limit) levels.push(numeric(d.limit, bid));
  }
  const visible = [...levels, ...bars, bid].filter((v) => v > 0 && Number.isFinite(v));
  if (!visible.length) return null;
  const pad = Math.max(
    0.01,
    Math.max(...visible) * 0.008,
    (Math.max(...visible) - Math.min(...visible)) * 0.16,
  );
  const lo = drag?.lo ?? Math.min(...visible) - pad,
    hi = drag?.hi ?? Math.max(...visible) + pad;
  const y = (p: number) => (100 * (hi - p)) / (hi - lo);
  function move(i: number, p: number) {
    const price = Math.max(0.01, p).toFixed(2);
    if (i < d.rows.length) change({ rows: d.rows.map((r, j) => (j === i ? { ...r, price } : r)) });
    else if (i > d.rows.length) change({ limit: price });
    else if (trailing && high)
      change({ trail: Math.max(0.01, (high - p) * (d.unit === "percent" ? 100 / high : 1)).toFixed(2) });
    else change({ floor: price });
  }
  return (
    <div className="xp-chart" aria-label="Drag prices or use arrow keys">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden>
        <polyline
          points={bars.map((v, i) => (100 * i) / bars.length + "," + y(v)).join(" ")}
          fill="none"
          stroke="var(--text-3)"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      {bid > 0 && <span style={{ top: y(bid) + "%" }}>Bid {cash(bid)}</span>}
      {levels.map(
        (v, i) =>
          v > 0 &&
          Number.isFinite(v) && (
            <button
              type="button"
              key={i}
              className={i < d.rows.length ? "target" : "floor"}
              style={{ top: y(v) + "%", zIndex: drag?.i === i ? 3 : 1 }}
              aria-label={
                "Drag " + (i < d.rows.length ? "target " + (i + 1) : i === d.rows.length ? "floor" : "limit")
              }
              onPointerDown={(e) => {
                e.currentTarget.setPointerCapture(e.pointerId);
                setDrag({ i, lo, hi });
              }}
              onPointerMove={(e) => {
                if (drag?.i === i && e.currentTarget.hasPointerCapture(e.pointerId)) {
                  const box = e.currentTarget.parentElement!.getBoundingClientRect();
                  move(i, hi - ((hi - lo) * (e.clientY - box.top)) / box.height);
                }
              }}
              onLostPointerCapture={() => setDrag(null)}
              onKeyDown={(e) => {
                if (["ArrowUp", "ArrowDown"].includes(e.key)) {
                  e.preventDefault();
                  move(i, v + (e.key === "ArrowUp" ? 0.01 : -0.01));
                }
              }}
            >
              <b style={{ marginRight: (i % 3) * 25 + "%" }}>
                {i < d.rows.length ? "↑" : "↓"} {cash(v)}
              </b>
            </button>
          ),
      )}
    </div>
  );
}
function Editor({ picked, current }: { picked: Picked; current?: Plan }) {
  const { pid, symbol, convert } = picked;
  const dialog = useRef<HTMLDialogElement>(null);
  const [base, setBase] = useState(current);
  const plan = useExits((s) => current ?? s.plans.find((p) => p.id === base?.id)) ?? base;
  const quote = useQuote(symbol);
  const pos = useStore((s) =>
    Object.values(s.positions).find(
      (p) => p.portfolioId === pid && p.symbol === symbol && p.secType === "STK",
    ),
  );
  const book = useStore((s) => s.portfolios.find((b) => b.id === pid));
  const pref = "exit-defaults:" + pid + ":" + symbol;
  const [d, set] = useState<Draft>(() => {
    if (current) return defaults(current);
    if (convert) {
      const timed = convert.find((r) => r.at);
      return {
        ...defaults(),
        kind: "none",
        rows: convert.filter((r) => !r.at).map(({ qty, price }) => ({ qty, price })),
        timed: !!timed,
        offset: !timed,
        at: timed?.at || "15:56",
      };
    }
    try {
      return { ...defaults(), ...JSON.parse(localStorage.getItem(pref) || "{}"), timed: false };
    } catch {
      return defaults();
    }
  });
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState("");
  const [sell, setSell] = useState("all");
  const [now, setNow] = useState(Date.now());
  const [result, preview] = useState<{ key: string; v?: Preview; err?: string }>();
  const pending = useRef<{ payload: string; key: string }>();
  const lock = useRef(false);
  const qty = plan?.remaining ?? Math.floor(pos?.qty ?? 0);
  const cost = plan?.cost ?? pos?.avgCost ?? 0;
  const closed = !!plan && final(plan);
  const paused = plan && ["paused", "needs_attention"].includes(plan.status);
  const until = plan?.undoUntil ? Date.parse(plan.undoUntil) : 0;
  const dirty = JSON.stringify(defaults(base)) !== JSON.stringify(d);
  const conflict = !!plan && (plan.id !== base?.id || plan.version !== base?.version) && dirty;
  const spec = request(d);
  if (!plan && d.kind === "floor" && !d.floor && !d.limit && (d.rows.length || d.timed))
    spec.protection = { kind: "none" };
  const body = { portfolioId: pid, symbol, qty, ...spec };
  const payload = JSON.stringify(body);
  const v = result?.key === payload ? result.v : undefined;
  const liveBid = v && !v.bid ? undefined : quote?.bid;
  const bid = liveBid || v?.bid || pos?.last || 0;
  const reset = (p: Plan) => {
    setBase(p);
    set(defaults(p));
    fail("");
  };
  function change(p: Partial<Draft>) {
    set((prev) => ({ ...prev, ...p }));
    fail("");
  }
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    const timer = setInterval(() => setNow(Date.now()), 500);
    return () => {
      el.close();
      clearInterval(timer);
    };
  }, []);
  useEffect(() => {
    if (plan && !dirty && (base?.id !== plan.id || base?.version !== plan.version)) reset(plan);
  }, [plan, dirty, base]);
  useEffect(() => {
    if (closed || !qty) return;
    let active = true;
    let fetching = false;
    const fetchPreview = () => {
      if (fetching) return;
      fetching = true;
      return api
        .post<Preview>(url + "/preview", JSON.parse(payload))
        .then((v) => {
          if (active) preview({ key: payload, v });
        })
        .catch((e) => {
          if (active) preview({ key: payload, err: readable(e) });
        })
        .finally(() => {
          fetching = false;
        });
    };
    const timer = setTimeout(fetchPreview, 130);
    const poll = setInterval(fetchPreview, 1200);
    return () => {
      active = false;
      clearTimeout(timer);
      clearInterval(poll);
    };
  }, [payload, closed, qty]);
  async function send(action: string) {
    if (
      lock.current ||
      (plan && (plan.id !== base?.id || plan.version !== base?.version) && action === "edit")
    )
      return;
    lock.current = true;
    setBusy(true);
    fail("");
    try {
      const prior = request(defaults(base));
      const delta = Object.fromEntries(
        Object.entries(request(d)).filter(
          ([k, val]) => JSON.stringify(val) !== JSON.stringify(prior[k as keyof typeof prior]),
        ),
      );
      const path = plan ? url + "/" + plan.id : url;
      const details = plan
        ? { version: plan.version, ...(action === "sell-now" ? { qty: sell } : {}) }
        : {
            ...body,
            takeOver: !!v?.managedBy.length,
            expectedManagers: v?.managedBy,
            convertStandingIds: v?.standing ?? [],
          };
      const fingerprint = JSON.stringify([path, action, details]);
      if (pending.current?.payload !== fingerprint)
        pending.current = {
          payload: fingerprint,
          key: Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-"),
        };
      const p =
        action === "edit" || action === "add"
          ? await api.patch<Plan>(path, {
              version: base?.version,
              ...(action === "add" ? { addShares: plan?.extra } : delta),
            })
          : await api.post<Plan>(action === "start" ? path : path + "/" + action, {
              ...details,
              ...(["start", "sell-now"].includes(action) ? { idempotencyKey: pending.current.key } : {}),
            });
      pending.current = undefined;
      receive(p);
      reset(p);
      setSell("all");
      setNow(Date.now());
      if (["start", "edit"].includes(action)) {
        try {
          localStorage.setItem(pref, JSON.stringify({ ...d, timed: false }));
        } catch {
          /* optional */
        }
      }
    } catch (e) {
      fail(readable(e));
      window.dispatchEvent(new Event("exit-refresh"));
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }
  function preset(which: number) {
    const price = (factor: number) => (bid * factor).toFixed(2);
    if (which === 0)
      change({
        rows: [
          { qty: "half", price: price(1) },
          { qty: "", price: price(1.05) },
        ],
      });
    if (which === 1) change({ kind: "floor", floor: ((bid + cost) / 2).toFixed(2), limit: "" });
    if (which === 2)
      change({
        ...(d.kind === "floor" && !d.floor ? { kind: "none" as const } : {}),
        timed: true,
        offset: true,
        minutes: "4",
      });
    if (which === 3) change({ kind: "floor", floor: price(0.97), limit: "", rows: [], timed: false });
  }
  function split(rows: Row[]) {
    change({
      rows: rows.map((r, i) => ({
        ...r,
        qty: i === rows.length - 1 ? "" : String(Math.floor(qty / rows.length)),
      })),
    });
  }
  function row(i: number, value: Partial<Row>) {
    change({ rows: d.rows.map((r, j) => (i === j ? { ...r, ...value } : r)) });
  }
  const immediate =
    v?.immediateQty && v.bid && !paused ? "Sell " + v.immediateQty + " now at about " + cash(v.bid) : "";
  const owner = v?.managedBy.length && !plan ? "Take over" : "";
  const replace =
    v?.standing.length && !plan
      ? "Replace " + v.standing.length + " standing sale" + (v.standing.length === 1 ? "" : "s")
      : "";
  const close = () => useExits.setState({ picked: undefined });
  let left = qty;
  return (
    <dialog ref={dialog} className="xp" aria-label={symbol + " exit plan"} onCancel={close}>
      <header>
        <div>
          <strong>{symbol}</strong> · {qty} shares · {book?.name} ({book?.kind})
          <div>
            {cost > 0 ? "Cost " + cash(cost) : "Cost unknown"}{" "}
            {bid > 0 && (
              <>
                {" "}
                · {liveBid ? "Bid" : "Price"} {cash(bid)}{" "}
                {cost > 0 && (
                  <>
                    {" "}
                    · {gain((bid - cost) * qty)} ({((bid / cost - 1) * 100).toFixed(1)}%)
                  </>
                )}
              </>
            )}
          </div>
          <small>{plan?.coverage ?? "This plan needs your PC on"} · Regular hours</small>
        </div>
        <button onClick={close} aria-label="Close exit plan">
          ×
        </button>
      </header>
      <div className="xp-body">
        {plan && (
          <div className={needsReview(plan) ? "xp-info xp-fault" : "xp-info"}>
            <b>
              {plan.status.replace("_", " ")} · {plan.coverage} · {plan.sold} sold
            </b>
            <div>
              {plan.message} {plan.expiresOn ? "Ends " + plan.expiresOn + " ET." : "Until stopped."}
            </div>
            {!!plan.extra && !closed && (
              <button disabled={busy || dirty} onClick={() => send("add")}>
                Add {plan.extra} new shares?
              </button>
            )}
          </div>
        )}
        {!closed && (
          <>
            <div className="xp-presets">
              {["Half now, half later", "Lock in my gain", "Out by the close", "Just protect me"].map(
                (item, i) => (
                  <button
                    key={item}
                    disabled={(i !== 2 && !bid) || (i === 0 && qty < 2) || (i === 1 && bid <= cost)}
                    onClick={() => preset(i)}
                  >
                    {item}
                  </button>
                ),
              )}
            </div>
            <LevelChart
              symbol={symbol}
              bid={v && !v.bid ? 0 : bid}
              high={Math.max(bid, plan?.highWater || 0)}
              d={d}
              change={change}
            />
            <section>
              <div className="xp-line">
                <b>Sell higher</b>
                <small>Drag a price or type $ or %</small>
              </div>
              {d.rows.length > 0 && (
                <small>Shares, %, half or all. The last blank quantity sells the rest.</small>
              )}
              {d.rows.map((r, i) => {
                const shares =
                  r.qty === "half"
                    ? Math.max(1, Math.floor(qty / 2))
                    : !r.qty || r.qty === "all"
                      ? left
                      : r.qty.endsWith("%")
                        ? Math.floor((qty * Number(r.qty.slice(0, -1))) / 100)
                        : Number(r.qty);
                const profit = (numeric(r.price, bid) - cost) * shares;
                left -= shares;
                return (
                  <div className="xp-row" key={i}>
                    <input
                      aria-label={"Shares " + (i + 1)}
                      value={r.qty}
                      placeholder={i === d.rows.length - 1 ? String(shares) : "half"}
                      onChange={(e) => row(i, { qty: e.target.value })}
                    />
                    <span>at</span>
                    <input
                      aria-label={"Target " + (i + 1)}
                      placeholder="+2%"
                      value={r.price}
                      onChange={(e) => row(i, { price: e.target.value })}
                    />
                    <small>
                      {r.price && cost > 0 && Number.isFinite(profit) && shares > 0 && gain(profit)}
                    </small>
                    <button
                      aria-label={"Remove target " + (i + 1)}
                      onClick={() => change({ rows: d.rows.filter((_, j) => j !== i) })}
                    >
                      ×
                    </button>
                  </div>
                );
              })}
              <div className="xp-line">
                <button
                  disabled={d.rows.length >= qty}
                  onClick={() => {
                    const rows = [...d.rows, { qty: "", price: "" }];
                    if (d.rows.length && (!d.rows.at(-1)?.qty || left <= 0)) split(rows);
                    else change({ rows });
                  }}
                >
                  + Add price
                </button>
                {d.rows.length > 1 && <button onClick={() => split(d.rows)}>Split evenly</button>}
              </div>
            </section>
            <section>
              <b>Protect what’s left</b>
              <div className="xp-tabs">
                {(["floor", "trailing", "none"] as const).map((kind) => (
                  <button key={kind} aria-pressed={kind === d.kind} onClick={() => change({ kind })}>
                    {kind}
                  </button>
                ))}
              </div>
              {d.kind === "floor" && (
                <label>
                  {!plan && !d.floor ? "Floor off · Enter a bid" : "Sell if bid falls to"}{" "}
                  <input
                    aria-label="Floor"
                    value={d.floor}
                    placeholder="148 or -5%"
                    onChange={(e) => change({ floor: e.target.value })}
                  />
                </label>
              )}
              {d.kind === "trailing" && (
                <label>
                  Drop from high
                  <input
                    aria-label="Trailing amount"
                    value={d.trail}
                    onChange={(e) => change({ trail: e.target.value })}
                  />
                  <select
                    aria-label="Trailing unit"
                    value={d.unit}
                    onChange={(e) => change({ unit: e.target.value as Draft["unit"] })}
                  >
                    <option value="percent">%</option>
                    <option value="dollars">$</option>
                  </select>
                </label>
              )}
              {(d.kind === "trailing" || (d.kind === "floor" && !!d.floor)) && (
                <label>
                  Never below
                  <input
                    aria-label="Lowest sale price"
                    placeholder="Optional"
                    value={d.limit}
                    onChange={(e) => change({ limit: e.target.value })}
                  />
                </label>
              )}
              {d.kind !== "none" && d.limit && (
                <small>A limit can leave shares unsold. It applies only to protection.</small>
              )}
            </section>
            <section>
              <b>Duration</b>
              <div className="xp-tabs">
                <button aria-pressed={d.ends === "today"} onClick={() => change({ ends: "today" })}>
                  Today only
                </button>
                <button
                  aria-pressed={d.ends === "until_stopped"}
                  onClick={() => change({ ends: "until_stopped" })}
                >
                  Until I stop it
                </button>
              </div>
              <label>
                <input
                  type="checkbox"
                  checked={d.timed}
                  onChange={(e) => change({ timed: e.target.checked })}
                />{" "}
                Sell what’s left near the close
              </label>
              {d.timed && (
                <>
                  <div className="xp-line">
                    <select
                      aria-label="Sale timing"
                      value={d.offset ? "offset" : "at"}
                      onChange={(e) => change({ offset: e.target.value === "offset" })}
                    >
                      <option value="offset">Minutes before close</option>
                      <option value="at">Time in ET</option>
                    </select>
                    {d.offset ? (
                      <input
                        aria-label="Minutes"
                        inputMode="numeric"
                        value={d.minutes}
                        onChange={(e) => change({ minutes: e.target.value })}
                      />
                    ) : (
                      <input
                        aria-label="Time ET"
                        type="time"
                        value={d.at}
                        onChange={(e) => change({ at: e.target.value })}
                      />
                    )}
                  </div>
                  <strong>{clocks(v?.effectiveTime ?? null)}</strong>
                </>
              )}
              <small>
                {d.ends === "until_stopped"
                  ? "A gap below your floor can sell at the opening bid, even below the floor."
                  : "The plan expires at today’s close."}
              </small>
            </section>
            <div className="xp-info">
              {v?.summary}
              {!!v?.managedBy.length && (
                <div>Managed by {v.managedBy.join(", ")}. Taking over releases the prior stop.</div>
              )}
              {!!v?.standing.length && (
                <div>Starting this plan cancels the standing sales on this holding.</div>
              )}
            </div>
          </>
        )}
      </div>
      <footer>
        {!closed && v && (v.issue || !v.bid) && (
          <div className="xp-warning" role="alert">
            {v.issue || "No fresh bid and ask. This plan cannot sell until live prices arrive."}
          </div>
        )}
        {!closed && (!plan || dirty) && spec.protection.kind === "none" && (
          <div className="xp-warning" role="alert">
            No floor. A price drop will not trigger a protective sale.
          </div>
        )}
        {conflict && <button onClick={() => plan && reset(plan)}>Plan changed · Load latest</button>}
        {(error || (!closed && (!plan || dirty) && result?.key === payload && result.err)) && (
          <div role="alert">{error || result?.err}</div>
        )}
        {!closed && (!plan || dirty) && (
          <>
            <div className="xp-line">
              {v && cost > 0 && (
                <>
                  {!!v.targets.length && <span>Targets {gain(v.profitAtTargets)}</span>}
                  {spec.protection.kind !== "none" && v.profitAtFloor != null && (
                    <span>Floor ≈ {gain(v.profitAtFloor)}</span>
                  )}
                </>
              )}
            </div>
            <button
              className="xp-start"
              disabled={!v || busy || conflict}
              onClick={() => send(plan ? "edit" : "start")}
            >
              {[
                owner,
                replace,
                immediate ||
                  (plan
                    ? "Save changes"
                    : spec.protection.kind === "none"
                      ? "Start without a floor"
                      : "Start plan"),
              ]
                .filter(Boolean)
                .join(" · ")}
            </button>
          </>
        )}
        {plan && !closed && plan.status !== "stopped" && (
          <div className="xp-actions">
            <input aria-label="Sell quantity" value={sell} onChange={(e) => setSell(e.target.value)} />
            <button disabled={busy} onClick={() => send("sell-now")}>
              Sell now
            </button>
            <button disabled={busy} onClick={() => send(paused ? "resume" : "pause")}>
              {paused ? "Resume" : "Pause"}
            </button>
            <button disabled={busy} onClick={() => send("stop")}>
              Stop plan
            </button>
          </div>
        )}
        {plan && (
          <div className="xp-line">
            <small>Sent sales cannot be undone.</small>
            {until > now && plan.status !== "finished" && (
              <button disabled={busy} onClick={() => send("undo")}>
                Undo {Math.ceil((until - now) / 1000)}s
              </button>
            )}
          </div>
        )}
      </footer>
    </dialog>
  );
}
function readable(e: unknown) {
  const msg = e instanceof Error ? e.message : "";
  return /^[A-Z][^{}[\]_<]*[.!?]$/.test(msg) && msg.length < 170
    ? msg
    : "Could not confirm the change. Check the plan and try again.";
}

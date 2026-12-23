"""The durable position manager — phase 2b of the platform plan (§2.4).

A `ManagedPosition` lives until its POLICY closes it: days, weeks, across
restarts, weekends, holidays and feed outages. It is the second object next to
the session plan (`planrunner.py`, which expires at each close); the Tip /
Flow / Drift / Premium techniques hold through it.

Iron-clad rules implemented here (the chaos suite in
`tests/test_position_chaos.py` is the acceptance gate — this ships with it or
not at all):

- **Write-ahead**: the position row is persisted before any order; every order
  intent carries an idempotent client id; unknown outcomes are reconciled,
  never resubmitted blindly (the venue adapters already do that half).
- **Restored on boot regardless of date** (`restore()`), order index rebuilt.
- **Decisions on CLOSED bars of the policy's timeframe** (5m/15m/1h/1d), and
  only while the venue can fill (RTH for anything with an option leg). A stale
  quote allows exits and forbids nothing else — there are no entries here.
- **The quote watch is the crash brake** (underlying decisively through the
  stop; option mark bleeding past the premium stop) — reduce-only, N
  consecutive polls, exactly the session runner's semantics.
- **`dte_close` is enforced by the manager**: `execution.min_dte` is the floor a
  technique may only raise; an ITM contract never reaches auto-exercise.
- **Overnight protection**: a share position gets a resting venue GTC stop
  (cancel/replace as the policy tightens it). Option legs cannot rest a stop at
  our venues (verified 2026-08-27) — holding them overnight requires
  `overnight="app_managed"` PLUS the explicit acknowledgement, and the position
  is flagged loudly (`appManagedOnly`) until closed.
- **Exits are reduce-only** and can never be trapped by a halt or cap; the
  failed-exit watchdog retries at market and then alerts.
- **Multi-leg is one position**: legs are a child list (put spread = short put
  + long put), P&L is the net, the policy is evaluated on the net, closes
  reduce every leg together and partial closes stay proportional.
- **Reconciliation, not trust**: on boot and every pre-open, our legs are
  compared to the broker's book; options lifecycle transitions are *explained*
  (expired worthless → closed + scored; short-put assignment → the shares are
  adopted into the SAME position with the cash delta; short-call assignment
  mirror); anything unexplained flags the position and halts new entries on
  that symbol until a person looks.

Hooks stay out: techniques configure positions with *data* (the policy, sizing,
overnight mode); they do not subclass this. The runner journals everything
(`ManagedPosition*` kinds, registered in the event contracts).
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging
import time
from dataclasses import dataclass, field, replace

from sqlalchemy import select

from .. import bus as topics
from ..domain import Bar, new_id
from ..marketstructure.sessions import ET, in_regular_session, session_date, session_window
from ..models import ManagedPositionRow, Order
from ..options import occ as occ_mod
from .exits import reduce_only_exit_intent
from .serialization import serialized_adapter
from .policies import (
    DEFAULT_TIMEFRAME,
    PolicyState,
    PositionView,
    advance_premium_state,
    apply_moves,
    apply_premium_decision,
    effective_policy,
    evaluate,
    evaluate_premium,
    quote_target_decision,
    has_no_stop,
    stop_price,
    validate_policy,
)

log = logging.getLogger("zargar.execution.positions")

# journal kinds (contracts registered in zargar/research/events_contract.py)
POSITION_OPENED = "ManagedPositionOpened"
POSITION_ADOPTED = "ManagedPositionAdopted"
POSITION_EXIT = "ManagedPositionExit"
POSITION_CLOSED = "ManagedPositionClosed"
POSITION_POLICY = "ManagedPositionPolicyChanged"
POSITION_RECONCILED = "ManagedPositionReconciled"
POSITION_ATTENTION = "ManagedPositionAttention"
POSITION_SCALED = "ManagedPositionScaledIn"
POSITION_ROLLED = "ManagedPositionRolledUp"
POSITION_BRACKET_RELEASED = "ManagedPositionBracketReleased"
# an order the venue may still work (the OrderManager's OPEN_STATUSES plus NEW, which
# has been written ahead but not yet handed over)
_WORKING_ORDER = ("NEW", "SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED", "WORKING")

TF_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60, "1d": 390}


@dataclass
class Leg:
    """One instrument inside the position. qty is SIGNED (+long / -short)."""
    symbol: str                    # what is traded (unpadded OCC for options, ticker for shares)
    sec_type: str                  # STK | OPT
    qty: float                     # signed
    avg_fill: float | None = None
    multiplier: float = 1.0
    entry_order_id: str | None = None
    origin: str = "entry"          # entry | assignment | adoption

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "secType": self.sec_type, "qty": self.qty, "avgFill": self.avg_fill,
                "multiplier": self.multiplier, "entryOrderId": self.entry_order_id, "origin": self.origin}

    @classmethod
    def from_dict(cls, d: dict) -> "Leg":
        return cls(symbol=str(d["symbol"]), sec_type=str(d.get("secType") or "STK"),
                   qty=float(d.get("qty") or 0), avg_fill=d.get("avgFill"),
                   multiplier=float(d.get("multiplier") or 1.0), entry_order_id=d.get("entryOrderId"),
                   origin=str(d.get("origin") or "entry"))

    def dte(self, today: dt.date | None = None) -> int | None:
        if self.sec_type != "OPT":
            return None
        o = occ_mod.parse(self.symbol)
        return o.dte(today) if o else None


@dataclass
class Managed:
    """In-memory shape of one durable position (the DB row is the projection)."""
    id: str
    portfolio_id: str
    symbol: str                    # the underlying
    direction: str                 # long | short (the idea's side, on the underlying)
    technique: str
    policy: dict
    legs: list[Leg]
    entry: float                   # underlying reference entry
    risk: float
    status: str = "open"           # open | closing | closed | attention
    overnight: str = "venue_stop"  # venue_stop | app_managed | day_only
    overnight_ack: bool = False
    tags: list[str] = field(default_factory=list)
    run_id: str | None = None
    state: PolicyState = field(default_factory=PolicyState)
    entry_mark: float | None = None      # net premium per unit (+debit / -credit) at open
    entry_iv: float | None = None        # contract IV at open (vega-driven-gain marker for monetize)
    realized_pnl: float = 0.0
    exits: list[dict] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    sessions_seen: list[str] = field(default_factory=list)   # ET session dates with bars since open
    opened_ms: int = 0
    closed_ms: int | None = None
    close_reason: str | None = None
    last_tf_bar_ts: int | None = None
    venue_stop_order_id: str | None = None
    venue_stop_at: float | None = None
    venue_stop_qty: float | None = None   # the quantity resting at the venue (RKT 2026-09-15: a trim left a 148-share stop on 89 held)
    attention: list[str] = field(default_factory=list)
    halt_entries: bool = False           # set by reconciliation on unexplained drift
    extras: dict = field(default_factory=dict)   # technique-owned facts (tips: riskPlan, geometry exception state); never read by the evaluator

    # ---------------------------------------------------------------- views
    @property
    def open_legs(self) -> list[Leg]:
        return [l for l in self.legs if abs(l.qty) > 1e-9]

    @property
    def has_options(self) -> bool:
        return any(l.sec_type == "OPT" for l in self.open_legs)

    def dte_min(self, today: dt.date | None = None) -> int | None:
        ds = [d for d in (l.dte(today) for l in self.open_legs) if d is not None]
        return min(ds) if ds else None

    def sessions_held(self) -> int:
        return max(0, len(self.sessions_seen) - 1)     # the opening session is day 0

    def net_mark(self, quote_of) -> float | None:
        """Net premium per unit across option legs, marked at bid (long) / ask
        (short) — what a close-now would roughly cost/realize. None when any
        open option leg has no usable quote."""
        opt = [l for l in self.open_legs if l.sec_type == "OPT"]
        if not opt:
            return None
        unit = min(abs(l.qty) for l in opt)
        total = 0.0
        for l in opt:
            q = quote_of(l.symbol)
            if q is None:
                return None
            px = (q.bid if l.qty > 0 else q.ask)
            px = float(px) if px and px > 0 else (float(q.last) if q.last and q.last > 0 else None)
            if px is None:
                return None
            total += (1 if l.qty > 0 else -1) * px * (abs(l.qty) / unit)
        return round(total, 4)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "portfolioId": self.portfolio_id, "symbol": self.symbol,
            "direction": self.direction, "technique": self.technique, "status": self.status,
            "policy": self.policy, "legs": [l.to_dict() for l in self.legs],
            "entry": self.entry, "risk": self.risk, "entryMark": self.entry_mark,
            "entryIv": self.entry_iv,
            "overnight": self.overnight, "overnightAck": self.overnight_ack,
            "appManagedOnly": self.overnight == "app_managed" and self.has_options,
            "tags": list(self.tags), "runId": self.run_id,
            "state": self.state.to_dict(), "realizedPnl": round(self.realized_pnl, 2),
            "exits": self.exits[-40:], "events": self.events[-100:],
            "sessionsSeen": self.sessions_seen, "sessionsHeld": self.sessions_held(),
            "openedMs": self.opened_ms, "closedMs": self.closed_ms,
            "closeReason": self.close_reason,
            "lastTfBarTs": self.last_tf_bar_ts,
            "venueStopOrderId": self.venue_stop_order_id, "venueStopAt": self.venue_stop_at,
            "venueStopQty": self.venue_stop_qty,
            "attention": self.attention, "haltEntries": self.halt_entries,
            "extras": dict(self.extras or {}),
        }


class PositionManager:
    """Owns every durable position. One instance on the engine
    (`engine.position_manager`), started with it, restored on boot."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self._pos: dict[str, Managed] = {}
        self._bar_task: asyncio.Task | None = None
        self._watch_task: asyncio.Task | None = None
        self._orders_task: asyncio.Task | None = None
        self._order_index: dict[str, str] = {}
        self._breaches: dict[tuple[str, str], int] = {}
        self._mismatch_alerted: dict[tuple[str, str], int] = {}
        self._roll_ticks: dict[str, int] = {}
        self._exit_retries: dict[tuple[str, str], tuple[float, int]] = {}
        self._last_decide: dict[str, int] = {}   # position id -> raw-bar ts last decided on
        self._mark_evidence: dict[str, str] = {}  # position id -> last mark provenance (1B)
        self._mark_obs_ts: dict[str, int | None] = {}   # position id -> mark observation identity
        self._premium_confirm: dict[str, dict] = {}     # position id -> pending stop confirmation
        self._entry_halted: set[str] = set()           # symbols where reconciliation found drift
        # V1.6 (2026-10-05): venue stops we asked to cancel (order id -> position id) - their fill still belongs to
        # the position (a stop that triggered while the cancel was in flight), and positions whose replacement stop
        # waits for such a cancel to be confirmed
        self._retired_stops: dict[str, str] = {}
        self._stop_replace_pending: set[str] = set()
        self._venue_stop_busy: dict[str, bool] = {}     # 2026-11-02: one venue-stop pass per position at a time
        self._venue_heal_at: dict[str, float] = {}       # 2026-10-05: last missing-venue-stop heal per position
        self._gf_noted: set[tuple] = set()             # V1.7 good-faith deferrals already journaled (pos, kind, day)
        self._now = time.time                          # injectable clock (chaos tests)
        self._policy_adapters: dict[str, object] = {}

    def register_policy_adapter(self, name: str, adapter) -> None:
        """Explicit opt-in policy extension. The manager retains orders/fills/protection."""
        existing = self._policy_adapters.get(name)
        if existing is not None and existing is not adapter:
            raise ValueError(f"policy adapter already registered: {name}")
        self._policy_adapters[name] = adapter

    def _policy_adapter(self, p):
        name = p.policy.get("adapter")
        return self._policy_adapters.get(name) if name == p.technique else None

    # ---------------------------------------------------------------- helpers
    def now_ms(self) -> int:
        return int(self._now() * 1000)

    def _setting(self, key: str, default):
        return self.engine.settings.get(key, default)

    # ---------------------------------------------------------------- real-book sell safety (V1.6, 2026-10-05)
    def _real_book(self, p: Managed) -> bool:
        """A live/paper book: its cancels are asynchronous at the venue (IBKR confirms them later)."""
        try:
            pf = self.engine.positions.portfolio(p.portfolio_id) or {}
        except Exception:                                  # noqa: BLE001 - a keeper without books (unit rigs)
            return False
        return pf.get("kind") in ("live", "paper")

    async def _await_cancels(self, order_ids: list[str], *, wait: bool = True) -> dict[str, str]:
        """Poll each order to a terminal state, bounded by `execution.cancel_confirm_seconds` (default 5 s) in total
        (`wait=False`: one read). Returns {orderId: final status | "PENDING"} - PENDING = not confirmed yet."""
        ids = [i for i in order_ids if i]
        out: dict[str, str] = {}
        if not ids:
            return out
        wait_s = max(0.0, min(5.0, float(self._setting("execution.cancel_confirm_seconds", 5.0) or 5.0))) if wait else 0.0
        deadline = time.monotonic() + wait_s
        while True:
            try:
                async with self.engine.sf() as session:
                    rows = (await session.execute(select(Order.id, Order.status).where(Order.id.in_(ids)))).all()
                st = {r[0]: r[1] for r in rows}
            except Exception:                              # noqa: BLE001 - unknown is not confirmed
                st = {}
            out = {i: (st.get(i) if st.get(i) and st.get(i) not in _WORKING_ORDER else "PENDING") for i in ids}
            if all(v != "PENDING" for v in out.values()) or time.monotonic() >= deadline:
                return out
            await asyncio.sleep(0.1)

    async def _working_sells(self, p: Managed, symbol: str, *, exclude: tuple = ()) -> float:
        """Unfilled quantity of every working SELL on `symbol` in the position's book (the venue's view: exit
        records, the venue stop, a stop whose cancel is still in flight, bracket children)."""
        return await self._working_qty(p, symbol, "SELL", exclude=exclude)

    async def _working_qty(self, p: Managed, symbol: str, side: str, *, exclude: tuple = ()) -> float:
        """Unfilled quantity of every working order on `symbol` and `side` in the position's book."""
        try:
            async with self.engine.sf() as session:
                rows = (await session.execute(select(Order).where(
                    Order.portfolio_id == p.portfolio_id, Order.symbol == symbol, Order.side == side,
                    Order.status.in_(_WORKING_ORDER)))).scalars().all()
        except Exception:                                  # noqa: BLE001
            return 0.0
        return sum(max(0.0, float(o.qty or 0) - float(o.filled_qty or 0)) for o in rows if o.id not in exclude)

    async def _stale_own_stops(self, p: Managed) -> list[str]:
        """Working SELL stops on this position's share symbols that no position holds as its current venue stop: a
        stop this position retired (the cancel was lost - also across a restart, where the in-memory retire list is
        gone). A stop another position owns or retired is never touched."""
        symbols = {l.symbol for l in p.open_legs if l.sec_type == "STK" and l.qty > 0}
        if not symbols:
            return []
        current = {x.venue_stop_order_id for x in self._pos.values() if x.venue_stop_order_id}
        try:
            async with self.engine.sf() as session:
                rows = (await session.execute(select(Order.id).where(
                    Order.portfolio_id == p.portfolio_id, Order.symbol.in_(symbols), Order.side == "SELL",
                    Order.order_type == "STP", Order.source == "technique",
                    Order.status.in_(_WORKING_ORDER)))).all()
        except Exception:                                  # noqa: BLE001 - unknown: nothing to re-cancel
            return []
        return [r[0] for r in rows if r[0] not in current and self._retired_stops.get(r[0], p.id) == p.id]

    async def _cancel_stop_confirmed(self, p: Managed, order_id: str) -> str:
        """Cancel our own venue stop. On a real book wait (bounded) for the venue's confirmation and remember the id:
        a fill that lands while the cancel is in flight still reduces this position. Returns the final status
        (CANCELLED / FILLED / ... / PENDING); a sim book returns "SENT" without waiting (the sim confirms in-band)."""
        self._retired_stops[order_id] = p.id
        self._register_exit_order(p, order_id)
        with contextlib.suppress(Exception):
            await self.engine.orders.cancel(order_id)
        if not self._real_book(p):
            return "SENT"
        return (await self._await_cancels([order_id])).get(order_id, "PENDING")

    # ---------------------------------------------------------------- good-faith guard (V1.7, 2026-10-05)
    def _gf_applies(self, p: Managed) -> bool:
        try:
            pf = self.engine.positions.portfolio(p.portfolio_id) or {}
        except Exception:                                  # noqa: BLE001 - an unknown book is never deferred
            return False
        if pf.get("kind") not in ("live", "paper") or pf.get("venue") == "snaptrade":
            return False
        try:
            if not bool(self._setting("execution.good_faith_guard", True)):
                return False
            if not bool(self._setting("ibkr.cash_account", True)):
                return False
        except Exception:                                  # noqa: BLE001
            return False
        return any(l.sec_type == "STK" and l.qty > 0 for l in p.open_legs)

    async def _gf_unsettled_funded(self, p: Managed) -> float:
        """$ of this position's entry cost paid TODAY from unsettled same-day sale proceeds (0 = free to sell)."""
        from ..models import Execution
        from .goodfaith import unsettled_funded
        entry_ids = {l.entry_order_id for l in p.legs if l.entry_order_id}
        if not entry_ids:
            return 0.0
        sod = dt.datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            async with self.engine.sf() as session:
                rows = (await session.execute(select(Execution).where(
                    Execution.portfolio_id == p.portfolio_id, Execution.ts >= sod))).scalars().all()
        except Exception:                                  # noqa: BLE001 - unknown is not a deferral
            return 0.0
        if not any(r.order_id in entry_ids for r in rows):
            return 0.0                                     # bought on an earlier day: settled by now (T+1)
        cash = float((self.engine.positions.portfolio(p.portfolio_id) or {}).get("cash") or 0.0)
        funded = unsettled_funded([{"orderId": r.order_id, "side": r.side, "qty": r.qty, "price": r.price,
                                    "commission": r.commission, "ts": r.ts.timestamp() if r.ts else 0}
                                   for r in rows], cash_now=cash)
        return sum(v for k, v in funded.items() if k in entry_ids)

    async def _good_faith_defers(self, p: Managed, *, kind: str, reason: str) -> bool:
        """True = this sale is deferred to the next trading day (journaled `TipGoodFaithDeferred`, once per position,
        kind and day). A protective sale is never deferred; on a position at risk it is journaled
        (`TipGoodFaithStopSent`) and alerted."""
        if not self._gf_applies(p):
            return False
        funded = await self._gf_unsettled_funded(p)
        if funded <= 0.01:
            return False
        from .goodfaith import is_protective
        day = session_date(self.now_ms())
        nxt = None
        with contextlib.suppress(Exception):
            from ..marketstructure import market_calendar as _mc
            nxt = _mc.next_trading_day(dt.date.fromisoformat(day)).isoformat()
        payload = {"positionId": p.id, "symbol": p.symbol, "kind": kind, "reason": str(reason)[:200],
                   "unsettledFunded": round(funded, 2), "session": day, "settlesOn": nxt}
        if is_protective(kind, reason):
            key = (p.id, "protective", day)
            if key not in self._gf_noted:
                self._gf_noted.add(key)
                await self._journal("TipGoodFaithStopSent", p, payload)
                await self._alert(p, f"{kind} exit sent on shares bought with unsettled proceeds (${funded:,.0f}) - "
                                     "a possible good-faith violation on the cash account; protection comes first",
                                  level="warning", stage="good_faith")
            return False
        key = (p.id, str(kind), day)
        if key not in self._gf_noted:
            self._gf_noted.add(key)
            await self._journal("TipGoodFaithDeferred", p, payload)
            self._log(p, "good_faith_deferred",
                      f"{kind} deferred to {nxt or 'the next session'}: ${funded:,.0f} of the entry was paid with "
                      "unsettled sale proceeds (cash account, T+1) - the stop stays in force")
        return True

    def _fresh_net_mark(self, p: Managed) -> float | None:
        """net_mark judged only on FRESH, non-delayed option quotes (Codex
        performance audit 1B, 2026-09-10): SPCX's premium stop fired on a
        0.97 mark roughly an hour stale while the contract traded ~2.02. A
        delayed chain row or an old print is not evidence for a market exit —
        with no usable mark the premium rules stand down this bar, while the
        underlying stop, expiry/DTE and reduce-only protections keep running.
        The mark's provenance is kept for the exit decision's log line."""
        stale_ms = int(float(self._setting(
            "execution.premium_mark_max_age_seconds", 90) or 90) * 1000)
        now = self.now_ms()
        evidence: list[str] = []
        obs: dict[str, int] = {}

        def fresh(sym: str):
            q = self.engine.quotes.get(sym)
            if q is None:
                evidence.append(f"{sym}: no quote")
                return None
            if getattr(q, "delayed", False) or getattr(q, "source", "") == "chain":
                evidence.append(f"{sym}: delayed source {getattr(q, 'source', '?')} — refused")
                return None
            ts = getattr(q, "source_ts", None) or getattr(q, "ts", None)
            age_s = (now - int(ts)) / 1000 if ts else None
            if age_s is None or age_s > stale_ms / 1000:
                evidence.append(
                    f"{sym}: {getattr(q, 'source', '?')} quote "
                    f"{'of unknown age' if age_s is None else f'{age_s:.0f}s old'} — refused")
                return None
            evidence.append(f"{sym}: {getattr(q, 'source', '?')} {age_s:.0f}s old bid={q.bid}")
            obs[sym] = int(ts)
            return q
        mark = p.net_mark(fresh)
        self._mark_evidence[p.id] = "; ".join(evidence) or "no option legs"
        # the OBSERVATION IDENTITY (Codex debounce spec, 2026-09-12; v2
        # 2026-09-13): the FULL per-leg evidence set — a minimum timestamp
        # does not uniquely describe a multi-leg net mark
        self._mark_obs_ts[p.id] = dict(obs) if obs else None
        return mark

    def _confirm_premium_stop(self, p: Managed, d, now: int):
        """A tick-path premium STOP needs two DISTINCT fresh observations
        (Codex debounce spec, 2026-09-12): DAL was market-exited on a single
        anomalous flash print (bid 0.82; the exit itself filled at 1.53 one
        second later). Rules: a re-poll of the SAME cached quote (same
        observation timestamp) never confirms; the confirmation must arrive
        within `execution.premium_stop_confirm_window_seconds` of the first
        sighting, else the sighting starts over; recovery (no breach) resets
        the pending state at the caller. Urgent protections — underlying
        stop, expiry/DTE flatten, reduce-only exits — never pass through
        here; the bar path is untouched (1m closes are already discrete
        observations and slower by construction)."""
        window_ms = int(float(self._setting(
            "execution.premium_stop_confirm_window_seconds", 45) or 45) * 1000)
        obs = self._mark_obs_ts.get(p.id)
        if not obs:
            return None                  # absent identity never confirms (v2)
        prev = self._premium_confirm.get(p.id)
        if prev is not None and now - prev["at"] > window_ms:
            self._log(p, "premium_stop_pending_expired",
                      "the earlier sighting found no qualifying second "
                      "observation inside the window — starting over")
            prev = None
        if prev is None:
            self._premium_confirm[p.id] = {"at": now, "obs": dict(obs)}
            self._log(p, "premium_stop_pending",
                      f"{d.reason} — first sighting; a second DISTINCT, "
                      f"FORWARD-ordered observation within {window_ms // 1000}s "
                      f"confirms [mark: {self._mark_evidence.get(p.id, '?')}]")
            return None
        pobs = prev.get("obs") or {}
        if set(obs) != set(pobs):
            # leg set changed (partial fill / roll): a different position —
            # restart the sighting rather than pairing unlike evidence
            self._premium_confirm[p.id] = {"at": now, "obs": dict(obs)}
            return None
        if any(obs[k] < pobs[k] for k in obs):
            return None      # out-of-order packet arriving late: quarantined (v2)
        if all(obs[k] == pobs[k] for k in obs):
            return None      # same cached observation re-polled: not confirmation
        # forward-advanced evidence (no leg moved backward, at least one advanced):
        # CONFIRMED. The accepted pair is FROZEN here as the decision's evidence
        # (C95-01) — the exit receipt carries this immutable record, never a
        # rebuild from the pending state that is cleared next
        self.__dict__.setdefault("_premium_confirmed", {})[p.id] = {
            "confirmed": True,
            "observations": [{"at": prev.get("at"), "sourceTs": dict(pobs)},
                             {"at": now, "sourceTs": dict(obs)}],
            "mark": self._mark_evidence.get(p.id)}
        self._premium_confirm.pop(p.id, None)
        return d

    def min_dte_floor(self) -> int:
        return max(0, int(self._setting("execution.min_dte", 1) or 0))

    def positions(self, *, status: str | None = None) -> list[dict]:
        out = [p.to_dict() for p in self._pos.values() if status is None or p.status == status]
        out.sort(key=lambda d: d["openedMs"], reverse=True)
        return out

    def get(self, pid: str) -> Managed | None:
        return self._pos.get(pid)

    def entries_halted(self, symbol: str) -> bool:
        return symbol.upper() in self._entry_halted

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        om = getattr(self.engine, "orders", None)
        if om is not None and getattr(om, "bracket_guard", None) is None:
            # a bracket that would spawn AFTER adoption (the entry filled the rest of
            # a partial) is refused - the manager is already the exit authority
            om.bracket_guard = self.owns_entry_order
        if self._bar_task is None:
            self._bar_task = asyncio.create_task(self._bar_loop(), name="positions-bars")
        if self._watch_task is None:
            self._watch_task = asyncio.create_task(self._watch_loop(), name="positions-watch")
        if getattr(self, "_orders_task", None) is None:
            self._orders_task = asyncio.create_task(self._orders_loop(), name="positions-orders")

    async def stop(self) -> None:
        for attr in ("_bar_task", "_watch_task", "_orders_task"):
            t = getattr(self, attr)
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t
                setattr(self, attr, None)

    async def restore(self) -> int:
        """Reload every non-closed position, whatever its date (a position that
        slept through a weekend keeps being managed on Monday)."""
        async with self.engine.sf() as session:
            rows = (await session.execute(select(ManagedPositionRow).where(
                ManagedPositionRow.status.in_(("open", "closing", "attention", "opening"))))).scalars().all()
        n = 0
        for row in rows:
            try:
                p = self._from_row(row)
                if (self.engine.positions.portfolio(p.portfolio_id) or {}).get("archived"):
                    # a retired book (2026-09-07 Practice reset): its holdings are history,
                    # not exposure - never managed again, never restored into memory
                    log.info("managed position %s %s left in the archived book", p.id[:8], p.symbol)
                    continue
                if p.status == "opening":
                    # a crash mid-open: some legs may exist at the broker with no manager —
                    # a person must look before anything else happens on this symbol
                    p.status = "attention"
                    p.attention.append("restart interrupted the open — verify the legs at the broker")
                    p.halt_entries = True
                    self._entry_halted.add(p.symbol.upper())
                self._pos[p.id] = p
                for l in p.legs:
                    if l.entry_order_id:
                        pass                            # entry orders are terminal by now; exits re-register below
                for x in p.exits:
                    if x.get("orderId") and x.get("status") in (None, "SUBMITTED", "WORKING", "PARTIALLY_FILLED"):
                        self._register_exit_order(p, x["orderId"])
                # the resting venue GTC stop is an exit order too: its fill after a
                # restart must reach this position (RKT 2026-09-15: the stop filled 148
                # at 11:17 ET and the manager, which had forgotten the id, kept 89 open)
                if p.status == "open" and p.venue_stop_order_id:
                    self._register_exit_order(p, p.venue_stop_order_id)
                # a record adopted before the one-exit-authority rule (2026-09-15) may
                # still have its entry's bracket children resting beside the manager's
                # stop: release them now, before the first bar is judged
                if p.status in ("open", "attention"):
                    with contextlib.suppress(Exception):
                        await self._release_bracket_children(p, phase="restore")
                # the feeds must follow the position across a restart: the stop
                # is judged on the UNDERLYING's bars/quotes and the premium stop
                # on each leg's — RKLB's underlying went unwatched after an
                # 11:1x restart on 2026-09-02 (last bar 10:59, stop blind)
                for sym in [p.symbol, *[l.symbol for l in p.legs]]:
                    with contextlib.suppress(Exception):
                        await self.engine.ensure_symbol(sym)
                n += 1
            except Exception:
                log.exception("restoring managed position %s failed", row.id)
        if n:
            log.info("restored %d managed position(s)", n)
        return n

    def _from_row(self, row: ManagedPositionRow) -> Managed:
        cfg = row.config or {}
        st = row.state or {}
        p = Managed(
            id=row.id, portfolio_id=row.portfolio_id, symbol=row.symbol,
            direction=str(cfg.get("direction") or "long"), technique=row.technique or "generic",
            policy=dict(cfg.get("policy") or {}), legs=[Leg.from_dict(d) for d in (row.legs or [])],
            entry=float(cfg.get("entry") or 0), risk=float(cfg.get("risk") or 0) or 1e-9,
            status=row.status, overnight=str(cfg.get("overnight") or "venue_stop"),
            overnight_ack=bool(cfg.get("overnightAck")), tags=list(row.tags or []),
            run_id=cfg.get("runId"), state=PolicyState.from_dict(st.get("policyState")),
            entry_mark=cfg.get("entryMark"), entry_iv=cfg.get("entryIv"),
            realized_pnl=float(st.get("realizedPnl") or 0),
            exits=list(st.get("exits") or []), events=list(st.get("events") or []),
            sessions_seen=list(st.get("sessionsSeen") or []),
            opened_ms=int(st.get("openedMs") or 0), closed_ms=st.get("closedMs"),
            close_reason=st.get("closeReason"),
            last_tf_bar_ts=st.get("lastTfBarTs"),
            venue_stop_order_id=st.get("venueStopOrderId"), venue_stop_at=st.get("venueStopAt"),
            venue_stop_qty=st.get("venueStopQty"),
            attention=list(st.get("attention") or []), halt_entries=bool(st.get("haltEntries")),
            extras=dict(cfg.get("extras") or {}),
        )
        return p

    @serialized_adapter
    async def _persist(self, p: Managed) -> None:
        try:
            async with self.engine.sf() as session:
                row = await session.get(ManagedPositionRow, p.id)
                cfg = {"direction": p.direction, "policy": p.policy, "entry": p.entry, "risk": p.risk,
                       "overnight": p.overnight, "overnightAck": p.overnight_ack, "runId": p.run_id,
                       "entryMark": p.entry_mark, "entryIv": p.entry_iv, "extras": dict(p.extras or {})}
                st = {"policyState": p.state.to_dict(), "realizedPnl": round(p.realized_pnl, 2),
                      "exits": p.exits[-100:], "events": p.events[-200:], "sessionsSeen": p.sessions_seen,
                      "openedMs": p.opened_ms, "closedMs": p.closed_ms, "lastTfBarTs": p.last_tf_bar_ts,
                      "closeReason": p.close_reason,
                      "venueStopOrderId": p.venue_stop_order_id, "venueStopAt": p.venue_stop_at,
                      "venueStopQty": p.venue_stop_qty,
                      "attention": p.attention, "haltEntries": p.halt_entries}
                if row is None:
                    row = ManagedPositionRow(id=p.id, technique=p.technique, symbol=p.symbol,
                                             portfolio_id=p.portfolio_id, status=p.status, tags=list(p.tags),
                                             config=cfg, legs=[l.to_dict() for l in p.legs], state=st)
                    session.add(row)
                else:
                    row.status = p.status
                    row.config = cfg
                    row.legs = [l.to_dict() for l in p.legs]
                    row.state = st
                    row.tags = list(p.tags)
                    row.updated_at = dt.datetime.now(dt.timezone.utc)
                await session.commit()
        except Exception:
            log.exception("persisting managed position failed")
            if p.policy.get("adapter"):
                raise  # opt-in adapters require durable state before proceeding

    def _log(self, p: Managed, what: str, text: str, **detail) -> None:
        p.events.append({"ts": self.now_ms(), "event": what, "text": text, **detail})
        if len(p.events) > 300:
            del p.events[:-300]

    async def _journal(self, kind: str, p: Managed, extra: dict | None = None) -> None:
        payload = {"positionId": p.id, "technique": p.technique, "symbol": p.symbol,
                   "portfolioId": p.portfolio_id, "status": p.status, **(extra or {})}
        if p.policy.get("adapter"):
            await self._persist(p)
            await self.engine.journal.append(kind, payload, aggregate_type="managed_position",
                                             aggregate_id=p.id, portfolio_id=p.portfolio_id)
        else:
            with contextlib.suppress(Exception):
                await self.engine.journal.append(kind, payload, aggregate_type="managed_position",
                                                 aggregate_id=p.id, portfolio_id=p.portfolio_id)
        with contextlib.suppress(Exception):
            self.engine.bus.publish(topics.TECHNIQUE, {"kind": "position", "event": kind, "position": p.to_dict()})

    async def _alert(self, p: Managed, text: str, *, level: str = "critical", stage: str = "alert") -> None:
        self._log(p, "alert", text)
        await self._journal(POSITION_ATTENTION, p, {"error": text, "level": level, "stage": stage})
        with contextlib.suppress(Exception):
            self.engine.bus.publish(topics.TECHNIQUE, {"kind": "alert", "level": level,
                                                       "text": f"{p.symbol} position: {text}",
                                                       "portfolioId": p.portfolio_id})
        tg = getattr(self.engine, "telegram", None)
        if tg is not None:
            with contextlib.suppress(Exception):
                await tg.send(f"⚠ {p.symbol} managed position: {text}")

    # ---------------------------------------------------------------- open / adopt
    def _validate_spec(self, spec: dict) -> list[str]:
        problems = validate_policy(spec.get("policy") or {})
        adapter_name = (spec.get("policy") or {}).get("adapter")
        if adapter_name:
            adapter = self._policy_adapters.get(adapter_name)
            if adapter is None or spec.get("techniqueId") != adapter_name:
                problems.append("policy adapter must be registered and belong to this technique")
            else:
                problems.extend(adapter.validate(spec))
        legs = spec.get("legs") or []
        if not legs:
            problems.append("a position needs at least one leg")
        overnight = str(spec.get("overnight") or "venue_stop")
        if overnight not in ("venue_stop", "app_managed", "day_only"):
            problems.append(f"unknown overnight mode {overnight!r}")
        has_opt = any((l.get("secType") or "STK") == "OPT" for l in legs)
        if overnight == "venue_stop" and has_opt:
            problems.append("option legs cannot rest a stop at the venue (verified 2026-08-27) — "
                            "hold options overnight with overnight='app_managed' and overnightAck=true, "
                            "or overnight='day_only'")
        if overnight == "app_managed" and not bool(spec.get("overnightAck")):
            problems.append("overnight='app_managed' requires the explicit acknowledgement (overnightAck) — "
                            "the app being down would leave this position unprotected")
        if has_no_stop(spec.get("policy") or {}):
            # legal only with a declared guard AND a real loss-halt link on the account
            if not float(spec.get("dailyLossLink") or 0) and not spec.get("guardAccepted"):
                problems.append("a no-stop policy also needs guardAccepted=true (the declared portfolio-level "
                                "guard is a decision, not a default)")
        return problems

    async def _claim_exits(self, p, spec):
        """Serialize initial ownership with standing sells and Exit Plan creation."""
        from ..models import ExitPlan
        service = getattr(self.engine, "standing_orders", None)
        stocks = {str(x["symbol"]).upper() for x in spec["legs"] if x.get("secType","STK") == "STK"}
        if not stocks or not getattr(service, "exit_plans", None):
            return await self._persist(p)
        async with service._arm_lock:
            async with self.engine.sf() as session:
                if await session.scalar(select(ExitPlan.id).where(
                        ExitPlan.portfolio_id == p.portfolio_id, ExitPlan.symbol.in_(stocks),
                        ExitPlan.active_key.is_not(None))):
                    raise ValueError("An Exit Plan already controls this holding.")
            await self._persist(p)

    async def open(self, spec: dict) -> dict:
        """Place the entry legs and manage the result. Write-ahead: the position
        row exists (status=opening) before any order. Legs the risk gate rejects
        fail the whole open (partial multi-leg entries are rolled back at market)."""
        problems = self._validate_spec(spec)
        sym = str(spec.get("symbol") or "").upper()
        if sym in self._entry_halted:
            problems.append(f"new entries on {sym} are halted (unexplained reconciliation drift) — "
                            "clear it from the positions API after checking the broker")
        if problems:
            raise ValueError("; ".join(problems))
        from ..orders import OrderIntent
        p = Managed(
            id=new_id(), portfolio_id=str(spec["portfolioId"]), symbol=sym,
            direction=str(spec.get("direction") or "long"), technique=str(spec.get("techniqueId") or "generic"),
            policy=dict(spec.get("policy") or {}), legs=[], entry=float(spec.get("entry") or 0),
            risk=max(float(spec.get("risk") or 0), 1e-9), status="opening",
            overnight=str(spec.get("overnight") or "venue_stop"), overnight_ack=bool(spec.get("overnightAck")),
            tags=[str(t) for t in (spec.get("tags") or [])], run_id=spec.get("runId"),
            opened_ms=self.now_ms(),
        )
        p.state = PolicyState(stop=stop_price(p.policy, PolicyState()))
        await self._claim_exits(p, spec)                # write-ahead
        self._pos[p.id] = p
        filled: list[Leg] = []
        for legspec in spec["legs"]:
            sec = str(legspec.get("secType") or "STK")
            side = str(legspec.get("side") or "BUY").upper()
            qty = float(legspec.get("qty") or 0)
            intent = OrderIntent(
                portfolio_id=p.portfolio_id, symbol=str(legspec["symbol"]), sec_type=sec, side=side,
                qty=qty, order_type=str(legspec.get("orderType") or "LMT"),
                limit_price=legspec.get("limitPrice"), tif="DAY", source="technique",
                technique_id=p.technique, tags=list(p.tags))
            try:
                res = await self.engine.orders.place(intent)
            except Exception as exc:
                res = {"status": "ERROR", "rejectReason": f"{type(exc).__name__}: {exc}"}
            status = res.get("status")
            if status in ("REJECTED", "REJECTED_RISK", "ERROR"):
                self._log(p, "entry_rejected", f"{legspec['symbol']}: {res.get('rejectReason') or status}")
                # roll back what already filled — a half-open spread is unmanaged risk
                for done in filled:
                    with contextlib.suppress(Exception):
                        await self._close_leg(p, done, abs(done.qty), force_market=True,
                                              kind="rollback", reason="another leg was rejected")
                p.status = "closed"
                p.closed_ms = self.now_ms()
                await self._persist(p)
                self._pos.pop(p.id, None)
                raise ValueError(f"leg {legspec['symbol']} was rejected: {res.get('rejectReason') or status}")
            signed = qty if side == "BUY" else -qty
            leg = Leg(symbol=str(legspec["symbol"]).upper(), sec_type=sec, qty=signed,
                      avg_fill=res.get("avgFillPrice"), multiplier=100.0 if sec == "OPT" else 1.0,
                      entry_order_id=res.get("id"))
            p.legs.append(leg)
            filled.append(leg)
        p.entry_mark = self._entry_mark(p)
        p.status = "open"
        today = session_date(self.now_ms())
        p.sessions_seen = [today]
        await self._persist(p)
        await self._journal(POSITION_OPENED, p, {"legs": [l.to_dict() for l in p.legs],
                                                 "policy": p.policy, "tags": p.tags})
        self._log(p, "opened", f"{len(p.legs)} leg(s), policy tf {p.policy.get('timeframe', DEFAULT_TIMEFRAME)}")
        await self._ensure_venue_stop(p)
        self.start()
        return p.to_dict()

    async def adopt(self, spec: dict) -> dict:
        """Create a managed position from fills that already exist (an approved
        proposal, an assignment, a manual buy the user wants managed)."""
        problems = self._validate_spec(spec)
        if problems:
            raise ValueError("; ".join(problems))
        adoption_id = spec.get("positionId")
        if adoption_id:
            if not spec.get("policy", {}).get("adapter") or len(str(adoption_id)) > 64:
                raise ValueError("explicit adoption identity requires a registered policy adapter")
            async with self.engine.sf() as session:
                if await session.get(ManagedPositionRow, adoption_id) is not None:
                    raise ValueError("adoption identity already exists; recover it rather than adopting twice")
        p = Managed(
            id=str(adoption_id) if adoption_id else new_id(), portfolio_id=str(spec["portfolioId"]), symbol=str(spec.get("symbol") or "").upper(),
            direction=str(spec.get("direction") or "long"), technique=str(spec.get("techniqueId") or "generic"),
            policy=dict(spec.get("policy") or {}),
            legs=[Leg.from_dict({**l, "origin": l.get("origin") or "adoption"}) for l in spec["legs"]],
            entry=float(spec.get("entry") or 0), risk=max(float(spec.get("risk") or 0), 1e-9),
            overnight=str(spec.get("overnight") or "venue_stop"), overnight_ack=bool(spec.get("overnightAck")),
            tags=[str(t) for t in (spec.get("tags") or [])], run_id=spec.get("runId"),
            opened_ms=self.now_ms(),
        )
        p.state = PolicyState(stop=stop_price(p.policy, PolicyState()))
        p.extras = dict(spec.get("extras") or {})
        p.entry_mark = spec.get("entryMark", self._entry_mark(p))
        p.sessions_seen = [session_date(self.now_ms())]
        await self._claim_exits(p, spec)
        self._pos[p.id] = p
        await self._journal(POSITION_ADOPTED, p, {"legs": [l.to_dict() for l in p.legs], "policy": p.policy})
        # the underlying's bars/quotes drive the stop; the legs' quotes drive
        # the premium stop — both must be flowing from the moment we manage
        # (after the write-ahead persist: ensure_symbol can take a while)
        for sym in [p.symbol, *[l.symbol for l in p.legs]]:
            with contextlib.suppress(Exception):
                await self.engine.ensure_symbol(sym)
        # entry IV: the vega-driven-gain marker the monetize floors tighten on
        opt_legs = [l for l in p.open_legs if l.sec_type == "OPT"]
        if p.entry_iv is None and len(opt_legs) == 1 and getattr(self.engine, "options", None) is not None:
            with contextlib.suppress(Exception):
                snap = self.engine.options.snapshot_cached(opt_legs[0].symbol)
                iv = ((snap or {}).get("greeks") or {}).get("mid_iv")
                if iv:
                    p.entry_iv = float(iv)
                    await self._persist(p)
        # the entry's bracket children go BEFORE the venue stop rests: never two
        # stops on one lot, not even for a beat
        await self._release_bracket_children(p, phase="adopt")
        await self._ensure_venue_stop(p)
        self.start()
        return p.to_dict()

    def owns_entry_order(self, order_id: str | None) -> bool:
        """True when a live managed position (not an adapter's) was built on this
        entry order - its exits are the manager's, so no bracket may spawn on it."""
        if not order_id:
            return False
        for p in self._pos.values():
            if p.status in ("open", "attention", "closing") and not p.policy.get("adapter") \
                    and any(l.entry_order_id == order_id for l in p.legs):
                return True
        return False

    async def _release_bracket_children(self, p: Managed, *, phase: str) -> int:
        """ONE exit authority (MRNA 2026-09-15). The entry order's bracket children
        (the proposal's take-profit + stop-loss, GTC, spawned by the OrderManager on
        the fill) protect the fill until the manager adopts it; left resting they
        DOUBLE every exit - at the target the bracket sells the whole lot and the
        ladder trims on top, at the stop both stops fire (Tips Practice held 7 MRNA
        with 14 resting to sell at 134.37 - the RKT short, one bug class over).
        Cancel them at adoption, scale-in and restore (records adopted before this
        rule). Adapter positions run their own venue orders - untouched."""
        if p.policy.get("adapter"):
            return 0
        parents = sorted({l.entry_order_id for l in p.legs if l.entry_order_id})
        if not parents:
            return 0
        try:
            async with self.engine.sf() as session:
                rows = (await session.execute(select(Order).where(
                    Order.parent_id.in_(parents), Order.source == "bracket",
                    Order.status.in_(_WORKING_ORDER)))).scalars().all()
        except Exception as exc:
            await self._alert(p, f"could not read the entry's bracket orders: {exc}", level="warning",
                              stage="bracket_release")
            return 0
        released: list[dict] = []
        for o in rows:
            try:
                await self.engine.orders.cancel(o.id)
                released.append({"orderId": o.id, "type": o.order_type, "qty": float(o.qty),
                                 "price": o.limit_price if o.order_type == "LMT" else o.stop_price,
                                 "parentId": o.parent_id})
            except Exception as exc:
                await self._alert(p, f"could not release the entry's resting bracket order {o.id[:8]} "
                                     f"({o.order_type} {o.qty:g}) - two exit authorities rest on this lot: {exc}",
                                  stage="bracket_release")
        if released:
            self._log(p, "bracket_released",
                      f"{len(released)} resting bracket order(s) from the entry cancelled ({phase}) - "
                      f"the manager's stop and exits are the only exit authority", orders=released)
            await self._journal(POSITION_BRACKET_RELEASED, p, {"phase": phase, "orders": released})
        return len(released)

    async def append_leg(self, pid: str, leg: dict, *,
                         entry_ref: float | None = None) -> dict | None:
        """Scale-in accumulation (tips, ARM-PLAN P3): a later fill of the same
        idea joins the existing position — the leg list grows, the underlying
        reference entry re-averages (weighted by |qty|), the entry mark
        recomputes. The policy is untouched: ONE exit campaign over the
        combined size."""
        p = self._pos.get(pid)
        if p is None or p.status not in ("open", "attention"):
            return None
        if p.policy.get("adapter"):
            raise ValueError("adapter positions require confirmed-fill reconciliation, not generic leg accumulation")
        new = Leg.from_dict({**leg, "origin": leg.get("origin") or "scale_in"})
        old_abs = sum(abs(l.qty) for l in p.legs) or 1.0
        p.legs.append(new)
        if entry_ref and entry_ref > 0:
            tot = old_abs + abs(new.qty)
            p.entry = (p.entry * old_abs + float(entry_ref) * abs(new.qty)) / tot
        p.entry_mark = self._entry_mark(p)
        await self._persist(p)
        await self._journal(POSITION_SCALED, p, {"leg": new.to_dict(),
                                                 "entry": round(p.entry, 4)})
        self._log(p, "scaled_in",
                  f"+{abs(new.qty):g} {new.symbol} — entry re-averaged to {p.entry:.4f}")
        await self._release_bracket_children(p, phase="scale_in")
        await self._ensure_venue_stop(p)
        return p.to_dict()

    async def grow_entry_leg(self, pid: str, *, entry_order_id: str, add_qty: float,
                             price: float | None) -> dict | None:
        """V1.4 (2026-10-05): a partially filled entry was adopted at once; a later fill of the SAME order grows that
        leg in place (average re-weighted) and the venue stop follows the held quantity. None = the position is not
        open (the caller adopts the late fill separately) or holds no leg of that order."""
        p = self._pos.get(pid)
        if p is None or p.status not in ("open", "attention") or add_qty <= 0 or p.policy.get("adapter"):
            return None
        leg = next((l for l in p.legs if l.entry_order_id == entry_order_id and abs(l.qty) > 1e-9), None)
        if leg is None:
            return None
        old = abs(leg.qty)
        new = old + float(add_qty)
        if leg.avg_fill is not None and price:
            leg.avg_fill = (float(leg.avg_fill) * old + float(price) * float(add_qty)) / new
        leg.qty = new if leg.qty > 0 else -new
        p.entry_mark = self._entry_mark(p)
        await self._persist(p)
        await self._journal(POSITION_SCALED, p, {"leg": leg.to_dict(), "added": float(add_qty),
                                                 "partialFill": True, "entryOrderId": entry_order_id})
        self._log(p, "partial_fill", f"+{float(add_qty):g} {leg.symbol} from the same entry order — leg now {new:g}")
        await self._ensure_venue_stop(p)
        return p.to_dict()

    def _entry_mark(self, p: Managed) -> float | None:
        opt = [l for l in p.legs if l.sec_type == "OPT"]
        if not opt or any(l.avg_fill is None for l in opt):
            return None
        unit = min(abs(l.qty) for l in opt)
        return round(sum((1 if l.qty > 0 else -1) * float(l.avg_fill) * (abs(l.qty) / unit) for l in opt), 4)

    # ---------------------------------------------------------------- venue stop
    @serialized_adapter
    async def _ensure_venue_stop(self, p: Managed) -> None:
        """Share positions that may be held overnight get a resting GTC stop at
        the venue; the app being down must never leave them naked. Tightened
        stops cancel + replace.
        SINGLE-FLIGHT per position (2026-11-02): open() and the entry's fill
        report both ran this at once (ZS 10-29, 48 ms apart) - each saw no stop
        id across the other's `place` await and BOTH rested a full-size stop. A
        call that lands while a pass is running marks it dirty instead; the
        running pass re-checks once with the settled state."""
        busy = self._venue_stop_busy
        if p.id in busy:
            busy[p.id] = True
            return
        busy[p.id] = False
        try:
            while True:
                await self._ensure_venue_stop_once(p)
                if not busy.get(p.id):
                    break
                busy[p.id] = False
        finally:
            busy.pop(p.id, None)

    async def _ensure_venue_stop_once(self, p: Managed) -> None:
        adapter = self._policy_adapter(p)
        if adapter is not None and hasattr(adapter, "ensure_venue_stop"):
            if await adapter.ensure_venue_stop(self, p):
                return
        if p.overnight != "venue_stop" or p.status not in ("open",):
            return
        _check = getattr(getattr(self.engine, "orders", None), "account_mismatch", None)
        if callable(_check) and _check(p.portfolio_id):
            return      # 2026-11-19: the other account type's gateway is connected - leave the resting stop alone
        stk = [l for l in p.open_legs if l.sec_type == "STK" and l.qty > 0]
        if not stk:
            return
        stop = stop_price(p.policy, p.state)
        if stop is None:
            return
        # generic (2026-10-05): a close-judged policy rests its venue stop `venue_stop_beyond_r` R beyond the decision
        # stop - the resting order is the crash brake (and the gap net), the close decides the ordinary stop-out
        _beyond = float(effective_policy(p.policy, p.state).get("venue_stop_beyond_r") or 0.0)
        if _beyond > 0 and p.risk > 0:
            stop = max(0.01, stop - _beyond * p.risk)          # long shares only (stk legs with qty > 0)
        leg = stk[0]
        # every open long share leg of the symbol (a partial entry grown in place / scale-in legs) is covered
        want_qty = float(sum(abs(l.qty) for l in stk if l.symbol.upper() == leg.symbol.upper()))
        real = self._real_book(p)
        if real:
            if p.id in self._stop_replace_pending:
                # V1.6: the previous stop's cancel is not confirmed yet - its terminal report re-runs this. A lost
                # report must not leave the position unprotected forever: the venue's current view decides
                mine = [oid for oid, owner in self._retired_stops.items() if owner == p.id]
                st = await self._await_cancels(mine, wait=False) if mine else {}
                if any(v == "PENDING" for v in st.values()):
                    return
                self._stop_replace_pending.discard(p.id)
                if any(v in ("FILLED", "PARTIALLY_FILLED") for v in st.values()):
                    return                                  # its fill report reduces the position first
            # V1.6 (2026-10-05): never two resting sells beyond the held quantity on a real book - a resting exit
            # (a trim LMT, a bracket child) leaves the stop only what it does not already cover
            other = await self._working_sells(p, leg.symbol, exclude=((p.venue_stop_order_id,) if p.venue_stop_order_id else ()))
            want_qty = float(int(max(0.0, want_qty - other)))
            if want_qty < 1:
                return
        # unchanged price AND quantity: the resting stop is right. A trim that
        # reduced the leg must resize it - the old stop kept the ORIGINAL size and
        # sold 148 RKT against 89 held (2026-09-15, a 59-share unintended short)
        if (p.venue_stop_order_id and p.venue_stop_at is not None and abs(p.venue_stop_at - stop) < 1e-9
                and p.venue_stop_qty is not None and abs(float(p.venue_stop_qty) - want_qty) < 1e-9):
            return
        from ..orders import OrderIntent
        if p.venue_stop_order_id:
            _old_stop, p.venue_stop_order_id = p.venue_stop_order_id, None   # our own cancel: clear the id FIRST
            st = await self._cancel_stop_confirmed(p, _old_stop)
            if real and st in ("FILLED", "PARTIALLY_FILLED"):
                # the old stop executed while we were replacing it: its fill report reduces the position - nothing
                # new rests on top of it (the next pass re-sizes for whatever is still held)
                self._log(p, "venue_stop", f"old stop {_old_stop[:8]} {st.lower()} during the replace - not re-placed")
                await self._persist(p)
                return
            if real and st == "PENDING":
                # cancel/replace race (review R1 M3): the old sell may still rest at the venue - a replacement now
                # could sell twice the held quantity. The old stop keeps protecting; its CANCELLED report places
                # the replacement (on_order_update)
                self._stop_replace_pending.add(p.id)
                p.venue_stop_at = None
                await self._alert(p, f"venue stop {_old_stop[:8]}: cancel not confirmed within "
                                     f"{float(self._setting('execution.cancel_confirm_seconds', 5.0) or 5.0):g}s - the "
                                     "replacement waits for the venue's confirmation", level="warning",
                                  stage="venue_stop")
                await self._persist(p)
                return
        intent = OrderIntent(portfolio_id=p.portfolio_id, symbol=leg.symbol, sec_type="STK", side="SELL",
                             qty=want_qty, order_type="STP", stop_price=round(float(stop), 2), tif="GTC",
                             source="technique", technique_id=p.technique, tags=list(p.tags), reduce_only=True)
        try:
            res = await self.engine.orders.place(intent)
            p.venue_stop_order_id = res.get("id")
            p.venue_stop_at = float(stop)
            p.venue_stop_qty = want_qty
            self._register_exit_order(p, p.venue_stop_order_id)
            self._log(p, "venue_stop", f"resting GTC stop {stop:.2f} at the venue (order {str(res.get('id'))[:8]})")
        except Exception as exc:
            await self._alert(p, f"could not place the venue GTC stop at {stop:.2f}: {exc} — "
                              f"the position is app-managed until this succeeds", level="warning",
                              stage="venue_stop")
        await self._persist(p)

    # ---------------------------------------------------------------- exits
    _EXIT_DEAD = ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED", "ERROR")

    def _register_exit_order(self, p: Managed, order_id: str | None) -> None:
        if order_id:
            self._order_index[order_id] = p.id

    def _inflight_exit_qty(self, p: Managed, leg_symbol: str) -> float:
        """Qty this position is already trying to exit on `leg_symbol` — submitted
        but not yet filled or dead. New exits may only cover what's left beyond it.
        A record with zero fills past the TTL stops counting: a zombie order
        (crashed venue, lost ack) must never block getting flat."""
        adapter = self._policy_adapter(p)
        if adapter is not None and hasattr(adapter, "pending_qty"):
            return adapter.pending_qty(p, leg_symbol)
        ttl_ms = int(float(self._setting("execution.exit_inflight_ttl_seconds", 900) or 900) * 1000)
        now = self.now_ms()
        out = 0.0
        for rec in p.exits:
            if rec.get("leg") != leg_symbol or rec.get("status") in self._EXIT_DEAD:
                continue
            if rec.get("status") == "FILLED":
                # TERMINAL (Codex audit 1C, 2026-09-10): a venue-normalized
                # fractional request (2.5 -> filled 2) is done — its phantom
                # 0.5 remainder must never block the real residual's exit
                continue
            if (float(rec.get("filledQty") or 0) <= 0
                    and rec.get("ts") and now - rec["ts"] > ttl_ms):
                continue
            out += max(0.0, float(rec.get("qty") or 0) - float(rec.get("filledQty") or 0))
        return out

    async def _supersede_stale_exits(self, p: Managed, leg_symbol: str) -> None:
        """An unfilled exit older than `execution.exit_inflight_ttl_seconds` stops blocking a new exit (a zombie must
        never block getting flat) - and is CANCELLED first, so the new exit replaces it instead of stacking on it
        (2026-10-05: a 0DTE short leg's buy-to-close re-issued every 15 min while every earlier one stayed working -
        20 orders for 3 contracts)."""
        ttl_ms = int(float(self._setting("execution.exit_inflight_ttl_seconds", 900) or 900) * 1000)
        now = self.now_ms()
        for rec in p.exits:
            if (rec.get("leg") != leg_symbol or rec.get("status") in self._EXIT_DEAD + ("FILLED",)
                    or float(rec.get("filledQty") or 0) > 0 or not rec.get("ts") or now - rec["ts"] <= ttl_ms):
                continue
            oid = rec.get("orderId")
            if oid:
                with contextlib.suppress(Exception):
                    await self.engine.orders.cancel(oid)
            rec["status"] = "CANCELLED"
            rec["superseded"] = True
            self._log(p, "exit_superseded", f"{leg_symbol}: unfilled exit {str(oid)[:8]} older than the in-flight "
                                            f"TTL cancelled before a replacement")

    def _venue_qty(self, portfolio_id: str, symbol: str) -> float | None:
        """The venue/book quantity for a symbol, or None when the book has no
        line for it (unknown — never treated as flat)."""
        try:
            rows = self.engine.positions.positions_list(portfolio_id)
        except Exception:
            return None
        for x in rows:
            if (x.get("symbol") or "").upper() == symbol.upper():
                return float(x.get("qty") or 0)
        return None

    @serialized_adapter
    async def _close_leg(self, p: Managed, leg: Leg, qty: float, *, force_market: bool,
                         kind: str, reason: str, attempt_tag: str | None = None) -> dict | None:
        qty = float(int(min(qty, abs(leg.qty)))) if leg.sec_type == "OPT" else float(min(qty, abs(leg.qty)))
        await self._supersede_stale_exits(p, leg.symbol)
        # total outstanding exits must never exceed the leg: a policy decision,
        # the quote watch and a manual close can race a slow fill, and the
        # overshoot flips the position past flat. A further ladder rung while an
        # earlier one is still filling stays legal — only the overlap is cut.
        avail = abs(leg.qty) - self._inflight_exit_qty(p, leg.symbol)
        qty = min(qty, avail)
        if leg.sec_type == "OPT":
            qty = float(int(qty))
        if qty <= 0:
            self._log(p, "exit_skip",
                      f"{kind} {leg.symbol}: exits already in flight cover this qty")
            return None
        if leg.qty != 0 and self._real_book(p):
            # V1.6 (2026-10-05): on a real book the venue's own working exits bound the new one - a stop whose
            # cancel is still in flight, a bracket child, an exit the records already marked dead. Never two resting
            # exits beyond the held quantity (a cash account would reject the short; a margin one would open it).
            # 2026-10-05 (MU short-leg stack): a SHORT leg's exits are BUYs - counted the same way
            working = await self._working_qty(p, leg.symbol, "SELL" if leg.qty > 0 else "BUY")
            room = abs(leg.qty) - working
            if leg.sec_type == "STK":
                room = float(int(max(0.0, room) + 1e-9))
            else:
                room = float(int(max(0.0, room)))
            if room < qty:
                self._log(p, "exit_clamp", f"{kind} {leg.symbol}: {working:g} already working at the venue - "
                                           f"sending {room:g} of {qty:g}")
                qty = room
            if qty <= 0:
                return None
        # HARD invariant: a reduce-only exit never takes the venue book through
        # zero. When the venue already shows this symbol flat or on the other
        # side, the leg is stale bookkeeping — mark it flat instead of selling
        # what we do not hold. An UNKNOWN venue line (never seen, or a lagging
        # live poll) never blocks a protective exit.
        held = self._venue_qty(p.portfolio_id, leg.symbol)
        if held is not None:
            room = (-held) if leg.qty < 0 else held
            if room <= 1e-9:
                self._log(p, "exit_skip",
                          f"{kind} {leg.symbol}: venue holds {held:g}, nothing on the leg's side to "
                          f"reduce — leg ({leg.qty:g}) marked flat")
                leg.qty = 0.0
                p.venue_flat_legs = getattr(p, "venue_flat_legs", 0) + 1
                return None
            if abs(leg.qty) > room + 1e-9:
                # the surplus above what the venue holds is stale bookkeeping:
                # shrink the leg to the venue line so the fill brings it to flat
                self._log(p, "exit_clamp", f"{kind} {leg.symbol}: leg {leg.qty:g} but venue holds "
                                           f"{room:g} on that side — leg shrunk to the venue line")
                leg.qty = room if leg.qty > 0 else -room
                qty = min(qty, room)
                qty = float(int(qty)) if leg.sec_type == "OPT" else float(qty)
                if qty <= 0:
                    leg.qty = 0.0
                    return None
        closing_short = leg.qty < 0
        if closing_short:
            # buying back a short leg is reduce-only in spirit but is a BUY order
            from ..orders import OrderIntent
            q = self.engine.quotes.get(leg.symbol)
            ask = float(q.ask) if q is not None and q.ask and q.ask > 0 else None
            intent = OrderIntent(portfolio_id=p.portfolio_id, symbol=leg.symbol, sec_type=leg.sec_type,
                                 side="BUY", qty=qty,
                                 order_type=("LMT" if (ask and not force_market) else "MKT"),
                                 limit_price=(round(ask, 2) if (ask and not force_market) else None),
                                 tif="DAY", source="technique", technique_id=p.technique,
                                 tags=list(p.tags), reduce_only=True)
        else:
            q = self.engine.quotes.get(leg.symbol)
            bid = float(q.bid) if q is not None and q.bid and q.bid > 0 else None
            intent = reduce_only_exit_intent(portfolio_id=p.portfolio_id, symbol=leg.symbol,
                                             sec_type=leg.sec_type, qty=qty, bid=bid,
                                             force_market=force_market, source="technique",
                                             technique_id=p.technique)
        return await self._submit_exit(p, intent, kind=kind, reason=reason, attempt_tag=attempt_tag)

    @serialized_adapter
    async def _submit_exit(self, p, intent, *, kind, reason, attempt_tag: str | None = None):
        """Shared write-ahead router for reduce-only exits, including adapter stops."""
        if not intent.reduce_only or intent.portfolio_id != p.portfolio_id or intent.technique_id != p.technique:
            raise ValueError("managed exit intent must reduce exposure on its owned portfolio/technique")
        rec = {"kind": kind, "leg": intent.symbol, "qty": intent.qty, "orderId": None, "status": None,
               "filledQty": 0.0, "price": None, "ts": self.now_ms(), "reason": reason}
        if p.policy.get("adapter"):
            attempt_tag = f"managed_exit:{p.id}:{new_id()}"
        if attempt_tag:
            # a DURABLE attempt identity bound to the order intent (C95-04): the
            # venue order carries it as a tag, so recovery can find an accepted
            # order even when the local exit record never learned its id
            intent = intent.model_copy(update={"tags": [*intent.tags, attempt_tag]})
            rec.update(attemptTag=attempt_tag, intent=intent.model_dump())
        p.exits.append(rec)
        await self._journal(POSITION_EXIT, p, {"kind": kind, "leg": intent.symbol, "qty": intent.qty,
                                               "reduceOnly": True, "reason": reason})
        try:
            res = await self.engine.orders.place(intent)
        except Exception as exc:
            rec["status"] = "ERROR"
            rec["error"] = f"{type(exc).__name__}: {exc}"
            await self._alert(p, f"exit {kind} on {intent.symbol} errored: {exc} — watchdog will retry",
                              stage="exit_failed")
            return None
        rec["orderId"] = res.get("id")
        rec["status"] = res.get("status")
        if kind == "venue_stop":
            p.venue_stop_order_id = rec["orderId"]
            p.venue_stop_at = intent.stop_price
        self._register_exit_order(p, rec["orderId"])
        if rec["status"] in ("REJECTED", "REJECTED_RISK"):
            rec["error"] = res.get("rejectReason")
            await self._alert(p, f"exit {kind} on {intent.symbol} REJECTED — {rec['error']} "
                              f"(watchdog will retry)", stage="exit_failed")
        elif rec["status"] in ("FILLED", "PARTIALLY_FILLED"):
            await self.on_order_update(res)
        await self._persist(p)
        return rec

    def _premium_confirmation_record(self, p: Managed) -> dict:
        """The STRUCTURED evidence of a confirmed premium stop (KB-06 I93-02):
        the immutable pair frozen by `_confirm_premium_stop` at the moment the
        decision was confirmed (consumed once), or an honest `confirmed: false`
        when no confirmation was recorded for this decision."""
        frozen = self.__dict__.setdefault("_premium_confirmed", {}).pop(p.id, None)
        if frozen:
            return dict(frozen)
        return {"confirmed": False, "observations": [], "mark": self._mark_evidence.get(p.id)}

    @serialized_adapter
    async def close(self, pid: str, *, fraction: float = 1.0, reason: str = "manual close",
                    kind: str = "close", force_market: bool = False,
                    evidence: dict | None = None, attempt_tag: str | None = None) -> dict | None:
        """Reduce every open leg together (partial closes stay proportional).
        `evidence` (optional, structured) rides on the exit records — a
        premium stop's confirmation record, never prose."""
        p = self._pos.get(pid)
        if p is None:
            return None
        adapter = self._policy_adapter(p)
        if adapter is not None and hasattr(adapter, "before_close"):
            if await adapter.before_close(self, p, fraction=fraction, reason=reason, kind=kind, force_market=force_market):
                return p.to_dict()
        fraction = min(1.0, max(0.0, fraction))
        # V1.7 (2026-10-05): a cash IBKR book never sells shares bought with unsettled proceeds before they settle
        # unless the sale is protective (stops always go - journaled + alerted)
        if await self._good_faith_defers(p, kind=kind, reason=reason):
            return p.to_dict()
        if await self._held_for_account_mismatch(p, kind=kind, reason=reason):
            return p.to_dict()
        if fraction >= 1.0 - 1e-9:
            p.status = "closing"
        real = self._real_book(p)
        # cancel a resting venue stop first so it can't double-fill with the close. 2026-10-04 (review H5): a PARTIAL
        # sell too - a resting full-size stop plus a trim sells more than is held, which a cash account rejects; the
        # stop is re-placed for the remaining quantity once the trim settles (_ensure_venue_stop follows held qty)
        cancelling: list[str] = []
        if p.venue_stop_order_id:
            _old_stop, p.venue_stop_order_id = p.venue_stop_order_id, None
            self._retired_stops[_old_stop] = p.id
            self._register_exit_order(p, _old_stop)
            with contextlib.suppress(Exception):
                await self.engine.orders.cancel(_old_stop)
            p.venue_stop_at = None
            cancelling.append(_old_stop)
        if real:
            # 2026-10-12 (MGM/CYRX paper, broker logged out): a stop retired by an EARLIER attempt whose cancel never
            # reached the venue still rests there and the id above is already cleared - without asking again every
            # later close counts it as "already working" and sends nothing, so the position stays "closing" for good
            for _oid in await self._stale_own_stops(p):
                if _oid in cancelling:
                    continue
                self._retired_stops[_oid] = p.id
                self._register_exit_order(p, _oid)
                with contextlib.suppress(Exception):
                    await self.engine.orders.cancel(_oid)
                cancelling.append(_oid)
        # a forced (stop) close supersedes any resting limit exit: cancel it so
        # the in-flight guard doesn't suppress the stop, and mark it dead
        # optimistically — a zombie order must never block getting flat
        if force_market:
            for rec in p.exits:
                if rec.get("orderId") and rec.get("status") not in self._EXIT_DEAD + ("FILLED",):
                    with contextlib.suppress(Exception):
                        await self.engine.orders.cancel(rec["orderId"])
                    rec["status"] = "CANCELLED"
                    cancelling.append(rec["orderId"])
        if real and cancelling:
            # V1.6 (2026-10-05, review R1 M3): IBKR cancels are asynchronous - the replacement sell waits (bounded)
            # for the venue's confirmation. A sell still working after the wait is counted against the held quantity
            # in _close_leg (the venue view), so the close never sells twice what is held; whatever it could not
            # send now is decided again on the next bar / watch pass.
            st = await self._await_cancels(cancelling)
            pending = [i for i, v in st.items() if v == "PENDING"]
            if pending:
                await self._alert(p, f"{len(pending)} cancel(s) not confirmed by the venue within the wait - the "
                                     "close sends only what no resting sell already covers", level="warning",
                                  stage="cancel_replace")
        self._log(p, "close", f"closing {fraction:.0%} — {reason}")
        for leg in list(p.open_legs):
            want = abs(leg.qty) * fraction
            if leg.sec_type == "OPT":
                want = float(int(round(want))) or (1.0 if fraction > 0 else 0.0)
            rec = await self._close_leg(p, leg, want, force_market=force_market, kind=kind, reason=reason,
                                        attempt_tag=attempt_tag)
            if rec is not None and evidence is not None:
                rec["confirmation" if kind == "premium_stop" else "evidence"] = dict(evidence)
        if getattr(p, "venue_flat_legs", 0) and not p.open_legs and p.status != "closed":
            # every remaining leg was stale against the venue book: the
            # position is flat already — close the record instead of looping
            msg = f"closed on a stale record: the venue already held nothing to reduce ({reason})"
            if msg not in p.attention:
                p.attention.append(msg)
            await self._alert(p, msg, level="warning", stage="venue_flat")
            await self._mark_closed(p, reason=f"venue already flat — {reason}")
            return p.to_dict()
        await self._persist(p)
        return p.to_dict()

    @serialized_adapter
    async def release(self, pid: str, *, reason: str = "released to the user") -> dict | None:
        """2026-11-19 (user, holding ANT through the swings: "let's just keep it"): hand a position back to the user.
        The resting venue stop is cancelled and the record leaves management (status `released`: never evaluated,
        never restored) - no automatic exit of any kind fires afterwards. The shares stay in the account; selling is
        the user's own order. A policy change cannot do this: it may only TIGHTEN a stop."""
        p = self._pos.get(pid)
        if p is None:
            return None
        if p.status not in ("open", "attention", "closing"):
            raise ValueError(f"only an open position can be released (this one is {p.status})")
        if p.status == "closing" and any(x.get("orderId") and x.get("status") not in self._EXIT_DEAD + ("FILLED",)
                                         for x in p.exits):
            raise ValueError("an exit order is still live - cancel it first")
        real = self._real_book(p)
        if real:
            if p.status == "closing" or p.id in self._stop_replace_pending:
                raise ValueError("An exit or stop replacement is in progress. Verify it before releasing.")
            if any(owner == p.id for owner in self._retired_stops.values()) or await self._stale_own_stops(p):
                raise ValueError("A previous stop is unresolved. Reconcile the broker orders first.")
            if p.venue_stop_order_id:
                issue = self.engine.orders.account_mismatch(p.portfolio_id)
                if issue:
                    raise ValueError(f"Release blocked. {issue}")
        stop_id, p.venue_stop_order_id = p.venue_stop_order_id, None
        if stop_id:
            if real:
                # A disconnected executor cannot prove that a GTC stop disappeared.
                # A late fill remains owned by this position while the request is pending.
                status = await self._cancel_stop_confirmed(p, stop_id)
                if status not in ("CANCELLED", "EXPIRED") or p.status == "closed":
                    if status == "PENDING" and p.status != "closed":
                        self._retired_stops.pop(stop_id, None)
                        p.venue_stop_order_id = stop_id
                        await self._persist(p)
                    await self._alert(p, "Release deferred. Verify stop cancellation and fills at the broker.",
                                      level="warning", stage="release")
                    raise ValueError(f"Stop status {status}. Position not released.")
            else:
                self._retired_stops[stop_id] = p.id
                with contextlib.suppress(Exception):
                    await self.engine.orders.cancel(stop_id)
        p.status = "released"
        self._breaches = {k: v for k, v in self._breaches.items() if k[0] != p.id}
        self._log(p, "released", reason)
        await self._journal(POSITION_POLICY, p, {"policy": p.policy, "released": True, "reason": reason,
                                                 "cancelledVenueStop": stop_id})
        await self._persist(p)
        return p.to_dict()

    async def set_policy(self, pid: str, policy: dict) -> dict | None:
        p = self._pos.get(pid)
        if p is None:
            return None
        old_adapter, new_adapter = p.policy.get("adapter"), policy.get("adapter")
        if old_adapter or new_adapter:
            if old_adapter != new_adapter or new_adapter != p.technique:
                raise ValueError("cannot switch a held position's policy adapter through generic policy replacement")
            adapter = self._policy_adapter(p)
            if adapter is None:
                raise ValueError("position policy adapter is unavailable")
            adapter_problems = adapter.validate_update(p, policy)
            if adapter_problems:
                raise ValueError("; ".join(adapter_problems))
        problems = validate_policy(policy)
        if problems:
            raise ValueError("; ".join(problems))
        old_tf = p.policy.get("timeframe", DEFAULT_TIMEFRAME)
        p.policy = dict(policy)
        new_stop = stop_price(p.policy, PolicyState())
        if new_stop is not None:
            short = p.direction == "short"
            if p.state.stop is None or (new_stop > p.state.stop if not short else new_stop < p.state.stop):
                p.state.stop = new_stop            # a policy change may only TIGHTEN the live stop
        self._log(p, "policy_changed", f"policy updated (tf {old_tf} -> {p.policy.get('timeframe', old_tf)})")
        await self._journal(POSITION_POLICY, p, {"policy": p.policy})
        await self._ensure_venue_stop(p)
        await self._persist(p)
        return p.to_dict()

    async def set_extras(self, pid: str, patch: dict, *, strict: bool = False) -> dict | None:
        """Technique-owned facts on a position (tips geometry rev 2: the
        pre-entry riskPlan, a post-fill exception's state machine). Persisted
        in config.extras; the policy evaluator never reads them. `strict=True`
        (a write that must be DURABLE before money moves — the trim attempt
        record) raises on a database failure and leaves the in-memory extras
        as they were; the default keeps the legacy best-effort persist."""
        p = self._pos.get(pid)
        if p is None:
            return None
        before = dict(p.extras or {})
        p.extras = {**before, **(patch or {})}
        if strict:
            try:
                await self._persist_candidate(p, policy=dict(p.policy), stop=p.state.stop)
            except Exception:
                p.extras = before
                raise
            return p.to_dict()
        await self._persist(p)
        return p.to_dict()

    async def _persist_candidate(self, p: Managed, *, policy: dict, stop: float | None) -> None:
        """STRICT durability for a candidate protection change (C95-03): writes
        the row with the candidate policy/stop WITHOUT touching the in-memory
        position, and RAISES on any failure — the legacy `_persist` swallows
        errors for non-adapter positions, which an exposure-increasing change
        can never rely on."""
        from dataclasses import replace as _replace
        async with self.engine.sf() as session:
            row = await session.get(ManagedPositionRow, p.id)
            cfg = {"direction": p.direction, "policy": dict(policy), "entry": p.entry, "risk": p.risk,
                   "overnight": p.overnight, "overnightAck": p.overnight_ack, "runId": p.run_id,
                   "entryMark": p.entry_mark, "entryIv": p.entry_iv, "extras": dict(p.extras or {})}
            st = {"policyState": _replace(p.state, stop=stop).to_dict(), "realizedPnl": round(p.realized_pnl, 2),
                  "exits": p.exits[-100:], "events": p.events[-200:], "sessionsSeen": p.sessions_seen,
                  "openedMs": p.opened_ms, "closedMs": p.closed_ms, "lastTfBarTs": p.last_tf_bar_ts,
                  "closeReason": p.close_reason,
                  "venueStopOrderId": p.venue_stop_order_id, "venueStopAt": p.venue_stop_at,
                  "attention": p.attention, "haltEntries": p.halt_entries}
            if row is None:
                row = ManagedPositionRow(id=p.id, technique=p.technique, symbol=p.symbol,
                                         portfolio_id=p.portfolio_id, status=p.status, tags=list(p.tags),
                                         config=cfg, legs=[l.to_dict() for l in p.legs], state=st)
                session.add(row)
            else:
                row.status = p.status
                row.config = cfg
                row.legs = [l.to_dict() for l in p.legs]
                row.state = st
                row.tags = list(p.tags)
                row.updated_at = dt.datetime.now(dt.timezone.utc)
            await session.commit()

    async def widen_stop(self, pid: str, new_stop: float, *, reason: str,
                         max_qty: float | None = None, unit_loss: float | None = None,
                         budget: float | None = None) -> dict | None:
        """The ONE way a live stop gets WIDER (set_policy only tightens). A
        shared method that INCREASES exposure trusts no caller and no
        error-swallowing helper (G91-05 / C95-03): under the position guard it
        re-reads the actual remaining quantity and the position state, refuses
        when the position is not open, when a protective exit is still in
        flight (a retained stop may be filling), when the remaining quantity
        exceeds `max_qty`, or when `qty x unit_loss` would exceed `budget`;
        then makes the candidate DURABLE first (strict persist + strict
        journal, both raise) while the in-memory stop stays tight, and only
        then exposes the wider stop. A durable write that fails leaves the
        tight stop in force; an UNCERTAIN outcome (the row may hold the wider
        stop while memory holds the tight one) is recorded explicitly in
        `extras.widenUncertain` and reconciled at restore — never assumed.
        Refused on adapter positions and when the stop is not actually wider."""
        from .serialization import position_guard
        async with position_guard(self, pid):
            p = self._pos.get(pid)
            if p is None:
                return None
            if p.policy.get("adapter"):
                raise ValueError("adapter positions cannot widen their stop through the generic path")
            if p.status not in ("open", "attention"):
                raise ValueError(f"position is {p.status} — nothing to widen")
            remaining = float(sum(abs(l.qty) for l in p.open_legs))
            if remaining <= 1e-9:
                raise ValueError("no remaining quantity")
            inflight = [x for x in p.exits if x.get("orderId") and x.get("kind") in ("stop", "premium_stop", "quote_stop", "venue_stop", "bleed")
                        and x.get("status") not in self._EXIT_DEAD + ("FILLED",)]
            if inflight:
                raise ValueError("a protective exit is in flight — the stop cannot be widened while it may fill")
            if max_qty is not None and remaining > float(max_qty) + 1e-9:
                raise ValueError(f"remaining quantity {remaining:g} exceeds the admissible {float(max_qty):g}")
            if unit_loss is not None and budget is not None and remaining * float(unit_loss) > float(budget) + 0.01:   # a cent of rounding slack, never more
                raise ValueError(f"{remaining:g} x {float(unit_loss):.4g} at the wider stop exceeds the "
                                 f"${float(budget):,.0f} budget")
            short = p.direction == "short"
            cur = p.state.stop
            if cur is not None and not (float(new_stop) < cur if not short else float(new_stop) > cur):
                raise ValueError(f"{new_stop} is not wider than the live stop {cur}")
            candidate = {**p.policy, "stop": {"kind": "fixed", "price": float(new_stop)}}
            payload = {"positionId": p.id, "technique": p.technique, "symbol": p.symbol,
                       "portfolioId": p.portfolio_id, "status": p.status, "policy": candidate,
                       "widened": {"from": cur, "to": float(new_stop), "reason": reason, "remaining": remaining}}
            # (1) durable candidate — the in-memory stop is still the tight one
            try:
                await self._persist_candidate(p, policy=candidate, stop=float(new_stop))
            except Exception as exc:
                # the row's state is UNKNOWN (the commit may or may not have landed):
                # say so explicitly, keep the tight stop, and try to write it back
                p.extras = {**(p.extras or {}), "widenUncertain": {"tightStop": cur, "attempted": float(new_stop),
                                                                  "error": str(exc)[:160],
                                                                  "at": dt.datetime.now(dt.timezone.utc).isoformat()}}
                self._log(p, "stop_widen_failed", f"durable write failed — tight stop {cur} retained: {exc}")
                with contextlib.suppress(Exception):
                    await self._persist_candidate(p, policy=dict(p.policy), stop=cur)
                raise
            # (2) durable journal — still nothing exposed
            try:
                await self.engine.journal.append(POSITION_POLICY, payload, aggregate_type="managed_position",
                                                 aggregate_id=p.id, portfolio_id=p.portfolio_id)
            except Exception as exc:
                self._log(p, "stop_widen_failed", f"journal failed — tight stop {cur} retained: {exc}")
                try:
                    await self._persist_candidate(p, policy=dict(p.policy), stop=cur)   # roll the row back
                except Exception as exc2:
                    p.extras = {**(p.extras or {}), "widenUncertain": {"tightStop": cur, "attempted": float(new_stop),
                                                                      "error": f"rollback failed: {exc2}"[:160],
                                                                      "at": dt.datetime.now(dt.timezone.utc).isoformat()}}
                raise
            # (3) expose
            p.policy = candidate
            p.state.stop = float(new_stop)
            p.extras = {k: v for k, v in (p.extras or {}).items() if k != "widenUncertain"}
            self._log(p, "stop_widened", f"stop widened {cur} -> {float(new_stop):g}: {reason}")
            with contextlib.suppress(Exception):
                self.engine.bus.publish(topics.TECHNIQUE, {"kind": "position", "event": POSITION_POLICY, "position": p.to_dict()})
            await self._ensure_venue_stop(p)
            await self._persist(p)
            return p.to_dict()

    # ---------------------------------------------------------------- order updates
    @serialized_adapter
    async def _resend_close_after_cancel(self, p: Managed, stop_id: str) -> None:
        """2026-12-04 (ANT, Wealthsimple): a full close fired while the resting venue stop's cancel was still
        unconfirmed - the close counted that stop as "already working" and sent 0 of 22; when the cancel confirmed a
        moment later nothing re-sent the sell and the shares stayed held (closed by hand 38 s later). When a retired
        stop dies UNFILLED under a position that is closing, the close is sent again for whatever no live exit
        covers - the clamp in _close_leg still bounds it by the venue's working sells, so it can never oversell."""
        if not p.open_legs or any(v == p.id for v in self._retired_stops.values()):
            return                              # flat already, or another retired stop is still being cancelled
        uncovered = any(abs(l.qty) - self._inflight_exit_qty(p, l.symbol) > 1e-9 for l in p.open_legs)
        if not uncovered:
            return
        last = next((x for x in reversed(p.exits) if x.get("kind")), None)
        kind = str((last or {}).get("kind") or "close")
        self._log(p, "close_resend", f"stop {stop_id[:8]} cancel confirmed - re-sending the close for the uncovered qty")
        await self.close(p.id, fraction=1.0, reason="re-sent after the venue stop's cancel confirmed",
                         kind=kind if kind in ("stop", "trim", "close", "time", "event", "flatten") else "close",
                         force_market=True)

    async def on_order_update(self, o: dict) -> None:
        idx = getattr(self, "_order_index", {})
        pid = idx.get(o.get("id"))
        if not pid:
            return
        p = self._pos.get(pid)
        if p is None:
            return
        status = o.get("status")
        rec = next((x for x in p.exits if x.get("orderId") == o["id"]), None)
        was_retired = o["id"] in self._retired_stops and o["id"] != p.venue_stop_order_id
        if was_retired:
            # V1.6 (2026-10-05): a venue stop we asked to cancel. A FILL still belongs to this position (it triggered
            # while the cancel was in flight - before this, that fill was dropped and the record kept the shares);
            # once it is terminal, a replacement that waited for the confirmation is placed now.
            if status in ("FILLED", "PARTIALLY_FILLED"):
                rec = rec or {"kind": "venue_stop", "leg": o.get("symbol"), "qty": float(o.get("filledQty") or 0),
                              "orderId": o["id"], "status": status, "filledQty": 0.0, "price": None,
                              "ts": self.now_ms(), "reason": "venue-side GTC stop (filled while being replaced)"}
                if rec not in p.exits:
                    p.exits.append(rec)
            if status in ("FILLED", "REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
                self._retired_stops.pop(o["id"], None)
                if p.id in self._stop_replace_pending and not any(
                        v == p.id for v in self._retired_stops.values()):
                    self._stop_replace_pending.discard(p.id)
                    if status != "FILLED" and rec is None:
                        await self._ensure_venue_stop(p)
                        await self._persist(p)
                if status != "FILLED" and rec is None and p.status == "closing":
                    await self._resend_close_after_cancel(p, o["id"])
            if rec is None:
                return
        if o["id"] == p.venue_stop_order_id and status in ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
            # review (2026-10-04): the resting venue stop died without us cancelling it (our own cancels clear the
            # id first) - the position would sit unprotected overnight. Alert, then re-place it (at most once a
            # minute so a venue that keeps refusing cannot loop).
            p.venue_stop_order_id = None
            p.venue_stop_at = None
            p.venue_stop_qty = None
            why = o.get("rejectReason") or status
            if status == "REJECTED_RISK" and "no lot to sell" in str(why):
                # 2026-11-03 (DX, ZS): a SHADOW book's lot ledger is authoritative and holds none of this
                # symbol - another (untracked, doubled) stop already sold it. Re-placing would be refused every
                # minute forever; the leg is stale bookkeeping, so close the record like the exit path does
                sym = str(o.get("symbol") or "").upper()
                for leg in p.open_legs:
                    if leg.sec_type == "STK" and leg.symbol.upper() == sym and leg.qty > 0:
                        leg.qty = 0.0
                        p.venue_flat_legs = getattr(p, "venue_flat_legs", 0) + 1
                if not p.open_legs and p.status != "closed":
                    msg = f"closed on a stale record: the book holds no {sym} for the venue stop to protect ({why})"
                    if msg not in p.attention:
                        p.attention.append(msg)
                    await self._alert(p, msg, level="warning", stage="venue_flat")
                    await self._mark_closed(p, reason="venue already flat — the book holds no lot for the stop")
                    return
            await self._alert(p, f"venue stop {status.lower()} at the broker ({why}) - re-placing it",
                              level="warning", stage="venue_stop")
            last = getattr(self, "_venue_stop_replaced", {}).get(p.id, 0.0)
            if self._now() - last >= 60.0:
                self._venue_stop_replaced = {**getattr(self, "_venue_stop_replaced", {}), p.id: self._now()}
                await self._ensure_venue_stop(p)
            await self._persist(p)
            return
        if o["id"] == p.venue_stop_order_id and status in ("FILLED", "PARTIALLY_FILLED"):
            rec = rec or {"kind": "venue_stop", "leg": o.get("symbol"), "qty": float(o.get("filledQty") or 0),
                          "orderId": o["id"], "status": status, "filledQty": 0.0, "price": None,
                          "ts": self.now_ms(), "reason": "venue-side GTC stop"}
            if rec not in p.exits:
                p.exits.append(rec)
        if rec is None:
            return
        if status in ("FILLED", "PARTIALLY_FILLED"):
            fq = float(o.get("filledQty") or 0)
            prev = float(rec.get("filledQty") or 0)
            if fq > prev:
                rec["filledQty"] = fq
                rec["price"] = o.get("avgFillPrice")
                rec["filledTs"] = self.now_ms()               # the fill's arrival, never the intent's time
                sym = (o.get("symbol") or rec.get("leg") or "").upper()
                remaining = fq - prev
                px = float(rec.get("price") or 0)
                # Reduce TOWARD FLAT across every open leg of that symbol and
                # never past zero. A scaled-in position holds several
                # same-symbol legs; the old first-match lookup applied the
                # second leg's fill to the first (already flat) leg and flipped
                # it back open, so the stop re-fired on every tick — APLD
                # 2026-09-14: 3,282 stop exits, a shadow book 37,625 shares
                # short before the pre-open tick caught it.
                for leg in [l for l in p.legs if l.symbol.upper() == sym and abs(l.qty) > 1e-9]:
                    take = min(abs(leg.qty), remaining)
                    if take <= 1e-9:
                        break
                    if leg.avg_fill is not None and px:
                        per_unit = (px - float(leg.avg_fill)) if leg.qty > 0 else (float(leg.avg_fill) - px)
                        p.realized_pnl += per_unit * take * leg.multiplier
                    leg.qty += (-take if leg.qty > 0 else take)
                    if abs(leg.qty) < 1e-9:
                        leg.qty = 0.0
                    remaining -= take
                if remaining > 1e-9:
                    msg = (f"exit fill exceeded the open legs by {remaining:g} {sym} — "
                           "the venue book must be reconciled before this position is trusted")
                    if msg not in p.attention:
                        p.attention.append(msg)
                        await self._alert(p, msg, stage="exit_overfill")
                rec["status"] = status
                if status == "FILLED" and fq < float(rec.get("qty") or 0):
                    # venue normalized the request (2.5 -> 2): persist the real
                    # size so the record never claims a phantom remainder (1C)
                    rec["requestedQty"] = rec.get("qty")
                    rec["qty"] = fq
                self._exit_retries.pop((p.id, "exit"), None)      # a fill resets the watchdog
                self._log(p, "exit_fill", f"{rec['kind']} {rec.get('leg')}: {fq:g} @ {rec.get('price')}")
                adapter = self._policy_adapter(p)
                if adapter is not None:
                    try:
                        await adapter.after_fill(self, p)
                    except Exception as exc:
                        p.halt_entries = True
                        self._entry_halted.add(p.symbol.upper())
                        message = f"policy fill update failed: {exc}"
                        if message not in p.attention:
                            p.attention.append(message)
                            await self._alert(p, message, stage="policy_adapter")
                if not p.open_legs and p.status != "closed":
                    await self._mark_closed(p, reason=rec.get("reason") or rec["kind"])
                elif was_retired or (rec.get("kind") != "venue_stop" and o["id"] != p.venue_stop_order_id):
                    # a partial exit (trim) changed the held quantity: the resting venue
                    # stop must cover exactly what remains, never the pre-trim size
                    await self._ensure_venue_stop(p)
                await self._persist(p)
        elif status in ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
            rec["status"] = status
            rec["error"] = o.get("rejectReason")
            if status in ("REJECTED", "REJECTED_RISK"):
                await self._alert(p, f"exit {rec['kind']} {rec.get('leg')} {status} — {rec.get('error')}",
                                  stage="exit_failed")
            await self._persist(p)

    async def _mark_closed(self, p: Managed, *, reason: str) -> None:
        p.status = "closed"
        # confirmation/evidence state dies with the position (Codex 2026-09-13)
        self._premium_confirm.pop(p.id, None)
        self._mark_obs_ts.pop(p.id, None)
        self._mark_evidence.pop(p.id, None)
        p.closed_ms = self.now_ms()
        p.close_reason = reason        # persisted: the session brake reads it
        if p.venue_stop_order_id:
            _old_stop, p.venue_stop_order_id = p.venue_stop_order_id, None
            with contextlib.suppress(Exception):
                await self.engine.orders.cancel(_old_stop)
        await self._journal(POSITION_CLOSED, p, {"realizedPnl": round(p.realized_pnl, 2), "reason": reason,
                                                 "sessionsHeld": p.sessions_held()})
        self._log(p, "closed", f"{reason} — realized {p.realized_pnl:+.2f}")
        # CAP187-01 (2026-09-16): persist the closed state BEFORE the position leaves memory.
        # Between the pop and the write nothing could observe the close (neither the in-memory
        # book nor the durable record held it) - a capture in that interval missed the exit.
        # Now a reader sees the closed position in memory until the durable row carries it.
        try:
            await self._persist(p)
        finally:
            self._pos.pop(p.id, None)

    # ---------------------------------------------------------------- bar loop
    async def _orders_loop(self) -> None:
        async with self.engine.bus.subscription(topics.ORDERS) as q:
            while True:
                msg = await q.get()
                try:
                    if msg.get("id") in getattr(self, "_order_index", {}):
                        await self.on_order_update(msg)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("position order handling failed")

    async def _bar_loop(self) -> None:
        async with self.engine.bus.subscription(topics.BARS) as q:
            while True:
                msg = await q.get()
                try:
                    if msg.get("tf") != "1m":
                        continue
                    bar = msg.get("bar")
                    symbol = msg.get("symbol")
                    from ..delivery_health import handling
                    # KFIN-03: the position manager records handler start AND its end (ok / failed /
                    # cancelled) in the telemetry's `finally`, like every other bar consumer
                    with handling(self.engine, 'position_manager', msg, queue=q):
                        for p in [x for x in self._pos.values() if x.symbol == symbol and x.status in ("open", "closing", "attention")]:
                            await self.on_minute_bar(p, bar)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("position bar handling failed")

    @serialized_adapter
    async def on_minute_bar(self, p: Managed, bar: Bar) -> None:
        """Advance the session ledger on every RTH 1m bar; DECIDE only when a bar
        of the policy's timeframe has closed."""
        adapter = self._policy_adapter(p)
        if p.policy.get("adapter") and adapter is None:
            message = "Policy adapter unavailable or ownership mismatch; only protective exits remain active."
            if message not in p.attention:
                p.attention.append(message)
                p.halt_entries = True
                await self._alert(p, message, stage="policy_adapter")
            # A missing optional extension must never remove basic protection.
            from ..marketstructure.aggregate import bar_session
            if bar.symbol == p.symbol and bar.tf == "1m" and bar_session(bar.ts) == "rth" \
                    and bar.ts + 60_000 > p.opened_ms \
                    and 0 <= self.now_ms()-(bar.ts + 60_000) <= 120_000:
                stop = stop_price(p.policy, p.state)
                breached = stop is not None and (bar.close >= stop if p.direction == "short" else bar.close <= stop)
                dte = p.dte_min(dt.datetime.fromtimestamp(self.now_ms()/1000, ET).date())
                if breached or (dte is not None and dte <= self.min_dte_floor()):
                    await self.close(p.id, fraction=1, kind="stop" if breached else "dte", force_market=True,
                                     reason="Protective exit while policy adapter is unavailable")
            return
        if adapter is not None:
            try:
                await adapter.on_minute_bar(self, p, bar)
            except Exception as exc:
                p.halt_entries = True
                message = f"policy bar update failed: {exc}"
                if message not in p.attention:
                    p.attention.append(message)
                    await self._alert(p, message, stage="policy_adapter")
            return
        w = session_window(bar.ts)
        if w == "extended":
            return                                       # R6.5 stays runner-core here too
        day = session_date(bar.ts)
        if day not in p.sessions_seen:
            p.sessions_seen.append(day)
        pol = effective_policy(p.policy, p.state)
        if pol.get("gap_exit") and await self._gap_exit(p, bar, day, pol):
            return
        tf = str(pol.get("timeframe", DEFAULT_TIMEFRAME))
        step = TF_MINUTES.get(tf, 5)
        if tf == "1d":
            # the daily decision runs on the last RTH bar of the session
            closes_tf = (bar.ts // 60_000) % 390 == 0 or session_window(bar.ts + 60_000) == "extended"
        else:
            closes_tf = ((bar.ts // 60_000) + 1) % step == 0
        if not closes_tf:
            return
        tf_bars = self.engine.bars.bars(p.symbol, tf="5m" if tf == "1d" else tf, limit=(80 if tf == "1d" else 40),
                                        include_forming=False) \
            if hasattr(self.engine, "bars") else []
        if tf == "1d":
            # 2026-10-05 (generic): the DAILY decision is judged on the session's own bar - open of its first 5m bar,
            # the session's high/low, the closing minute's close - not on the last 5m bar alone (a daily ladder rung
            # touched at 11:00 was invisible to a 15:55 5m bar)
            today = [b for b in tf_bars if session_date(b.ts) == day
                     and not (p.opened_ms and session_date(p.opened_ms) == day and b.ts + 300_000 <= p.opened_ms)]
            if today:
                tfbar = Bar(symbol=p.symbol, tf="1d", ts=today[0].ts, open=today[0].open,
                            high=max([b.high for b in today] + [bar.high]), low=min([b.low for b in today] + [bar.low]),
                            close=bar.close, volume=sum(int(b.volume or 0) for b in today))
                tf_bars = [*(await self._daily_bars(p.symbol, day)), tfbar]
            else:
                tfbar = tf_bars[-1] if tf_bars else bar
        else:
            tfbar = tf_bars[-1] if tf_bars else bar
        if p.last_tf_bar_ts is not None and tfbar.ts <= p.last_tf_bar_ts:
            tfbar = bar                                  # fall back to the raw bar (tests feed those directly)
        entered_today = bool(p.opened_ms) and session_date(p.opened_ms) == day
        if entered_today and tf != "1d" and tfbar.ts + step * 60_000 <= p.opened_ms:
            # 2026-11-19: after a restart the newest COMPLETED tf bar was the ANT opening spike from BEFORE the
            # position existed (high 113 vs entry 99.77) - "TP1 reached" sold 20 shares at market at 98.56. A bar
            # that closed before the entry says nothing about this position: judge the raw bar instead.
            tfbar = bar
        if entered_today and bar.ts + 60_000 <= p.opened_ms:
            return                                       # a minute that closed before the entry
        p.last_tf_bar_ts = max(p.last_tf_bar_ts or 0, tfbar.ts)
        # a re-delivered closing minute (the ~5s exchange-corrected bar, or any
        # duplicate on the bus) must not re-run the policy: the first decision's
        # exit order can still be unfilled, and a second full-size exit turns a
        # long into a naked short (AAPL +4 → -4, 2026-08-31)
        if self._last_decide.get(p.id, -1) >= bar.ts:
            return
        self._last_decide[p.id] = bar.ts
        await self._decide(p, tfbar, tf_bars or [bar])

    async def _daily_bars(self, symbol: str, day: str | None = None) -> list[Bar]:
        """Completed DAILY bars before `day` (ET session date; default today) for the MA / daily-timeframe rules,
        cached per (symbol, day). [] when unknown - the synthetic sim feed never fetches history. Generic
        (2026-10-05): a rule that needs daily history and gets [] treats it as unknown, never as a pass."""
        day = day or session_date(self.now_ms())
        cache: dict = self.__dict__.setdefault("_daily_cache", {})
        key = (symbol, day)
        hit = cache.get(key)
        if hit is not None and (hit[1] or self._now() - hit[0] < 600):
            return hit[1]                                 # an EMPTY answer is retried after 10 minutes
        out: list[Bar] = []
        if type(getattr(self.engine, "feed", None)).__name__ != "SimQuoteFeed":
            with contextlib.suppress(Exception):
                from ..marketstructure.history import fetch_window
                now = self.now_ms()
                got = await fetch_window(symbol, "1d", now - 60 * 86_400_000, now)
                out = [b for b in (got or []) if session_date(b.ts) < day]
        if len(cache) > 500:
            cache.clear()
        cache[key] = (self._now(), out)
        return out

    async def _gap_exit(self, p: Managed, bar: Bar, day: str, pol: dict) -> bool:
        """`gap_exit` (generic, 2026-10-05): a position held into a session whose FIRST regular-session minute opens
        beyond the stop exits at once - the crash brake for a close-judged stop whose resting venue stop sits beyond
        it (`venue_stop_beyond_r`). Exit-only, reduce-only, once per position and session."""
        t = dt.datetime.fromtimestamp(bar.ts / 1000, ET)
        if (t.hour, t.minute) != (9, 30) or len(p.sessions_seen) < 2 or bar.ts < p.opened_ms:
            return False
        seen: set = self.__dict__.setdefault("_gap_checked", set())
        if (p.id, day) in seen:
            return False
        seen.add((p.id, day))
        stop = stop_price(pol, p.state)
        if stop is None:
            return False
        short = p.direction == "short"
        through = (bar.open >= stop) if short else (bar.open <= stop)
        if not through or any(x.get("status") not in self._EXIT_DEAD + ("FILLED",) for x in p.exits if x.get("orderId")):
            return False
        self._log(p, "gap_stop", f"session opened at {bar.open:g} through the stop {stop:.4f}")
        await self.close(p.id, fraction=1.0, kind="stop", force_market=True,
                         reason=f"gap: the session opened at {bar.open:g}, through the stop {stop:.4f}")
        return True

    async def _decide(self, p: Managed, bar: Bar, bars: list[Bar]) -> None:
        days_to_event = None
        event_due = None
        fb = p.policy.get("flatten_before") or {}
        if fb and getattr(self.engine, "calendar", None) is not None:
            with contextlib.suppress(Exception):
                if fb.get("event") == "earnings" and fb.get("timing") == "session":
                    from .policies import earnings_exit_due
                    from ..research.market_events import next_earnings as _next_earn
                    nxt = await _next_earn(self.engine, p.symbol)
                    if nxt:
                        event_due = earnings_exit_due(
                            dt.datetime.fromtimestamp(self.now_ms() / 1000, ET), nxt[0], nxt[1],
                            at=str(fb.get("at") or "15:45"))
                elif fb.get("event") == "earnings":
                    days_to_event = await self.engine.calendar.days_to_earnings(p.symbol)
                elif fb.get("event") == "ex_dividend":
                    days_to_event = await self.engine.calendar.days_to_ex_dividend(p.symbol)
        view = PositionView(
            direction=p.direction, entry=p.entry, risk=p.risk, bar=bar, bars=bars,
            net_mark=self._fresh_net_mark(p), entry_mark=p.entry_mark,
            dte_min=p.dte_min(dt.datetime.fromtimestamp(self.now_ms() / 1000, ET).date()),
            sessions_held=p.sessions_held(), days_to_event=days_to_event, event_due=event_due,
            min_dte_floor=self.min_dte_floor(),
        )
        pol = effective_policy(p.policy, p.state)
        if p.policy.get("promote") or pol.get("time_stop_unless_above_ma"):
            with contextlib.suppress(Exception):
                view.daily_bars = await self._daily_bars(p.symbol)
        decisions, moves = evaluate(p.policy, p.state, view)
        # ONE confirmation state across bar and tick paths (Codex 2026-09-13
        # P1: an underlying candle close is not a second OPTION observation —
        # the bar path fired on the very flash quote the tick path was
        # holding). Underlying stops, expiry/DTE and every non-premium
        # decision pass through untouched.
        had_premium_stop = any(_d.kind == "premium_stop" for _d in decisions)
        kept = []
        for _d in decisions:
            if _d.kind == "premium_stop":
                _d = self._confirm_premium_stop(p, _d, self.now_ms())
                if _d is None:
                    continue
            kept.append(_d)
        decisions = kept
        if view.net_mark is not None and not had_premium_stop:
            # HEALTHY fresh evidence on the bar path resets a pending tick
            # sighting too (Codex 2026-09-13 P1: recovery reset lived only in
            # the tick path — a healthy bar between two isolated bad ticks
            # did not invalidate the pair). A mark-less bar (degraded data)
            # never resets. DECIDED: a quantity-only partial fill of our own
            # position does NOT invalidate a sighting — the evidence is the
            # contract's premium, unchanged by our size.
            self._premium_confirm.pop(p.id, None)
        old_stop = p.state.stop
        was_promoted = p.state.promoted
        p.state = apply_moves(p.state, view, decisions, moves, p.policy)
        if p.state.promoted and not was_promoted:
            from .policies import promotion_due as _pdue
            why = _pdue(p.policy, replace(p.state, promoted=False), view) or "promoted"
            self._log(p, "promoted", why)
            await self._journal(POSITION_POLICY, p, {"promotion": why,
                                                     "label": (p.policy.get("promote") or {}).get("label"),
                                                     "overlay": (p.policy.get("promote") or {}).get("overlay")})
        if p.state.stop != old_stop and p.state.stop is not None:
            self._log(p, "stop_moved", f"stop -> {p.state.stop:.4f}")
            await self._ensure_venue_stop(p)
        for d in decisions:
            reason = d.reason
            evidence = None
            if "premium" in d.kind:
                # a premium exit names its evidence (Codex 1B): which quote,
                # from where, how old — never a bare number of unknown origin
                reason = f"{d.reason} [mark: {self._mark_evidence.get(p.id, '?')}]"
            if d.kind == "premium_stop":
                evidence = self._premium_confirmation_record(p)
            self._log(p, d.kind, reason)
            await self.close(p.id, fraction=d.fraction, reason=reason, kind=d.kind,
                             force_market=d.kind in ("stop", "premium_stop"), evidence=evidence)
        if not decisions:
            await self._persist(p)

    # ---------------------------------------------------------------- roll-up
    async def _maybe_rollup(self, p: Managed) -> bool:
        """McMillan/Bhansali (research 2026-09-04): a deep-ITM winner — delta at
        or past `rollup.delta` (0.75), or extrinsic ≤ 10% of the premium — is
        mostly intrinsic: the convexity we paid for is spent. If a strike near
        `rollup.target_delta` (0.35) exists whose ask leaves a net CREDIT ≥ the
        original debit, sell the winner and buy it: more cash is banked than the
        trade ever cost (it can no longer lose), and the upside stays on. Max
        `rollup.max` rolls per position; both legs must quote real-time and
        tight. Returns True when a roll executed (the caller re-loops)."""
        cfg = p.policy.get("rollup") or {}
        if not cfg.get("enabled"):
            return False
        if p.status != "open" or p.state.rolls_done >= int(cfg.get("max", 2)):
            return False
        legs = [l for l in p.open_legs if l.sec_type == "OPT"]
        if len(legs) != 1 or len(p.open_legs) != 1 or legs[0].qty <= 0:
            return False                              # single-leg LONG options only
        if any(x.get("orderId") and x.get("status") not in self._EXIT_DEAD + ("FILLED",)
               for x in p.exits):
            return False                              # never roll around an in-flight exit
        leg = legs[0]
        opts = getattr(self.engine, "options", None)
        q = self.engine.quotes.get(leg.symbol)
        uq = self.engine.quotes.get(p.symbol)
        if opts is None or q is None or uq is None or getattr(q, "delayed", False) \
                or not (q.bid and q.bid > 0) or not (uq.last and uq.last > 0):
            return False
        o = occ_mod.parse(leg.symbol)
        if o is None:
            return False
        snap = opts.snapshot_cached(leg.symbol) or {}
        delta = ((snap.get("greeks") or {}).get("delta"))
        try:
            delta = abs(float(delta)) if delta is not None else None
        except (TypeError, ValueError):
            delta = None
        intrinsic = max(0.0, float(uq.last) - o.strike) if o.right == "C" \
            else max(0.0, o.strike - float(uq.last))
        extrinsic = max(0.0, float(q.bid) - intrinsic)
        deep = (delta is not None and delta >= float(cfg.get("delta", 0.75))) or \
               (intrinsic > 0 and extrinsic <= 0.10 * float(q.bid))
        if not deep:
            return False
        cand = await self._rollup_candidate(p, leg, o, cfg)
        if cand is None:
            return False
        new_sym, new_ask = cand
        credit = float(q.bid) - new_ask
        if not p.entry_mark or credit < p.entry_mark:
            return False                              # McMillan's test: credit must beat the original debit
        max_spread = float(cfg.get("max_spread_pct", 10.0))
        if q.ask and q.bid and (q.ask - q.bid) / max((q.ask + q.bid) / 2, 0.01) * 100 > max_spread:
            return False
        return await self._execute_rollup(p, leg, new_sym, new_ask, credit)

    async def _rollup_candidate(self, p: Managed, leg: Leg, o, cfg: dict) -> tuple[str, float] | None:
        """The strike nearest `target_delta` on the SAME expiry, out-of-the-money
        side (calls roll UP, puts roll DOWN), with a tight real-time quote."""
        opts = self.engine.options
        try:
            rows = await opts.provider().all_rows(o.underlying)
        except Exception:
            return None
        want = float(cfg.get("target_delta", 0.35))
        max_spread = float(cfg.get("max_spread_pct", 10.0))
        best: tuple[float, str] | None = None
        for r in rows:
            if r.get("expiry") != o.expiry.isoformat() or r.get("option_type") != o.option_type:
                continue
            strike = float(r.get("strike") or 0)
            if (o.right == "C" and strike <= o.strike) or (o.right == "P" and strike >= o.strike):
                continue
            d = (r.get("greeks") or {}).get("delta")
            try:
                d = abs(float(d)) if d is not None else None
            except (TypeError, ValueError):
                d = None
            if d is None or d < 0.15 or d > 0.55:
                continue
            score = abs(d - want)
            if best is None or score < best[0]:
                best = (score, r["symbol"])
        if best is None:
            return None
        sym = best[1]
        # price the candidate on the REAL-TIME quote, never the chain row
        with contextlib.suppress(Exception):
            await opts.track(sym)
        nq = self.engine.quotes.get(sym)
        if nq is None or getattr(nq, "delayed", False) or not (nq.ask and nq.ask > 0):
            return None
        if nq.bid and (nq.ask - nq.bid) / max((nq.ask + nq.bid) / 2, 0.01) * 100 > max_spread:
            return None
        return sym, float(nq.ask)

    async def _execute_rollup(self, p: Managed, leg: Leg, new_sym: str, new_ask: float,
                              credit: float) -> bool:
        """SELL the winner (reduce-only), then BUY the new strike. If the buy
        fails we are flat with more cash banked than the trade cost — the
        position closes as a winner, never limbo."""
        from ..orders import OrderIntent
        qty = abs(leg.qty)
        eng = self.engine
        q = eng.quotes.get(leg.symbol)
        self._log(p, "rollup", f"rolling {leg.symbol} -> {new_sym}: bid {q.bid:.2f} - ask {new_ask:.2f} "
                               f"= credit {credit:.2f}/contract ≥ debit {p.entry_mark:.2f} — the trade "
                               f"can no longer lose")
        sell = await eng.orders.place(reduce_only_exit_intent(
            portfolio_id=p.portfolio_id, symbol=leg.symbol, sec_type="OPT", qty=qty,
            bid=float(q.bid), technique_id=p.technique))
        ok, fill = await self._await_terminal(sell)
        if not ok:
            self._log(p, "rollup_abort", f"sell leg {sell.get('status')} — roll abandoned, position unchanged")
            with contextlib.suppress(Exception):
                await eng.orders.cancel(sell.get("id"))
            return False
        p.realized_pnl += (fill - (leg.avg_fill or fill)) * qty * leg.multiplier
        buy = await eng.orders.place(OrderIntent(
            portfolio_id=p.portfolio_id, symbol=new_sym, sec_type="OPT", side="BUY",
            qty=qty, order_type="LMT", limit_price=round(new_ask, 2), tif="DAY",
            source="rollup", technique_id=p.technique))
        ok2, fill2 = await self._await_terminal(buy)
        if not ok2:
            leg.qty = 0.0
            p.status = "closed"
            p.closed_ms = self.now_ms()
            await self._persist(p)
            await self._journal(POSITION_CLOSED, p, {"reason": "roll-up sell filled, replacement buy "
                                                     f"{buy.get('status')} — banked flat as a winner"})
            self._log(p, "rollup_flat", "replacement buy failed — flat, gain banked")
            return True
        old_sym, old_debit = leg.symbol, p.entry_mark
        leg.symbol, leg.avg_fill, leg.entry_order_id, leg.origin = new_sym, fill2, buy.get("id"), "rollup"
        p.entry_mark = fill2
        p.entry_iv = None                       # re-captured from the new contract's snapshot
        p.state = replace(p.state, premium_peak=None, premium_floor=None, premium_floor_gain=None,
                          premium_take_done=False, premium_trims_done=0,
                          rolls_done=p.state.rolls_done + 1)
        with contextlib.suppress(Exception):
            await eng.ensure_symbol(new_sym)
            snap = eng.options.snapshot_cached(new_sym)
            iv = ((snap or {}).get("greeks") or {}).get("mid_iv")
            if iv:
                p.entry_iv = float(iv)
        await self._persist(p)
        await self._journal(POSITION_ROLLED, p, {
            "from": old_sym, "to": new_sym, "qty": qty, "soldAt": fill, "boughtAt": fill2,
            "creditPerContract": round(fill - fill2, 4), "originalDebit": old_debit,
            "rollsDone": p.state.rolls_done})
        self._log(p, "rolled", f"{old_sym} -> {new_sym} @ {fill2:.2f}; credit {fill - fill2:.2f}/contract "
                               f"banked (roll {p.state.rolls_done})")
        return True

    async def _await_terminal(self, order: dict, *, timeout_s: float = 20.0) -> tuple[bool, float]:
        """(filled?, avg fill) — polls the order layer briefly; test fakes fill
        synchronously, the sim within a second or two."""
        oid = str(order.get("id") or "")
        st = order.get("status")
        fill = order.get("avgFillPrice")
        deadline = self._now() + timeout_s
        while st not in ("FILLED",) + self._EXIT_DEAD and self._now() < deadline:
            await asyncio.sleep(0.25)
            got = None
            with contextlib.suppress(Exception):
                lister = getattr(self.engine.orders, "list_orders", None)
                if lister is not None:
                    for o in await lister(open_only=False, limit=50):
                        if o.get("id") == oid:
                            got = o
                            break
            if got is None:
                break
            st, fill = got.get("status"), got.get("avgFillPrice") or fill
        return st == "FILLED" and fill is not None, float(fill or 0)

    def _iv_ratio(self, p: Managed) -> float | None:
        """Contract IV now / IV at entry — marks a vega-driven gain (which
        mean-reverts, so the monetize floors tighten). None when either side
        is unknown; single-leg long options only."""
        entry_iv = p.entry_iv
        if not entry_iv or entry_iv <= 0:
            return None
        opt = [l for l in p.open_legs if l.sec_type == "OPT"]
        if len(opt) != 1:
            return None
        snap = getattr(self.engine, "options", None)
        snap = snap.snapshot_cached(opt[0].symbol) if snap is not None else None
        iv = (snap or {}).get("greeks", {}).get("mid_iv")
        try:
            iv = float(iv) if iv else None
        except (TypeError, ValueError):
            iv = None
        return (iv / entry_iv) if iv and iv > 0 else None

    @staticmethod
    def _take_units(p: Managed, fraction: float) -> int:
        """How many whole contracts a fractional take would actually sell."""
        total = sum(abs(l.qty) for l in p.open_legs)
        return int(total * min(1.0, max(0.0, fraction)))

    # ---------------------------------------------------------------- quote watch + watchdog
    async def _watch_loop(self) -> None:
        await asyncio.sleep(1.0)
        while True:
            try:
                await self._watch_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("position quote watch failed")
            await asyncio.sleep(max(0.05, float(self._setting("execution.quote_exit_seconds", 2.0) or 2.0)))

    async def _watch_once(self) -> None:
        """One pass of the quote watch / failed-exit watchdog over every
        position. EOD-04 (2026-09-14): positions progress INDEPENDENTLY — each
        one runs as its own task (its per-position guard keeps ordering and
        prevents duplicates within the position), a pass waits a bounded time
        for them, and a position whose previous step is still blocked (a held
        guard, a slow venue) is skipped by the next pass instead of blocking
        every other position's protective work behind it."""
        if not self._pos:
            return
        excess = float(self._setting("execution.quote_exit_excess_r", 0.25) or 0.25)
        need = max(1, int(self._setting("execution.quote_exit_polls", 2) or 2))
        stale_ms = int(self._setting("execution.stale_seconds", 180) or 180) * 1000
        now = self.now_ms()
        inflight: dict = self.__dict__.setdefault("_watch_tasks", {})
        for pid_, t in list(inflight.items()):
            if t.done():
                inflight.pop(pid_, None)
                exc = t.exception() if not t.cancelled() else None
                if exc is not None:
                    log.error("position watch step failed for %s: %r", pid_, exc)
        started = []
        for p in list(self._pos.values()):
            if p.status not in ("open", "closing", "attention") or not p.open_legs:
                continue
            if p.id in inflight:
                continue                        # still busy from an earlier pass — never a second step
            t = asyncio.create_task(self._watch_position(p, now=now, excess=excess, need=need, stale_ms=stale_ms))
            inflight[p.id] = t
            started.append(t)
        if started:
            wait_s = float(self._setting("execution.watch_pass_timeout_seconds", 5.0) or 5.0)
            await asyncio.wait(started, timeout=wait_s)
            for t in started:
                if t.done():
                    for pid_, tt in list(inflight.items()):
                        if tt is t:
                            inflight.pop(pid_, None)
                    if not t.cancelled() and t.exception() is not None:
                        log.error("position watch step failed: %r", t.exception())

    def _open_grace(self, p: Managed, now: int, *, mark: float | None = None) -> bool:
        """P3 (2026-09-24 review): an OPTION position's quote-driven stops (premium stop, underlying crash brake)
        wait out the first `techniques.<technique>.open_stop_grace_s` seconds after the 09:30 ET open, when option
        spreads are widest (6 of 6 first-seconds exits lost -$830 over the Tips record) - unless the premium is
        already down past `open_stop_catastrophe_pct`. Technique-scoped (0 = off); venue stops are untouched."""
        if not p.has_options:
            return False
        try:
            g = float(self.engine.settings.get(f"techniques.{p.technique}.open_stop_grace_s", 0) or 0)
            cat = float(self.engine.settings.get(f"techniques.{p.technique}.open_stop_catastrophe_pct", 60) or 60)
        except Exception:
            return False
        if g <= 0 or not in_regular_session(now):
            return False
        t = dt.datetime.fromtimestamp(now / 1000, ET)
        opened = t.replace(hour=9, minute=30, second=0, microsecond=0)
        if (t - opened).total_seconds() >= g:
            return False
        if mark is not None and p.entry_mark and (mark / p.entry_mark - 1.0) * 100.0 <= -cat:
            return False                               # a catastrophe is never waited out
        key = (p.id, t.date().isoformat())
        seen = self.__dict__.setdefault("_grace_logged", set())
        if key not in seen:
            seen.add(key)
            self._log(p, "open_grace", f"opening quotes: option stops wait {g:.0f}s after 09:30 ET "
                                       f"(catastrophe floor -{cat:.0f}%)")
        return True

    async def _watch_position(self, p: Managed, *, now: int, excess: float, need: int, stale_ms: int) -> None:
        """The per-position step of `_watch_once` (adapter watch, failed-exit
        watchdog, expiry-day clock flatten, roll-up, premium watch, the
        underlying crash brake). `return` = this position is done for the pass."""
        adapter = self._policy_adapter(p)
        if adapter is not None and hasattr(adapter, "on_watch"):
            if await adapter.on_watch(self, p):
                return
            if p.status == "closed" or not p.open_legs:
                return
        # missing venue stop heal (2026-10-05, CYRX paper): a share position that should rest a GTC stop at the venue but
        # has none (e.g. the entry's bracket children were still cancelling when the stop was first sized) gets one -
        # at most once a minute per position; _ensure_venue_stop itself decides price, quantity and the oversell guard
        if (p.overnight == "venue_stop" and p.status == "open" and not p.venue_stop_order_id
                and p.id not in self._stop_replace_pending
                and any(l.sec_type == "STK" and l.qty > 0 for l in p.open_legs)):
            _last = self._venue_heal_at.get(p.id, 0.0)
            if self._now() - _last >= 60.0:
                self._venue_heal_at[p.id] = self._now()
                with contextlib.suppress(Exception):
                    await self._ensure_venue_stop(p)
                    if p.venue_stop_order_id:
                        self._log(p, "venue_stop", "missing venue stop re-placed by the watch loop")
                        await self._persist(p)
        # failed-exit watchdog
        last = p.exits[-1] if p.exits else None
        if last and last.get("status") in ("ERROR", "REJECTED", "REJECTED_RISK") \
                and not getattr(adapter, "handles_exit_retries", False)                 and not self._account_mismatch(p):
            # 2026-12-02: a paper book's exit refused for an account-type mismatch is HELD (0.9.62) - each watchdog
            # "retry" was a no-op hold, so after every restart the counter ran to 5 and raised a critical "needs a
            # person" alert for MAR/MRNA/RBLX. The hold path owns that case (one warning per 6 h); the watchdog waits.
            key = (p.id, "exit")          # one counter per position: each retry mints a new order id
            ts0, attempts = self._exit_retries.get(key, (0.0, 0))
            if attempts < 5 and self._now() - ts0 >= 30.0:
                self._exit_retries[key] = (self._now(), attempts + 1)
                # 2026-10-04 (review H5): retry the FAILED exit as what it was - a rejected trim is retried as that
                # trim (by its quantity), never escalated into a full market flatten; protective exits stay full
                lk = str(last.get("kind") or "stop")
                held = sum(abs(float(lg.qty)) for lg in p.open_legs) or 0.0
                full_kinds = ("stop", "event", "time", "dte", "premium_stop", "flatten", "expiry", "manual")
                if lk in full_kinds or held <= 0:
                    frac, rkind = 1.0, ("stop" if lk not in full_kinds else lk)
                else:
                    frac, rkind = min(1.0, float(last.get("qty") or held) / held), lk
                self._log(p, "exit_retry", f"watchdog retry {attempts + 1}/5 for {lk} ({frac:.0%})")
                await self.close(p.id, fraction=frac, reason=f"watchdog retry {attempts + 1} ({lk})",
                                 kind=rkind, force_market=True)
                return
            if attempts >= 5 and ts0 < 1e12:      # not yet alerted (the sentinel below)
                await self._alert(p, "exit still failing after 5 retries — needs a person "
                                  "(close it at the broker)", stage="exit_watchdog")
                self._exit_retries[key] = (1e18, attempts)   # alert exactly once
                return
        # expiry-day flatten by the CLOCK (a policy that holds into expiry
        # day — the tips lotto lane): the bar-driven decision is primary,
        # this is the net under it if the closing bars never arrive
        flat_et = p.policy.get("expiry_day_flatten_et")
        if flat_et:
            today = dt.datetime.fromtimestamp(now / 1000, ET).date()
            d = p.dte_min(today)
            if d is not None and d <= 0:
                now_et = dt.datetime.fromtimestamp(now / 1000, ET)
                hh, mm = (int(x) for x in str(flat_et).split(":"))
                if now_et.hour * 60 + now_et.minute >= hh * 60 + mm \
                        and not any(x.get("status") not in self._EXIT_DEAD + ("FILLED",)
                                    for x in p.exits if x.get("orderId")):
                    self._log(p, "dte", f"expiry day — clock flatten at {flat_et} ET")
                    await self.close(p.id, fraction=1.0, kind="dte", force_market=True,
                                     reason=f"expiry day — flattened at {flat_et} ET (clock)")
                    return
        # roll-up check at a slow cadence (~every 30th watch pass ≈ 60 s, RTH only)
        if p.policy.get("rollup", {}).get("enabled"):
            self._roll_ticks[p.id] = self._roll_ticks.get(p.id, 0) + 1
            if self._roll_ticks[p.id] % 30 == 1 and session_window(now) == "regular":
                with contextlib.suppress(Exception):
                    if await self._maybe_rollup(p):
                        return
        # premium watch (the tips lotto lane): the contract's own mark judged
        # every tick — a 0DTE tripled and gave it all back inside one 15m bar
        # on 2026-09-02 (GOOGL 340C) while the underlying ladder never hit
        if p.policy.get("premium_watch") and p.entry_mark and \
                not any(x.get("status") not in self._EXIT_DEAD + ("FILLED",)
                        for x in p.exits if x.get("orderId")):
            # SOURCE-age-aware mark, same evaluator as the bar path (Codex
            # v0.7.44 review 1B, 2026-09-10): receipt time is not evidence —
            # an hour-old OPRA bid re-received a second ago must not fire a
            # market exit. Delayed/chain sources are refused outright; the
            # mark's provenance lands on the exit record.
            mark = self._fresh_net_mark(p)
            if mark is not None:
                today = dt.datetime.fromtimestamp(now / 1000, ET).date()
                uq = self.engine.quotes.get(p.symbol)
                und_move = ((float(uq.last) / p.entry - 1) * 100
                            if uq is not None and uq.last and uq.last > 0 and p.entry else None)
                d = evaluate_premium(p.policy, p.state, mark, p.entry_mark,
                                     dte=p.dte_min(today), iv_ratio=self._iv_ratio(p),
                                     underlying_move_pct=und_move)
                if d is None or d.kind != "premium_stop":
                    # no breach, or a NON-stop outcome (a take): an earlier
                    # adverse sighting must not be preserved by accident
                    self._premium_confirm.pop(p.id, None)
                if d is not None and d.kind == "premium_stop" and self._open_grace(p, now, mark=mark):
                    d = None                          # P3: the opening quote does not decide an option stop
                if d is not None and d.kind == "premium_stop":
                    d = self._confirm_premium_stop(p, d, now)
                if d is not None and d.kind == "premium_take" \
                        and self._take_units(p, d.fraction) < 1:
                    # a 1-lot cannot sell half: skip the take, the ratchet
                    # floors and (for deep-ITM winners) the roll-up govern
                    p.state = apply_premium_decision(p.policy, p.state, d, p.entry_mark)
                    self._log(p, "premium_take_skipped",
                              f"{d.reason} — but selling {d.fraction:.0%} of "
                              f"{sum(abs(l.qty) for l in p.open_legs):g} contract(s) rounds to 0; "
                              "floors govern instead")
                    d = None
                if d is not None:
                    p.state = apply_premium_decision(p.policy, p.state, d, p.entry_mark)
                    p.state = advance_premium_state(p.policy, p.state, mark, p.entry_mark,
                                                    dte=p.dte_min(today), iv_ratio=self._iv_ratio(p))
                    wreason = (f"{d.reason} (quote watch) "
                               f"[mark: {self._mark_evidence.get(p.id, '?')}]")
                    self._log(p, d.kind, wreason)
                    await self.close(p.id, fraction=d.fraction, reason=wreason, kind=d.kind,
                                     force_market=d.kind == "premium_stop",
                                     evidence=(self._premium_confirmation_record(p) if d.kind == "premium_stop" else None))
                    return
                new_state = advance_premium_state(p.policy, p.state, mark, p.entry_mark,
                                                  dte=p.dte_min(today), iv_ratio=self._iv_ratio(p))
                if new_state is not p.state:
                    floor_moved = new_state.premium_floor_gain != p.state.premium_floor_gain
                    p.state = new_state
                    if floor_moved:                     # write-ahead only for the money-relevant change;
                        await self._persist(p)          # the peak persists with the next bar close
                        self._log(p, "premium_floor",
                                  f"ratchet floor -> +{new_state.premium_floor_gain:.0f}% "
                                  f"(peak {((new_state.premium_peak or 0) / p.entry_mark - 1) * 100:+.0f}%)")
        # crash brake on the underlying - REGULAR SESSION ONLY, and never while an exit is already working
        # (2026-09-24 JELD: an after-hours print of 1.60 under a 1.6708 stop fired this brake every ~4 s from
        # 16:57 to 18:01 ET - 305 exits - released the venue GTC stop and left a market sell resting for the
        # open. PLATFORM-RULES F-HOLD-01: stop triggers happen only in the regular session, on a plausible quote.
        # The venue-side GTC stop remains the protection outside the session.)
        if not in_regular_session(now):
            self._breaches.pop((p.id, "quote"), None)
            return
        if p.has_options and self._open_grace(p, now, mark=self._fresh_net_mark(p) if p.entry_mark else None):
            self._breaches.pop((p.id, "quote"), None)   # P3: no option exit on the first minutes' quotes
            return
        if any(x.get("status") not in self._EXIT_DEAD + ("FILLED",) for x in p.exits if x.get("orderId")):
            return
        stop = stop_price(p.policy, p.state)
        q = self.engine.quotes.get(p.symbol)
        fresh = q is not None and (now - q.ts) <= stale_ms
        if p.policy.get("target_watch") and not p.has_options and fresh:
            # Q5 (2026-09-27): a share ladder rung is taken on the live exit-side quote (bid for a long), not a
            # closed 15m bar later. Exit-only; the rung is marked taken BEFORE the order so the bar path cannot
            # take it again; no resting orders, so the venue stop stays the only resting sell.
            side_px = (q.ask if p.direction == "short" else q.bid) or None
            d = quote_target_decision(p.policy, p.state, p.direction, float(side_px) if side_px else None)
            if d is not None:
                p.state = replace(p.state, trims_done=p.state.trims_done + 1)
                await self._persist(p)
                self._log(p, "trim", f"{d.reason} (quote watch)")
                await self.close(p.id, fraction=d.fraction, reason=f"{d.reason} (quote watch)", kind="trim")
                return
        if stop is not None and fresh and q.last and q.last > 0:
            short = p.direction == "short"
            beyond = (float(q.last) - stop) if short else (stop - float(q.last))
            # generic (2026-10-05): a close-judged policy declares its own crash-brake distance (`quote_brake_r`)
            _brake = effective_policy(p.policy, p.state).get("quote_brake_r")
            _excess = float(_brake) if _brake is not None and float(_brake) > 0 else excess
            if beyond >= _excess * p.risk:
                k = (p.id, "quote")
                n = self._breaches.get(k, 0) + 1
                self._breaches[k] = n
                if n >= need:
                    self._breaches.pop(k, None)
                    if self._blocked_by_account_mismatch(p, now):
                        return
                    self._log(p, "quote_stop", f"underlying {q.last} decisively through the stop {stop:.4f}")
                    await self.close(p.id, fraction=1.0, kind="stop", force_market=True,
                                     reason=f"intra-bar quote breach ({q.last} vs stop {stop:.4f})")
                return
            self._breaches.pop((p.id, "quote"), None)


    MISMATCH_ALERT_MS = 6 * 60 * 60 * 1000

    def _account_mismatch(self, p):
        check = getattr(getattr(self.engine, "orders", None), "account_mismatch", None)
        try:
            return check(p.portfolio_id) if callable(check) else None
        except Exception:
            return None

    async def _held_for_account_mismatch(self, p, *, kind: str, reason: str) -> bool:
        """2026-11-19 (user: "fix what is causing this"): while the gateway is logged into the OTHER account type (the
        live account during ANT week), every exit of a paper book is refused by the order guard - and before this the
        manager kept trying (and cancelled its own copy of the resting venue stop on the way), pushing the user's phone
        for each refusal. Now the exit is HELD before anything is touched: the position keeps its policy, its resting
        venue stop is not cancelled, one alert says why (at most every 6 h), and the next decision after the matching
        gateway is back exits as usual."""
        why = self._account_mismatch(p)
        if not why:
            return False
        key = (p.id, "account_mismatch")
        now = self.now_ms()
        if now - self._mismatch_alerted.get(key, 0) >= self.MISMATCH_ALERT_MS:
            self._mismatch_alerted[key] = now
            await self._alert(p, f"{kind} exit on {p.symbol} held ({reason}): {why} - it runs when the matching "
                                 f"gateway is connected", stage="exit_held", level="warning")
        return True

    MISMATCH_BACKOFF_MS = 15 * 60 * 1000

    @staticmethod
    def _blocked_by_account_mismatch(p, now: int) -> bool:
        """2026-11-18: a paper book's MRNA quote brake re-fired every ~30 s all morning (34 refusals in 15 min) while
        the gateway is logged into the LIVE account - the order guard refuses every one ("account type mismatch").
        That refusal cannot clear until the gateway changes, so the quote brake stands down for 15 minutes after it.
        ONLY that reason: any other refusal (a stale quote, a venue reject) still re-fires on the next breach."""
        last = p.exits[-1] if p.exits else None
        return bool(last and last.get("status") in ("REJECTED", "REJECTED_RISK")
                    and "account type mismatch" in str(last.get("error") or "")
                    and now - int(last.get("ts") or 0) < PositionManager.MISMATCH_BACKOFF_MS)

    # ---------------------------------------------------------------- reconciliation
    async def reconcile(self) -> dict:
        """Boot + daily pre-open: our legs vs the broker's book. Options lifecycle
        transitions are EXPLAINED; anything else flags the position and halts new
        entries on that symbol."""
        report = {"positions": 0, "explained": [], "unexplained": []}
        today = dt.datetime.fromtimestamp(self.now_ms() / 1000, ET).date()
        for p in list(self._pos.values()):
            if p.status not in ("open", "closing", "attention"):
                continue
            report["positions"] += 1
            broker = {(x.get("symbol") or "").upper(): float(x.get("qty") or 0)
                      for x in self.engine.positions.positions_list(p.portfolio_id)}
            for leg in list(p.open_legs):
                have = broker.get(leg.symbol.upper())
                if have is not None and abs(have) >= abs(leg.qty) - 1e-9:
                    continue                              # broker holds at least what we think
                o = occ_mod.parse(leg.symbol) if leg.sec_type == "OPT" else None
                expired = o is not None and o.dte(today) < 0
                und_q = self.engine.quotes.get(p.symbol)
                und = float(und_q.last) if und_q is not None and und_q.last and und_q.last > 0 else None
                if expired and o is not None and und is not None:
                    itm = (und > o.strike) if o.right == "C" else (und < o.strike)
                    if not itm:
                        msg = f"{leg.symbol} expired worthless — leg closed at 0"
                        if leg.avg_fill and leg.qty > 0:
                            p.realized_pnl -= float(leg.avg_fill) * abs(leg.qty) * leg.multiplier
                        elif leg.avg_fill and leg.qty < 0:
                            p.realized_pnl += float(leg.avg_fill) * abs(leg.qty) * leg.multiplier
                        leg.qty = 0.0
                        report["explained"].append({"positionId": p.id, "what": msg})
                        self._log(p, "reconciled", msg)
                        continue
                    if o.right == "P" and leg.qty < 0:
                        shares = abs(leg.qty) * 100
                        got = broker.get(p.symbol.upper(), 0.0)
                        if got >= shares - 1e-9:
                            msg = (f"short put {leg.symbol} assigned — adopted {shares:g} shares at "
                                   f"{o.strike:.2f} into this position")
                            leg.qty = 0.0
                            p.legs.append(Leg(symbol=p.symbol, sec_type="STK", qty=shares,
                                              avg_fill=o.strike, multiplier=1.0, origin="assignment"))
                            report["explained"].append({"positionId": p.id, "what": msg})
                            self._log(p, "reconciled", msg)
                            await self._ensure_venue_stop(p)
                            continue
                    if o.right == "C" and leg.qty < 0:
                        contracts = abs(leg.qty)
                        msg = f"short call {leg.symbol} assigned — shares called away at {o.strike:.2f}"
                        leg.qty = 0.0
                        stk = next((l for l in p.legs if l.sec_type == "STK" and l.qty > 0), None)
                        if stk is not None:
                            called = min(stk.qty, contracts * 100)
                            if stk.avg_fill:
                                p.realized_pnl += (o.strike - float(stk.avg_fill)) * called
                            stk.qty -= called
                        report["explained"].append({"positionId": p.id, "what": msg})
                        self._log(p, "reconciled", msg)
                        continue
                # not explained
                msg = (f"{leg.symbol}: we hold {leg.qty:g}, the broker shows {have if have is not None else 'nothing'}"
                       f" — unexplained; new entries on {p.symbol} are halted until a person checks")
                p.status = "attention"
                p.attention.append(msg)
                p.halt_entries = True
                self._entry_halted.add(p.symbol.upper())
                report["unexplained"].append({"positionId": p.id, "what": msg})
                await self._alert(p, msg, stage="reconcile")
            if not p.open_legs and p.status != "closed":
                await self._mark_closed(p, reason="reconciliation: every leg resolved")
            else:
                await self._persist(p)
        with contextlib.suppress(Exception):
            await self.engine.journal.append(POSITION_RECONCILED, {
                "positions": report["positions"], "explained": report["explained"][:20],
                "unexplained": report["unexplained"][:20]})
        return report

    def clear_entry_halt(self, symbol: str) -> None:
        self._entry_halted.discard(symbol.upper())

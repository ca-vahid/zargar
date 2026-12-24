"""PositionKeeper: positions, cash, realized/unrealized P&L, equity, daily loss.

Keeps an in-memory mirror for the hot path (risk checks on every order) and
persists projections to the DB. Average-cost method; options use a 100x
multiplier.
"""
from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
import datetime as dt
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import bus as topics
from . import events as ev
from .bus import Bus
from .domain import now_ms
from .events import Journal
from .fx import FxService, currency_for_symbol
from .marketdata import QuoteCache
from .models import BrokerageAccount, EquityPoint, Event, Portfolio, Position, StandingOrder
from .options import occ

ET = ZoneInfo("America/New_York")
log = logging.getLogger(__name__)


def publish_committed(send, *args):
    """Notification failures must not turn a committed fill into a delivery retry."""
    try:
        return send(*args)
    except Exception:
        log.exception("Post-commit notification failed. Refresh from the durable ledger.")


def _mult(sec_type: str) -> float:
    return 100.0 if sec_type == "OPT" else 1.0


def _decimate(points: list[list], budget: int) -> list[list]:
    """Thin a series to ~`budget` samples WITHOUT losing its range.

    Keeping every Nth sample drops the highs and lows, so the same window came
    back with a different high depending on where the buckets happened to fall
    (a real 11,335 spike on one read, gone on the next — 2026-09-14). Min/max
    decimation keeps each bucket's extremes in time order instead, so the shape
    and the range survive at any budget.
    """
    if not budget or len(points) <= budget:
        return points
    buckets = max(1, budget // 2)
    step = len(points) / buckets
    keep: set[int] = {0, len(points) - 1}          # never drop the live point
    for b in range(buckets):
        lo_i = int(b * step)
        hi_i = min(len(points), int((b + 1) * step))
        if hi_i <= lo_i:
            continue
        window = range(lo_i, hi_i)
        keep.add(min(window, key=lambda i: points[i][1]))
        keep.add(max(window, key=lambda i: points[i][1]))
    return [p for i, p in enumerate(points) if i in keep]


class StalePortfolioSnapshot(Exception):
    """The book or broker binding changed while the venue was being read."""


class PositionKeeper:
    def __init__(
        self,
        session_factory: async_sessionmaker,
        bus: Bus,
        journal: Journal,
        quotes: QuoteCache,
    ) -> None:
        self._sf = session_factory
        self._bus = bus
        self._journal = journal
        self._quotes = quotes
        self.fx = FxService(quotes)
        self._verified_equity: dict[str,float] = {}
        self._pending_fx: set[str] = set()
        self.write_locks = defaultdict(asyncio.Lock)  # serialize fills and broker sync per book
        self._revisions: dict[str, int] = {}
        self._portfolios: dict[str, dict] = {}
        self._positions: dict[tuple[str, str, str], dict] = {}
        self._day_start_equity: dict[tuple[str, str], float] = {}  # (pid, ET date) -> equity

    # --- loading ------------------------------------------------------------
    async def load(self) -> None:
        async with self._sf() as session:
            venues = {}
            for acct in (await session.execute(select(BrokerageAccount))).scalars():
                pid = acct.portfolio_id
                venues[pid] = acct.venue
                if acct.venue == "snaptrade":
                    if (acct.meta or {}).get("pendingFx") or (acct.meta or {}).get("walletFx"):
                        self._pending_fx.add(pid)
                    previous = await session.scalar(select(EquityPoint.equity).where(
                        EquityPoint.portfolio_id == pid).order_by(EquityPoint.ts.desc()).limit(1))
                    if previous is not None:
                        self._verified_equity[pid] = float(previous)
            for p in (await session.execute(select(Portfolio))).scalars():
                self._portfolios[p.id] = {
                    "id": p.id, "name": p.name, "kind": p.kind, "cash": p.cash,
                    "startingCash": p.starting_cash, "baseCurrency": p.base_currency,
                    "sourceName": p.source_name, "isDefault": p.is_default,
                    "book": getattr(p, "book", None), "archived": bool(getattr(p, "archived", False)),
            "quarantined": bool(getattr(p, "quarantined", False)),
            "quarantineNote": getattr(p, "quarantine_note", None),
                    "venue": venues.get(p.id, "ibkr"),
                }
            for pos in (await session.execute(select(Position))).scalars():
                self._positions[(pos.portfolio_id, pos.symbol, pos.sec_type)] = {
                    "portfolioId": pos.portfolio_id, "symbol": pos.symbol,
                    "secType": pos.sec_type, "qty": pos.qty, "avgCost": pos.avg_cost,
                    "realizedPnl": pos.realized_pnl,
                    "currency": currency_for_symbol(pos.symbol),
                }
            # commissions paid per holding, from the fills themselves (realizedPnl is stored before fees)
            from sqlalchemy import func
            from .models import Execution
            for pid, symbol, fees in (await session.execute(
                    select(Execution.portfolio_id, Execution.symbol, func.sum(Execution.commission))
                    .group_by(Execution.portfolio_id, Execution.symbol))).all():
                for (ppid, sym, _st), held in self._positions.items():
                    if ppid == pid and sym == symbol:
                        held["feesPaid"] = float(fees or 0.0)

    def register_portfolio(self, p: Portfolio, *, venue: str = "ibkr") -> None:
        self._portfolios[p.id] = {
            "id": p.id, "name": p.name, "kind": p.kind, "cash": p.cash,
            "startingCash": p.starting_cash, "baseCurrency": p.base_currency,
            "sourceName": p.source_name, "isDefault": p.is_default,
            "book": getattr(p, "book", None), "archived": bool(getattr(p, "archived", False)),
            "quarantined": bool(getattr(p, "quarantined", False)),
            "quarantineNote": getattr(p, "quarantine_note", None),
            "venue": venue,
        }

    async def set_quarantine(self, pid: str, on: bool, note: str = "") -> dict:
        """EOD-09: flag / clear a research book's quarantine (persisted, journaled by the caller)."""
        info = self._portfolios.get(pid)
        if info is None:
            raise ValueError("unknown portfolio")
        async with self._sf() as session:
            row = await session.get(Portfolio, pid)
            if row is None:
                raise ValueError("unknown portfolio")
            row.quarantined = bool(on)
            row.quarantine_note = (note or None) if on else None
            await session.commit()
        info["quarantined"] = bool(on)
        info["quarantineNote"] = (note or None) if on else None
        return dict(info)

    async def remove_shadow(self, pid: str) -> dict:
        """Delete a SHADOW research book (demo/test cleanup, user 2026-08-30).
        Shadow-kind ONLY — sim/paper/live portfolios are never deletable. The
        book's simulated orders/executions/positions/equity points go with it;
        the JOURNAL (append-only) keeps the audit trail. A future tip from the
        same source simply re-creates a fresh book."""
        from sqlalchemy import delete as _delete

        from .models import Execution, Order
        info = self._portfolios.get(pid)
        if info is None:
            raise ValueError("unknown portfolio")
        if info.get("kind") != "shadow":
            raise ValueError("only shadow research books can be removed")
        async with self._sf() as session:
            order_ids = list((await session.execute(
                select(Order.id).where(Order.portfolio_id == pid))).scalars())
            if order_ids:
                await session.execute(
                    _delete(Execution).where(Execution.order_id.in_(order_ids)))
                await session.execute(_delete(Order).where(Order.id.in_(order_ids)))
            await session.execute(_delete(Position).where(Position.portfolio_id == pid))
            await session.execute(_delete(EquityPoint).where(EquityPoint.portfolio_id == pid))
            row = await session.get(Portfolio, pid)
            if row is not None:
                await session.delete(row)
            await session.commit()
        self._portfolios.pop(pid, None)
        for key in [k for k in self._positions if k[0] == pid]:
            self._positions.pop(key, None)
        await self._journal.append(
            ev.PORTFOLIO_REMOVED,
            {"id": pid, "name": info.get("name"), "kind": "shadow",
             "source": info.get("sourceName"), "orders": len(order_ids)},
            aggregate_type="portfolio", aggregate_id=pid)
        return info

    # --- queries ------------------------------------------------------------
    def portfolios(self, *, include_archived: bool = False) -> list[dict]:
        """Live books. Archived books (a retired Practice book) stay addressable by
        id for history and orders but never appear in lists or totals."""
        return [p for p in self._portfolios.values() if include_archived or not p.get("archived")]

    async def set_archived(self, pid: str, archived: bool) -> dict:
        p = self._portfolios.get(pid)
        if p is None:
            raise ValueError("unknown portfolio")
        if p.get("kind") not in ("sim", "shadow"):
            raise ValueError("only practice/research books can be archived")
        async with self._sf() as session:
            row = await session.get(Portfolio, pid)
            row.archived = bool(archived)
            await session.commit()
        p["archived"] = bool(archived)
        return dict(p)

    def portfolio(self, pid: str) -> dict | None:
        return self._portfolios.get(pid)

    def position_qty(self, pid: str, symbol: str, sec_type: str = "STK") -> float:
        pos = self._positions.get((pid, symbol, sec_type))
        return pos["qty"] if pos else 0.0

    def positions_list(self, pid: str | None = None) -> list[dict]:
        out = []
        for (p, _sym, _st), pos in self._positions.items():
            if pid and p != pid:
                continue
            if not pid and (self._portfolios.get(p) or {}).get("archived"):
                continue            # an archived book's holdings are history, not exposure
            if abs(pos["qty"]) < 1e-9 and abs(pos["realizedPnl"]) < 1e-9:
                continue
            out.append(self._enrich(pos))
        return out

    def _pos_currency(self, pos: dict) -> str:
        return (pos.get("currency") or currency_for_symbol(pos["symbol"])).upper()

    def _mark(self, pos: dict) -> float:
        """What one unit of this position is worth right now.

        Options mark at the MID of a two-sided market. A thin contract's last
        print is not a valuation: on 2026-09-14 one print marked two INTC 0DTE
        calls bought at $1.00 near $7, which put a +$1,406 spike into the
        book's equity history permanently and set the dashboard chart's whole
        vertical range. The same figure feeds `daily_loss_pct`, so a bad print
        the other way would halt a book that had not lost anything.

        Falls back exactly as before: the last print, then the broker's own
        mark from the last sync, then avg cost (which reads as flat P&L).
        """
        q = self._quotes.get(pos["symbol"])
        # An option marks on its BOOK, at the mid — including a 0 bid, where
        # half the ask is the honest read on a contract going worthless. Only
        # with no ask at all does a print get used: a lone print on a thin
        # contract is what put +$1,406 into a book for one sample.
        if pos["secType"] == "OPT" and q is not None and q.ask > 0 and q.ask >= q.bid:
            return (max(q.bid, 0.0) + q.ask) / 2
        if q is not None and q.last > 0:
            return q.last
        return pos.get("mark") or pos["avgCost"]

    def mark_price(self, symbol: str, sec_type: str = "STK") -> float | None:
        """The valuation `equity()` uses for one unit of `symbol` — for callers
        that hold a LOT rather than a position (the ledger's FIFO lots).

        Same rule as `_mark` (PLATFORM-RULES invariant 22). The ledger used to
        take the last print here while the book marked options at the mid, so
        the day the mid rule shipped the ledger grew a "+4.00 unexplained" gap
        that was nothing but (mid − last) × qty across three open lots
        (2026-09-14). None when there is nothing to mark against.
        """
        held = next((p for (_pid, s, st), p in self._positions.items()
                     if s == symbol and st == sec_type and p.get("mark")), None)
        probe = {"symbol": symbol, "secType": sec_type, "avgCost": 0.0,
                 **({"mark": held["mark"]} if held else {})}
        return self._mark(probe) or None

    def _pos_value(self, pos: dict, target_ccy: str) -> float:
        """Position market value converted into target_ccy (signed)."""
        native = pos["qty"] * self._mark(pos) * _mult(pos["secType"])
        return self.fx.convert(native, self._pos_currency(pos), target_ccy)

    def _enrich(self, pos: dict) -> dict:
        # one definition of the mark, so the displayed P&L and the equity that
        # the risk halt reads can never disagree
        last = self._mark(pos)
        mult = _mult(pos["secType"])
        unreal = (last - pos["avgCost"]) * pos["qty"] * mult
        option = None
        if pos["secType"] == "OPT":
            o = occ.parse(pos["symbol"])
            option = o.to_dict() if o else None
        return {
            **pos,
            "option": option,
            "currency": self._pos_currency(pos),
            "last": round(last, 4),
            "marketValue": round(pos["qty"] * last * mult, 2),  # native currency
            # realizedPnl is price-only; realizedNet takes off every commission paid on this holding
            # (entry fees of contracts still open included), so it is what the cash actually kept.
            "feesPaid": round(pos.get("feesPaid", 0.0), 2),
            "realizedNet": round(pos["realizedPnl"] - pos.get("feesPaid", 0.0), 2),
            "unrealizedPnl": round(unreal, 2),
            "unrealizedPnlPct": round(
                (last / pos["avgCost"] - 1) * 100 * (1 if pos["qty"] >= 0 else -1), 2)
            if pos["avgCost"] > 0 else 0.0,
        }

    def valuation_ready(self, pid: str) -> bool:
        pf = self._portfolios.get(pid, {})
        if pf.get("venue") != "snaptrade":
            return True
        base = pf.get("baseCurrency") or "USD"
        return pid not in self._pending_fx and all(
            self.fx.rate(self._pos_currency(p), base, max_age_ms=4*86_400_000) is not None
            for (book,_,_),p in self._positions.items() if book==pid and abs(p["qty"])>1e-9
        )

    async def equity(self, pid: str) -> float:
        """Cash + positions, each converted into the portfolio's base currency."""
        p = self._portfolios.get(pid)
        if p is None:
            return 0.0
        base = (p.get("baseCurrency") or "USD").upper()
        if not self.valuation_ready(pid):
            # Cached display only. Never feed an incomplete point to limits,
            # the loss circuit breaker or the historical equity series.
            return self._verified_equity.get(pid, p["cash"])
        total = p["cash"]
        for (ppid, _sym, _st), pos in self._positions.items():
            if ppid != pid or abs(pos["qty"]) < 1e-9:
                continue
            total += self._pos_value(pos, base)
        self._verified_equity[pid] = total
        return total

    async def gross_exposure(self, pid: str) -> float:
        p = self._portfolios.get(pid)
        base = ((p or {}).get("baseCurrency") or "USD").upper()
        total = 0.0
        for (ppid, _sym, _st), pos in self._positions.items():
            if ppid != pid or abs(pos["qty"]) < 1e-9:
                continue
            total += abs(self._pos_value(pos, base))
        return total

    def _quotes_ready(self, pid: str) -> bool:
        """True when every open position in the portfolio has a live quote.

        Anchoring the day-start equity on avgCost fallbacks produces false
        baselines (and false daily-loss triggers) — wait for real prices.
        """
        for (ppid, sym, _st), pos in self._positions.items():
            if ppid != pid or abs(pos["qty"]) < 1e-9:
                continue
            q = self._quotes.get(sym)
            if q is None or q.last <= 0:
                return False
        return True

    async def day_start_equity(self, pid: str) -> float | None:
        """This ET day's opening equity — the number every "today" figure measures from.

        Read from the PERSISTED equity points, not from whatever the process
        happened to see first: the last sample before today's 04:00 ET (i.e.
        the previous session's close, which is how every broker quotes a day
        change — see the day-change rule in CLAUDE.md), else the first sample
        of today for a book with no history, else its starting cash.

        Durability is the point. The old in-memory anchor was seeded with
        "equity the first time we looked today", so a mid-day restart re-based
        the day at the restart price: a book down 4% came back reading flat and
        the daily-loss halt forgot it (found 2026-09-14 while fixing the
        dashboard's red/green flip).
        """
        today = dt.datetime.now(tz=ET).date().isoformat()
        key = (pid, today)
        if key in self._day_start_equity:
            return self._day_start_equity[key] or None
        day0_dt = dt.datetime.now(tz=ET).replace(hour=4, minute=0, second=0, microsecond=0)
        day0 = int(day0_dt.timestamp() * 1000)
        async with self._sf() as session:
            prev = (await session.execute(
                select(EquityPoint).where(EquityPoint.portfolio_id == pid)
                .where(EquityPoint.ts < day0)
                .order_by(EquityPoint.ts.desc()).limit(1))).scalars().first()
            first = None if prev is not None else (await session.execute(
                select(EquityPoint).where(EquityPoint.portfolio_id == pid)
                .where(EquityPoint.ts >= day0)
                .order_by(EquityPoint.ts).limit(1))).scalars().first()
            # Broker level-sets since the open (cash in/out, holdings that
            # appeared or vanished) were journaled as they happened; a process
            # that starts mid-day replays them, or a $1,600 transfer reads as
            # a -28% day the moment the engine restarts (2026-09-15).
            shifts = (await session.execute(
                select(Event).where(Event.type == ev.DAY_ANCHOR_SHIFTED)
                .where(Event.portfolio_id == pid)
                .where(Event.ts >= day0_dt))).scalars().all()
        row = prev or first
        if row is not None:
            # 2026-12-06 (Qtrade linked mid-day): a book with no history anchors on TODAY'S first sample, which already
            # contains every level-set journaled before it - adding those shifts again doubled the anchor (USD book
            # equity 47,226.72, dayStart 94,453.44 -> "-50% today"). Only shifts AFTER the anchor sample move it.
            if prev is None:
                cut = dt.datetime.fromtimestamp(int(row.ts) / 1000, tz=dt.timezone.utc)
                shifts = [e for e in shifts if e.ts is not None and (e.ts if e.ts.tzinfo else e.ts.replace(
                    tzinfo=dt.timezone.utc)) > cut]
            shifted = float(row.equity) + sum(
                float((e.payload or {}).get("delta") or 0.0) for e in shifts)
            # A concurrent sync may have resolved and shifted this anchor during the read.
            return self._day_start_equity.setdefault(key, shifted) or None
        # a book with no samples at all: anchor on live equity once prices are
        # real, exactly as the old path did — but never on avgCost fallbacks
        if not self.valuation_ready(pid) or not self._quotes_ready(pid):
            return None
        eq = await self.equity(pid)
        return self._day_start_equity.setdefault(key, eq) or None

    async def daily_loss_pct(self, pid: str) -> float | None:
        """Percent change of equity vs this ET day's opening equity."""
        if not self.valuation_ready(pid):
            return None
        start = await self.day_start_equity(pid)
        if not start or start <= 0:
            return None
        eq = await self.equity(pid)
        return (eq - start) / start * 100

    # --- mutations -----------------------------------------------------------
    async def apply_fill(
        self,
        portfolio_id: str,
        symbol: str,
        sec_type: str,
        side: str,
        qty: float,
        price: float,
        commission: float,
    ) -> dict:
        # Standalone settlements also use the same commit-before-publish contract.
        async with self.write_locks[portfolio_id], self._sf() as session:
            change = await self.stage_fill(session, portfolio_id, symbol, sec_type, side, qty, price, commission)
            await session.commit()
            return self.apply_committed_fill(change)

    async def stage_fill(self, session, portfolio_id, symbol, sec_type, side, qty, price, commission):
        """Compute on a detached copy and stage both projections in the execution transaction."""
        pf_row = await session.get(Portfolio, portfolio_id, with_for_update=True)
        if pf_row is None or portfolio_id not in self._portfolios:
            raise ValueError("Fill has no loaded portfolio")
        row = await session.scalar(select(Position).where(
            Position.portfolio_id == portfolio_id, Position.symbol == symbol,
            Position.sec_type == sec_type).with_for_update())
        mult = _mult(sec_type)
        signed = qty if side == "BUY" else -qty
        key = (portfolio_id, symbol, sec_type)
        pos = dict(self._positions.get(key) or {
            "portfolioId": portfolio_id, "symbol": symbol, "secType": sec_type,
            "currency": currency_for_symbol(symbol),
        })
        pos.update(qty=row.qty if row else 0.0, avgCost=row.avg_cost if row else 0.0,
                   realizedPnl=row.realized_pnl if row else 0.0)
        old_qty, avg = pos["qty"], pos["avgCost"]
        realized_delta = 0.0

        if old_qty == 0 or old_qty * signed > 0:
            total = abs(old_qty) + abs(signed)
            pos["avgCost"] = (abs(old_qty) * avg + abs(signed) * price) / total if total else 0.0
            pos["qty"] = old_qty + signed
        else:
            closed = min(abs(old_qty), abs(signed))
            direction = 1.0 if old_qty > 0 else -1.0
            realized_delta = (price - avg) * closed * direction * mult
            pos["realizedPnl"] += realized_delta
            new_qty = old_qty + signed
            if abs(new_qty) < 1e-9:
                pos["qty"], pos["avgCost"] = 0.0, 0.0
            elif old_qty * new_qty > 0:
                pos["qty"] = new_qty  # partial close keeps avg cost
            else:
                pos["qty"], pos["avgCost"] = new_qty, price  # crossed through flat
        pos["feesPaid"] = pos.get("feesPaid", 0.0) + commission
        if row is None:
            row = Position(portfolio_id=portfolio_id, symbol=symbol, sec_type=sec_type)
            session.add(row)
        row.qty, row.avg_cost, row.realized_pnl = pos["qty"], pos["avgCost"], pos["realizedPnl"]
        # 2026-12-23: price and commission are in the INSTRUMENT's currency, cash is in the BOOK's. Selling 52 ANT
        # (US$7,934) on the CAD Webull book credited C$7,934: equity fell C$3,400 at the fill, "today" read red on
        # an up day, and the next broker sync booked the missing FX as an anchor shift instead of a correction.
        base = str(self._portfolios[portfolio_id].get("baseCurrency") or "USD").upper()
        amount = signed * price * mult + commission
        currency = self._pos_currency(pos)
        if (self._portfolios[portfolio_id].get("venue") == "snaptrade"
                and self.fx.rate(currency,base,max_age_ms=4*86_400_000) is None):
            # A confirmed sale must still reduce shares. Keep its cash leg in
            # native units until a wallet sync can settle it at a known rate.
            link = await session.scalar(select(BrokerageAccount).where(
                BrokerageAccount.portfolio_id==portfolio_id).with_for_update())
            if link is None:
                raise ValueError("Missing brokerage link for settlement")
            pending = dict((link.meta or {}).get("pendingFx",{}))
            pending[currency] = pending.get(currency,0.0)+amount
            link.meta = {**(link.meta or {}),"pendingFx":pending}
            pos["pendingFx"] = True
        else:
            pf_row.cash -= self.fx.convert(amount,currency,base)
        evt = self._journal.stage(session, ev.POSITION_UPDATED,
            {"symbol": symbol, "qty": pos["qty"], "avgCost": round(pos["avgCost"], 4),
             "realizedDelta": round(realized_delta, 2), "commission": commission},
            aggregate_type="position", aggregate_id=f"{portfolio_id}:{symbol}", portfolio_id=portfolio_id)
        return key, pos, pf_row.cash, evt

    def apply_committed_fill(self, change):
        key, pos, cash, _ = change
        if pos.pop("pendingFx",False):
            self._pending_fx.add(key[0])
        self._positions[key] = pos
        self._portfolios[key[0]]["cash"] = cash
        self._revisions[key[0]] = self.revision(key[0]) + 1
        return publish_committed(self.publish_fill, change) or dict(pos)

    def publish_fill(self, change):
        key, pos, cash, evt = change
        publish_committed(self._journal.publish, evt)
        enriched = self._enrich(pos)
        publish_committed(self._bus.publish, topics.POSITIONS, enriched)
        publish_committed(self._bus.publish, topics.PORTFOLIO,
                          {"portfolioId": key[0], "cash": round(cash, 2), "ts": now_ms()})
        return enriched

    def revision(self, pid: str) -> int:
        """Sample before requesting venue data. A newer committed write makes that response stale."""
        return self._revisions.get(pid, 0)

    async def sync_portfolio_state(self, pid: str, *, cash: float, positions: list[dict],
                                   source: str = "snaptrade", expected_revision: int | None = None,
                                   binding_ok: Callable[[], bool] | None = None, wallet_fx=False) -> dict:
        async with self.write_locks[pid]:
            if expected_revision is not None and self.revision(pid) != expected_revision:
                raise StalePortfolioSnapshot
            return await self._sync_locked(pid, cash=float(cash), positions=positions, source=source,
                                           binding_ok=binding_ok, wallet_fx=wallet_fx)

    async def _sync_locked(self, pid, *, cash, positions, source, binding_ok=None, wallet_fx=False):
        """Stage one book and its audit records together. Readers see only committed state."""
        pf = self._portfolios.get(pid)
        if pf is None:
            return {}
        await self.day_start_equity(pid)
        # Other books keep filling during DB waits. Never iterate the shared mapping
        # across an await or mutate its nested records while the commit is pending.
        staged = {key: pos.copy() for key, pos in self._positions.items() if key[0] == pid}
        incoming = {(pid, p["symbol"].upper(), p.get("secType", "STK")): p for p in positions}
        changes = []
        for key, pos in staged.items():
            _, sym, st = key
            new = incoming.pop(key, None)
            new_qty = float(new["qty"]) if new else 0.0
            new_avg = float(new["avgCost"]) if new else 0.0
            if abs(pos["qty"] - new_qty) > 1e-9 or abs(pos["avgCost"] - new_avg) > 1e-6:
                changes.append({"symbol": sym, "secType": st,
                                "qtyBefore": pos["qty"], "qtyAfter": new_qty})
                pos["qty"], pos["avgCost"] = new_qty, new_avg
            if new and new.get("currency"):
                pos["currency"] = str(new["currency"]).upper()
            if new and new.get("price"):
                pos["mark"] = float(new["price"])
        for key, new in incoming.items():
            _, sym, st = key
            staged[key] = {
                "portfolioId": pid, "symbol": sym, "secType": st, "qty": float(new["qty"]),
                "avgCost": float(new["avgCost"]), "realizedPnl": 0.0,
                "currency": str(new.get("currency") or currency_for_symbol(sym)).upper(),
                **({"mark": float(new["price"])} if new.get("price") else {}),
            }
            changes.append({"symbol": sym, "secType": st, "qtyBefore": 0.0, "qtyAfter": float(new["qty"])})

        # Only value the quantities that moved. A remark or currency correction
        # alone must never shift the day anchor. A vanished lot retains its old
        # valuation fallback here, even though its new average cost is zero.
        base = str(pf.get("baseCurrency") or "USD").upper()
        holdings_delta = 0.0
        pending = {}
        snap = pf.get("venue")=="snaptrade"
        for change in changes:
            dq = change["qtyAfter"] - change["qtyBefore"]
            if abs(dq) < 1e-9:
                continue
            key = (pid, change["symbol"], change["secType"])
            pos = self._positions[key] if change["qtyAfter"] == 0 and key in self._positions else staged[key]
            amount = dq * self._mark(pos) * _mult(key[2])
            currency = self._pos_currency(pos)
            if snap and self.fx.rate(currency,base,max_age_ms=4*86_400_000) is None:
                pending[currency] = pending.get(currency,0.0)+amount
            else:
                holdings_delta += self.fx.convert(amount,currency,base)
        cash_delta = cash - pf["cash"]
        shift = cash_delta + holdings_delta
        today = dt.datetime.now(tz=ET).date().isoformat()
        day_key = (pid, today)
        diff = {"source": source, "cashBefore": round(pf["cash"], 2), "cashAfter": round(cash, 2),
                "positionsChanged": changes}
        events = []
        async with self._sf() as session:
            # Same lock order as stage_fill. Query this book once, regardless of lot count.
            pf_row = await session.get(Portfolio, pid, with_for_update=True)
            if pf_row is None:
                raise ValueError("Broker sync has no persisted portfolio")
            rows = (await session.execute(select(Position).where(
                Position.portfolio_id == pid).with_for_update())).scalars()
            held = {(row.symbol, row.sec_type): row for row in rows}
            for (_, sym, st), pos in staged.items():
                row = held.get((sym, st))
                if row is None:
                    row = Position(portfolio_id=pid, symbol=sym, sec_type=st)
                    session.add(row)
                row.qty, row.avg_cost, row.realized_pnl = pos["qty"], pos["avgCost"], pos["realizedPnl"]
            pf_row.cash = cash
            if snap:
                link = await session.scalar(select(BrokerageAccount).where(
                    BrokerageAccount.portfolio_id==pid).with_for_update())
                if link is not None:
                    for cur,value in (link.meta or {}).get("pendingFx",{}).items():
                        rate = self.fx.rate(cur,base,max_age_ms=4*86_400_000)
                        if rate is None or wallet_fx:
                            pending[cur]=pending.get(cur,0.0)+value
                        else:
                            holdings_delta += value*rate
                    # The broker cash delta already includes any fills whose
                    # FX was deferred. Offset that component exactly once.
                    shift = cash_delta + holdings_delta
                    link.meta={**(link.meta or {}),"pendingFx":pending,"walletFx":wallet_fx}
            if abs(shift) >= 0.005:
                events.append(self._journal.stage(session, ev.DAY_ANCHOR_SHIFTED, {
                    "day": today, "delta": round(shift, 2), "cashDelta": round(cash_delta, 2),
                    "holdingsDelta": round(holdings_delta, 2), "source": source},
                    aggregate_type="portfolio", aggregate_id=pid, portfolio_id=pid))
            if changes or abs(cash_delta) > 0.005:
                events.append(self._journal.stage(session, ev.BROKER_SYNC, diff, aggregate_type="portfolio",
                                                  aggregate_id=pid, portfolio_id=pid))
            for change in changes:
                events.append(self._journal.stage(session, ev.POSITION_RECONCILED, change,
                                                  aggregate_type="position",
                                                  aggregate_id=f"{pid}:{change['symbol']}", portfolio_id=pid))
            # An authoritative sync can observe a sale outside the app, even
            # when there is no local lot row to emit a quantity delta for.
            delegated = await session.scalars(select(StandingOrder.symbol).distinct().where(
                StandingOrder.portfolio_id == pid, StandingOrder.side == "BUY",
                StandingOrder.armed_by.startswith("claude:delegation:")))
            quantities = {sym: max(0.0, staged.get((pid, sym, "STK"), {}).get("qty", 0.0))
                          for sym in delegated}
            if quantities:
                events.append(self._journal.stage(
                    session, "DelegationStockSnapshot", {"quantities": quantities, "source": source},
                    aggregate_type="portfolio", aggregate_id=pid, portfolio_id=pid))
            if binding_ok is not None and not binding_ok():
                raise StalePortfolioSnapshot
            await session.commit()
            # No await between the successful commit and installing all three projections.
            if wallet_fx or pending:
                self._pending_fx.add(pid)
            else:
                self._pending_fx.discard(pid)
            self._positions.update(staged)
            pf["cash"] = cash
            if abs(shift) >= 0.005 and day_key in self._day_start_equity:
                self._day_start_equity[day_key] += round(shift, 2)
            self._revisions[pid] = self.revision(pid) + 1

        for event in events:
            publish_committed(self._journal.publish, event)
        for change in changes:
            pos = staged[pid, change["symbol"], change["secType"]]
            enriched = publish_committed(self._enrich, pos)
            if enriched is not None:
                publish_committed(self._bus.publish, topics.POSITIONS, enriched)
        publish_committed(self._bus.publish, topics.PORTFOLIO, {
            "portfolioId": pid, "cash": round(cash, 2), "ts": now_ms()})
        return diff

    async def snapshot_equity(self) -> list[dict]:
        """Persist an equity point per portfolio (called periodically by the engine)."""
        out = []
        async with self._sf() as session:
            for pid in tuple(self._portfolios):
                if pid not in self._portfolios or not self.valuation_ready(pid):
                    continue
                eq = await self.equity(pid)
                cash = self._portfolios[pid]["cash"]
                session.add(EquityPoint(portfolio_id=pid, ts=now_ms(), equity=eq, cash=cash))
                today = await self.daily_loss_pct(pid)
                start = await self.day_start_equity(pid)
                point = {"portfolioId": pid, "equity": round(eq, 2),
                         "cash": round(cash, 2), "ts": now_ms(),
                         "dayStart": round(start, 2) if start is not None else None,
                         "todayPct": round(today, 2) if today is not None else None}
                out.append(point)
                self._bus.publish(topics.PORTFOLIO, point)
            await session.commit()
        return out

    async def equity_series(self, pid: str, limit: int = 2000, *,
                            since: int | None = None, points: int = 0) -> list[list]:
        """Equity samples, newest last. `since` (epoch ms) bounds the window and
        `points` caps how many come back — a month of 30-second samples is 86k
        rows, so the caller asks for a budget and gets one value per bucket
        (the LAST in each, so the final point is always the live one)."""
        # 2026-10-06: the Portfolios chart asks for limit=200000 per book every 5 min; materializing that many ORM rows on
        # the event loop froze the engine 2.5-4.5 s every few minutes. The min/max decimation now runs IN POSTGRES (the
        # same rule as `_decimate`: count-based buckets, each bucket's low and high, both ends kept) and only the kept
        # points cross to Python - as plain tuples, never ORM objects.
        from sqlalchemy import text as _text
        since_sql = "AND ts >= :since" if since is not None else ""
        params = {"pid": pid, "limit": int(limit), **({"since": int(since)} if since is not None else {})}
        async with self._sf() as session:
            if points and points > 0:
                n = (await session.execute(_text(
                    "SELECT count(*) FROM (SELECT 1 FROM equity_points WHERE portfolio_id = :pid " + since_sql
                    + " ORDER BY ts DESC LIMIT :limit) c"), params)).scalar() or 0
                if n > points:
                    rows = (await session.execute(_text(
                        "WITH w AS (SELECT ts, equity FROM equity_points WHERE portfolio_id = :pid " + since_sql
                        + " ORDER BY ts DESC LIMIT :limit),"
                        " b AS (SELECT ts, equity, ntile(:buckets) OVER (ORDER BY ts) AS nb,"
                        "       row_number() OVER (ORDER BY ts) AS rn, count(*) OVER () AS n FROM w),"
                        " lo AS (SELECT DISTINCT ON (nb) ts, equity FROM b ORDER BY nb, equity ASC, ts),"
                        " hi AS (SELECT DISTINCT ON (nb) ts, equity FROM b ORDER BY nb, equity DESC, ts),"
                        " ends AS (SELECT ts, equity FROM b WHERE rn = 1 OR rn = n)"
                        " SELECT DISTINCT ts, equity FROM (SELECT * FROM lo UNION ALL SELECT * FROM hi"
                        "  UNION ALL SELECT * FROM ends) x ORDER BY ts"),
                        {**params, "buckets": max(1, int(points) // 2)})).all()
                    return [[int(r[0]), round(float(r[1]), 2)] for r in rows]
            rows = (await session.execute(_text(
                "SELECT ts, equity FROM equity_points WHERE portfolio_id = :pid " + since_sql
                + " ORDER BY ts DESC LIMIT :limit"), params)).all()
        out = [[int(r[0]), round(float(r[1]), 2)] for r in reversed(rows)]
        return _decimate(out, points)

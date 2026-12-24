"""OrderManager: intent → risk gate → routing → lifecycle → projections.

Write-ahead discipline: the intent is journaled and persisted before anything
is routed, every risk verdict is journaled, and executor reports drive all
state transitions.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import inspect
import logging
import math
from collections.abc import Callable

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import bus as topics
from . import events as ev
from .brokers.base import BrokerOrder, ExecReport, Executor
from .bus import Bus
from .domain import OrderSide, OrderStatus, OrderType, TimeInForce, new_id
from .events import Journal
from .marketdata import QuoteCache
from .models import Execution, Order
from .options import occ
from .portfolio import PositionKeeper, publish_committed
from .risk import RiskGate


class SubmitUncertain(Exception):
    """The order was written ahead and handed to the venue, and the venue's answer never arrived (F, 2026-09-14):
    the outcome is UNKNOWN, not a failure. Carries the order id so the caller keeps the submission identity and
    the exposure reservation until the venue's records reconcile it. Never retried as a fresh order."""

    def __init__(self, order_id: str, cause: BaseException) -> None:
        super().__init__(f"submission outcome unknown for order {order_id}: {type(cause).__name__}: {cause}")
        self.order_id = order_id
        self.cause = cause

log = logging.getLogger('zargar.orders')


class BracketSpec(BaseModel):
    take_profit: float | None = None      # absolute price
    stop_loss: float | None = None        # absolute price
    take_profit_pct: float | None = None  # % offset from fill
    stop_loss_pct: float | None = None    # % offset from fill

    @property
    def empty(self) -> bool:
        return not any([self.take_profit, self.stop_loss, self.take_profit_pct, self.stop_loss_pct])


class OrderIntent(BaseModel):
    portfolio_id: str
    symbol: str
    sec_type: str = "STK"
    side: str
    qty: float = Field(gt=0)
    order_type: str = "LMT"
    limit_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    tif: str = "DAY"
    bracket: BracketSpec | None = None
    source: str = "manual"
    signal_id: str | None = None
    proposal_id: str | None = None
    technique_id: str | None = None   # registry id of the technique that raised it (source stays "technique")
    tags: list[str] = Field(default_factory=list)   # free-form exposure tags (e.g. source:xyz) — capped in RiskGate
    dry_run: bool = False
    client: str = "desktop"     # phone | tablet | desktop — set by the API from X-Zargar-Client;
    #                             phones are exit-only on real accounts (mobile.exit_only)
    reduce_only: bool = False   # an exit that only reduces exposure — RiskGate runs the
    #                             reduced (safety-only) check list so a stop/flatten is never
    #                             blocked by an entry cap, the rate/duplicate window, or the
    #                             daily-loss halt (see RiskGate.evaluate)

    @field_validator("symbol")
    @classmethod
    def _sym(cls, v: str) -> str:
        return occ.normalize(v)

    @field_validator("sec_type")
    @classmethod
    def _st(cls, v: str) -> str:
        v = (v or "STK").strip().upper()
        if v not in ("STK", "ETF", "OPT", "CASH"):
            raise ValueError(f"unsupported sec_type {v!r}")
        return v

    @field_validator("side")
    @classmethod
    def _side(cls, v: str) -> str:
        return OrderSide(v.upper()).value

    @field_validator("order_type")
    @classmethod
    def _ot(cls, v: str) -> str:
        return OrderType(v.upper()).value

    @field_validator("tif")
    @classmethod
    def _tif(cls, v: str) -> str:
        return TimeInForce(v.upper()).value


def order_dict(o: Order) -> dict:
    return {
        "id": o.id,
        "portfolioId": o.portfolio_id,
        "symbol": o.symbol,
        "secType": o.sec_type,
        "side": o.side,
        "qty": o.qty,
        "orderType": o.order_type,
        "limitPrice": o.limit_price,
        "stopPrice": o.stop_price,
        "tif": o.tif,
        "status": o.status,
        "filledQty": o.filled_qty,
        "avgFillPrice": o.avg_fill_price,
        "source": o.source,
        "technique": o.technique, "tags": list(o.tags or []),
        "parentId": o.parent_id,
        "ocaGroup": o.oca_group,
        "signalId": o.signal_id,
        "proposalId": o.proposal_id,
        "rejectReason": o.reject_reason,
        "bracket": o.bracket,
        "option": _option_block(o.symbol) if o.sec_type == "OPT" else None,
        "createdAt": o.created_at.isoformat() if o.created_at else None,
        "updatedAt": o.updated_at.isoformat() if o.updated_at else None,
    }


def _option_block(symbol: str) -> dict | None:
    o = occ.parse(symbol)
    return o.to_dict() if o else None


def derive_option_action(side: str, position_qty: float, qty: float) -> str:
    """BUY/SELL + current contract position -> the broker's open/close action.

    A BUY against a short position closes (never flips in one order); a SELL
    against a long position closes; anything else opens.
    """
    if side == "BUY":
        return "BUY_TO_CLOSE" if position_qty < -1e-9 else "BUY_TO_OPEN"
    return "SELL_TO_CLOSE" if position_qty > 1e-9 else "SELL_TO_OPEN"


# W1.8: marks a shadow book's CLOSING sell (shares, reduce-only, *_TO_CLOSE) so
# the fill-time clamp can tell it from an opening option leg
SHADOW_CLOSE_TAG = "shadow:close"

OPEN_STATUSES = (
    OrderStatus.SUBMITTED.value,
    OrderStatus.ACCEPTED.value,
    OrderStatus.PARTIALLY_FILLED.value,
)


def market_order_age(created: dt.datetime, now: dt.datetime) -> float:
    """Seconds a MARKET order has been live IN A REGULAR SESSION (2026-09-23, FIVN shadow order killed overnight).
    An order placed outside 09:30-close ET is meant to wait for the next open, so its clock starts there; before that
    open the age is negative (never stale). Inside a session it is simply now - created. Pure."""
    from zoneinfo import ZoneInfo

    from .marketstructure import market_calendar as mc
    et = ZoneInfo("America/New_York")
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    c = created.astimezone(et)
    d = c.date()
    open_t = dt.time(9, 30)
    close_min = mc.session_close_minutes(d) if mc.is_trading_day(d) else 0
    in_session = mc.is_trading_day(d) and open_t <= c.time() and (c.hour * 60 + c.minute) < close_min
    if in_session:
        start = created
    else:
        day = d if (mc.is_trading_day(d) and c.time() < open_t) else mc.next_trading_day(d)
        start = dt.datetime.combine(day, open_t, tzinfo=et)
    return (now - start).total_seconds()


class OrderManager:
    def __init__(
        self,
        session_factory: async_sessionmaker,
        bus: Bus,
        journal: Journal,
        risk: RiskGate,
        settings,
        positions: PositionKeeper,
        quotes: QuoteCache,
        executor_for: Callable[[dict | None], Executor | None],
        ensure_symbol,  # async Callable[[str], None] — make sure quotes flow
    ) -> None:
        self._sf = session_factory
        self._bus = bus
        self._journal = journal
        self._risk = risk
        self._settings = settings
        self._positions = positions
        self._quotes = quotes
        self._executor_for = executor_for
        self._ensure_symbol = ensure_symbol
        self._report_lock = asyncio.Lock()
        self._sell_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.retired = frozenset()
        self.paired = False
        self.gateway_block = lambda portfolio: None
        # set by the PositionManager: a fully filled entry that a managed position
        # already owns spawns NO bracket children (one exit authority, 2026-09-15)
        self.bracket_guard: Callable[[str], bool] | None = None
        # venue capability gate for option orders: portfolio_id -> (ok, reason);
        # the engine points this at OptionsService.allows_options
        self.option_gate: Callable[[str], tuple[bool, str]] | None = None

    def _held_long(self, portfolio_id: str, symbol: str, sec_type: str) -> float:
        sym = occ.normalize(symbol) if sec_type == "OPT" else symbol
        return max(0.0, float(self._positions.position_qty(portfolio_id, sym, sec_type) or 0.0))

    async def _shadow_sell_room(self, portfolio_id: str, symbol: str, sec_type: str) -> float:
        """Clamp shadow closes to holdings before the shared reservation check."""
        return self._held_long(portfolio_id, symbol, sec_type)

    def option_action(self, portfolio_id: str, symbol: str, side: str, qty: float) -> str:
        pos = self._positions.position_qty(portfolio_id, occ.normalize(symbol), "OPT")
        return derive_option_action(side.upper(), pos, qty)

    # ------------------------------------------------------------------ place
    @staticmethod
    def _kind_mismatch(kind: str, executor, *, reduce_only: bool) -> str | None:
        """review B2 (2026-10-04): a PAPER book only routes to a paper account and a LIVE book only to a live one -
        the gateway port alone must never decide whose money trades. Unknown account type refuses new entries (exits
        are allowed so a held position can always be closed). Shared by place() and account_mismatch()."""
        _ak = getattr(executor, "account_kind", None)
        if callable(_ak) and kind in ("paper", "live"):
            ak = _ak()
            if ak != kind and not (ak is None and reduce_only):
                return (f"account type mismatch: a '{kind}' book cannot route to an IBKR "
                        f"{ak or 'unknown'} account (check the gateway login / port)")
        return None

    def account_mismatch(self, portfolio_id: str) -> str | None:
        """Would an EXIT for this book be refused for the account type right now? (2026-11-19) The position manager
        asks before it starts an exit, so it holds instead of looping on a refusal that cannot clear."""
        portfolio = self._positions.portfolio(portfolio_id) or {}
        kind = portfolio.get("kind")
        if kind not in ("paper", "live"):
            return None
        try:
            executor = self._executor_for(portfolio)
        except Exception:                                      # noqa: BLE001
            return None
        if executor is None or not (getattr(executor, "connected", True)
                                    or getattr(executor, "exits_when_degraded", False)):
            # 2026-11-20: after a reboot with IB Gateway logged out, the paper book's MRNA exit was refused "no
            # connected execution venue" 59 times in 15 minutes (a push each). No venue = the exit cannot leave;
            # the manager holds it the same way and it runs once the gateway is back.
            return f"no connected execution venue for '{kind}' portfolio (gateway logged out?)"
        return self._kind_mismatch(kind, executor, reduce_only=True)

    def entry_block(self, portfolio, *techniques):
        if self.retired.intersection(techniques):
            return "Technique retired. Only exits are permitted."
        if "scout" in techniques and portfolio.get("kind") == "live":
            return "Scout cannot submit directly to a real account. Use a confirmed standing authorization."
        mode = self._settings.get("trading.mode", "practice")
        kind = portfolio["kind"]
        allowed = kind in ("shadow", "sim") and mode in ("practice", "live")
        if kind == "paper":
            paper = self._settings.get("trading.paper_mode", "follow")
            allowed = paper == "on" or (paper == "follow" and not self.paired and mode == "live")
            if paper == "scout":
                allowed = (self.paired and techniques == ("scout",)
                           and self._settings.get("techniques.scout.paper_enabled") is True
                           and bool(portfolio.get("id"))
                           and portfolio["id"] == self._settings.get("techniques.scout.paper_portfolio_id")
                           == self._settings.get("ibkr.paper_portfolio_id"))
                if not allowed:
                    return "Independent paper entries are restricted to Scout on its linked paper account"
        elif kind == "live":
            allowed = mode == "live"
        if not allowed:
            return f"trading.mode={mode} blocks orders on a '{kind}' portfolio"
        return self.gateway_block(portfolio)

    def sell_lock(self, pid: str, symbol: str):
        return self._sell_locks.setdefault((pid, symbol.upper()), asyncio.Lock())

    async def sell_available(self, pid: str, symbol: str, exclude=None) -> float:
        """Uncertain, NEW and cancel-pending sells retain their unfilled shares."""
        terminal = [s.value for s in OrderStatus if s.is_terminal]
        async with self._report_lock, self._sf() as session:
            sells = (await session.execute(select(Order.id, Order.qty, Order.filled_qty, Order.oca_group,
                                                   Order.source, Order.status, Order.parent_id).where(
                Order.portfolio_id == pid, Order.symbol == symbol, Order.sec_type == "STK",
                Order.side == "SELL", Order.status.notin_(terminal)))).all()
            # Only native mutually exclusive brackets share a reservation. SnapTrade
            # sends standalone orders. Unknown legs always reserve independently.
            book = self._positions.portfolio(pid) or {}
            native = book.get("kind") in ("sim", "shadow") or book.get("venue") == "ibkr"
            groups = {}
            reserved = 0.0
            for oid, qty, filled, group, source, status, parent in sells:
                if oid == exclude:
                    continue
                left = max(0, qty - (filled or 0))
                if native and group and source == "bracket" and status in ("ACCEPTED", "PARTIALLY_FILLED"):
                    groups[group, parent] = max(groups.get((group, parent), 0), left)
                else:
                    reserved += left
            reserved += sum(groups.values())
            return max(0.0, self._held_long(pid, symbol, "STK") - reserved)

    async def place(self, intent: OrderIntent, *, before_submit: Callable[[], None] | None = None,
                    exit_order_id: str | None = None) -> dict:
        if exit_order_id and not (intent.source == "exit_plan" and intent.side == "SELL"
                                  and intent.sec_type == "STK" and intent.reduce_only):
            raise ValueError("Invalid exit intent")
        await self._ensure_symbol(intent.symbol)
        if intent.sec_type == "STK" and intent.side == "SELL":
            async with self.sell_lock(intent.portfolio_id, intent.symbol):
                # Shadow time sweeps historically closed through both resting
                # bracket children. Retire those simulated legs first. Dry runs,
                # partial closes and broker accounts never cancel other orders.
                if (intent.reduce_only and not intent.dry_run and intent.order_type == "MKT"
                        and (self._positions.portfolio(intent.portfolio_id) or {}).get("kind") == "shadow"
                        and intent.qty >= self._held_long(intent.portfolio_id, intent.symbol, "STK")):
                    async with self._sf() as session:
                        children = list(await session.scalars(select(Order.id).where(
                            Order.portfolio_id == intent.portfolio_id, Order.symbol == intent.symbol,
                            Order.side == "SELL", Order.sec_type == "STK", Order.source == "bracket",
                            Order.parent_id.is_not(None), Order.status.in_(OPEN_STATUSES))))
                    for child in children:
                        await self.cancel(child)
                room = await self.sell_available(intent.portfolio_id, intent.symbol)
                if intent.reduce_only and intent.source in ("standing", "exit_plan") and 1 <= room < intent.qty:
                    intent = intent.model_copy(update={"qty": float(math.floor(room))})
                return await self._place_locked(intent, before_submit, room, exit_order_id)
        return await self._place_locked(intent, before_submit)

    async def _place_locked(self, intent, before_submit, sell_room=None, exit_order_id=None) -> dict:
        portfolio = self._positions.portfolio(intent.portfolio_id)
        if portfolio is None:
            raise ValueError(f"unknown portfolio: {intent.portfolio_id}")

        is_option = intent.sec_type == "OPT"
        if is_option and not occ.is_occ(intent.symbol):
            raise ValueError(f"{intent.symbol!r} is not an OCC option symbol")
        option_action = (
            self.option_action(intent.portfolio_id, intent.symbol, intent.side, intent.qty)
            if is_option else None)
        if is_option and option_action.endswith("_TO_CLOSE"):
            held = abs(self._positions.position_qty(intent.portfolio_id, intent.symbol, "OPT"))
            if intent.qty > held + 1e-9:
                raise ValueError(
                    f"closing {intent.qty:g} contracts but only {held:g} held - "
                    "split into a close and a separate open")
        # W1.8 (2026-10-02 review, D9): a SHADOW book never goes short through a
        # sell that has no lot behind it ("Shadow: tt" 1 sell / 11 units, "Shadow:
        # ab (armed)" 2 sells / 16 units). A shadow closing sell (shares — shadow
        # books never short shares — a reduce-only exit, or an option *_TO_CLOSE)
        # is capped at the held quantity; zero held = no order, journaled (a
        # second resting sell is clamped at fill time). Opening option legs (a spread's short leg,
        # SELL_TO_OPEN) are untouched.
        shadow_close = (portfolio.get("kind") == "shadow" and intent.side == "SELL"
                        and (intent.sec_type == "STK" or intent.reduce_only
                             or (option_action or "").endswith("_TO_CLOSE")))
        shadow_capped_from = None
        shadow_refused = None
        if shadow_close:
            room = await self._shadow_sell_room(intent.portfolio_id, intent.symbol, intent.sec_type)
            if room <= 1e-9:
                shadow_refused = {
                    "symbol": intent.symbol, "secType": intent.sec_type, "qty": intent.qty,
                    "held": self._held_long(intent.portfolio_id, intent.symbol, intent.sec_type),
                    "room": max(room, 0.0), "signalId": intent.signal_id, "source": intent.source,
                    "phase": "place",
                    "reason": "shadow book holds no lot to sell - nothing ordered (never a phantom short)"}
            elif intent.qty > room + 1e-9:
                shadow_capped_from = float(intent.qty)
                intent = intent.model_copy(update={"qty": float(room)})
        order = Order(
            id=exit_order_id or new_id(),
            portfolio_id=intent.portfolio_id,
            symbol=intent.symbol,
            sec_type=intent.sec_type,
            side=intent.side,
            qty=intent.qty,
            order_type=intent.order_type,
            limit_price=intent.limit_price,
            technique=intent.technique_id,
            tags=list(intent.tags or []) + ([SHADOW_CLOSE_TAG] if shadow_close else []),
            stop_price=intent.stop_price,
            tif=intent.tif,
            status=OrderStatus.NEW.value,
            source=intent.source,
            signal_id=intent.signal_id,
            proposal_id=intent.proposal_id,
            bracket=intent.bracket.model_dump() if intent.bracket and not intent.bracket.empty else None,
        )
        async with self._sf() as session:
            session.add(order)
            await session.commit()
        await self._journal.append(
            ev.ORDER_INTENT_CREATED, {**order_dict(order), "optionAction": option_action,
                                      **({"shadowCappedFrom": shadow_capped_from}
                                         if shadow_capped_from is not None else {})},
            aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
        extra_out = {"optionAction": option_action} if option_action else {}
        if shadow_refused is not None:
            await self._journal.append(
                ev.SHADOW_SELL_REFUSED, {**shadow_refused, "orderId": order.id},
                aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
            return await self._transition(
                order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                reject_reason="shadow book holds no lot to sell (no phantom short)",
                extra=extra_out or None)

        # ---- risk gate -----------------------------------------------------
        class _P:  # RiskGate uses the authoritative account kind and venue.
            kind = portfolio["kind"]
            venue = portfolio.get("venue")
        verdict = await self._risk.evaluate(intent, _P)
        if sell_room is not None and intent.qty > sell_room + 1e-9:
            from .risk import RiskCheck, RiskVerdict
            verdict = RiskVerdict(passed=False, checks=[*verdict.checks, RiskCheck(
                "sell_available", False, f"Only {sell_room:g} uncommitted shares available")])
        await self._journal.append(
            ev.RISK_CHECK_PASSED if verdict.passed else ev.RISK_CHECK_FAILED,
            verdict.to_dict(),
            aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
        if not verdict.passed:
            reason = "; ".join(c.detail or c.name for c in verdict.failures)
            return await self._transition(
                order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                reject_reason=reason, extra={"risk": verdict.to_dict(), **extra_out})

        # Venue capability: only brokerages verified to accept option orders via
        # SnapTrade get them (Wealthsimple returns code 1156 - never discover
        # that with a real order). Checked before the dry-run short-circuit so
        # the confirm dialog's pre-flight shows it.
        if (is_option and portfolio.get("venue") == "snaptrade"
                and portfolio["kind"] in ("live", "paper") and self.option_gate is not None):
            ok, why = self.option_gate(intent.portfolio_id)
            if not ok:
                return await self._transition(
                    order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                    reject_reason=f"options unavailable on this account: {why}",
                    extra={"risk": verdict.to_dict(), **extra_out})

        # Venue capability check before the dry-run short-circuit so a
        # pre-flight dry run surfaces it in the confirm dialog too.
        if (order.bracket and portfolio.get("venue") == "snaptrade"
                and not bool(self._settings.get("snaptrade.allow_brackets", False))):
            return await self._transition(
                order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                reject_reason="bracket orders are not supported on SnapTrade venues")

        # ---- routing gate ----------------------------------------------------
        kind = portfolio["kind"]
        if intent.dry_run:
            est = self._estimate_price(intent)
            return await self._transition(
                order.id, OrderStatus.DRY_RUN, ev.ORDER_DRY_RUN,
                extra={"estimatedPrice": est, "risk": verdict.to_dict(), **extra_out})
        # Dry runs never consume rate/duplicate budget (a confirm-dialog
        # pre-flight would otherwise block the real submit that follows).
        # Reduce-only exits are also exempt: a stop/flatten must never be
        # throttled by the very budget that protects entries.
        if not intent.reduce_only:
            self._risk.note_submission(intent.symbol, intent.side, intent.qty,
                                       intent.order_type, portfolio_id=intent.portfolio_id)
            if intent.side == "BUY" and not intent.reduce_only:
                px = intent.limit_price or intent.stop_price or 0.0
                mult = 100.0 if intent.sec_type == "OPT" else 1.0
                self._risk.note_exposure(intent, float(intent.qty) * float(px or 0.0) * mult)
        block = None if intent.reduce_only else self.entry_block(portfolio, intent.technique_id)
        if block:
            return await self._transition(order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                          reject_reason=block)
        executor = self._executor_for(portfolio)
        # 2026-10-13: a venue whose health flag is only "the last status poll failed" (SnapTrade: stateless HTTP,
        # rate-limited polls) opts in to still being handed a CLOSING order - a throttled poll must never trap a
        # held position. The submit itself reports a real refusal. Entries keep the strict check.
        degraded_exit = (intent.reduce_only and executor is not None
                         and getattr(executor, "exits_when_degraded", False))
        if executor is None or not (executor.connected or degraded_exit):
            return await self._transition(
                order.id, OrderStatus.REJECTED, ev.ORDER_REJECTED,
                reject_reason=f"no connected execution venue for '{kind}' portfolio")
        # review B2 (2026-10-04): a PAPER book only routes to a paper account and a LIVE book only to a live one -
        # the gateway port alone must never decide whose money trades. Unknown account type refuses new entries
        # (exits are allowed so a held position can always be closed).
        why = self._kind_mismatch(kind, executor, reduce_only=intent.reduce_only)
        if why:
            return await self._transition(order.id, OrderStatus.REJECTED, ev.ORDER_REJECTED, reject_reason=why)

        result = await self._transition(order.id, OrderStatus.SUBMITTED, ev.ORDER_SUBMITTED,
                                        extra=extra_out or None)
        # Optional server-owned entry authority. No await is permitted between
        # this check and executor.submit; the preceding risk/journal/DB work can
        # otherwise outlive a technique's executable quote or policy evidence.
        # Protective exits never depend on an entry-only guard.
        if not intent.reduce_only:
            block = self.entry_block(portfolio, intent.technique_id)
            if block:
                return await self._transition(order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                              reject_reason=block)
        if sell_room is not None:
            available = await self.sell_available(intent.portfolio_id, intent.symbol, order.id)
            if intent.qty > available + 1e-9:
                return await self._transition(order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                              reject_reason="Available shares changed before submission")
        if before_submit is not None and (not intent.reduce_only or intent.source == "exit_plan"):
            try:
                checked = before_submit()
                if inspect.isawaitable(checked):
                    if inspect.iscoroutine(checked):
                        checked.close()
                    raise TypeError('before_submit must be synchronous')
                if checked is not None:
                    raise TypeError('before_submit must return None or raise')
            except Exception as exc:  # noqa: BLE001 - known pre-routing failure, never an ambiguous broker outcome
                return await self._transition(order.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                    reject_reason=f'Pre-submit validation failed: {exc}',
                    extra={'beforeSubmitRejected': True, **extra_out})
        def final_gateway_check():
            if intent.reduce_only:
                if before_submit is not None:
                    before_submit()
                return
            reason = self.entry_block(portfolio, intent.technique_id)
            if reason:
                raise ValueError(reason)
            if before_submit is not None and (intent.source == "standing" or intent.technique_id == "scout"):
                before_submit()

        try:
            await executor.submit(BrokerOrder(
                preflight=final_gateway_check if (self.paired and not intent.reduce_only) or intent.source == "exit_plan" else None,
                id=order.id, symbol=order.symbol, sec_type=order.sec_type,
                side=OrderSide(order.side), qty=order.qty,
                order_type=OrderType(order.order_type),
                limit_price=order.limit_price, stop_price=order.stop_price,
                tif=TimeInForce(order.tif), portfolio_id=order.portfolio_id,
                option_action=option_action,
            ))
        except Exception as exc:  # noqa: BLE001 - past this point a failure is an UNKNOWN outcome, never "not sent"
            raise SubmitUncertain(order.id, exc) from exc
        return result

    def _estimate_price(self, intent: OrderIntent) -> float | None:
        q = self._quotes.get(intent.symbol)
        if q is None:
            return intent.limit_price
        if intent.order_type == "MKT":
            return q.ask if intent.side == "BUY" else q.bid
        return intent.limit_price

    # ------------------------------------------------------------- native spreads
    async def place_spread(self, long_intent: OrderIntent, short_intent: OrderIntent, *,
                           net_limit: float, max_loss: float, gid: str) -> dict:
        """NATIVE defined-risk spread (NEXT-GAPS M): both legs written ahead as
        Order rows, ONE RiskGate verdict on the structure's max loss
        (`evaluate_spread`), ONE combined venue submit (`executor.submit_mleg`).
        This is not a side-door: write-ahead, journaled, risk-gated, kill-switch
        honoring — the same guarantees as `place`, applied to the pair as the
        unit the venue actually executes."""
        intents = [long_intent, short_intent]
        pid = long_intent.portfolio_id
        if short_intent.portfolio_id != pid:
            raise ValueError("spread legs must share a portfolio")
        portfolio = self._positions.portfolio(pid)
        if portfolio is None:
            raise ValueError(f"unknown portfolio: {pid}")
        rows: list[Order] = []
        async with self._sf() as session:
            for it in intents:
                o = Order(id=new_id(), portfolio_id=pid, symbol=it.symbol,
                          sec_type="OPT", side=it.side, qty=it.qty,
                          order_type="LMT", limit_price=it.limit_price,
                          technique=it.technique_id, tags=list(it.tags or []),
                          tif=it.tif, status=OrderStatus.NEW.value, source=it.source,
                          signal_id=it.signal_id, oca_group=gid)
                session.add(o)
                rows.append(o)
            await session.commit()
        for o in rows:
            await self._journal.append(ev.ORDER_INTENT_CREATED,
                                       {**order_dict(o), "mlegGroup": gid,
                                        "netLimit": net_limit, "maxLoss": max_loss},
                                       aggregate_type="order", aggregate_id=o.id,
                                       portfolio_id=pid)

        class _P:
            kind = portfolio["kind"]
        verdict = await self._risk.evaluate_spread(intents, _P, max_loss=max_loss)
        for o in rows:
            await self._journal.append(
                ev.RISK_CHECK_PASSED if verdict.passed else ev.RISK_CHECK_FAILED,
                verdict.to_dict(), aggregate_type="order", aggregate_id=o.id,
                portfolio_id=pid)
        if not verdict.passed:
            reason = "; ".join(c.detail or c.name for c in verdict.failures)
            out = [await self._transition(o.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                          reject_reason=reason,
                                          extra={"risk": verdict.to_dict()}) for o in rows]
            return {"gid": gid, "legs": out, "status": "REJECTED_RISK", "reason": reason}

        _closing = bool(long_intent.reduce_only and short_intent.reduce_only)
        reason = None if _closing else self.entry_block(portfolio, long_intent.technique_id, short_intent.technique_id)
        if reason:
            out = [await self._transition(o.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                          reject_reason=reason) for o in rows]
            return {"gid": gid, "legs": out, "status": "REJECTED_RISK", "reason": reason}
        executor = self._executor_for(portfolio)
        if executor is None or not executor.connected or not getattr(executor, "supports_mleg", False):
            reason = "no connected venue with native multi-leg support"
            out = [await self._transition(o.id, OrderStatus.REJECTED, ev.ORDER_REJECTED,
                                          reject_reason=reason) for o in rows]
            return {"gid": gid, "legs": out, "status": "REJECTED", "reason": reason}
        self._risk.note_submission(long_intent.symbol, long_intent.side,
                                   long_intent.qty, long_intent.order_type,
                                   portfolio_id=long_intent.portfolio_id)
        out = []
        for o in rows:
            out.append(await self._transition(o.id, OrderStatus.SUBMITTED, ev.ORDER_SUBMITTED,
                                              extra={"mlegGroup": gid}))
        brokers = [BrokerOrder(
            id=o.id, symbol=o.symbol, sec_type="OPT", side=OrderSide(o.side), qty=o.qty,
            order_type=OrderType(o.order_type), limit_price=o.limit_price,
            tif=TimeInForce(o.tif), portfolio_id=pid,
            option_action=("BUY_TO_OPEN" if o.side == "BUY" else "SELL_TO_OPEN"),
        ) for o in rows]
        net = net_limit
        reason = None if _closing else self.entry_block(portfolio, long_intent.technique_id, short_intent.technique_id)
        if reason:
            out = [await self._transition(o.id, OrderStatus.REJECTED_RISK, ev.ORDER_REJECTED,
                                          reject_reason=reason) for o in rows]
            return {"gid": gid, "legs": out, "status": "REJECTED_RISK", "reason": reason}
        try:
            await executor.submit_mleg(brokers, net_limit=net,
                                       price_effect=("DEBIT" if net > 0 else "CREDIT"), gid=gid)
        except Exception as exc:
            # the venue choked on the COMBINED order: the legs never reached it.
            # Mark them REJECTED (which also frees the duplicate-window slot) so
            # the verified leg-sequencing fallback can place the same legs —
            # they used to linger SUBMITTED and the fallback's long leg was
            # blocked as an "identical order" (found 2026-09-01, un-breaking
            # the duplicate guard).
            for o in rows:
                try:
                    await self._transition(o.id, OrderStatus.REJECTED, ev.ORDER_REJECTED,
                                           reject_reason=f"mleg submit failed: {exc}")
                except Exception:
                    log.exception("mleg leg cleanup failed for %s", o.id)
            raise
        return {"gid": gid, "legs": out, "status": "SUBMITTED"}

    # ------------------------------------------------------------------ cancel
    async def cancel(self, order_id: str) -> dict:
        async with self._sf() as session:
            order = await session.get(Order, order_id)
        if order is None:
            raise ValueError(f"unknown order: {order_id}")
        if order.status in OPEN_STATUSES:
            portfolio = self._positions.portfolio(order.portfolio_id) or {}
            executor = self._executor_for(portfolio)
            if executor is not None:
                held = await executor.cancel(order_id)
                if held is not False:
                    return order_dict(order)  # final state arrives via report
                if portfolio.get("kind") not in ("sim", "shadow"):
                    # A different session can see no local trade while the broker
                    # still holds a GTC stop. Only a venue report can retire it.
                    reason = "Order missing from the connected executor. Verify broker status."
                    await self._journal.append(ev.ORDER_CANCEL_UNCONFIRMED,
                                               {"orderId": order_id, "symbol": order.symbol, "reason": reason},
                                               aggregate_type="order", aggregate_id=order_id,
                                               portfolio_id=order.portfolio_id)
                    async with self._sf() as session:
                        current = await session.get(Order, order_id)
                    result = order_dict(current)
                    if current.status in OPEN_STATUSES:
                        result["cancelWarning"] = reason
                    return result
                # A lost simulated order cannot fill outside this process.
                return await self._transition(order_id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED,
                                              reject_reason="not held by the executor (restart) - cancelled")
            elif portfolio.get("kind") in ("paper", "live"):
                result = order_dict(order)
                result["cancelWarning"] = "No connected executor. Verify broker status."
                return result
        if order.status == OrderStatus.NEW.value:
            return await self._transition(order_id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED)
        return order_dict(order)

    # ------------------------------------------------------------- reports
    async def on_report(self, report: ExecReport) -> None:
        # NOTE: bracket children are spawned OUTSIDE the lock. Submitting a
        # child emits its "accepted" report synchronously (sim, and any venue
        # that acks in-band), which re-enters this method — doing that while
        # holding the non-reentrant lock deadlocked the whole report pipeline
        # (found 2026-08-27 by the tip-runner rig; latent since day one).
        bracket_parent = None
        shadow_cancels: list[str] = []
        async with self._report_lock:
            if report.kind == "fill":
                # W1.8: a shadow closing sell can never fill past the held lot
                report, shadow_cancels = await self._shadow_clamp_fill(report)
            if report is None:
                pass
            elif report.kind == "accepted":
                await self._transition(report.order_id, OrderStatus.ACCEPTED, ev.ORDER_ACCEPTED)
            elif report.kind == "fill":
                bracket_parent = await self._apply_fill(report)
            elif report.kind == "cancelled":
                await self._transition(report.order_id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED,
                                       extra={"reason": report.reason})
            elif report.kind == "rejected":
                await self._transition(report.order_id, OrderStatus.REJECTED, ev.ORDER_REJECTED,
                                       reject_reason=report.reason)
            elif report.kind == "expired":
                await self._transition(report.order_id, OrderStatus.EXPIRED, ev.ORDER_EXPIRED)
            elif report.kind == "fill_waiting":
                async with self._sf() as session:
                    order = await session.get(Order, report.order_id)
                if order is not None:
                    await self._journal.append("SimFillWaiting", {"reason": report.reason, "evidence": report.evidence},
                        aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
        # outside the lock: a sim cancel emits its report in-band (re-enters here)
        for oid in shadow_cancels:
            with contextlib.suppress(Exception):
                await self.cancel(oid)
        if bracket_parent is not None:
            guard = self.bracket_guard
            owned = False
            if guard is not None:
                with contextlib.suppress(Exception):
                    owned = bool(guard(bracket_parent.id))
            if owned:
                await self._journal.append(
                    ev.ORDER_BRACKET_SKIPPED,
                    {"reason": "a managed position already owns this entry - its exits are the manager's",
                     "bracket": bracket_parent.bracket},
                    aggregate_type="order", aggregate_id=bracket_parent.id, portfolio_id=bracket_parent.portfolio_id)
            else:
                await self._spawn_bracket_children(bracket_parent)

    async def _shadow_clamp_fill(self, report: ExecReport) -> tuple[ExecReport | None, list[str]]:
        """W1.8 fill-time guarantee for SHADOW books: a closing sell (shares,
        a bracket child, or one tagged `shadow:close` at placement) fills at
        most the held long quantity. Nothing held = the fill is not booked
        (journaled `ShadowSellRefused`) and the order is cancelled; a partial
        excess is clamped and the remainder cancelled. When a closing sell
        takes the lot flat, the book's other resting sells of that symbol are
        cancelled too (a dangling bracket child would otherwise short later).
        Returns the (possibly clamped) report — None when nothing is booked —
        and the order ids to cancel OUTSIDE the report lock."""
        async with self._sf() as session:
            # A replay must not even clamp a shadow lot or cancel siblings.
            if await session.get(Execution, report.exec_id) is not None:
                return None, []
            order = await session.get(Order, report.order_id)
        if order is None or order.side != "SELL":
            return report, []
        portfolio = self._positions.portfolio(order.portfolio_id) or {}
        if portfolio.get("kind") != "shadow":
            return report, []
        closing = (order.sec_type == "STK" or bool(order.parent_id)
                   or SHADOW_CLOSE_TAG in (order.tags or []))
        if not closing:
            return report, []
        held = self._held_long(order.portfolio_id, order.symbol, order.sec_type)
        cancels: list[str] = []
        if report.fill_qty > held + 1e-9:
            await self._journal.append(
                ev.SHADOW_SELL_REFUSED,
                {"orderId": order.id, "symbol": order.symbol, "secType": order.sec_type,
                 "fillQty": report.fill_qty, "held": held, "bookedQty": held,
                 "parentId": order.parent_id, "phase": "fill",
                 "reason": ("shadow book holds no lot to sell - fill not booked" if held <= 1e-9
                            else "fill clamped to the held lot - remainder cancelled")},
                aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
            cancels.append(order.id)
            if held <= 1e-9:
                return None, cancels
            import dataclasses
            report = dataclasses.replace(report, fill_qty=held)
        if held - report.fill_qty <= 1e-9:
            async with self._sf() as session:
                rows = (await session.execute(select(Order).where(
                    Order.portfolio_id == order.portfolio_id, Order.symbol == order.symbol,
                    Order.side == "SELL", Order.id != order.id,
                    Order.status.in_(OPEN_STATUSES)))).scalars().all()
            for o in rows:
                if (o.sec_type == "STK" or o.parent_id or SHADOW_CLOSE_TAG in (o.tags or [])) \
                        and o.id not in cancels:
                    cancels.append(o.id)
        return report, cancels

    async def _apply_fill(self, report: ExecReport) -> Order | None:
        """Apply one fill. Returns the parent Order when its bracket children
        should be spawned (fully filled, has a bracket, not itself a child) —
        the caller spawns them outside the report lock."""
        async with self._sf() as session:
            order = await session.get(Order, report.order_id, with_for_update=True)
            if order is None:
                return
            if await session.get(Execution, report.exec_id) is not None:
                return
            async with self._positions.write_locks[order.portfolio_id]:
                exec_row = Execution(
                    id=report.exec_id, order_id=order.id, portfolio_id=order.portfolio_id,
                    symbol=order.symbol, side=order.side, qty=report.fill_qty,
                    price=report.fill_price, commission=report.commission,
                    ts=dt.datetime.fromtimestamp(report.ts/1000, dt.UTC),
                )
                session.add(exec_row)
                if report.evidence:
                    from .models import ExecutionEvidence
                    await session.flush()
                    session.add(ExecutionEvidence(execution_id=report.exec_id, evidence=report.evidence))
                prev_filled = order.filled_qty or 0.0
                prev_avg = order.avg_fill_price or 0.0
                new_filled = prev_filled + report.fill_qty
                order.avg_fill_price = (
                    (prev_filled * prev_avg + report.fill_qty * report.fill_price) / new_filled
                    if new_filled > 0 else None)
                order.filled_qty = new_filled
                fully = new_filled >= order.qty - 1e-9
                order.status = OrderStatus.FILLED.value if fully else OrderStatus.PARTIALLY_FILLED.value
                change = await self._positions.stage_fill(
                    session, order.portfolio_id, order.symbol, order.sec_type, order.side,
                    report.fill_qty, report.fill_price, report.commission)
                metadata = dict(aggregate_type="order", aggregate_id=order.id, portfolio_id=order.portfolio_id)
                fill_event = self._journal.stage(session, ev.ORDER_FILL, {
                    "qty": report.fill_qty, "price": report.fill_price, "commission": report.commission,
                    "executionId": report.exec_id, "executedAt": report.ts, "evidence": report.evidence}, **metadata)
                done_event = self._journal.stage(session, ev.ORDER_FILLED,
                    {"avgFillPrice": order.avg_fill_price, "qty": order.filled_qty}, **metadata) if fully else None
                await session.commit()
                # No await between commit and updating the hot risk mirror.
                self._positions.apply_committed_fill(change)
                publish_committed(self._journal.publish, fill_event)
                if done_event is not None:
                    publish_committed(self._journal.publish, done_event)
                odict = order_dict(order)

        publish_committed(self._bus.publish, topics.EXECUTIONS, {
            "id": report.exec_id, "orderId": order.id, "portfolioId": order.portfolio_id,
            "symbol": order.symbol, "side": order.side, "qty": report.fill_qty,
            "price": report.fill_price, "commission": report.commission, "ts": report.ts,
        })
        publish_committed(self._bus.publish, topics.ORDERS, odict)

        if fully and order.bracket and not order.parent_id:
            return order          # caller spawns the children OUTSIDE the report lock
        return None

    async def _spawn_bracket_children(self, parent: Order) -> None:
        if parent.sec_type == "STK" and parent.side == "BUY":
            async with self.sell_lock(parent.portfolio_id, parent.symbol):
                if await self.sell_available(parent.portfolio_id, parent.symbol) < parent.filled_qty:
                    await self._journal.append(ev.ORDER_BRACKET_SKIPPED,
                        {"reason": "Shares already committed to another exit"},
                        aggregate_type="order", aggregate_id=parent.id, portfolio_id=parent.portfolio_id)
                    return
                await self._bracket_locked(parent)
                return
        await self._bracket_locked(parent)

    async def _bracket_locked(self, parent: Order) -> None:
        spec = BracketSpec(**parent.bracket)
        fill = parent.avg_fill_price or parent.limit_price or 0.0
        if fill <= 0:
            return
        long = parent.side == "BUY"
        sign = 1 if long else -1
        tp = spec.take_profit or (
            round(fill * (1 + sign * spec.take_profit_pct / 100), 2) if spec.take_profit_pct else None)
        sl = spec.stop_loss or (
            round(fill * (1 - sign * spec.stop_loss_pct / 100), 2) if spec.stop_loss_pct else None)
        child_side = "SELL" if long else "BUY"
        oca = f"oca-{parent.id[:12]}"
        portfolio = self._positions.portfolio(parent.portfolio_id) or {}
        executor = self._executor_for(portfolio)
        children: list[Order] = []
        if tp:
            children.append(Order(
                id=new_id(), portfolio_id=parent.portfolio_id, symbol=parent.symbol,
                sec_type=parent.sec_type, side=child_side, qty=parent.filled_qty,
                order_type="LMT", limit_price=tp, tif="GTC",
                status=OrderStatus.SUBMITTED.value, source="bracket",
                parent_id=parent.id, oca_group=oca))
        child_action = None
        if parent.sec_type == "OPT":
            child_action = "SELL_TO_CLOSE" if long else "BUY_TO_CLOSE"
        if sl:
            children.append(Order(
                id=new_id(), portfolio_id=parent.portfolio_id, symbol=parent.symbol,
                sec_type=parent.sec_type, side=child_side, qty=parent.filled_qty,
                order_type="STP", stop_price=sl, tif="GTC",
                status=OrderStatus.SUBMITTED.value, source="bracket",
                parent_id=parent.id, oca_group=oca))
        if not children:
            return
        async with self._sf() as session:
            session.add_all(children)
            await session.commit()
        for child in children:
            await self._journal.append(
                ev.ORDER_INTENT_CREATED, order_dict(child),
                aggregate_type="order", aggregate_id=child.id, portfolio_id=child.portfolio_id)
            self._bus.publish(topics.ORDERS, order_dict(child))
            if executor is not None and executor.connected:
                await executor.submit(BrokerOrder(
                    id=child.id, symbol=child.symbol, sec_type=child.sec_type,
                    side=OrderSide(child.side), qty=child.qty,
                    order_type=OrderType(child.order_type),
                    limit_price=child.limit_price, stop_price=child.stop_price,
                    tif=TimeInForce(child.tif), oca_group=oca, parent_id=parent.id,
                    portfolio_id=child.portfolio_id, option_action=child_action,
                ))

    # ------------------------------------------------------------------ util
    async def _transition(
        self,
        order_id: str,
        status: OrderStatus,
        event_type: str,
        *,
        reject_reason: str | None = None,
        extra: dict | None = None,
    ) -> dict:
        async with self._sf() as session:
            order = await session.get(Order, order_id)
            if order is None:
                return {}
            if OrderStatus(order.status).is_terminal and status != OrderStatus(order.status):
                return order_dict(order)  # never regress a terminal order
            order.status = status.value
            if reject_reason:
                order.reject_reason = reject_reason
            await session.commit()
            odict = order_dict(order)
        if status in (OrderStatus.REJECTED, OrderStatus.REJECTED_RISK):
            # a rejected order never became exposure — free its duplicate-window
            # slot so a deliberate resubmit (spread fallback, retry) can pass
            try:
                self._risk.forget_submission(odict["symbol"], odict["side"], odict["qty"],
                                             odict["orderType"],
                                             portfolio_id=odict.get("portfolioId", ""))
            except Exception:   # never let bookkeeping break a transition
                log.debug("forget_submission failed", exc_info=True)
        payload = {"status": status.value}
        if reject_reason:
            payload["reason"] = reject_reason
        if extra:
            payload.update(extra)
        await self._journal.append(
            event_type, payload,
            aggregate_type="order", aggregate_id=order_id, portfolio_id=odict.get("portfolioId"))
        self._bus.publish(topics.ORDERS, odict)
        # extra (risk verdict, estimated price) rides the API response only —
        # the UI shows failed checks and the confirm dialog's pre-flight result.
        return {**odict, **(extra or {})}

    # ------------------------------------------------------------------ queries
    async def restore_sim_book(self, *, stale_market_seconds: int = 60) -> dict:
        """After a restart, put the open orders of sim-executed books back in the
        sim executor's in-memory book (resting stops/limits/brackets), and
        cancel market orders that never filled - a market order that is still
        open a minute later had no quote to fill against, and filling it at
        whatever prints after the restart would be a chase (T4.1). Real venues
        keep their own books; this is only for executors that expose restore()."""
        restored: list[str] = []
        cancelled: list[str] = []
        cancel_reasons: dict[str, str] = {}
        async with self._sf() as session:
            rows = (await session.execute(select(Order).where(Order.status.in_(OPEN_STATUSES)))).scalars().all()
        for order in rows:
            portfolio = self._positions.portfolio(order.portfolio_id) or {}
            if portfolio.get("kind") not in ("sim", "shadow"):
                continue  # A simulator restart cannot cancel or recover orders at a broker.
            if order.technique in self.retired:
                held = float(self._positions.position_qty(order.portfolio_id, order.symbol, order.sec_type) or 0)
                remaining = float(order.qty) - float(order.filled_qty or 0)
                reduces = (0 < remaining <= abs(held) and
                           ((order.side == "SELL" and held > 0) or (order.side == "BUY" and held < 0)))
                if not reduces:
                    why = "retired technique - simulator entry not reactivated"
                    await self._transition(order.id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED, reject_reason=why)
                    cancelled.append(order.id)
                    cancel_reasons[order.id] = why
                    continue
            if portfolio.get("archived"):
                # a retired book trades nothing: its resting orders are cancelled, not re-seated
                await self._transition(order.id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED,
                                       reject_reason="book archived - resting order cancelled at restart")
                cancelled.append(order.id)
                continue
            executor = self._executor_for(portfolio)
            restore = getattr(executor, "restore", None)
            if executor is None or restore is None:
                continue
            age = market_order_age(order.created_at, dt.datetime.now(dt.timezone.utc)) if order.created_at else 0.0
            if order.order_type == OrderType.MKT.value and age > stale_market_seconds:
                why = f"market order still open {int(age)}s into the session - lost in a restart, not chased"
                await self._transition(order.id, OrderStatus.CANCELLED, ev.ORDER_CANCELLED, reject_reason=why)
                cancelled.append(order.id)
                cancel_reasons[order.id] = why
                continue
            await restore(BrokerOrder(
                id=order.id, symbol=order.symbol, sec_type=order.sec_type,
                side=OrderSide(order.side), qty=max(order.qty - (order.filled_qty or 0.0), 0.0) or order.qty,
                order_type=OrderType(order.order_type),
                limit_price=order.limit_price, stop_price=order.stop_price,
                tif=TimeInForce(order.tif), portfolio_id=order.portfolio_id,
            ))
            restored.append(order.id)
        if restored or cancelled:
            await self._journal.append("SimBookRestored", {"restored": len(restored), "cancelled": len(cancelled),
                                                           "restoredIds": restored[:50], "cancelledIds": cancelled[:50],
                                                           "cancelReasons": dict(list(cancel_reasons.items())[:50])})
        return {"restored": restored, "cancelled": cancelled}

    async def list_orders(
        self, portfolio_id: str | None = None, open_only: bool = False, limit: int | None = 200
    ) -> list[dict]:
        async with self._sf() as session:
            stmt = select(Order).order_by(Order.created_at.desc()).limit(limit)
            if portfolio_id:
                stmt = stmt.where(Order.portfolio_id == portfolio_id)
            if open_only:
                stmt = stmt.where(Order.status.in_(OPEN_STATUSES))
            rows = (await session.execute(stmt)).scalars().all()
        return [order_dict(o) for o in rows]

    async def list_executions(self, portfolio_id: str | None = None, limit: int = 200) -> list[dict]:
        async with self._sf() as session:
            stmt = select(Execution).order_by(Execution.ts.desc()).limit(limit)
            if portfolio_id:
                stmt = stmt.where(Execution.portfolio_id == portfolio_id)
            rows = (await session.execute(stmt)).scalars().all()
        return [{
            "id": e.id, "orderId": e.order_id, "portfolioId": e.portfolio_id,
            "symbol": e.symbol, "side": e.side, "qty": e.qty, "price": e.price,
            "commission": e.commission, "ts": e.ts.isoformat(),
        } for e in rows]

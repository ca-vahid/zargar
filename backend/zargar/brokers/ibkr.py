"""IBKR broker adapter: executor (and optional quote feed) over ib_async -> IB Gateway/TWS.

Activated with ZARGAR_BROKER=ibkr. Requires `pip install zargar[ibkr]` and a running IB Gateway (paper: port 4002,
live: 4001) with API access enabled - the user logs into the gateway; the app never sees credentials.

Hardened for real money (2026-10-02, live go-live on IBKR):
- EXECUTOR ONLY by default: `quotes=False` keeps the app's market-data feed (Alpaca/Yahoo) for every desk; IBKR's own
  data (delayed without a subscription) is opt-in.
- Order errors from the gateway (`errorEvent`) reject the order instead of leaving it "accepted" forever.
- Fills carry the real commission: a fill waits briefly for its `commissionReportEvent`, then is emitted once with a
  deterministic exec id (`ibkr:<execId>`) - re-delivered or caught-up executions are never applied twice.
- A dropped gateway connection reconnects with backoff; after every (re)connect the adapter catches up: open orders
  are re-bound by their `orderRef` (our order id) and today's executions are replayed through the same dedupe.
- STK only: an option / multi-leg order is rejected here (there is no IBKR option path).
"""
from __future__ import annotations

import asyncio
import math
import logging
from typing import Awaitable, Callable

from ..domain import OrderSide, OrderType, Quote, now_ms
from .base import BrokerOrder, ExecReport, Executor, QuoteFeed

log = logging.getLogger("zargar.ibkr")
# every awaited gateway request is bounded: during IBKR's nightly maintenance a request can never answer (2026-10-05)
REQUEST_TIMEOUT_S = 30.0

# Order errors: ib_async already turns a non-warning order error into status Cancelled (and treats 105/110/321/399/...
# as WARNINGS on a still-live order). So the error event is only RECORDED; the order's own status decides - Cancelled
# with an error in its log (and no cancel requested by us) = rejected, Inactive = rejected.
COMMISSION_WAIT_S = 4.0
RECONNECT_BACKOFF_S = (1, 2, 5, 10, 30)


def _contract_for(symbol: str, sec_type: str):
    from ib_async import Stock
    if symbol.endswith(".TO"):
        return Stock(symbol.removesuffix(".TO"), "SMART", "CAD", primaryExchange="TSE")
    if symbol.endswith(".V"):
        return Stock(symbol.removesuffix(".V"), "SMART", "CAD", primaryExchange="VENTURE")
    return Stock(symbol, "SMART", "USD")


def exec_id_for(ib_exec_id: str) -> str:
    """Deterministic execution id: the same IBKR execution always maps to the same row (dedupe key)."""
    return f"ibkr:{ib_exec_id}"


def error_from_log(trade) -> str | None:
    """The last gateway error recorded on an ib_async trade (TradeLogEntry.errorCode != 0), as text."""
    for entry in reversed(list(getattr(trade, "log", None) or [])):
        code = int(getattr(entry, "errorCode", 0) or 0)
        if code and not (2100 <= code < 2200):
            return f"IBKR {code}: {getattr(entry, 'message', '')}"[:300]
    return None



def to_tick(price: float, direction: str) -> float:
    """US stock minimum tick: $0.01 at/above $1, $0.0001 below. Rounded `up` or `down` to the tick."""
    import decimal
    p = decimal.Decimal(str(price))
    tick = decimal.Decimal("0.01") if p >= 1 else decimal.Decimal("0.0001")
    q = (p / tick).to_integral_value(rounding=decimal.ROUND_CEILING if direction == "up" else decimal.ROUND_FLOOR)
    return float(q * tick)


class IBKRBroker(QuoteFeed, Executor):
    """Executor (and optional feed) for IBKR live/paper portfolios."""

    def __init__(self, host: str, port: int, client_id: int, on_quote, *, quotes: bool = False,
                 exec_seen: Callable[[str], Awaitable[bool]] | None = None,
                 on_state: Callable[[str, dict], Awaitable[None]] | None = None, ib_factory=None) -> None:
        Executor.__init__(self)
        self.expected_account = ""
        self.bound_portfolio = ""
        self._identity_refused = False
        self.last_sync_refusal: str | None = None
        self._host = host
        self._port = port
        self._client_id = client_id
        self._on_quote = on_quote
        self._quotes = bool(quotes)
        self._exec_seen = exec_seen
        self._on_state = on_state
        self._ib_factory = ib_factory
        self._ib = None
        self._tickers: dict[str, object] = {}
        self._trades: dict[str, object] = {}       # our order id -> ib trade
        self._last_error: dict[str, str] = {}      # our order id -> last gateway error text
        self._emitted: set[str] = set()            # exec ids emitted by this process
        self._unconfirmed: set[str] = set()        # reported fills awaiting a successful delivery or dedupe
        self._pending: dict[str, tuple] = {}       # ib execId -> (trade, fill) waiting for its commission
        self._stopping = False
        self._reconnect_task: asyncio.Task | None = None
        self._cancel_requested: set[str] = set()   # our order ids we asked IBKR to cancel
        # V1.2 (2026-10-05): False from a (re)connect until the execution catch-up has run - an account sync before
        # it would level-set to IBKR's numbers and the replayed fills would then count a second time
        self.caught_up = False

    # ------------------------------------------------------------- connection
    def identity_ok(self) -> bool:
        if not self.expected_account:
            return True
        try:
            return list(self._ib.managedAccounts()) == [self.expected_account]
        except Exception:
            return False

    def account_kind(self) -> str | None:
        """'paper' when every managed account is an IBKR paper account (DU...), 'live' when none is, None unknown
        (review B2, 2026-10-04: which money trades must never depend on the gateway port alone)."""
        try:
            accts = [str(a) for a in (self._ib.managedAccounts() or [])] if self._ib is not None else []
        except Exception:                                  # noqa: BLE001
            return None
        if not accts:
            return None
        if all(a.upper().startswith("DU") for a in accts):
            return "paper"
        if not any(a.upper().startswith("DU") for a in accts):
            return "live"
        return None

    @property
    def connected(self) -> bool:
        # 2026-10-05: the API socket to the gateway can stay up while the GATEWAY has lost IBKR's servers (notice 1100,
        # 00:17 ET to 10:18 ET+ that morning): orders sat "submitted" and the account sync re-read cached numbers.
        # A lost server link is NOT connected - new orders are refused visibly until IBKR restores it (1101/1102).
        return bool(self._ib and self._ib.isConnected()) and not getattr(self, "_link_down", False)

    def _new_ib(self):
        if self._ib_factory is not None:
            return self._ib_factory()
        from ib_async import IB
        return IB()

    async def start(self) -> None:
        """Connect once; on failure the adapter keeps retrying in the background (the app boots without a gateway
        and starts routing the moment one is logged in)."""
        self._stopping = False
        try:
            await self._connect()
        except Exception as exc:  # noqa: BLE001 - the gateway may simply not be running yet
            log.warning("IBKR connect failed (%s) - retrying in the background", exc)
            self._schedule_reconnect()

    async def _connect(self) -> None:
        self.caught_up = False
        ib = self._new_ib()
        await ib.connectAsync(self._host, self._port, clientId=self._client_id, timeout=10)
        if self.expected_account:
            try:
                if list(ib.managedAccounts() or []) != [self.expected_account]:
                    raise RuntimeError("IBKR account does not match the pinned gateway identity")
            except Exception:
                ib.disconnect()
                if not self._identity_refused:
                    self._identity_refused = await self._notify("identity_refused", {"port": self._port})
                raise
            self._identity_refused = False
        if self._stopping:
            ib.disconnect()
            return
        self._ib = ib
        self._trades.clear()
        self._cancel_requested.clear()
        self._last_error.clear()
        # 2026-10-06 05:15 PT: a NEW session starts linked - the 1100 "link lost" flag of the previous session was only
        # ever cleared by 1101/1102, which a restarted gateway never sends, so the app kept refusing orders and kept
        # reconnecting over a healthy connection. If the gateway is still cut off it says so again (1100).
        self._link_down = False
        if self._quotes:
            ib.reqMarketDataType(3)   # delayed data fallback for unsubscribed instruments
            ib.pendingTickersEvent += self._on_pending_tickers
        ib.orderStatusEvent += self._on_order_status
        ib.execDetailsEvent += self._on_exec_details
        ib.commissionReportEvent += self._on_commission
        ib.errorEvent += self._on_error
        ib.disconnectedEvent += self._on_disconnected
        log.info("connected to IBKR at %s:%s (client %s, quotes %s)", self._host, self._port, self._client_id,
                 "on" if self._quotes else "off")
        await self._notify("connected", {"host": self._host, "port": self._port,
                                         "accounts": list(getattr(ib, "managedAccounts", lambda: [])() or [])})
        # V1.2 (2026-10-05, review R1 M1): replay the executions FIRST, then let the account sync level-set - a fill
        # made during the outage is applied once (catch-up), never on top of a sync that already contains it
        out = await self.catch_up()
        if (out or {}).get("ok") is False:
            # 2026-10-05: a catch-up the gateway did not answer (nightly maintenance) is NOT done - the account sync keeps
            # waiting (no level-set before the replay) and the replay is retried until it succeeds
            self._schedule_catch_up_retry()
            return
        self.caught_up = True
        await self._notify("ready", {"replayed": int((out or {}).get("replayed") or 0)})

    def _schedule_catch_up_retry(self, every_s: float = 60.0) -> None:
        if getattr(self, "_catch_up_task", None) is not None and not self._catch_up_task.done():
            return

        async def _retry() -> None:
            while not self._stopping and self.connected and not self.caught_up:
                await asyncio.sleep(every_s)
                if self._stopping or not self.connected or self.caught_up:
                    return
                out = await self.catch_up()
                if (out or {}).get("ok") is not False:
                    self.caught_up = True
                    log.warning("IBKR catch-up completed on retry (%s replayed)", (out or {}).get("replayed"))
                    await self._notify("ready", {"replayed": int((out or {}).get("replayed") or 0)})
                    return
        self._catch_up_task = asyncio.ensure_future(_retry())

    def recover_paper(self) -> str:
        """Supervise the pinned paper API only. Never treat a TCP socket as server proof."""
        if self._stopping or not self.bound_portfolio or not self.expected_account.upper().startswith("DU"):
            return "inactive"
        if self._ib is None or not self._ib.isConnected():
            self.caught_up = False
            self._schedule_reconnect()
            return "reconnecting"
        if getattr(self, "_link_down", False):
            # IBKR 1100 requires a genuine 1101/1102 or a newly authenticated session.
            self.caught_up = False
            return "server_offline"
        if not self.identity_ok():
            self.caught_up = False
            return "identity"
        if not self.caught_up:
            self._schedule_catch_up_retry()
            return "replaying"
        return "ready"

    def _on_disconnected(self) -> None:
        self.caught_up = False
        if self._stopping:
            return
        log.warning("IBKR gateway disconnected - reconnecting")
        asyncio.ensure_future(self._notify("disconnected", {}))
        self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.ensure_future(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        i = 0
        while not self._stopping and not self.connected:
            await asyncio.sleep(RECONNECT_BACKOFF_S[min(i, len(RECONNECT_BACKOFF_S) - 1)])
            i += 1
            if self._stopping or self.connected or (self._ib and self._ib.isConnected()):
                return
            try:
                await self._connect()
            except Exception as exc:  # noqa: BLE001
                if i in (1, 5) or i % 20 == 0:
                    log.warning("IBKR reconnect attempt %d failed: %s", i, exc)

    async def stop(self) -> None:
        self._stopping = True
        self.caught_up = False
        retry = getattr(self, "_catch_up_task", None)
        if retry is not None:
            retry.cancel()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
        if self._ib and self._ib.isConnected():
            self._ib.disconnect()

    async def _notify(self, kind: str, data: dict) -> bool:
        if self._on_state is not None:
            try:
                await self._on_state(kind, data)
            except Exception:  # pragma: no cover - journaling is best-effort
                log.debug("ibkr state callback failed", exc_info=True)
                return False
            return True
        return False

    # ------------------------------------------------------------- catch-up
    async def catch_up(self) -> dict:
        """Re-bind open orders by orderRef and replay today's executions (deduped)."""
        out = {"openOrders": 0, "replayed": 0}
        if not self.connected:
            return {**out, "ok": False}
        connection = self._ib
        try:
            for t in list(connection.openTrades() or []):
                oid = self._order_id_for(t.order)
                if oid:
                    self._trades[oid] = t
                    out["openOrders"] += 1
            # bounded (2026-10-05): during IBKR's nightly maintenance a request can simply never answer
            fills = await asyncio.wait_for(connection.reqExecutionsAsync(), timeout=REQUEST_TIMEOUT_S)
            if fills is None or not self.connected or self._ib is not connection:
                return {**out, "ok": False}
            for f in fills:
                if not self.connected or self._ib is not connection:
                    return {**out, "ok": False}
                ref = getattr(getattr(f, "execution", None), "orderRef", None) or None
                if not ref:
                    continue
                if await self._emit_fill(ref, f, from_catch_up=True):
                    out["replayed"] += 1
        except Exception:  # noqa: BLE001
            log.exception("IBKR catch-up failed")
            out["ok"] = False
        if out["replayed"]:
            await self._notify("caught_up", out)
        if self._unconfirmed or not self.connected or self._ib is not connection:
            # An omitted execution is not a positive acknowledgement.
            out["ok"] = False
        return out

    # ------------------------------------------------------------- quotes (opt-in)
    async def watch(self, symbol: str) -> None:
        symbol = symbol.upper()
        if not self._quotes or symbol in self._tickers or not self.connected:
            return
        contract = _contract_for(symbol, "STK")
        qualified = await self._ib.qualifyContractsAsync(contract)
        if not qualified or qualified[0] is None:       # ib_async >= 2.0: failures come back None in-slot
            log.warning("could not qualify contract for %s — no quotes", symbol)
            return
        ticker = self._ib.reqMktData(qualified[0], "", False, False)
        ticker.zargar_symbol = symbol
        self._tickers[symbol] = ticker

    def _on_pending_tickers(self, tickers) -> None:
        for t in tickers:
            symbol = getattr(t, "zargar_symbol", None)
            if not symbol:
                continue

            def _num(v):
                return float(v) if v is not None and v == v else 0.0

            self._on_quote(Quote(
                symbol=symbol, bid=_num(t.bid), ask=_num(t.ask), last=_num(t.last) or _num(t.close),
                bid_size=int(_num(t.bidSize)), ask_size=int(_num(t.askSize)), volume=int(_num(t.volume)),
                halted=bool(getattr(t, "halted", 0) or 0), ts=now_ms()))

    # ------------------------------------------------------------- executor
    async def submit(self, order: BrokerOrder) -> None:
        if str(order.sec_type).upper() != "STK":
            await self.emit(ExecReport(kind="rejected", order_id=order.id,
                                       reason=f"IBKR adapter trades shares only - {order.sec_type} refused"))
            return
        if not self.connected:
            await self.emit(ExecReport(kind="rejected", order_id=order.id, reason="IBKR gateway not connected"))
            return
        from ib_async import LimitOrder, MarketOrder, Order as IbOrder, StopOrder

        session = self._ib
        contract = _contract_for(order.symbol, order.sec_type)
        qualified = await self._ib.qualifyContractsAsync(contract)
        if not qualified or qualified[0] is None:
            await self.emit(ExecReport(kind="rejected", order_id=order.id,
                                       reason=f"IBKR could not resolve contract for {order.symbol}"))
            return
        contract = qualified[0]
        action = "BUY" if order.side == OrderSide.BUY else "SELL"
        # 2026-10-05: IBKR rejects prices off the minimum tick (error 110 on a 320.435 bracket stop). Limits round in
        # our favour (buy down, sell up); stops round toward the market (sell stop up, buy stop down) - never looser.
        if order.limit_price is not None:
            order.limit_price = to_tick(order.limit_price, "down" if action == "BUY" else "up")
        if order.stop_price is not None:
            order.stop_price = to_tick(order.stop_price, "up" if action == "SELL" else "down")
        if order.order_type == OrderType.MKT:
            ib_order = MarketOrder(action, order.qty)
        elif order.order_type == OrderType.LMT:
            ib_order = LimitOrder(action, order.qty, order.limit_price)
        elif order.order_type == OrderType.STP:
            ib_order = StopOrder(action, order.qty, order.stop_price)
        else:  # STP_LMT
            ib_order = IbOrder(orderType="STP LMT", action=action, totalQuantity=order.qty,
                               lmtPrice=order.limit_price, auxPrice=order.stop_price)
        ib_order.tif = order.tif.value
        ib_order.outsideRth = bool(getattr(order, "outside_rth", False))   # default: the regular session only
        ib_order.orderRef = order.id                   # ties fills back to our client order id (and survives restarts)
        if order.oca_group:
            ib_order.ocaGroup = order.oca_group
            ib_order.ocaType = 1
        if self.expected_account:
            if (not self.connected or session is not self._ib or not self.identity_ok()
                    or order.portfolio_id != self.bound_portfolio):
                await self.emit(ExecReport(kind="rejected", order_id=order.id, reason="Gateway binding changed"))
                return
            ib_order.account = self.expected_account
            if order.preflight:
                try:
                    order.preflight()
                except Exception as exc:
                    await self.emit(ExecReport(kind="rejected", order_id=order.id,
                                               reason=f"Final entry check: {exc}"))
                    return
        trade = self._ib.placeOrder(contract, ib_order)
        self._trades[order.id] = trade
        await self.emit(ExecReport(kind="accepted", order_id=order.id))

    async def cancel(self, order_id: str):
        trade = self._trades.get(order_id)
        if trade is None and self.connected:
            for t in list(self._ib.openTrades() or []):         # after a restart: find it by our orderRef
                if self._order_id_for(t.order) == order_id:
                    trade = t
                    self._trades[order_id] = t
                    break
        if trade is None or not self.connected or not self.identity_ok():
            return False
        if self.expected_account and trade.order.account != self.expected_account:
            return False
        self._cancel_requested.add(order_id)
        self._ib.cancelOrder(trade.order)
        return True

    def _order_id_for(self, ib_order) -> str | None:
        if self.expected_account and getattr(ib_order, "account", None) != self.expected_account:
            return None
        return getattr(ib_order, "orderRef", None) or None

    def _oid_for_req(self, req_id: int) -> str | None:
        for oid, t in self._trades.items():
            if getattr(getattr(t, "order", None), "orderId", None) == req_id:
                return oid
        return None

    def _on_error(self, req_id, error_code, error_string, contract=None) -> None:
        oid = self._oid_for_req(req_id) if req_id is not None and int(req_id) > 0 else None
        if oid is None:
            code = int(error_code)
            if code in (1100, 2110):                 # the gateway lost IBKR's servers (2110: TWS <-> server broken)
                if not getattr(self, "_link_down", False):
                    self._link_down = True
                    self.caught_up = False
                    log.warning("IBKR server link LOST (%s): %s - new orders refused until restored", code, error_string)
                    asyncio.ensure_future(self._notify("link_lost", {"code": code, "message": str(error_string)[:200]}))
                return
            if code in (1101, 1102):                 # restored (1101: data lost - resubscribe; 1102: data kept)
                if getattr(self, "_link_down", False):
                    self._link_down = False
                    log.warning("IBKR server link RESTORED (%s): %s", code, error_string)
                    asyncio.ensure_future(self._notify("link_restored", {"code": code, "message": str(error_string)[:200]}))
                return
            if code < 2100 or code > 2199:      # 21xx are connectivity/info notices
                log.info("IBKR notice %s: %s", error_code, error_string)
            return
        self._last_error[oid] = f"IBKR {error_code}: {error_string}"[:300]
        log.warning("IBKR message on order %s: %s %s", oid[:8], error_code, error_string)

    def _on_order_status(self, trade) -> None:
        oid = self._order_id_for(trade.order)
        if not oid:
            return
        self._trades.setdefault(oid, trade)
        status = trade.orderStatus.status
        err = error_from_log(trade) or self._last_error.get(oid)
        if status in ("Cancelled", "ApiCancelled"):
            if oid in self._cancel_requested or not err:
                asyncio.ensure_future(self.emit(ExecReport(kind="cancelled", order_id=oid, reason=err or status)))
            else:                                   # the venue killed an order we did not cancel: a rejection
                asyncio.ensure_future(self.emit(ExecReport(kind="rejected", order_id=oid, reason=err)))
        elif status == "Inactive":
            asyncio.ensure_future(self.emit(ExecReport(kind="rejected", order_id=oid, reason=err or "inactive")))

    # ------------------------------------------------------------- fills
    def _on_exec_details(self, trade, fill) -> None:
        oid = self._order_id_for(trade.order)
        if not oid:
            return
        ib_id = fill.execution.execId
        if self._commission_of(fill) is not None:
            asyncio.ensure_future(self._deliver_callback(oid, fill))
            return
        self._pending[ib_id] = (oid, fill)
        asyncio.ensure_future(self._flush_after(ib_id))

    def _on_commission(self, trade, fill, report) -> None:
        ib_id = fill.execution.execId
        item = self._pending.pop(ib_id, None)
        oid = (item[0] if item else None) or self._order_id_for(trade.order)
        if oid:
            asyncio.ensure_future(self._deliver_callback(oid, fill))

    async def _flush_after(self, ib_id: str) -> None:
        await asyncio.sleep(COMMISSION_WAIT_S)
        item = self._pending.pop(ib_id, None)
        if item is not None:                       # no commission report in time: emit, commission marked unknown
            await self._deliver_callback(item[0], item[1], commission_unknown=True)

    async def _deliver_callback(self, oid, fill, *, commission_unknown=False) -> None:
        """A failed callback needs a fresh execution replay before account sync."""
        try:
            await self._emit_fill(oid, fill, commission_unknown=commission_unknown)
        except Exception as exc:  # noqa: BLE001 - the venue callback is a background task
            log.warning("IBKR fill delivery needs reconciliation (%s)", type(exc).__name__)
            self.caught_up = False
            if not self._stopping:
                self._schedule_catch_up_retry()
                await self._notify("replay_pending", {})

    @staticmethod
    def _commission_of(fill) -> float | None:
        rep = getattr(fill, "commissionReport", None)
        c = getattr(rep, "commission", None) if rep is not None else None
        if c is None or c != c or (getattr(rep, "execId", "") or "") == "":
            return None
        return float(c)

    async def _emit_fill(self, oid: str, fill, *, from_catch_up: bool = False, commission_unknown: bool = False) -> bool:
        ib_id = fill.execution.execId
        if self.expected_account and getattr(fill.execution, "acctNumber", None) != self.expected_account:
            raise RuntimeError("execution outside configured account")
        xid = exec_id_for(ib_id)
        if xid in self._emitted:
            return False
        self._unconfirmed.add(xid)
        if self.on_report is None:  # the early feed connection has no receiver yet
            return False
        # A lookup exception must propagate to catch_up or _deliver_callback.
        # Returning False here would incorrectly classify an outage as a duplicate.
        if self._exec_seen is not None and await self._exec_seen(xid):
            self._emitted.add(xid)
            self._unconfirmed.discard(xid)
            return False
        # Reserve during dispatch. A rolled back execution must be replayable.
        if xid in self._emitted:
            return False
        self._emitted.add(xid)
        try:
            commission = self._commission_of(fill)
            await self.emit(ExecReport(
                kind="fill", order_id=oid, exec_id=xid,
                fill_qty=float(fill.execution.shares), fill_price=float(fill.execution.price),
                commission=float(commission or 0.0),
                evidence={"venue": "ibkr", "ibExecId": ib_id, "account": getattr(fill.execution, "acctNumber", None),
                          **({"commission": "unknown"} if commission is None or commission_unknown else {}),
                          **({"replayed": True} if from_catch_up else {})}))
        except BaseException:
            self._emitted.discard(xid)
            raise
        self._unconfirmed.discard(xid)
        return True

    def observed_stops(self, account: str) -> list[dict] | None:
        """Read the connected session's cache only. Absence cannot prove cancellation."""
        if not account or not self.connected or not self.identity_ok():
            return None
        try:
            rows = []
            for trade in self._ib.openTrades():
                order, contract = trade.order, trade.contract
                if (getattr(order, "account", None) != account or contract.secType != "STK"
                        or order.action != "SELL" or order.orderType not in ("STP", "STP LMT")):
                    continue
                price = float(order.auxPrice)
                qty = float(order.totalQuantity) - float(getattr(trade.orderStatus, "filled", 0) or 0)
                if not (0 < price < 1e12 and 0 < qty < 1e12):
                    continue
                rows.append({"reference": getattr(order, "orderRef", None), "ticker": contract.symbol,
                             "price": price, "remaining": qty, "tif": order.tif,
                             "status": trade.orderStatus.status,
                             **({"ownedStop": order.orderType == "STP" and
                                 getattr(order, "clientId", None) == self._client_id}
                                if self.expected_account else {})})
            return rows
        except Exception:
            log.warning("Could not read the linked account's stop snapshot")
            return None

    # ------------------------------------------------------------- account
    async def account_state(self, *, cash_currency: str = "USD") -> dict | None:
        """{cash, cashByCurrency, positions:[{symbol, secType, qty, avgCost, currency}], account} or None."""
        # Keep the public state-or-None contract. The engine serializes reads per
        # Gateway and consumes this diagnostic immediately. No account data in it.
        self.last_sync_refusal = None

        def refuse(reason: str) -> None:
            self.last_sync_refusal = reason
            return None

        if not self.connected:
            return refuse("gateway disconnected")
        # ONE summary request in flight per session (2026-10-06): until the first summary arrives ib_async opens a NEW
        # subscription per call; timed-out passes during an outage piled them up past IBKR's limit (notice 322). The
        # pending request is shielded from the timeout and reused by the next pass; a new session starts a new one.
        task = getattr(self, "_acct_summary_task", None)
        if task is None or task.done() or getattr(self, "_acct_summary_ib", None) is not self._ib:
            task = asyncio.ensure_future(self._ib.accountSummaryAsync())
            self._acct_summary_task, self._acct_summary_ib = task, self._ib
        try:
            rows = await asyncio.wait_for(asyncio.shield(task), timeout=REQUEST_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("IBKR account summary did not answer within %ss - sync skipped this pass", REQUEST_TIMEOUT_S)
            return refuse("account summary timed out")
        if not self.connected or self._ib is not getattr(self, "_acct_summary_ib", None) or task is not self._acct_summary_task:
            return refuse("gateway session changed during summary")  # a reconnect replaced the session while the old summary was in flight
        # Some Gateways label the $LEDGER summary rows "All" even on a
        # single-account login. Never book that aggregate. Get the balances
        # from the account-specific subscription on the very same connection.
        if any(getattr(r, "account", None) == "All" for r in rows or ()):
            try:
                managed = list(self._ib.managedAccounts())
                if len(managed) != 1 or not managed[0] or managed[0] == "All":
                    return refuse("ambiguous managed accounts")
                owner = managed[0]
                named = [r for r in rows if r.account == owner]
                if not named or any(r.account not in (owner, "All") for r in rows):
                    return refuse("missing or mixed named summary")
                cash_tags = ("CashBalance", "$LEDGER-CashBalance")
                balances = [r for r in self._ib.accountValues() if r.account == owner
                            and not getattr(r, "modelCode", "") and r.tag in cash_tags
                            and r.currency and r.currency != "BASE"]
                expected = {r.currency for r in rows if r.tag in cash_tags
                            and r.currency and r.currency != "BASE"}
                currencies = {r.currency for r in balances}
                if (not balances or len(balances) != len(currencies) or not expected.issubset(currencies)
                        or any(not math.isfinite(float(r.value)) for r in balances)):
                    return refuse("invalid or incomplete named cash balances")
                rows = [r for r in named if r.tag not in cash_tags] + balances
            except (AttributeError, TypeError, ValueError):
                return refuse("malformed named balance")
        by_cur: dict[str, float] = {}
        settled_by_cur: dict[str, float] = {}
        account = None
        for r in rows or []:
            account = account or getattr(r, "account", None)
            if not account or getattr(r, "account", None) != account:
                log.warning("IBKR sync skipped: ambiguous account summary")
                return refuse("ambiguous account summary")
            tag = r.tag.removeprefix("$LEDGER-")
            if tag not in ("CashBalance", "SettledCash"):
                continue
            currency = str(r.currency or "").strip().upper()
            if currency == "BASE":
                continue
            amounts = by_cur if tag == "CashBalance" else settled_by_cur
            try:
                value = float(r.value)
            except (TypeError, ValueError, OverflowError):
                return refuse("malformed currency balance")
            if not currency or currency in amounts or not math.isfinite(value):
                log.warning("IBKR sync skipped: invalid or duplicate currency balance")
                return refuse("invalid or duplicate currency balance")
            amounts[currency] = value
        if account and not by_cur:
            return refuse("missing cash balances")
        settled = settled_by_cur.get(cash_currency.upper())
        if self.expected_account and (account != self.expected_account or not self.identity_ok()):
            log.warning("IBKR summary does not match pinned account")
            return refuse("summary identity mismatch")
        positions = []
        held = self._ib.positions()
        if held is None:
            return refuse("invalid position snapshot")
        symbols = set()
        for p in held:
            c = getattr(p, "contract", None)
            if not getattr(c, "secType", ""):
                return refuse("invalid position snapshot")
            if c.secType != "STK":
                continue
            if getattr(p, "account", None if self.expected_account else account) != account:
                log.warning("IBKR sync skipped: position and cash belong to different accounts")
                return refuse("position and cash account mismatch")
            sym = str(getattr(c, "symbol", "") or "").strip().upper()
            if not sym:
                return refuse("invalid position snapshot")
            if getattr(c, "primaryExchange", "") == "TSE" and not sym.endswith(".TO"):
                sym += ".TO"
            try:
                qty, avg = float(p.position), float(p.avgCost)
            except (AttributeError, ValueError, TypeError, OverflowError):
                return refuse("invalid position snapshot")
            if sym in symbols or not math.isfinite(qty) or not math.isfinite(avg):
                return refuse("invalid position snapshot")
            symbols.add(sym)
            positions.append({"symbol": sym, "secType": "STK", "qty": qty,
                              "avgCost": avg, "currency": getattr(c, "currency", None)})
        cash = by_cur.get(cash_currency.upper(), 0.0)
        return {"account": account, "cash": cash, "settledCash": settled, "cashByCurrency": by_cur,
                "positions": positions}

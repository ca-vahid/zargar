"""SnapTrade venue: signed API client, order executor, and account sync.

SnapTrade fronts brokerages that lack public APIs (here: Wealthsimple and
Webull Canada). Personal-account auth: requests are HMAC-signed with the
consumer key; userId/userSecret are omitted (the key identifies the user).

Money-path rules honored here:
  - The OrderManager persists intent + SUBMITTED before submit() runs.
  - On an unknown submit outcome we reconcile against recentOrders using our
    client_order_id — we never resubmit.
  - Fills are emitted as incremental deltas with deterministic exec ids, so
    re-polling the same broker state can never double-apply an execution.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import re
import time
import uuid
from typing import Any, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from .. import bus as topics
from .. import events as ev
from ..domain import new_id
from ..options import occ
from ..models import BrokerageAccount, Order, Portfolio
from ..portfolio import StalePortfolioSnapshot
from .base import BrokerOrder, ExecReport, Executor

log = logging.getLogger("zargar.snaptrade")

# Test seam: when set, SnapTradeClient uses this transport unless one is passed
# explicitly. Lets the engine integration tests stub the HTTP layer without
# touching the engine's construction path.
DEFAULT_TRANSPORT: httpx.AsyncBaseTransport | None = None

OPEN_STATUSES = ("SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED")

_ORDER_TYPE = {"MKT": "Market", "LMT": "Limit", "STP": "Stop", "STP_LMT": "StopLimit"}
_TIF = {"DAY": "Day", "GTC": "GTC", "IOC": "IOC"}
# the options endpoint (/trading/options) uses a different order-type vocabulary
_OPT_ORDER_TYPE = {"MKT": "MARKET", "LMT": "LIMIT", "STP": "STOP_LOSS_MARKET", "STP_LMT": "STOP_LOSS_LIMIT"}

# recentOrders defaults to executed-only rows; working/cancelled orders must be
# visible for accept/cancel detection (the param is accepted — verified 2026-08-21)
_RECENT_ORDERS_PARAMS = {"only_executed": "false"}
# SnapTrade recentOrders statuses that mean "broker acknowledged, working"
_WORKING = {"ACCEPTED", "ACTIVATED", "TRIGGERED", "REPLACE_PENDING", "CANCEL_PENDING", "REPLACED"}
_NO_ACTION = {"NONE", "PENDING", "QUEUED"}


class SnapTradeError(Exception):
    """Definitive API rejection (4xx with a response body)."""

    def __init__(self, status: int, body: Any):
        self.status = status
        self.body = body
        detail = body
        if isinstance(body, dict):
            detail = body.get("detail") or body.get("message") or body
        super().__init__(f"SnapTrade {status}: {str(detail)[:300]}")


class SnapTradeUnknownOutcome(Exception):
    """Timeout / transport failure / 5xx: the request MAY have been applied."""


class SnapTradeClient:
    """Minimal signed client for SnapTrade personal-account auth."""

    def __init__(
        self,
        client_id: str,
        consumer_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url: str = "https://api.snaptrade.com",
        timeout: float = 30.0,
    ) -> None:
        self._client_id = client_id
        self._consumer_key = consumer_key
        self._http = httpx.AsyncClient(
            transport=transport or DEFAULT_TRANSPORT, timeout=timeout, base_url=base_url)

    def _sign(self, path: str, query: str, body: dict | None) -> str:
        payload = {"content": body, "path": path, "query": query}
        data = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        digest = hmac.new(self._consumer_key.encode(), data.encode(), hashlib.sha256).digest()
        return base64.b64encode(digest).decode()

    async def request(self, method: str, path: str, body: dict | None = None,
                      params: dict[str, Any] | None = None) -> Any:
        # query params are signed as sent; keep them sorted so the signature
        # and the wire agree regardless of insertion order
        items = {"clientId": self._client_id, "timestamp": str(int(time.time()))}
        for k, v in (params or {}).items():
            if v is not None:
                items[str(k)] = str(v).lower() if isinstance(v, bool) else str(v)
        query = "&".join(f"{k}={items[k]}" for k in sorted(items))
        headers = {"Signature": self._sign(path, query, body)}
        try:
            resp = await self._http.request(
                method, f"{path}?{query}", headers=headers,
                json=body if body is not None else None)
        except httpx.HTTPError as exc:
            raise SnapTradeUnknownOutcome(f"{method} {path}: {exc}") from exc
        if resp.status_code >= 500:
            raise SnapTradeUnknownOutcome(f"{method} {path} -> {resp.status_code}")
        if resp.status_code >= 400:
            try:
                body_json = resp.json()
            except ValueError:
                body_json = resp.text[:300]
            raise SnapTradeError(resp.status_code, body_json)
        return resp.json()

    async def aclose(self) -> None:
        await self._http.aclose()


# --- symbol helpers ----------------------------------------------------------

_TSX_CODES = {"TSX", "TSE", "TOR", "XTSE"}
_TSXV_CODES = {"TSXV", "CDNX", "VENTURE", "XTSX"}

# instrument.kind values from /positions/all that map onto our STK handling
_EQUITY_KINDS = {"stock", "etf", "adr", "cef", "mutualfund"}


def normalize_symbol(raw: str, exchange_code: str | None) -> str:
    """SnapTrade symbol + exchange → zargar symbol (Yahoo-style suffixes)."""
    sym = (raw or "").upper().strip()
    if sym.endswith(".TO") or sym.endswith(".V"):
        return sym
    code = (exchange_code or "").upper()
    if code in _TSX_CODES:
        return f"{sym}.TO"
    if code in _TSXV_CODES:
        return f"{sym}.V"
    return sym


def extract_unified_position(raw: dict) -> dict | None:
    """Parse one row of GET /accounts/{id}/positions/all (the current API).

    Shape: {instrument: {kind, symbol, raw_symbol, currency, exchange(MIC)},
            units: "60", price: "139.42", cost_basis: "159.67", currency}
    Numbers arrive as strings. `instrument.symbol` already carries suffix
    conventions (e.g. AAPL.TO for CDRs).
    """
    instrument = raw.get("instrument") or {}
    kind = str(instrument.get("kind") or "").lower()
    sec_type = "STK" if kind in _EQUITY_KINDS else "OPT" if kind == "option" else None
    if sec_type is None:
        log.info("skipping unsupported position kind=%s symbol=%s",
                 kind, instrument.get("symbol"))
        return None
    ticker = instrument.get("symbol") or instrument.get("raw_symbol")
    if not ticker and sec_type != "OPT":
        return None
    try:
        qty = float(raw.get("units") or 0.0)
        price = float(raw.get("price") or 0.0)
        avg = float(raw.get("cost_basis") or 0.0)
    except (TypeError, ValueError):
        return None
    if abs(qty) < 1e-12:
        return None
    if sec_type == "OPT":
        symbol = _option_symbol_from_instrument(instrument)
        if symbol is None:
            log.warning("skipping option position with unrecognised instrument: %s", instrument)
            return None
        if instrument.get("is_mini_option"):
            log.warning("skipping mini option %s (10-share multiplier unsupported)", symbol)
            return None
        return {
            "symbol": symbol, "secType": "OPT", "qty": qty, "avgCost": avg,
            "price": price or None, "currency": "USD",
            "universalId": str(instrument.get("id") or "") or None,
        }
    return {
        "symbol": normalize_symbol(str(ticker), instrument.get("exchange")),
        "secType": sec_type,
        "qty": qty,
        "avgCost": avg,
        "price": price or None,
        "currency": str(raw.get("currency") or instrument.get("currency") or "") or None,
        "universalId": str(instrument.get("id") or "") or None,
    }


def _option_symbol_from_instrument(instrument: dict) -> str | None:
    """kind=option instrument -> canonical OCC. Accepts an OCC ticker in `symbol`
    (padded or not) or rebuilds it from the discriminated fields."""
    for key in ("symbol", "raw_symbol", "ticker"):
        sym = occ.from_snaptrade(str(instrument.get(key) or ""))
        if sym:
            return sym
    underlying = instrument.get("underlying") or instrument.get("underlying_symbol") or {}
    if isinstance(underlying, dict):
        underlying = underlying.get("symbol") or underlying.get("raw_symbol")
    right = str(instrument.get("option_type") or "").upper()[:1]
    strike = instrument.get("strike_price") or instrument.get("strike")
    exp = str(instrument.get("expiration_date") or instrument.get("expiry") or "")[:10]
    if not (underlying and right in ("C", "P") and strike and exp):
        return None
    try:
        return occ.make(str(underlying), exp, right, float(strike)).symbol
    except (ValueError, TypeError):
        return None


def extract_position(raw: dict) -> dict | None:
    """Defensively parse one SnapTrade position row into our shape."""
    sym_obj = raw.get("symbol") or {}
    # positions nest: position.symbol (account symbol) . symbol (universal symbol)
    uni = sym_obj.get("symbol") if isinstance(sym_obj.get("symbol"), dict) else sym_obj
    ticker = None
    exchange = None
    if isinstance(uni, dict):
        ticker = uni.get("symbol") or uni.get("raw_symbol")
        exch = uni.get("exchange") or {}
        exchange = exch.get("code") if isinstance(exch, dict) else None
    elif isinstance(sym_obj, str):
        ticker = sym_obj
    if not ticker:
        return None
    qty = raw.get("units")
    if qty is None:
        qty = raw.get("fractional_units") or 0.0
    return {
        "symbol": normalize_symbol(str(ticker), exchange),
        "secType": "STK",
        "qty": float(qty or 0.0),
        "avgCost": float(raw.get("average_purchase_price") or 0.0),
        "price": float(raw.get("price") or 0.0) or None,
        "currency": ((uni or {}).get("currency") or {}).get("code")
        if isinstance(uni, dict) else None,
    }


# account descriptors that read as an account *type* rather than a name
_TYPE_WORDS = {"CASH", "MARGIN", "PERSONAL", "CORPORATE", "TFSA", "RRSP", "FHSA",
               "RESP", "LIRA", "RRIF", "CRYPTO"}


def _display_name(institution: str, acct_name: str, account_type: str) -> str:
    """"Webull CASH" + type CASH -> "Webull (Cash)"; never duplicates the broker.

    A trailing type-word in the account name (PERSONAL, CASH, ...) wins over
    the broker-reported type — "Wealthsimple Trade PERSONAL" with reported
    type NON_REGISTERED should read "(Personal)", not "(Non Registered)".
    """
    base = acct_name.strip()
    last = base.split()[-1].upper() if base.split() else ""
    if last in _TYPE_WORDS:
        kind = last
        base = base[: len(base) - len(last)].strip()
    else:
        kind = account_type.strip()
        if kind and base.upper().endswith(kind.upper()):
            base = base[: len(base) - len(kind)].strip()
    if not base or institution.split()[0].lower() not in base.lower():
        base = f"{institution} {base}".strip()
    kind = kind.replace("_", " ").strip()
    return f"{base} ({kind.title()})" if kind else base


def dashed_uuid(hex_id: str) -> str:
    """Our uuid4().hex order id → SnapTrade's dashed-UUID client_order_id."""
    return str(uuid.UUID(hex=hex_id))


def throttle_wait_seconds(body: Any, default: float = 15.0) -> float:
    """Seconds to stand down after a 429 ("Request was throttled. Expected available in 7 seconds.")."""
    detail = body.get("detail") if isinstance(body, dict) else body
    found = re.search(r"available in (\d+(?:\.\d+)?) second", str(detail or ""))
    return min(60.0, max(1.0, float(found.group(1)) + 1.0)) if found else default


def exec_id_for(broker_order_id: str, cum_qty: float) -> str:
    """Deterministic executions PK: re-polling identical state can't double-insert."""
    return hashlib.sha256(f"snaptrade:{broker_order_id}:{cum_qty:g}".encode()).hexdigest()[:32]


# --- executor -----------------------------------------------------------------

class _Tracked:
    __slots__ = ("order_id", "account_id", "broker_order_id", "client_order_id",
                 "cum", "avg", "accepted_emitted", "cancel_requested", "report_lock", "pending_fill")

    def __init__(self, order_id: str, account_id: str, client_order_id: str,
                 broker_order_id: str | None = None, cum: float = 0.0):
        self.order_id = order_id
        self.account_id = account_id
        self.client_order_id = client_order_id
        self.broker_order_id = broker_order_id
        self.cum = cum
        self.avg = 0.0
        self.report_lock = asyncio.Lock()
        self.pending_fill: tuple[ExecReport, float, float, bool] | None = None
        self.accepted_emitted = False
        self.cancel_requested = False


class SnapTradeBroker(Executor):
    """Order executor for SnapTrade-linked accounts (polling, no push)."""

    def __init__(
        self,
        client: SnapTradeClient,
        session_factory: async_sessionmaker,
        journal,
        settings,
        account_for: Callable[[str], str | None],  # portfolio_id -> snaptrade account id
        symbol_ids: dict[tuple[str, str], str] | None = None,  # shared with the sync
    ) -> None:
        super().__init__()
        self._client = client
        self._sf = session_factory
        self._journal = journal
        self._settings = settings
        self._account_for = account_for
        self._tracked: dict[str, _Tracked] = {}       # our order id -> state
        self._symbol_ids = symbol_ids if symbol_ids is not None else {}
        self._last_submit: dict[str, float] = {}      # account id -> monotonic ts
        self._submit_locks: dict[str, asyncio.Lock] = {}
        self._task: asyncio.Task | None = None
        self._healthy = True
        self._poll_not_before: dict[str, float] = {}  # account id -> monotonic ts (rate-limit backoff)

    # `connected` here only means "the last status poll worked"; a closing order is still handed to the
    # venue when it is false (OrderManager.place) - the submit call reports a real refusal by itself.
    exits_when_degraded = True

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        await self._resume_tracking()
        self._task = asyncio.create_task(self._poll_loop(), name="snaptrade-order-poll")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def _resume_tracking(self) -> None:
        """Re-adopt open SnapTrade orders after a restart."""
        async with self._sf() as session:
            rows = (await session.execute(
                select(Order).where(Order.status.in_(OPEN_STATUSES)))).scalars().all()
        for order in rows:
            account_id = self._account_for(order.portfolio_id)
            if account_id is None:
                continue
            t = _Tracked(order.id, account_id, dashed_uuid(order.id),
                         broker_order_id=order.broker_order_id,
                         cum=order.filled_qty or 0.0)
            t.avg = order.avg_fill_price or 0.0
            t.accepted_emitted = True  # already past SUBMITTED in a prior run
            self._tracked[order.id] = t

    @property
    def connected(self) -> bool:
        return self._healthy

    # ---------------------------------------------------------------- submit
    async def submit(self, order: BrokerOrder) -> None:
        account_id = self._account_for(order.portfolio_id or "")
        if account_id is None:
            await self.emit(ExecReport(
                kind="rejected", order_id=order.id,
                reason="portfolio is not linked to a SnapTrade account"))
            return
        client_order_id = dashed_uuid(order.id)
        if order.sec_type == "OPT":
            try:
                body = option_order_body(order)
            except ValueError as exc:
                await self.emit(ExecReport(kind="rejected", order_id=order.id, reason=str(exc)))
                return
            path = f"/api/v1/accounts/{account_id}/trading/options"
        else:
            body = {
                "account_id": account_id,
                "action": order.side.value,
                "order_type": _ORDER_TYPE[order.order_type.value],
                "time_in_force": _TIF[order.tif.value],
                "symbol": order.symbol,
                "units": order.qty,
                "client_order_id": client_order_id,
            }
            if order.limit_price is not None:
                body["price"] = order.limit_price
            if order.stop_price is not None:
                body["stop"] = order.stop_price
            path = "/api/v1/trade/place"

        tracked = _Tracked(order.id, account_id, client_order_id)
        try:
            async with self._throttle(account_id):
                if getattr(order, "preflight", None):
                    try:
                        order.preflight()
                    except ValueError:
                        await self.emit(ExecReport(kind="rejected", order_id=order.id,
                                                   reason="Market or account changed before sale"))
                        return
                result = await self._client.request("POST", path, body)
            self._healthy = True
        except SnapTradeError as exc:
            await self.emit(ExecReport(kind="rejected", order_id=order.id, reason=str(exc)))
            return
        except SnapTradeUnknownOutcome as exc:
            await self._journal.append(
                ev.BROKER_SUBMIT_UNKNOWN,
                {"error": str(exc), "clientOrderId": client_order_id},
                aggregate_type="order", aggregate_id=order.id)
            await self._reconcile_unknown(order, tracked)
            return

        broker_id = str(result.get("brokerage_order_id") or "") or None
        if not broker_id and isinstance(result.get("orders"), list) and result["orders"]:
            broker_id = str((result["orders"][0] or {}).get("brokerage_order_id") or "") or None
        tracked.broker_order_id = broker_id
        self._tracked[order.id] = tracked
        if broker_id:
            await self._link_broker_order(order.id, broker_id)
        tracked.accepted_emitted = True
        await self.emit(ExecReport(kind="accepted", order_id=order.id))

    # native multi-leg (NEXT-GAPS M1): one combined /trading/options order with
    # a `legs` array — the shape the impact probe verified Webull CA accepts
    # (2026-08-29, `snaptrade_options_check --probe income`). Fill tracking
    # rides the shared recentOrders poll like every other option order.
    supports_mleg = True

    async def submit_mleg(self, orders: list[BrokerOrder], *, net_limit: float,
                          price_effect: str, gid: str) -> None:
        if not orders:
            return
        account_id = self._account_for(orders[0].portfolio_id or "")
        if account_id is None:
            for o in orders:
                await self.emit(ExecReport(kind="rejected", order_id=o.id,
                                           reason="portfolio is not linked to a SnapTrade account"))
            return
        try:
            legs = []
            for o in orders:
                action = o.option_action or ("BUY_TO_OPEN" if o.side.value == "BUY" else "SELL_TO_OPEN")
                units = int(round(o.qty))
                if units <= 0:
                    raise ValueError("option quantity must be a whole number of contracts")
                legs.append({"instrument": {"symbol": occ.to_snaptrade(o.symbol),
                                            "instrument_type": "OPTION"},
                             "action": action, "units": units})
        except ValueError as exc:
            for o in orders:
                await self.emit(ExecReport(kind="rejected", order_id=o.id, reason=str(exc)))
            return
        body = {"order_type": "LIMIT", "time_in_force": "Day",
                "price_effect": price_effect.upper(),
                "limit_price": f"{abs(net_limit):.2f}", "legs": legs}
        path = f"/api/v1/accounts/{account_id}/trading/options"
        try:
            async with self._throttle(account_id):
                result = await self._client.request("POST", path, body)
            self._healthy = True
        except SnapTradeError as exc:
            for o in orders:
                await self.emit(ExecReport(kind="rejected", order_id=o.id, reason=str(exc)))
            return
        except SnapTradeUnknownOutcome as exc:
            for o in orders:
                await self._journal.append(
                    ev.BROKER_SUBMIT_UNKNOWN,
                    {"error": str(exc), "mlegGroup": gid},
                    aggregate_type="order", aggregate_id=o.id)
                tracked = _Tracked(o.id, account_id, dashed_uuid(o.id))
                await self._reconcile_unknown(o, tracked)
            return
        broker_id = str(result.get("brokerage_order_id") or "") or None
        if not broker_id and isinstance(result.get("orders"), list) and result["orders"]:
            broker_id = str((result["orders"][0] or {}).get("brokerage_order_id") or "") or None
        for o in orders:
            tracked = _Tracked(o.id, account_id, dashed_uuid(o.id), broker_order_id=broker_id)
            tracked.accepted_emitted = True
            self._tracked[o.id] = tracked
            if broker_id:
                await self._link_broker_order(o.id, broker_id)
            await self.emit(ExecReport(kind="accepted", order_id=o.id))

    def _throttle(self, account_id: str):
        return _SubmitThrottle(self, account_id)

    async def _link_broker_order(self, order_id: str, broker_order_id: str) -> None:
        async with self._sf() as session:
            order = await session.get(Order, order_id)
            if order is not None:
                order.broker_order_id = broker_order_id
                await session.commit()
        await self._journal.append(
            ev.BROKER_ORDER_LINKED, {"brokerOrderId": broker_order_id},
            aggregate_type="order", aggregate_id=order_id)

    async def _reconcile_unknown(self, order: BrokerOrder, tracked: _Tracked) -> None:
        """Submit outcome unknown: search the broker for our client_order_id.

        Never resubmits. Found → adopt and track; not found after the window →
        the order was (as far as we can tell) never accepted, so reject.
        """
        window = float(self._settings.get("snaptrade.reconcile_seconds", 60))
        poll_interval = min(float(self._settings.get("snaptrade.order_poll_seconds", 7.0)),
                            max(0.05, window / 5))
        deadline = time.monotonic() + window
        while time.monotonic() < deadline:
            try:
                rows = await self._client.request(
                    "GET", f"/api/v1/accounts/{tracked.account_id}/recentOrders",
                    params=_RECENT_ORDERS_PARAMS)
            except (SnapTradeError, SnapTradeUnknownOutcome):
                rows = None
            match = self._find_reconcile_match(rows or {}, order, tracked)
            if match is not None:
                broker_id = str(match.get("brokerage_order_id") or "") or None
                tracked.broker_order_id = broker_id
                self._tracked[order.id] = tracked
                if broker_id:
                    await self._link_broker_order(order.id, broker_id)
                tracked.accepted_emitted = True
                await self.emit(ExecReport(kind="accepted", order_id=order.id))
                return
            await asyncio.sleep(poll_interval)
        await self.emit(ExecReport(
            kind="rejected", order_id=order.id,
            reason="submit outcome unknown; order not found at broker after reconcile"))

    def _find_reconcile_match(self, payload: Any, order: BrokerOrder,
                              tracked: _Tracked) -> dict | None:
        rows = payload.get("orders") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return None
        known = {t.broker_order_id for t in self._tracked.values() if t.broker_order_id}
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("client_order_id") or "") == tracked.client_order_id:
                return row
            # fallback heuristic when the broker doesn't echo client ids
            if (str(row.get("brokerage_order_id") or "") not in known
                    and self._row_symbol(row) == order.symbol
                    and str(row.get("action") or "").startswith(order.side.value)
                    and abs(float(row.get("total_quantity") or 0) - order.qty) < 1e-9):
                return row
        return None

    # ---------------------------------------------------------------- impact
    async def _universal_symbol_id(self, account_id: str, symbol: str) -> str:
        """Resolve a ticker to SnapTrade's universal symbol id (cached).

        Unlike trade/place, the impact endpoint refuses plain tickers.
        """
        key = (account_id, symbol.upper())
        cached = self._symbol_ids.get(key)
        if cached:
            return cached
        result = await self._client.request(
            "POST", f"/api/v1/accounts/{account_id}/symbols",
            {"substring": symbol.split(".")[0]})
        rows = result if isinstance(result, list) else []
        for row in rows:
            uni = row.get("symbol") if isinstance(row.get("symbol"), dict) else row
            if not isinstance(uni, dict):
                continue
            ticker = str(uni.get("symbol") or "").upper()
            if ticker == symbol.upper() and uni.get("id"):
                self._symbol_ids[key] = str(uni["id"])
                return str(uni["id"])
        raise SnapTradeError(404, f"symbol {symbol} not tradable in this account")

    async def order_impact(self, account_id: str, *, symbol: str, side: str,
                           qty: float, order_type: str = "MKT",
                           limit_price: float | None = None) -> dict:
        """Broker-verified pre-trade impact: exact commission + forex fees.

        Validation only — SnapTrade reserves nothing; the trade id it returns
        expires in ~5 minutes and is intentionally discarded here.
        """
        body: dict[str, Any] = {
            "account_id": account_id,
            "action": side.upper(),
            "order_type": _ORDER_TYPE.get(order_type, "Market"),
            "time_in_force": "Day",
            "universal_symbol_id": await self._universal_symbol_id(account_id, symbol),
            "units": qty,
        }
        if limit_price is not None:
            body["price"] = limit_price
        result = await self._client.request("POST", "/api/v1/trade/impact", body)
        impacts = result.get("trade_impacts") or []
        first = impacts[0] if impacts else {}
        combined = result.get("combined_remaining_balance") or {}
        cash = combined.get("cash")
        currency = (combined.get("currency") or {})
        code = currency.get("code") if isinstance(currency, dict) else currency
        return {
            "estimatedCommission": float(first.get("estimated_commission") or 0.0),
            "forexFees": float(first.get("forex_fees") or 0.0),
            "remainingCash": float(cash) if cash is not None else None,
            "remainingCashCurrency": str(code or "") or None,
        }

    async def option_impact(self, account_id: str, *, symbol: str, side: str, qty: float,
                            order_type: str = "LMT", limit_price: float | None = None,
                            stop_price: float | None = None, action: str | None = None) -> dict:
        """Broker-side preview of an option order (`/trading/options/impact`, BETA).

        A simulation - nothing is placed or reserved. Also the live capability
        probe: Wealthsimple answers 400 code 1156 "not supported for this brokerage".
        """
        from ..domain import OrderSide as _Side, OrderType as _Type, TimeInForce as _Tif
        bo = BrokerOrder(
            id="impact", symbol=occ.normalize(symbol), sec_type="OPT",
            side=_Side(side.upper()), qty=qty, order_type=_Type(order_type.upper()),
            limit_price=limit_price, stop_price=stop_price, tif=_Tif.DAY,
            option_action=action)
        body = option_order_body(bo)
        result = await self._client.request(
            "POST", f"/api/v1/accounts/{account_id}/trading/options/impact", body)

        def _f(v):
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        return {
            "estimatedCashChange": _f(result.get("estimated_cash_change")),
            "direction": str(result.get("cash_change_direction") or "") or None,
            "estimatedFees": _f(result.get("estimated_fee_total")),
            "request": body,
        }

    # ---------------------------------------------------------------- cancel
    async def cancel(self, order_id: str) -> None:
        t = self._tracked.get(order_id)
        if t is None:
            return
        if not t.broker_order_id:
            t.cancel_requested = True  # acted on once the reconcile links it
            return
        try:
            await self._client.request(
                "POST", f"/api/v1/accounts/{t.account_id}/trading/cancel",
                {"brokerage_order_id": t.broker_order_id})
        except SnapTradeError as exc:
            log.warning("snaptrade cancel rejected for %s: %s", order_id, exc)
        except SnapTradeUnknownOutcome:
            pass  # final state arrives via poll either way

    # ---------------------------------------------------------------- polling
    async def _poll_loop(self) -> None:
        while True:
            interval = float(self._settings.get("snaptrade.order_poll_seconds", 7.0))
            if not self._tracked:
                await asyncio.sleep(max(interval, 1.0))
                continue
            try:
                await self.poll_once()
            except Exception:  # pragma: no cover - defensive
                log.exception("snaptrade order poll failed")
            await asyncio.sleep(interval)

    async def poll_once(self) -> None:
        """One pass over accounts with tracked orders; emits deltas."""
        by_account: dict[str, list[_Tracked]] = {}
        for t in list(self._tracked.values()):
            if t.pending_fill is not None:
                # The venue can omit yesterday's terminal row or throttle our
                # next request. Retry durable delivery before asking it again.
                async with t.report_lock:
                    try:
                        await self._deliver_pending(t)
                    except Exception:
                        log.exception("SnapTrade fill retry failed; order retained")
                        continue
            if self._tracked.get(t.order_id) is t:
                by_account.setdefault(t.account_id, []).append(t)
        for account_id, tracked_list in by_account.items():
            if time.monotonic() < self._poll_not_before.get(account_id, 0.0):
                continue
            try:
                payload = await self._client.request(
                    "GET", f"/api/v1/accounts/{account_id}/recentOrders",
                    params=_RECENT_ORDERS_PARAMS)
                self._healthy = True
            except SnapTradeError as exc:
                if exc.status == 429:
                    # throttled is not disconnected: stand down for as long as the venue asks, keep routing
                    wait = throttle_wait_seconds(exc.body)
                    self._poll_not_before[account_id] = time.monotonic() + wait
                    log.warning("recentOrders throttled for %s; next poll in %.0fs", account_id, wait)
                    continue
                log.warning("recentOrders failed for %s: %s", account_id, exc)
                self._healthy = False
                continue
            except SnapTradeUnknownOutcome as exc:
                log.warning("recentOrders failed for %s: %s", account_id, exc)
                self._healthy = False
                continue
            rows = payload.get("orders") if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                continue
            by_broker_id = {
                str(r.get("brokerage_order_id") or ""): r
                for r in rows if isinstance(r, dict)}
            for t in list(tracked_list):
                row = by_broker_id.get(t.broker_order_id or "")
                if row is None and t.client_order_id:
                    row = next((r for r in rows if isinstance(r, dict)
                                and str(r.get("client_order_id") or "") == t.client_order_id),
                               None)
                if row is not None:
                    await self._apply_row(t, row)
                # act on cancels that were requested before the broker id existed
                if t.cancel_requested and t.broker_order_id:
                    t.cancel_requested = False
                    await self.cancel(t.order_id)

    @staticmethod
    def _row_symbol(row: dict) -> str | None:
        opt = row.get("option_symbol")
        if isinstance(opt, dict) and opt.get("ticker"):
            return occ.from_snaptrade(str(opt["ticker"])) or str(opt["ticker"]).replace(" ", "")
        uni = row.get("universal_symbol") or {}
        ticker = uni.get("symbol") if isinstance(uni, dict) else None
        exch = (uni.get("exchange") or {}) if isinstance(uni, dict) else {}
        code = exch.get("code") if isinstance(exch, dict) else None
        return normalize_symbol(str(ticker), code) if ticker else None

    async def _deliver_pending(self, t: _Tracked) -> None:
        if t.pending_fill is None:
            return
        report, cumulative, average, executed = t.pending_fill
        if self.on_report is None:
            raise RuntimeError("SnapTrade fill has no receiver")
        await self.emit(report)
        # The callback commits the execution. Keep the exact delta and ID on
        # failure, even if the next poll reports a later cumulative quantity.
        t.cum, t.avg = cumulative, average
        t.pending_fill = None
        if executed and self._tracked.get(t.order_id) is t:
            self._tracked.pop(t.order_id)

    async def _apply_row(self, t: _Tracked, row: dict) -> None:
        async with t.report_lock:
            await self._deliver_pending(t)
            await self._apply_current_row(t, row)

    async def _apply_current_row(self, t: _Tracked, row: dict) -> None:
        if not t.broker_order_id and row.get("brokerage_order_id"):
            t.broker_order_id = str(row["brokerage_order_id"])
            await self._link_broker_order(t.order_id, t.broker_order_id)
        status = str(row.get("status") or "").upper()
        if status in _NO_ACTION:
            return
        if status in _WORKING and not t.accepted_emitted:
            await self.emit(ExecReport(kind="accepted", order_id=t.order_id))
            t.accepted_emitted = True
            return
        try:
            cum = float(row.get("filled_quantity") or 0.0)
            price = float(row.get("execution_price") or 0.0)
        except (TypeError, ValueError, OverflowError):
            log.warning("SnapTrade malformed fill fields; retaining order for reconciliation")
            return
        if (not math.isfinite(cum) or cum < 0 or (status == "EXECUTED" and (cum <= 0 or cum < t.cum))
                or (cum > t.cum + 1e-9 and (not math.isfinite(price) or price <= 0))):
            log.warning("SnapTrade incomplete execution; retaining order for reconciliation")
            return
        if cum > t.cum + 1e-9:
            delta = cum - t.cum
            # derive the tranche price from cumulative averages when possible
            fill_price = price
            if t.cum > 0 and price > 0 and t.avg > 0:
                fill_price = (cum * price - t.cum * t.avg) / delta
                if not math.isfinite(fill_price) or fill_price <= 0:
                    log.warning("SnapTrade inconsistent cumulative average; retaining prior fill state")
                    return
            report = ExecReport(kind="fill", order_id=t.order_id, fill_qty=delta,
                                fill_price=fill_price or price,
                                exec_id=exec_id_for(t.broker_order_id or t.order_id, cum))
            t.pending_fill = (report, cum, price or t.avg, status == "EXECUTED")
            await self._deliver_pending(t)
        if status in ("CANCELED", "PARTIAL_CANCELED"):
            await self.emit(ExecReport(kind="cancelled", order_id=t.order_id, reason=status.lower()))
        elif status in ("REJECTED", "FAILED"):
            await self.emit(ExecReport(kind="rejected", order_id=t.order_id, reason=f"broker status {status}"))
        elif status == "EXPIRED":
            await self.emit(ExecReport(kind="expired", order_id=t.order_id))
        elif status != "EXECUTED":
            return
        if self._tracked.get(t.order_id) is t:
            self._tracked.pop(t.order_id)


def option_order_body(order: BrokerOrder) -> dict[str, Any]:
    """BrokerOrder (OPT) -> SnapTrade `/trading/options` request body."""
    sym = occ.to_snaptrade(order.symbol)  # raises ValueError on a non-OCC symbol
    action = order.option_action or ("BUY_TO_OPEN" if order.side.value == "BUY" else "SELL_TO_CLOSE")
    if action not in ("BUY_TO_OPEN", "BUY_TO_CLOSE", "SELL_TO_OPEN", "SELL_TO_CLOSE"):
        raise ValueError(f"invalid option action {action!r}")
    units = int(round(order.qty))
    if units <= 0 or abs(units - order.qty) > 1e-9:
        raise ValueError("option quantity must be a whole number of contracts")
    body: dict[str, Any] = {
        "order_type": _OPT_ORDER_TYPE[order.order_type.value],
        "time_in_force": _TIF[order.tif.value],
        "price_effect": "DEBIT" if order.side.value == "BUY" else "CREDIT",
        "legs": [{
            "instrument": {"symbol": sym, "instrument_type": "OPTION"},
            "action": action,
            "units": units,
        }],
    }
    if order.limit_price is not None:
        body["limit_price"] = f"{float(order.limit_price):.2f}"
    if order.stop_price is not None:
        body["stop_price"] = f"{float(order.stop_price):.2f}"
    return body


class _SubmitThrottle:
    """Async context manager enforcing >=1.1s between trade/place per account."""

    MIN_SPACING = 1.1

    def __init__(self, broker: SnapTradeBroker, account_id: str) -> None:
        self._broker = broker
        self._account_id = account_id
        self._lock = broker._submit_locks.setdefault(account_id, asyncio.Lock())

    async def __aenter__(self):
        await self._lock.acquire()
        last = self._broker._last_submit.get(self._account_id, 0.0)
        wait = last + self.MIN_SPACING - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        return self

    async def __aexit__(self, *exc):
        self._broker._last_submit[self._account_id] = time.monotonic()
        self._lock.release()
        return False


# --- account sync ---------------------------------------------------------------

class SnapTradeSync:
    """Periodic authoritative sync of connections, accounts, balances, positions."""

    def __init__(
        self,
        client: SnapTradeClient,
        session_factory: async_sessionmaker,
        positions,           # PositionKeeper
        journal,
        settings,
        bus,
        ensure_symbol,       # async Callable[[str], None]
        symbol_ids: dict[tuple[str, str], str] | None = None,  # shared with the broker
    ) -> None:
        self._client = client
        self._sf = session_factory
        self._positions = positions
        self._journal = journal
        self._settings = settings
        self._bus = bus
        self._ensure_symbol = ensure_symbol
        self.symbol_ids = symbol_ids if symbol_ids is not None else {}
        self._account_to_portfolio: dict[str, str] = {}
        self._portfolio_to_account: dict[str, str] = {}
        self._mismatch_warned: set[tuple[str, str]] = set()  # (account, day) journaled once
        self.last_sync_at: str | None = None
        self.providers: list[dict] = []
        self._sync_lock = asyncio.Lock()
        self._refresh = asyncio.Event()
        self._disabled: set[str] = set()

    def request_refresh(self) -> None:
        """Wake the single sync loop. Many plans can share a recovery probe."""
        self._refresh.set()

    def _refresh_delay(self) -> float:
        normal = max(60.0, float(self._settings.get("snaptrade.sync_minutes", 15)) * 60)
        waiting_fx = any(a.get("cashPendingFx") for p in self.providers
                         if not p.get("disabled") for a in p["accounts"])
        return min(15.0, normal) if waiting_fx else normal

    def account_for(self, portfolio_id: str) -> str | None:
        return self._portfolio_to_account.get(portfolio_id)

    async def load_links(self) -> None:
        async with self._sf() as session:
            for acct in (await session.execute(select(BrokerageAccount))).scalars():
                self._account_to_portfolio[acct.id] = acct.portfolio_id
                self._portfolio_to_account[acct.portfolio_id] = acct.id

    # ---------------------------------------------------------------- loop
    async def run(self) -> None:
        while True:
            self._refresh.clear()
            started = time.monotonic()
            try:
                await self.sync_once()
                delay = self._refresh_delay()
            except Exception:
                log.exception("snaptrade sync failed")
                delay = 15.0
            # A request arriving during a read needs a subsequent read, not
            # a completion timestamp on the snapshot already in progress.
            try:
                await asyncio.wait_for(self._refresh.wait(), timeout=delay)
            except TimeoutError:
                continue
            await asyncio.sleep(max(0.0, started + 5.0 - time.monotonic()))

    async def sync_once(self) -> dict:
        async with self._sync_lock:
            return await self._sync_once_inner()

    async def _sync_once_inner(self) -> dict:
        connections = await self._client.request("GET", "/api/v1/authorizations")
        accounts = await self._client.request("GET", "/api/v1/accounts")
        conn_by_id: dict[str, dict] = {}
        for conn in connections or []:
            cid = str(conn.get("id") or "")
            brokerage = (conn.get("brokerage") or {})
            conn_by_id[cid] = {
                "connectionId": cid,
                "broker": brokerage.get("display_name") or brokerage.get("name") or "?",
                "logoUrl": brokerage.get("aws_s3_square_logo_url")
                or brokerage.get("aws_s3_logo_url") or brokerage.get("logo_url"),
                "type": str(conn.get("type") or "read"),
                "disabled": bool(conn.get("disabled")),
                "accounts": [],
            }
            if conn.get("disabled") and cid not in self._disabled:
                await self._journal.append(
                    ev.BROKER_DISCONNECTED,
                    {"broker": "snaptrade", "connection": conn_by_id[cid]["broker"],
                     "error": "connection disabled — reconnect in SnapTrade"})
                self._disabled.add(cid)
            elif not conn.get("disabled") and cid in self._disabled:
                await self._journal.append(ev.BROKER_CONNECTED, {
                    "broker": "snaptrade", "connection": conn_by_id[cid]["broker"],
                    "reason": "authorization restored"})
                self._disabled.discard(cid)

        # A disabled authorization can still supply cached numbers. Keep the last
        # committed local quantities instead and never advance its freshness stamp.
        for acct in accounts or []:
            cid = str(acct.get("brokerage_authorization") or "")
            if cid and cid in conn_by_id and cid not in self._disabled:
                await self._sync_account(acct, conn_by_id)
        await self._retain_unverified(conn_by_id)

        self.providers = list(conn_by_id.values())
        self.last_sync_at = dt.datetime.now(dt.timezone.utc).isoformat()
        payload = self.payload()
        self._bus.publish(topics.SYSTEM, {"kind": "brokerage", **payload})
        return payload

    async def _retain_unverified(self, providers: dict[str, dict]) -> None:
        """Retain the account link even when an authorization or a data read failed.

        This also works before the first successful poll after a process restart.
        The UI needs the link to keep disconnected accounts grouped and labeled.
        """
        present = {a["id"] for provider in providers.values() for a in provider["accounts"]}
        missing = self._account_to_portfolio.keys() - present
        if not missing:
            return
        async with self._sf() as s:
            links = (await s.scalars(select(BrokerageAccount).where(
                BrokerageAccount.id.in_(missing), BrokerageAccount.venue == "snaptrade"))).all()
        for link in links:
            pid = link.portfolio_id
            book = self._positions.portfolio(pid)
            if not book or book.get("archived"):
                continue
            provider = providers.setdefault(link.connection_id or link.id, {
                "connectionId": link.connection_id or "", "broker": link.institution or "Unknown brokerage",
                "type": "read", "disabled": True, "accounts": []})
            positions = [{"symbol": p["symbol"], "qty": p["qty"], "avgCost": p["avgCost"],
                          "currency": p["currency"], "price": p["last"], "marketValue": p["marketValue"]}
                         for p in self._positions.positions_list(pid) if abs(p["qty"]) > 1e-9]
            provider["accounts"].append({
                "id": link.id, "portfolioId": pid, "institution": link.institution or "",
                "name": book["name"], "number": link.number or "", "currency": book["baseCurrency"],
                "accountType": link.account_type or "", "cash": round(book["cash"], 2),
                "equity": round(await self._positions.equity(pid), 2), "positions": positions,
                "syncedAt": None, "positionsSyncedAt": None, "stale": True,
            })

    def payload(self) -> dict:
        return {
            "enabled": True,
            "lastSyncAt": self.last_sync_at,
            "providers": self.providers,
        }

    async def _sync_account(self, acct: dict, conn_by_id: dict[str, dict]) -> None:
        account_id = str(acct.get("id") or "")
        if not account_id:
            return
        institution = str(acct.get("institution_name") or "?")
        acct_name = str(acct.get("name") or acct.get("number") or account_id[:8])
        number = str(acct.get("number") or "")
        currency = self._account_currency(acct)
        conn_id = str(acct.get("brokerage_authorization") or "")
        account_type = str((acct.get("meta") or {}).get("type") or acct.get("raw_type") or "")
        display_name = _display_name(institution, acct_name, account_type)

        portfolio_id = self._account_to_portfolio.get(account_id)
        if portfolio_id is None:
            portfolio_id = await self._provision(
                account_id, conn_id, institution, display_name, number, currency, acct)
        else:
            await self._maybe_rename(portfolio_id, display_name)

        revision = self._positions.revision(portfolio_id)
        cash, cash_balances = await self._fetch_cash(account_id, currency, acct)
        cash_known = cash is not None
        positions_requested = dt.datetime.now(dt.timezone.utc)
        positions = await self._fetch_positions(account_id)
        held = [p for p in self._positions.positions_list(portfolio_id) if abs(float(p.get("qty") or 0)) > 1e-9]
        if positions is None or (not cash_known and not cash_balances):
            # 2026-11-19: an outage answer (no balances, no positions) for a book that holds shares is NOT a flat
            # account - the 13:31 ET sync level-set Wealthsimple's 22 ANT to 0. Skip this pass; the book stands.
            skip_key = (account_id, "unavailable", dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H"))
            if skip_key not in self._mismatch_warned:
                self._mismatch_warned.add(skip_key)
                log.warning("SnapTrade sync skipped for %s: broker data unavailable", display_name)
                await self._journal.append(
                    "SnapTradeSyncSkipped",
                    {"account": display_name, "reason": "broker data unavailable (no balances/positions)",
                     "heldInBook": len(held)},
                    aggregate_type="portfolio", aggregate_id=portfolio_id, portfolio_id=portfolio_id)
            return
        if cash is None:
            # 2026-11-19: no FX rate for a currency the account holds (the first sync after a restart runs before
            # the USD/CAD quote arrives). Adding the wallets 1:1 read a C$24.7k account as C$19.7k, moved "today"
            # by thousands and tripped the daily-loss halt on two real books. The book's cash stands until a rate
            # is known; positions still level-set.
            cash = float((self._positions.portfolio(portfolio_id) or {}).get("cash") or 0.0)
            skip_key = (account_id, "cash-fx", dt.datetime.now(dt.timezone.utc).date().isoformat())
            if skip_key not in self._mismatch_warned:
                self._mismatch_warned.add(skip_key)
                log.warning("SnapTrade cash level-set skipped for %s: no FX rate into %s", display_name, currency)
                await self._journal.append(
                    "SnapTradeCashSkipped",
                    {"account": display_name, "reason": "no FX rate" if cash_balances else "balances unavailable",
                     "bookCurrency": currency, "cashBalances": cash_balances, "cashKept": round(cash, 2)},
                    aggregate_type="portfolio", aggregate_id=portfolio_id, portfolio_id=portfolio_id)
        # pre-seed the impact endpoint's symbol-id cache from held positions —
        # saves a brokerage API call per fee check (Wealthsimple rate-limits)
        for p in positions:
            if p.get("universalId"):
                self.symbol_ids[(account_id, p["symbol"].upper())] = p["universalId"]
        for p in positions:
            try:
                await self._ensure_symbol(p["symbol"])
            except Exception:  # pragma: no cover
                log.debug("ensure_symbol failed for %s", p["symbol"])

        try:
            await self._positions.sync_portfolio_state(
                portfolio_id, cash=cash, expected_revision=revision, wallet_fx=not cash_known,
                positions=[{"symbol": p["symbol"], "secType": p.get("secType", "STK"),
                            "qty": p["qty"], "avgCost": p["avgCost"],
                            "currency": p.get("currency"),
                            "price": p.get("price")} for p in positions])
        except StalePortfolioSnapshot:
            await self._journal.append(
                "SnapTradeSyncSkipped", {"reason": "position changed during sync"},
                aggregate_type="portfolio", aggregate_id=portfolio_id, portfolio_id=portfolio_id)
            return

        now = dt.datetime.now(dt.timezone.utc)
        if cash_known:
            async with self._sf() as session:
                row = await session.get(BrokerageAccount, account_id, with_for_update=True)
                if row is not None:
                    row.last_synced_at = now
                    row.meta = {**(row.meta or {}), "balance": acct.get("balance"), "rawName": acct.get("name")}
                    await session.commit()

        equity = await self._positions.equity(portfolio_id)
        # Cross-check our FX-converted equity against the broker's own total —
        # a silent currency/parsing bug should never hide again. The broker
        # total comes from SnapTrade's overnight holdings sync, so live-price
        # and FX-source drift is expected: only deviations beyond 5% are
        # structural enough to warn about.
        broker_total = float(((acct.get("balance") or {}).get("total") or {}).get("amount") or 0.0)
        broker_synced_at = ((acct.get("sync_status") or {}).get("holdings") or {}
                            ).get("last_successful_sync")
        mismatch = None
        fx_ready = self._positions.valuation_ready(portfolio_id)
        if fx_ready and broker_total > 1.0 and equity > 1.0:
            pct = (equity - broker_total) / broker_total * 100
            if abs(pct) > 5.0:
                mismatch = {"computedEquity": round(equity, 2),
                            "brokerTotal": round(broker_total, 2),
                            "pct": round(pct, 2)}
                warn_key = (account_id, dt.datetime.now(dt.timezone.utc).date().isoformat())
                if warn_key not in self._mismatch_warned:
                    self._mismatch_warned.add(warn_key)
                    await self._journal.append(
                        ev.BROKER_SYNC_MISMATCH,
                        {**mismatch, "account": display_name},
                        aggregate_type="portfolio", aggregate_id=portfolio_id,
                        portfolio_id=portfolio_id)
        entry = {
            "id": account_id,
            "portfolioId": portfolio_id,
            "institution": institution,
            "name": display_name,
            "number": number,
            "currency": currency,
            "accountType": str((acct.get("meta") or {}).get("type") or acct.get("raw_type") or ""),
            "cash": round(cash, 2),
            "cashBalances": cash_balances,
            "equity": round(equity, 2),
            "brokerTotal": round(broker_total, 2) if broker_total else None,
            "brokerSyncedAt": broker_synced_at,
            "closed": str(acct.get("status", "")).lower() == "closed" or acct.get("is_closed") is True,
            "mismatch": mismatch,
            "syncedAt": now.isoformat() if cash_known else None,
            "positionsSyncedAt": positions_requested.isoformat(),
            "cashPendingFx": not fx_ready,
            "stale": not fx_ready,
            "positions": positions,
        }
        target = conn_by_id.get(conn_id)
        if target is None:
            target = conn_by_id.setdefault(conn_id or account_id, {
                "connectionId": conn_id, "broker": institution, "type": "read",
                "disabled": False, "accounts": []})
        target["accounts"].append(entry)

    def _account_currency(self, acct: dict) -> str:
        bal = ((acct.get("balance") or {}).get("total") or {})
        cur = bal.get("currency")
        if isinstance(cur, dict):
            cur = cur.get("code")
        return str(cur or "CAD").upper()

    async def _maybe_rename(self, portfolio_id: str, name: str) -> None:
        pf = self._positions.portfolio(portfolio_id)
        if pf is None or pf.get("name") == name:
            return
        async with self._sf() as session:
            row = await session.get(Portfolio, portfolio_id)
            if row is not None:
                row.name = name
                await session.commit()
        pf["name"] = name

    async def _provision(self, account_id: str, conn_id: str, institution: str,
                         name: str, number: str, currency: str, acct: dict) -> str:
        pid = new_id()
        async with self._sf() as session:
            portfolio = Portfolio(
                id=pid, name=name, kind="live", base_currency=currency,
                starting_cash=0.0, cash=0.0, source_name="snaptrade")
            session.add(portfolio)
            await session.commit()  # link's FK needs the portfolio row first
            link = BrokerageAccount(
                id=account_id, portfolio_id=pid, venue="snaptrade",
                connection_id=conn_id or None, institution=institution,
                number=number or None, currency=currency,
                account_type=str((acct.get("meta") or {}).get("type") or "") or None)
            session.add(link)
            await session.commit()
        self._account_to_portfolio[account_id] = pid
        self._portfolio_to_account[pid] = account_id
        self._positions.register_portfolio(portfolio, venue="snaptrade")
        await self._journal.append(
            ev.BROKERAGE_ACCOUNT_LINKED,
            {"accountId": account_id, "institution": institution, "name": name,
             "currency": currency},
            portfolio_id=pid)
        self._bus.publish(topics.PORTFOLIO, {
            "id": pid, "name": name, "kind": "live", "cash": 0.0, "ts": now_iso()})
        return pid

    async def _fetch_cash(self, account_id: str, currency: str,
                          acct: dict) -> tuple[float | None, list[dict]]:
        """All cash balances FX-converted into the account currency.

        A total of None means a wallet could not be converted (no FX rate): the caller
        keeps the book's cash rather than level-set it to a 1:1 sum.

        Accounts hold cash in several currencies at once (Webull CASH keeps a
        USD wallet inside a CAD account) — dropping non-primary currencies
        silently undercounts equity.
        Returns (total in account ccy, [{currency, cash}] native breakdown).
        """
        try:
            balances = await self._client.request(
                "GET", f"/api/v1/accounts/{account_id}/balances")
        except (SnapTradeError, SnapTradeUnknownOutcome):
            balances = None
        # Account totals include securities. Only complete currency wallets can
        # establish cash. Absent, malformed or duplicate currencies mean unknown.
        if not isinstance(balances, list) or not balances:
            return None, []
        entries: list[dict] = []
        seen = set()
        for bal in balances:
            if not isinstance(bal, dict) or isinstance(bal.get("cash"), bool):
                return None, []
            cur = bal.get("currency") or {}
            code = str((cur.get("code") if isinstance(cur, dict) else cur) or "").strip().upper()
            try:
                amount = float(bal.get("cash"))
            except (TypeError, ValueError, OverflowError):
                return None, []
            if not code or code in seen or not math.isfinite(amount):
                return None, []
            seen.add(code)
            entries.append({"currency": code, "cash": amount})
        fx = self._positions.fx
        total = 0.0
        for entry in entries:
            if abs(entry["cash"]) < 0.005:
                continue
            rate = (fx.rate(entry["currency"], currency)
                    or fx.rate(entry["currency"], currency, max_age_ms=4 * 86_400_000))
            if rate is None or not math.isfinite(rate) or rate <= 0:
                return None, entries
            total += entry["cash"] * rate
        return (total, entries) if math.isfinite(total) else (None, [])

    @staticmethod
    def _parse_positions(rows, *, unified: bool) -> list[dict] | None:
        """Distinguish a verified empty list from a broken or partial response."""
        if not isinstance(rows, list):
            return None
        result, keys = [], set()
        for row in rows:
            if not isinstance(row, dict):
                return None
            if unified:
                instrument = row.get("instrument")
                if not isinstance(instrument, dict) or not instrument.get("kind"):
                    return None
                if str(instrument["kind"]).lower() not in _EQUITY_KINDS | {"option"}:
                    continue  # crypto and other asset classes are outside this projection
            try:
                qty = row.get("units")
                if not unified and qty is None:
                    qty = row.get("fractional_units")
                if isinstance(qty, bool) or not math.isfinite(float(qty)):
                    return None
                if abs(float(qty)) < 1e-12:
                    continue
                item = extract_unified_position(row) if unified else extract_position(row)
            except (AttributeError, TypeError, ValueError, OverflowError):
                return None
            if (not item or not item["symbol"] or not math.isfinite(item["avgCost"])
                    or not math.isfinite(item.get("price") or 0)):
                return None
            key = (item["symbol"], item["secType"])
            if key in keys:
                return None
            keys.add(key)
            result.append(item)
        return result

    async def _fetch_positions(self, account_id: str) -> list[dict] | None:
        """Parsed positions via the unified endpoint, legacy as fallback. None = the fetch FAILED (unknown) - never
        the same thing as an empty account (2026-11-19)."""
        try:
            payload = await self._client.request(
                "GET", f"/api/v1/accounts/{account_id}/positions/all")
            if not isinstance(payload, dict) or "results" not in payload:
                return None
            return self._parse_positions(payload.get("results"), unified=True)
        except SnapTradeError as exc:
            if exc.status not in (404, 410):
                log.warning("positions/all failed for %s: %s", account_id, exc)
                return None
        except SnapTradeUnknownOutcome as exc:
            log.warning("positions/all failed for %s: %s", account_id, exc)
            return None
        # older accounts: the pre-2026 positions endpoint
        try:
            rows = await self._client.request(
                "GET", f"/api/v1/accounts/{account_id}/positions")
        except (SnapTradeError, SnapTradeUnknownOutcome) as exc:
            log.warning("positions fetch failed for %s: %s", account_id, exc)
            return None
        return self._parse_positions(rows, unified=False)


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()

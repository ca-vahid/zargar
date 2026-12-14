"""One-shot, session-bound user authority over a future standing order.

No order submission here. A permission dies on restart, revocation or expiry. Standing
orders retain ownership of working orders and exits after the entry authority ends.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import math
from zoneinfo import ZoneInfo

from ..domain import new_id
from ..marketstructure.market_calendar import is_trading_day, session_close_minutes
from ..risk import BookRiskSettings

ET = ZoneInfo("America/New_York")
PHRASE = "AUTHORIZE ONE LIVE SHARE"


class ScoutPermission:
    def __init__(self, engine):
        self.engine = engine
        self.current = None
        self._lock = asyncio.Lock()

    def now(self):
        return dt.datetime.now(ET)

    def problem(self, pid):
        e = self.engine
        p = e.positions.portfolio(pid) if pid else None
        if (not e._paired or not p or p.get("kind") != "live" or p.get("venue") != "ibkr"
                or p.get("archived") or p.get("baseCurrency") != "USD"):
            return "Requires the pinned USD live account and separate gateways"
        if e.settings.get("execution.standing_orders.allow_live", False) is not True:
            return "Live standing orders disabled"
        if e.settings.get("trading.mode") != "live":
            return "Real order routing disabled"
        if e.config.quote_source == "sim" or type(getattr(e, "feed", None)).__name__ == "SimQuoteFeed":
            return "Simulation data cannot authorize real entries"
        if not getattr(e, "ibkr_settled_known", False):
            return "Settled cash unavailable"
        pct = float(BookRiskSettings(e.settings, pid).get("risk.daily_loss_halt_pct", 0) or 0)
        if not (0 < pct < 100):
            return "Set an account daily loss limit first"
        return e.trading_halted(pid) or e.gateway_block(p)

    def status(self):
        g = self.current
        if g and self.now() >= g["expires"]:
            self.current = g = None
        return None if not g else {**g, "expires": g["expires"].isoformat(), "start": g["start"].isoformat()}

    async def authorize(self, pid, lane, cap, risk, confirm):
        async with self._lock:
            now = self.now()
            if confirm != PHRASE or lane not in ("claude", "gpt"):
                raise ValueError("Explicit confirmation and a selected model are required")
            if not (math.isfinite(cap) and math.isfinite(risk) and 0 < risk < cap):
                raise ValueError("Choose positive USD caps with planned risk below price")
            if not is_trading_day(now.date()) or now.hour * 60 + now.minute >= 10 * 60:
                raise ValueError("Activate on the intended trading day before 10:00 ET")
            if not pid:
                raise ValueError("Choose an account")
            if self.status():
                raise ValueError("Revoke the existing permission first")
            problem = self.problem(pid)
            if problem:
                raise ValueError(problem)
            async with self.engine.sf() as session:
                if await self.engine.scout_service.desk._paper_unresolved(session):
                    raise ValueError("Reconcile the outstanding paper positions first")
            end = min(session_close_minutes(now.date()) - 15, 15 * 60 + 30)
            grant = dict(id=new_id(), portfolioId=pid, lane=lane, cap=cap, risk=risk,
                         start=now, expires=now.replace(hour=end//60, minute=end%60, second=0, microsecond=0),
                         symbol=None, orderId=None)
            await self.engine.journal.append("ScoutPermission", {"stage": "authorized", "id": grant["id"],
                "lane": lane, "cap": cap, "risk": risk, "expires": grant["expires"].isoformat()}, portfolio_id=pid)
            self.current = grant
            return self.status()

    async def revoke(self, *, order_id=None):
        async with self._lock:
            if order_id and (not self.current or self.current["orderId"] != order_id):
                return
            g, self.current = self.current, None
            if g:
                await self.engine.journal.append("ScoutPermission", {"stage": "revoked", "id": g["id"]},
                                                 portfolio_id=g["portfolioId"])

    async def offer(self, cid, lane, ticker, plan, run_started):
        """Only the first eligible new model limit pick. No replay of earlier alerts."""
        async with self._lock:
            g = self.current
            if (not g or not cid or g["symbol"] or lane != g["lane"] or run_started <= g["start"]
                    or run_started.astimezone(ET).date() != g["start"].date()):
                return
            if self.now() >= g["expires"] or self.problem(g["portfolioId"]):
                return
            entry = plan.get("entry", {})
            if entry.get("kind") != "limit" or not ticker.isalpha() or not ticker.isascii():
                return
            cap = round(float(entry.get("limit") or 0), 2)
            stop = float(plan.get("stop") or 0)
            target = float((plan.get("targets") or [0])[0])
            if not (0 < stop < cap <= g["cap"] and cap - stop <= g["risk"] and cap < target < cap * 2):
                return
            g["symbol"] = ticker
            service = self.engine.standing_orders
            # Reserve the grant before any I/O. A failed draft never falls through to another symbol.
            draft = await service.create({"portfolioId": g["portfolioId"], "symbol": ticker, "side": "BUY",
                "qty": 1, "trigger": "at", "notBefore": "10:00", "maxPrice": cap, "slippagePct": 0,
                "stopLossPct": 100 * (cap-stop) / cap, "takeProfitPct": 100 * (target-cap) / cap,
                "expiresOn": g["expires"].date().isoformat(), "note": f"Scout idea {cid} · one share"})
            g["orderId"] = draft["id"]
            g.update(stop=stop, limit=cap, firstTarget=target)
            try:
                await service.arm(draft["id"], "", armed_by="scout:" + g["id"])
            except Exception:
                # A failed grant cannot be reused to arm another symbol.
                self.current = None
                await self.engine.journal.append("ScoutPermission", {"stage": "arm_failed", "id": g["id"]},
                                                 portfolio_id=g["portfolioId"])
                raise
            await self.engine.journal.append("ScoutPermission", {
                "stage": "consumed", "id": g["id"], "candidateId": cid, "standingId": draft["id"],
                "lane": lane, "symbol": ticker, "limit": cap, "stop": stop, "target": target},
                portfolio_id=g["portfolioId"])

    def validate(self, row, limit=None):
        g = self.current
        if (not g or row.armed_by != "scout:" + g["id"] or g["orderId"] != row.id
                or g["portfolioId"] != row.portfolio_id or row.symbol != g["symbol"]
                or self.now() >= g["expires"] or row.qty != 1 or row.side != "BUY"
                or row.trigger != "at" or row.not_before != "10:00" or row.spend_all or row.budget is not None
                or row.expires_on != g["expires"].date().isoformat() or not row.max_price
                or not 0 < row.max_price <= g["cap"] or row.max_price != g["limit"]
                or not row.stop_loss_pct or not row.take_profit_pct
                or not math.isclose(row.stop_loss_pct, 100 * (g["limit"] - g["stop"]) / g["limit"])
                or not math.isclose(row.take_profit_pct, 100 * (g["firstTarget"] - g["limit"]) / g["limit"])
                or row.max_price * row.stop_loss_pct / 100 > g["risk"] + 1e-8):
            raise ValueError("Scout authorization absent, changed or expired")
        problem = self.problem(row.portfolio_id)
        if problem:
            raise ValueError(problem)
        if limit is not None:
            current = self.now()
            if current.hour < 10 or current.date() != g["start"].date():
                raise ValueError("Outside the approved entry window")
            q = self.engine.quotes.get(row.symbol)
            if (q is None or not q.bid or not q.ask or not math.isfinite(q.bid) or not math.isfinite(q.ask)
                    or q.bid <= 0 or q.ask < q.bid or getattr(q, "halted", False)
                    or q.ask <= g["stop"] or q.ask > row.max_price
                    or (q.ask - q.bid) * 200 / (q.ask + q.bid) > float(
                        self.engine.settings.get("techniques.scout.gate_max_spread_pct", 0.5))):
                raise ValueError("Current quote is outside the approved limit or spread")
            if not g["stop"] < limit <= row.max_price:
                raise ValueError("Price is outside the authorized plan")
            cash = float(self.engine.positions.portfolio(row.portfolio_id).get("cash") or 0)
            if not math.isfinite(cash) or cash < limit:
                raise ValueError("Insufficient settled funds")
            if self.engine.positions.position_qty(row.portfolio_id, row.symbol, "STK"):
                raise ValueError("Holding already exists in this account")
            age = self.engine.quotes.age_seconds(row.symbol)
            if age is None or not 0 <= age <= float(self.engine.settings.get("risk.stale_quote_seconds", 10)):
                raise ValueError("Quote expired before submission")

"""Long stock exit orchestration. All sales pass through OrderManager."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import logging
import math
import re
from collections import defaultdict

from sqlalchemy import select

from .. import bus
from ..domain import new_id
from ..marketstructure.market_calendar import is_trading_day, session_close_minutes
from ..models import ExitPlan, ExitPlanRequest, ExitPlanTarget, ManagedPositionRow, StandingOrder, utcnow
from . import exit_rules as rules
from .exit_runner import ExitRunner

log = logging.getLogger(__name__)
TERMINAL = ("stopped", "finished")


class Conflict(ValueError):
    pass


def _request(key, scope, body):
    if not isinstance(key, str) or not 1 <= len(key.strip()) <= 100:
        raise ValueError("An idempotency key is required.")
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return scope + ":" + key.strip(), digest


def _targets(rows):
    return [
        {"id": t.id, "price": t.price, "qty": t.qty, "filledQty": t.filled_qty, "status": t.status}
        for t in sorted(rows, key=lambda t: t.price)
        if t.status != "removed"
    ]


class ExitPlans(ExitRunner):
    def __init__(self, standing):
        self.standing = standing
        self.engine = standing.engine
        self.clock = utcnow
        self.locks = defaultdict(asyncio.Lock)
        self.task = None
        self.running = {}
        self.watch = {}
        self.notifications = set()
        self.next_sync = {}

    def setting(self, name, default):
        return self.engine.settings.get("execution.exit_plans." + name, default)

    def holding(self, pid, symbol):
        return next(
            (
                v
                for v in self.engine.positions.positions_list(pid)
                if v["symbol"] == symbol and v["secType"] == "STK" and v["qty"] > 0
            ),
            {},
        )

    def held(self, pid, symbol):
        return math.floor(max(0, self.engine.positions.position_qty(pid, symbol, "STK")) + 1e-9)

    def _ready(self, pid, now, since=0):
        e = self.engine
        pf = e.positions.portfolio(pid)
        if not pf or pf.get("archived") or pf.get("quarantined"):
            return "This account is unavailable."
        if pf["kind"] == "sim":
            return None if e.sim_executor.connected else "The simulator is disconnected."
        if pf["kind"] not in ("paper", "live"):
            return "Choose a personal stock account."
        if self.standing.s("allow_live", False) is not True:
            return "Broker orders are off. Enable them in Standing orders."
        venue = e.executor_for(pf)
        if not venue or not venue.connected or e.orders.account_mismatch(pid):
            return "Your broker is disconnected."
        if pf.get("venue") == "snaptrade":
            if not e.snaptrade_sync:
                return "Waiting for account sync."
            for provider in e.snaptrade_sync.payload().get("providers", []):
                for account in provider.get("accounts", []):
                    if account.get("portfolioId") != pid:
                        continue
                    if provider.get("disabled") or provider.get("type") != "trade" or account.get("closed"):
                        return "Your broker needs a fresh trading connection."
                    # Only a validated share snapshot may bypass missing wallet FX.
                    stamp = account.get("positionsSyncedAt")
                    if not stamp and not account.get("stale"):
                        stamp = account.get("syncedAt")
                    if (
                        stamp
                        and dt.datetime.fromisoformat(stamp).timestamp() > since
                        and 0
                        <= (now - dt.datetime.fromisoformat(stamp)).total_seconds()
                        <= max(120, 60 * float(e.settings.get("snaptrade.sync_minutes", 15)) + 60)
                    ):
                        return None
            return "Waiting for account sync."
        snapshot = e._gateway_snapshots.get(bool(e._paired and pf["kind"] == "paper"))
        if (
            not snapshot
            or snapshot[2].get("portfolioId") != pid
            or snapshot[0].timestamp() <= since
            or e.gateway_block(pf, reduce_only=True)
            or not getattr(venue, "caught_up", False)
        ):
            return "Waiting for a verified broker sync."
        return None

    async def owners(self, session, pid, symbol):
        rows = list(
            await session.scalars(
                select(ManagedPositionRow).where(
                    ManagedPositionRow.portfolio_id == pid,
                    ManagedPositionRow.symbol == symbol,
                    ManagedPositionRow.status.in_(("open", "opening", "closing", "attention")),
                )
            )
        )
        return [
            m
            for m in rows
            if not m.legs
            or any(
                leg.get("secType", "STK") == "STK" and leg.get("symbol", symbol) == symbol for leg in m.legs
            )
        ]

    def usable(self, q, now):
        return rules.quote_ok(q, now, float(self.engine.settings.get("risk.stale_quote_seconds", 10)))

    async def preview(self, body):
        pid = str(body.get("portfolioId", ""))
        symbol = str(body.get("symbol", "")).strip().upper()
        pf = self.engine.positions.portfolio(pid)
        if (
            not pf
            or pf.get("archived")
            or pf.get("quarantined")
            or pf["kind"] not in ("live", "paper", "sim")
            or body.get("secType", "STK") != "STK"
            or not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,30}", symbol)
        ):
            raise ValueError("Choose a held stock.")
        pos = self.holding(pid, symbol)
        total = self.held(pid, symbol)
        if not total:
            raise ValueError("There are no whole shares to sell.")
        qty = rules.shares(body.get("qty", "all"), total, total)
        now = self.clock().astimezone(rules.ET)
        q = self.engine.quotes.get(symbol)
        bid = q.bid if self.usable(q, now) else None
        cost = float(pos.get("avgCost") or 0)
        targets, protection, timed, ends = rules.parse(body, qty, bid)
        async with self.engine.sf() as session:
            managed = await self.owners(session, pid, symbol)
            existing = await session.scalar(select(ExitPlan).where(ExitPlan.active_key == pid + ":" + symbol))
            other = existing.id if existing else None
            standing = list(
                await session.scalars(
                    select(StandingOrder).where(
                        StandingOrder.portfolio_id == pid,
                        StandingOrder.symbol == symbol,
                        StandingOrder.side == "SELL",
                        StandingOrder.status.in_(("armed", "working", "placing")),
                    )
                )
            )
        peak = max(bid or 0, (existing.high_water or 0) if existing else 0) or None
        floor = rules.floor_price(protection, peak)
        immediate = 0
        reason = self._ready(pid, now)
        if bid and not reason and rules.regular(now):
            minute = rules.deadline(timed, now.date())
            if (floor and bid <= floor) or (minute is not None and now.hour * 60 + now.minute >= minute):
                immediate = qty
            elif targets and bid >= targets[0]["price"]:
                immediate = sum(t["qty"] for t in targets if t["price"] <= bid)
        lines = []
        for t in targets:
            t["profit"] = round((t["price"] - cost) * t["qty"], 2)
            lines.append(f"Sell {t['qty']} at ${t['price']:.2f} or higher.")
        if floor:
            lines.append(
                f"Sell what remains at a floor of ${floor:.2f}."
                if protection["kind"] == "floor"
                else "Trail the regular-session high."
            )
        if timed:
            lines.append(f"Sell what remains at {rules.clock(timed, now.date())} ET.")
        return {
            "portfolioId": pid,
            "symbol": symbol,
            "qty": qty,
            "held": total,
            "cost": cost,
            "bid": bid,
            "targets": targets,
            "protection": protection,
            "timedExit": timed,
            "ends": ends,
            "effectiveTime": rules.clock(timed, now.date()),
            "summary": " ".join(lines),
            "immediateQty": immediate,
            "profitAtTargets": round(sum(t["profit"] for t in targets), 2),
            "profitAtFloor": round((floor - cost) * qty, 2) if floor else None,
            "managedBy": [m.technique for m in managed],
            "standing": [v.id for v in standing],
            "existing": other,
            "backupAvailable": False,
            "afterHoursAvailable": False,
            "issue": reason
            or (None if bid else "No fresh bid and ask. This plan cannot sell until live prices arrive."),
        }

    def view(self, p, ts):
        now = self.clock().astimezone(rules.ET)
        state = p.state
        issue = self._ready(p.portfolio_id, now, state.get("offline", 0))
        pending = state.get("work")
        notice = state.get("note")
        until = state.get("undo", {}).get("until")
        q = self.engine.quotes.get(p.symbol)
        price = next((v["price"] for v in _targets(ts) if v["status"] == "pending"), None)
        waiting = None
        if price and self.usable(q, now) and price > q.bid:
            waiting = f"Waiting: ${price - q.bid:.2f} to go"
        disabled = bool(
            issue
            or p.status not in ("active", "selling")
            or state.get("blocked")
            or (rules.regular(now) and not self.usable(q, now))
        )
        return {
            "id": p.id,
            "version": p.version,
            "portfolioId": p.portfolio_id,
            "symbol": p.symbol,
            "qty": p.starting_qty,
            "remaining": p.remaining_qty,
            "status": p.status,
            "cost": p.cost,
            "targets": _targets(ts),
            "protection": p.protection,
            "highWater": p.high_water,
            "floor": rules.floor_price(p.protection, p.high_water),
            "timedExit": p.timed_exit,
            "effectiveTime": rules.clock(p.timed_exit, now.date()),
            "ends": p.ends,
            "expiresOn": state.get("expires"),
            "createdBy": p.created_by,
            "createdAt": p.created_at.isoformat(),
            "coverage": "Not protected" if disabled or p.protection["kind"] == "none" else "PC only",
            "backupAvailable": False,
            "afterHoursAvailable": False,
            "working": bool(pending),
            "extra": state.get("extra", 0),
            "sold": state.get("sold", 0),
            "undoUntil": until,
            "message": (
                notice if p.status in (*TERMINAL, "needs_attention", "paused") else issue or notice or waiting
            )
            or "",
        }

    async def _load(self, session, key):
        p = await session.get(ExitPlan, key)
        if p is None:
            raise ValueError("Plan not found.")
        return p, list(await session.scalars(select(ExitPlanTarget).where(ExitPlanTarget.plan_id == key)))

    async def listing(self, active=True):
        async with self.engine.sf() as s:
            query = select(ExitPlan).order_by(ExitPlan.created_at.desc())
            if active:
                query = query.where(ExitPlan.active_key.is_not(None))
            rows = list(await s.scalars(query.limit(500) if not active else query))
            by = defaultdict(list)
            if rows:
                for t in await s.scalars(
                    select(ExitPlanTarget).where(ExitPlanTarget.plan_id.in_([x.id for x in rows]))
                ):
                    by[t.plan_id].append(t)
            return [self.view(p, by[p.id]) for p in rows]

    async def get(self, key):
        async with self.engine.sf() as s:
            return self.view(*await self._load(s, key))

    async def save(self, s, p, ts, stage, message=None, *, bump=True):
        from sqlalchemy.orm.attributes import flag_modified

        if bump:
            p.version += 1
        if p.status in TERMINAL and not p.state.get("work"):
            p.active_key = None
        p.updated_at = self.clock()
        flag_modified(p, "state")
        event = self.engine.journal.stage(
            s,
            "ExitPlan",
            {
                "stage": stage,
                "symbol": p.symbol,
                "status": p.status,
                "version": p.version,
                "remaining": p.remaining_qty,
                "message": message,
                "work": p.state.get("work"),
                **(
                    {
                        "targets": _targets(ts),
                        "protection": p.protection,
                        "timedExit": p.timed_exit,
                        "ends": p.ends,
                        "expiresOn": p.state.get("expires"),
                    }
                    if stage in ("created", "edit", "stop", "undo", "taken_over")
                    else {}
                ),
            },
            aggregate_type="exit_plan",
            aggregate_id=p.id,
            portfolio_id=p.portfolio_id,
        )
        await s.commit()
        self.engine.journal.publish(event)
        result = self.view(p, ts)
        self.engine.bus.publish(bus.EXIT_PLAN, result)
        if p.active_key:
            self.watch[p.id] = p.symbol
        else:
            self.watch.pop(p.id, None)
        if message:
            task = asyncio.create_task(
                self.standing._push(
                    f"{p.symbol} exit plan",
                    message,
                    key=f"exit:{event.id}",
                    level="warning"
                    if p.status == "needs_attention"
                    or stage in ("offline", "quote_wait", "missed_time", "retry", "refused")
                    else "info",
                    action=p.status == "needs_attention"
                    or stage in ("offline", "quote_wait", "missed_time", "refused"),
                    portfolio_id=p.portfolio_id,
                )
            )
            self.notifications.add(task)
            task.add_done_callback(self.notifications.discard)
        return result

    async def _duplicate(self, s, key, digest):
        req = await s.get(ExitPlanRequest, key)
        if not req:
            return None
        if req.fingerprint != digest:
            raise Conflict("This request already used a different plan.")
        return await self.get(req.plan_id)

    @staticmethod
    async def _check_buy_exits(s, pid, symbol):
        if await s.scalar(
            select(StandingOrder.id).where(
                StandingOrder.portfolio_id == pid,
                StandingOrder.symbol == symbol,
                StandingOrder.side == "BUY",
                StandingOrder.status.in_(("armed", "working", "placing")),
                (StandingOrder.stop_loss_pct > 0) | (StandingOrder.take_profit_pct > 0),
            )
        ):
            raise Conflict(
                "A standing buy already has exits on this stock. Resolve it before starting a plan."
            )

    async def create(self, body, key):
        request, digest = _request(key, "create", body)
        async with self.standing._arm_lock, self.engine.sf() as s:
            existing = await self._duplicate(s, request, digest)
            if existing:
                return existing
            spec = await self.preview(body)
            pid, sym = spec["portfolioId"], spec["symbol"]
            await self._check_buy_exits(s, pid, sym)
            if spec["existing"]:
                raise Conflict("This holding already has a plan.")
            if (
                self.standing._kind(pid) in ("paper", "live")
                and self.standing.s("allow_live", False) is not True
            ):
                raise ValueError("Enable broker orders in Standing orders first.")
            if sorted(spec["standing"]) != sorted(body.get("convertStandingIds") or []):
                raise Conflict("Choose whether to replace the existing standing sales.")
            if body.get("expectedManagers", spec["managedBy"]) != spec["managedBy"]:
                raise Conflict("The exit manager changed. Review this holding again.")
            if spec["managedBy"] and body.get("takeOver") is not True:
                raise Conflict(
                    "Managed by " + ", ".join(spec["managedBy"]) + ". Choose Take over to replace its exits."
                )
            now = self.clock().astimezone(rules.ET)
            if spec["ends"] == "today" and (
                not is_trading_day(now.date())
                or now.hour * 60 + now.minute >= session_close_minutes(now.date())
            ):
                raise ValueError("Today’s session has ended. Choose until stopped.")
            if spec["managedBy"] and spec["issue"]:
                raise Conflict(spec["issue"])
            owners = await self.owners(s, pid, sym)
            if len(owners) > 1 or [m.technique for m in owners] != spec["managedBy"]:
                raise Conflict("Review the existing managers before taking over.")
            for sid in spec["standing"]:
                old = await s.get(StandingOrder, sid)
                if old.status != "armed" or old.order_id or old.filled_qty:
                    raise Conflict("Wait for the working standing sale to finish before converting.")
            await self.engine.ensure_symbol(sym)
            plan_id = new_id()
            state = {
                "held": spec["held"],
                "extra": 0,
                "sold": 0,
                "session": str(now.date()),
                "expires": str(now.date()) if spec["ends"] == "today" else None,
            }
            if owners:
                state.update(takeover=owners[0].id, note="Waiting for the prior stop to be released.")
            p = ExitPlan(
                id=plan_id,
                active_key=pid + ":" + sym,
                portfolio_id=pid,
                symbol=sym,
                starting_qty=spec["qty"],
                remaining_qty=spec["qty"],
                status="needs_attention" if owners else "active",
                cost=spec["cost"],
                protection=spec["protection"],
                timed_exit=spec["timedExit"],
                high_water=spec["bid"] if rules.regular(now) and not spec["issue"] else None,
                ends=spec["ends"],
                created_by="user",
                state=state,
                version=1,
                created_at=now,
            )
            ts = [
                ExitPlanTarget(
                    id=new_id(), plan_id=p.id, price=t["price"], qty=t["qty"], filled_qty=0, status="pending"
                )
                for t in spec["targets"]
            ]
            async with self.locks[plan_id]:
                s.add(p)
                await s.flush()
                for sid in spec["standing"]:
                    old = await s.get(StandingOrder, sid, with_for_update=True, populate_existing=True)
                    if old.status != "armed" or old.order_id or old.filled_qty:
                        raise Conflict("The standing sale changed. Refresh and try again.")
                    old.status = "cancelled"
                    old.last_error = "Converted to an exit plan"
                    self.engine.journal.stage(
                        s,
                        "StandingOrder",
                        {"stage": "converted", "plan": p.id},
                        aggregate_type="standing_order",
                        aggregate_id=old.id,
                        portfolio_id=pid,
                    )
                s.add_all(ts)
                s.add(ExitPlanRequest(key=request, fingerprint=digest, plan_id=p.id))
                result = await self.save(s, p, ts, "created", bump=False)
                if owners:
                    try:
                        released = await self.engine.position_manager.release(
                            owners[0].id, reason="Exit plan takeover"
                        )
                    except Exception:
                        log.exception("Unable to verify exit manager release")
                        released = None
                    if (
                        not released
                        or released.get("status") != "released"
                        or await self.engine.orders.sell_available(pid, sym) < p.remaining_qty
                    ):
                        return await self.attention(
                            s, p, ts, "Check the previous stop. No new sale was sent."
                        )
                    p.state.pop("takeover", None)
                    p.state.pop("note", None)
                    p.status = "active"
                    result = await self.save(s, p, ts, "taken_over")
            return result

    async def attention(self, s, p, ts, message):
        p.status = "needs_attention"
        p.state["note"] = message
        return await self.save(s, p, ts, "attention", message)

    def snapshot(self, p, ts):
        return {
            "targets": _targets(ts),
            "protection": p.protection,
            "timed": p.timed_exit,
            "ends": p.ends,
            "status": p.status,
            "expires": p.state.get("expires"),
            "remaining": p.remaining_qty,
            "starting": p.starting_qty,
            "sold": p.state["sold"],
            "high": p.high_water,
            "until": (self.clock() + dt.timedelta(seconds=10)).isoformat(),
        }

    def reset_targets(self, s, p, ts, rows):
        # Retain historical rows and only edit plans for the unsold balance.
        for t in ts:
            if t.status == "pending":
                t.status = "removed"
        for v in rows:
            if v["qty"] <= 0:
                continue
            t = ExitPlanTarget(
                id=new_id(), plan_id=p.id, price=v["price"], qty=v["qty"], filled_qty=0, status="pending"
            )
            s.add(t)
            ts.append(t)

    async def change(self, key, action, body, token=None):
        claim = self.standing._arm_lock if action == "undo" else contextlib.nullcontext()
        async with claim, self.locks[key], self.engine.sf() as s:
            p, ts = await self._load(s, key)
            if action == "sell-now":
                request, digest = _request(token, "sell:" + key, body)
                duplicate = await self._duplicate(s, request, digest)
                if duplicate:
                    return duplicate
                s.add(ExitPlanRequest(key=request, fingerprint=digest, plan_id=p.id))
            if (action == "edit" or "version" in body) and body.get("version") != p.version:
                raise Conflict("The plan changed. Refresh before editing.")
            st = p.state
            if p.status in TERMINAL and action != "undo":
                raise Conflict("This plan has ended.")
            now = self.clock().astimezone(rules.ET)
            if action in ("edit", "stop"):
                st["undo"] = self.snapshot(p, ts)
            if action == "edit":
                if st.get("takeover"):
                    raise Conflict("Check the old stop and resume before editing.")
                if not set(body) <= {"version", "targets", "timedExit", "protection", "ends", "addShares"}:
                    raise ValueError(
                        "Only unsold targets, protection, duration and additional shares can change."
                    )
                if body.get("addShares"):
                    extra = min(st.get("extra", 0), self.held(p.portfolio_id, p.symbol) - p.remaining_qty)
                    add = rules.shares(body["addShares"], extra, extra)
                    st["extra"] -= add
                    p.remaining_qty += add
                    p.starting_qty += add
                pending = [
                    {"qty": x.qty - x.filled_qty, "price": x.price} for x in ts if x.status == "pending"
                ]
                spec = {
                    "targets": pending,
                    "protection": p.protection,
                    "timedExit": p.timed_exit,
                    "ends": p.ends,
                    **body,
                }
                q = self.engine.quotes.get(p.symbol)
                targets, p.protection, p.timed_exit, p.ends = rules.parse(
                    spec, p.remaining_qty, q.bid if self.usable(q, now) else None
                )
                if p.ends == "today" and (
                    not is_trading_day(now.date())
                    or now.hour * 60 + now.minute >= session_close_minutes(now.date())
                ):
                    raise ValueError("Today’s session has ended. Choose until stopped.")
                st["expires"] = str(now.date()) if p.ends == "today" else None
                if "targets" in body:
                    st.pop("targetRefusals", None)
                    self.reset_targets(s, p, ts, targets)
                    if st.get("work", {}).get("cause") == "target":
                        st["cancel"] = True
                if "protection" in body:
                    st.pop("breach", None)
                changed_trigger = (st.get("urgent") == "floor" and "protection" in body) or (
                    st.get("urgent") == "timed" and "timedExit" in body
                )
                if changed_trigger and not st.get("work") and p.status == "active":
                    st.pop("urgent", None)
            elif action == "undo":
                prior = st.pop("undo", None)
                if not prior or now > dt.datetime.fromisoformat(prior["until"]):
                    raise Conflict("The undo window has ended.")
                if p.status == "finished" or not p.remaining_qty:
                    raise Conflict("A completed sale cannot be undone.")
                if await s.scalar(
                    select(ExitPlan.id).where(
                        ExitPlan.active_key == p.portfolio_id + ":" + p.symbol, ExitPlan.id != key
                    )
                ):
                    raise Conflict("A newer plan is active.")
                if not p.active_key:
                    await self._check_buy_exits(s, p.portfolio_id, p.symbol)
                    other = await s.scalar(
                        select(StandingOrder.id).where(
                            StandingOrder.portfolio_id == p.portfolio_id,
                            StandingOrder.symbol == p.symbol,
                            StandingOrder.side == "SELL",
                            StandingOrder.status.in_(("armed", "placing", "working")),
                        )
                    )
                    if other or await self.owners(s, p.portfolio_id, p.symbol):
                        raise Conflict("Another exit now controls this holding.")
                p.active_key = p.portfolio_id + ":" + p.symbol
                p.protection, p.timed_exit, p.ends = prior["protection"], prior["timed"], prior["ends"]
                p.high_water = max(p.high_water or 0, prior["high"] or 0) or None
                st["expires"] = prior["expires"]
                st.pop("breach", None)
                if p.starting_qty > prior["starting"]:
                    diff = min(p.remaining_qty, p.starting_qty - prior["starting"])
                    p.remaining_qty -= diff
                    p.starting_qty = prior["starting"]
                    st["extra"] += diff
                p.status = "active" if prior["status"] == "selling" else prior["status"]
                sold = st["sold"] - prior["sold"]
                remaining = []
                for t in prior["targets"]:
                    outstanding = t["qty"] - t["filledQty"]
                    used = min(sold, outstanding)
                    sold -= used
                    remaining.append({"qty": outstanding - used, "price": t["price"]})
                self.reset_targets(s, p, ts, remaining)
                self.trim(ts, p.remaining_qty)
                if st.get("work"):
                    st["cancel"] = True
                else:
                    st.pop("urgent", None)
                st.pop("note", None)
            elif action in ("pause", "stop"):
                p.status = "paused" if action == "pause" else "stopped"
                for k in ("urgent", "now", "breach", "pauseAfterSale"):
                    st.pop(k, None)
                if st.get("work"):
                    st["cancel"] = True
                st["note"] = "Cancelling the remaining order." if st.get("work") else "Plan " + p.status + "."
            elif action in ("resume", "sell-now"):
                if action == "resume":
                    st.pop("targetRefusals", None)
                    st.pop("rejections", None)
                    st.pop("retryAfter", None)
                if action == "resume" and (
                    not self.held(p.portfolio_id, p.symbol) or await self.owners(s, p.portfolio_id, p.symbol)
                ):
                    raise Conflict("Review this holding and its prior manager before resuming.")
                if st.get("takeover") and action == "resume":
                    owner = await s.get(ManagedPositionRow, st["takeover"], populate_existing=True)
                    if (
                        owner
                        and owner.status == "released"
                        and not self._ready(p.portfolio_id, now)
                        and await self.engine.orders.sell_available(p.portfolio_id, p.symbol)
                        >= p.remaining_qty
                    ):
                        st.pop("takeover")
                if st.get("takeover") or (p.status == "needs_attention" and st.get("work")):
                    raise Conflict("Resolve the earlier order or manager first.")
                if action == "sell-now":
                    if p.status == "paused":
                        st["pauseAfterSale"] = True
                    q = self.engine.quotes.get(p.symbol)
                    if not rules.regular(now) or not self.usable(q, now) or self._ready(p.portfolio_id, now):
                        raise Conflict("Sell now needs an open market and a current bid and ask.")
                    if p.status == "needs_attention":
                        raise Conflict("Review the holding and resume the plan first.")
                    if st.get("now") or st.get("urgent"):
                        raise Conflict("A sale is already pending.")
                    st["now"] = rules.shares(body.get("qty", "all"), p.remaining_qty, p.remaining_qty)
                    if st.get("work"):
                        st["cancel"] = True
                if p.status != "selling":
                    p.status = "active"
                st.pop("note", None)
                st.pop("breach", None)
            else:
                raise ValueError("Unknown plan action.")
            return await self.save(s, p, ts, action)

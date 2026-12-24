"""Durable one-at-a-time sell decisions. No broker-specific order submission."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re

from ..domain import OrderStatus, new_id
from ..marketstructure.market_calendar import is_trading_day, session_close_minutes
from ..models import Order
from ..orders import OrderIntent
from . import exit_rules as rules

log = logging.getLogger(__name__)


class ExitRunner:
    async def start(self):
        if self.task and not self.task.done():
            return
        for p in await self.listing():
            self.watch[p["id"]] = p["symbol"]
        for symbol in set(self.watch.values()):
            with contextlib.suppress(Exception):
                await self.engine.ensure_symbol(symbol)
        self.task = asyncio.create_task(self._loop(), name="exit-plans")

    async def stop(self):
        tasks = [t for t in (self.task, *self.running.values(), *self.notifications) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.task = None

    async def _pulse(self, url):
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as c:
                r = await c.get(url)
                if not r.is_success:
                    log.warning("Exit monitor pulse declined")
        except httpx.HTTPError:
            log.warning("Exit monitor pulse unavailable")

    async def _loop(self):
        ping = os.environ.get("ZARGAR_EXIT_HEARTBEAT_URL") or getattr(
            getattr(self.engine, "config", None), "exit_heartbeat_url", ""
        )
        next_ping = 0
        while True:
            for key in list(self.watch):
                if key not in self.running or self.running[key].done():
                    self.running[key] = asyncio.create_task(self._guarded(key))
            for key in list(self.running):
                if key not in self.watch and self.running[key].done():
                    del self.running[key]
            if self.clock().timestamp() >= next_ping and re.fullmatch(
                r"https://hc-ping\.com/[a-fA-F0-9-]{36}", ping
            ):
                next_ping = self.clock().timestamp() + 60
                job = asyncio.create_task(self._pulse(ping))
                self.notifications.add(job)
                job.add_done_callback(self.notifications.discard)
            await asyncio.sleep(0.25 if self.watch else 0.5)

    async def _guarded(self, key):
        try:
            await self.tick(key)
        except Exception:
            log.exception("Exit plan reconciliation failed")
            await asyncio.sleep(1)

    async def tick(self, key):
        async with self.locks[key], self.engine.sf() as session:
            p, ts = await self._load(session, key)
            if not p.active_key:
                self.watch.pop(key, None)
                return
            # Actions retain the order reference until a final report, even on stop.
            now = self.clock().astimezone(rules.ET)
            st = p.state
            work = st.get("work")
            issue = self._ready(p.portfolio_id, now, st.get("offline", 0))
            if work:
                order = await session.get(Order, work["id"])
                if order is None:
                    # No submit can occur before the Order row commits. An exception
                    # reported by the venue, however, always requires reconciliation.
                    if p.status in ("paused", "stopped"):
                        st.pop("work")
                        st.pop("cancel", None)
                        st["note"] = "Plan " + p.status + "."
                        return await self.save(session, p, ts, "ended_before_submit")
                    if p.status == "selling" and issue:
                        await self._link(session, p, ts, now, issue)
                        return
                    if p.status == "selling":
                        st.pop("work")
                        st.pop("cancel", None)
                        st.update(
                            freshAfter=now.timestamp() * 1000,
                            blocked=True,
                            note="Waiting for a new quote after restart.",
                        )
                        p.status = "active"
                        return await self.save(session, p, ts, "interrupted_before_submit")
                    if p.status != "needs_attention":
                        return await self.attention(
                            session, p, ts, "Submission interrupted. Verify the order before resuming."
                        )
                    return
                if (
                    order.portfolio_id != p.portfolio_id
                    or order.symbol != p.symbol
                    or order.side != "SELL"
                    or order.sec_type != "STK"
                    or order.source != "exit_plan"
                    or "exit:" + key not in (order.tags or [])
                ):
                    if p.status != "needs_attention":
                        return await self.attention(
                            session, p, ts, "Order evidence does not match this plan."
                        )
                    return
                if await self._settle(session, p, ts, order):
                    return
            expired = st.get("expires") and (
                str(now.date()) > st["expires"]
                or (
                    str(now.date()) == st["expires"]
                    and now.hour * 60 + now.minute >= session_close_minutes(now.date())
                )
            )
            if expired and p.status != "stopped":
                p.status = "stopped"
                st.update(note="The plan ended at the close.", cancel=bool(work))
                return await self.save(session, p, ts, "ended", st["note"])
            if work and (st.get("cancel") or p.status in ("paused", "stopped")):
                return await self._cancel(session, p, ts)
            if p.status in ("paused", "stopped", "needs_attention", "finished"):
                return
            if st.get("urgent") == "timed" and st.get("session") != str(now.date()):
                st.pop("urgent")
                st.pop("retryAfter", None)
                st.pop("rejections", None)
                st["step"] = 0
                if work and work["cause"] == "timed":
                    st["cancel"] = True
                await self.save(
                    session,
                    p,
                    ts,
                    "missed_time",
                    f"{p.symbol} did not finish selling by the close. The old timed sale expired.",
                )
                if st.get("cancel"):
                    return await self._cancel(session, p, ts)
            if await self._link(session, p, ts, now, issue):
                return
            held = self.held(p.portfolio_id, p.symbol)
            pos = self.holding(p.portfolio_id, p.symbol)
            if held != st["held"]:
                old = st["held"]
                avg = float(pos.get("avgCost") or 0)
                if not held or (
                    old
                    and p.cost
                    and avg
                    and abs(held / old - 1) >= 0.25
                    and math.isclose(held * avg, old * p.cost, rel_tol=0.015)
                ):
                    st["cancel"] = bool(work)
                    return await self.attention(
                        session,
                        p,
                        ts,
                        "Holding disappeared or changed units. Check for a split or symbol change.",
                    )
                st["held"] = held
                if held > old:
                    st["extra"] = st.get("extra", 0) + held - old
                    message = f"{p.symbol}: {held - old} new shares. Add them to the plan?"
                else:
                    p.remaining_qty = min(p.remaining_qty, held)
                    self.trim(ts, p.remaining_qty)
                    st["extra"] = min(st.get("extra", 0), max(0, held - p.remaining_qty))
                    if work and work["qty"] - work["count"] > p.remaining_qty:
                        st["cancel"] = True
                    message = f"{p.symbol}: holding changed. {p.remaining_qty} shares remain in the plan."
                return await self.save(session, p, ts, "holding", message)
            if not rules.regular(now):
                if work:
                    return await self._cancel(session, p, ts)
                return
            q = self.engine.quotes.get(p.symbol)
            if q and q.halted:
                st["cancel"] = bool(work)
                return await self.attention(
                    session, p, ts, "Trading halted. Review the plan before resuming."
                )
            if not self.usable(q, now) or rules.quote_time(q) <= st.get("freshAfter", 0):
                t = now.timestamp()
                first = st.get("priceDay") != str(now.date())
                if first:
                    st.update(
                        priceDay=str(now.date()),
                        priceWait=t,
                        blocked=True,
                        note="Waiting for a fresh bid and ask.",
                    )
                alert = t - st["priceWait"] >= 60 and t - st.get("priceAlert", 0) >= 900
                if alert:
                    st["priceAlert"] = t
                    st.pop("breach", None)
                if first or alert:
                    message = (
                        f"{p.symbol} cannot sell. No fresh bid and ask for at least a minute."
                        if alert
                        else None
                    )
                    await self.save(session, p, ts, "quote_wait", message, bump=False)
                if work and t - work["sent"] >= self.interval():
                    return await self._cancel(session, p, ts)
                return
            if st.pop("priceDay", None):
                st.pop("priceWait", None)
                notified = st.pop("priceAlert", None)
                st.pop("blocked", None)
                st.pop("note", None)
                await self.save(
                    session,
                    p,
                    ts,
                    "quotes_recovered",
                    f"{p.symbol} has a fresh bid and ask again." if notified else None,
                    bump=False,
                )
            old = (p.high_water, st.get("breach"), st.get("urgent"), st.get("blocked"), st.get("session"))
            if st.pop("blocked", None) and st.get("note") != "Waiting for other sales to finish.":
                st.pop("note", None)
            if st.get("pauseAfterSale"):
                trigger = ("now", min(p.remaining_qty, st["now"]), None) if st.get("now") else None
            else:
                trigger = rules.decide(p, ts, st, q, now, max(2, int(self.setting("quote_confirmations", 2))))
            if work:
                if now.timestamp() - work["sent"] >= self.interval() or (
                    trigger and trigger[0] != work["cause"] and trigger[0] in ("floor", "timed", "now")
                ):
                    return await self._cancel(session, p, ts)
            elif trigger:
                retry = st.get("targetRefusals", {}).get(trigger[2].id, {}) if trigger[2] else {}
                until = retry.get("after", 0) if trigger[0] == "target" else st.get("retryAfter", 0)
                if trigger[0] == "floor" and st.get("retryCause") == "timed":
                    until = 0
                    st.pop("retryAfter", None)
                    st.pop("rejections", None)
                if now.timestamp() >= until:
                    return await self._send(session, p, ts, trigger, q, now)
            if not trigger and st.get("note") == "Waiting for other sales to finish.":
                st.pop("note", None)
            if old != (
                p.high_water,
                st.get("breach"),
                st.get("urgent"),
                st.get("blocked"),
                st.get("session"),
            ):
                return await self.save(session, p, ts, "observed", bump=False)

    def interval(self):
        return min(10, max(5, float(self.setting("reprice_seconds", 6))))

    def _request_sync(self, pid, t):
        """Never wait for network I/O under the plan lock."""
        e = self.engine
        pf = e.positions.portfolio(pid) or {}
        if pf.get("kind") not in ("live", "paper") or not self.standing.s("allow_live", False):
            return
        snap = pf.get("venue") == "snaptrade"
        key = "snaptrade" if snap else pid
        if t < self.next_sync.get(key, 0):
            return
        venue = e.executor_for(pf)
        if not venue or not venue.connected or e.orders.account_mismatch(pid):
            return
        self.next_sync[key] = t + 5
        if snap:
            if e.snaptrade_sync:
                e.snaptrade_sync.request_refresh()
            return
        paper = e._paired and pf["kind"] == "paper"
        if not getattr(venue, "caught_up", False) or e._ibkr_sync_locks[paper].locked():
            return

        async def sync():
            try:
                await e.sync_ibkr_account(paper=paper)
            except Exception:
                log.exception("Gateway recovery sync failed")

        task = asyncio.create_task(sync())
        self.notifications.add(task)
        task.add_done_callback(self.notifications.discard)

    async def _link(self, s, p, ts, now, issue):
        st = p.state
        t = now.timestamp()
        minute = now.hour * 60 + now.minute
        before = is_trading_day(now.date()) and 555 <= minute < 570
        if issue:
            self._request_sync(p.portfolio_id, t)
            first = not st.get("offline")
            if first:
                st.pop("breach", None)
                st["offline"] = t
                st["blocked"] = True
                st["note"] = issue
            overdue = rules.regular(now) and t - st["offline"] >= min(
                60, float(self.setting("disconnect_alert_seconds", 60))
            )
            alert = (before or overdue) and t - st.get("alertAt", 0) >= 900
            if alert or first:
                if alert:
                    st["alertAt"] = t
                await self.save(
                    s, p, ts, "offline", f"{p.symbol} plan cannot run. {issue}" if alert else None, bump=False
                )
            return True
        if st.pop("offline", None):
            st["freshAfter"] = t * 1000
            notified = st.pop("alertAt", None)
            st.pop("note", None)
            await self.save(
                s, p, ts, "recovered", f"{p.symbol} account sync recovered." if notified else None, bump=False
            )
        return False

    @staticmethod
    def trim(ts, remaining):
        # Preserve nearer targets first when another sale consumes shares.
        for target in sorted(ts, key=lambda t: t.price):
            if target.status != "pending":
                continue
            qty = min(remaining, target.qty - target.filled_qty)
            if not qty:
                target.status = "removed"
            else:
                target.qty = target.filled_qty + qty
                remaining -= qty

    async def _settle(self, s, p, ts, order):
        st = p.state
        w = st["work"]
        filled = float(order.filled_qty or 0)
        done = any(x.value == order.status and x.is_terminal for x in OrderStatus)
        delta = filled - w["count"]
        if not done and delta == 0:
            return False
        message = None
        if (
            delta < 0
            or filled > order.qty
            or not delta.is_integer()
            or (delta and (not order.avg_fill_price or delta > p.remaining_qty))
        ):
            if p.status != "needs_attention":
                await self.attention(s, p, ts, "Check the broker fill and share count.")
            return True
        if delta:
            proceeds = filled * order.avg_fill_price
            px = (proceeds - w["proceeds"]) / delta
            delta = int(delta)
            w.update(count=int(filled), proceeds=proceeds)
            st["held"] = max(0, st["held"] - delta)
            st.pop("rejections", None)
            st.pop("retryAfter", None)
            st["sold"] += delta
            p.remaining_qty -= delta
            if st.get("now") and (w["cause"] == "now" or st.get("cancel")):
                st["now"] = max(0, st.get("now", 0) - delta)
            for target in ts:
                if target.id == w.get("target"):
                    target.filled_qty += delta
                    if target.status != "removed" and target.filled_qty >= target.qty:
                        target.status = "filled"
            self.trim(ts, p.remaining_qty)
            level = w.get("trigger")
            why = {
                "floor": f"Hit your ${level:.2f} floor. " if level else "Protection triggered. ",
                "timed": "Timed exit. ",
            }.get(w["cause"], "")
            profit = (px - p.cost) * delta
            message = (
                f"{why}Sold {delta} {p.symbol} at ${px:.2f}. "
                f"{'Gain' if profit >= 0 else 'Loss'} ${abs(profit):.2f} before fees. {p.remaining_qty} left."
            )
            levels = [t.price for t in ts if t.status == "pending"]
            floor = rules.floor_price(p.protection, p.high_water)
            if p.remaining_qty and levels:
                message += f" Next ${min(levels):.2f}."
            if p.remaining_qty and floor:
                message += f" Floor ${floor:.2f}."
        if done:
            st.pop("work", None)
            st.pop("cancel", None)
            st.pop("note", None)
            if not p.remaining_qty:
                p.status = "finished"
            elif (
                order.status == "FILLED"
                and p.status == "selling"
                and not any(t.status == "pending" for t in ts)
                and not p.timed_exit
                and p.protection["kind"] == "none"
                and not st.get("now")
            ):
                p.status = "finished"
                st["note"] = "All planned sales filled."
            elif p.status == "selling":
                p.status = "active"
                if order.status == "REJECTED_RISK" and (order.reject_reason or "").startswith(
                    "Pre-submit validation failed: Market or account changed."
                ):
                    st["step"] = 0
                    st["blocked"] = True
                    st["note"] = "Waiting for a fresh bid and ask."
                    await self.save(s, p, ts, "quote_changed", bump=False)
                    return True
                if order.status == "REJECTED" and not filled and w["cause"] == "now":
                    # A manual sale must never be replayed by an automatic retry.
                    st.pop("now", None)
                    if st.pop("pauseAfterSale", None):
                        p.status = "paused"
                    st["note"] = "Your manual sale was refused. Review the order before trying again."
                    await self.save(s, p, ts, "refused", st["note"])
                    return True
                if order.status == "REJECTED" and not filled and w["cause"] == "target":
                    # A refusal at a profit target cannot disable or delay the floor.
                    target = next((x for x in ts if x.id == w["target"] and x.status == "pending"), None)
                    if target:
                        retry = st.setdefault("targetRefusals", {}).setdefault(target.id, {"count": 0})
                        retry["count"] += 1
                        if retry["count"] <= 3:
                            delay = 5 * 2 ** (retry["count"] - 1)
                            retry["after"] = self.clock().timestamp() + delay
                            st["note"] = f"Target sale refused. Retrying in {delay} seconds."
                            await self.save(s, p, ts, "retry", st["note"] if retry["count"] == 1 else None)
                            return True
                        target.status = "refused"
                        st["note"] = f"Sale at ${target.price:.2f} repeatedly refused. Review this target."
                        if (
                            p.protection["kind"] == "none"
                            and not p.timed_exit
                            and not any(x.status == "pending" for x in ts)
                        ):
                            p.status = "needs_attention"
                        await self.save(s, p, ts, "refused", st["note"])
                    else:
                        await self.save(s, p, ts, "removed_target_final")
                    return True
                if order.status == "REJECTED" and not filled and w["cause"] in ("floor", "timed"):
                    # Only a terminal venue refusal with no executions can be
                    # retried. Never retry risk blocks, dry runs or unknowns.
                    n = st.get("rejections", 0) + 1
                    st["rejections"] = n
                    if n <= 3:
                        delay = 5 * 2 ** (n - 1)
                        st.update(
                            retryCause=w["cause"],
                            retryAfter=self.clock().timestamp() + delay,
                            note=f"Sale refused. Retrying in {delay} seconds.",
                        )
                        await self.save(s, p, ts, "retry", f"{p.symbol} {st['note']}" if n == 1 else None)
                        return True
                if order.status in ("REJECTED", "REJECTED_RISK", "DRY_RUN"):
                    await self.attention(
                        s, p, ts, "Sale was refused. Check your broker and available shares."
                    )
                    return True
            if p.status == "active" and not st.get("now") and st.pop("pauseAfterSale", None):
                p.status = "paused"
            st["step"] = 0 if order.status == "FILLED" else min(10, st.get("step", 0) + 1)
        await self.save(s, p, ts, "fill" if delta else "final", message)
        return True

    async def _cancel(self, s, p, ts):
        w = p.state["work"]
        now = self.clock().timestamp()
        if now - w.get("cancelAt", 0) < self.interval():
            return
        w["cancelAt"] = now
        p.state.update(cancel=True, note="Waiting for the previous sale to finish cancelling.")
        await self.save(s, p, ts, "cancel_requested", bump=False)
        try:
            res = await self.engine.orders.cancel(w["id"])
            if res.get("cancelWarning"):
                raise ValueError("unconfirmed")
        except Exception:
            log.exception("Unable to verify exit order cancellation")
            if p.status not in ("needs_attention", "paused", "stopped"):
                await self.attention(s, p, ts, "Cancellation unconfirmed. Check the broker before replacing.")

    async def _send(self, s, p, ts, trigger, q, now):
        cause, amount, target = trigger
        st = p.state
        owners = await self.owners(s, p.portfolio_id, p.symbol)
        if owners or st.get("takeover"):
            return await self.attention(s, p, ts, "Another manager owns the exits. Review this holding.")
        available = math.floor(await self.engine.orders.sell_available(p.portfolio_id, p.symbol))
        amount = min(amount, available)
        if amount < 1:
            st["blocked"] = True
            if st.get("note") != "Waiting for other sales to finish.":
                st.update(note="Waiting for other sales to finish.", blocked=True)
                await self.save(s, p, ts, "reserved", bump=False)
            return
        steps = self.setting("slippage_steps_pct", [0.1, 0.25, 0.5, 1, 2])
        index = min(len(steps) - 1, st.get("step", 0))
        slippage = float(steps[index])
        if not 0 <= slippage < 100:
            raise ValueError("Invalid exit slippage.")
        minimum = target.price if target else (p.protection.get("limit") if cause == "floor" else None)
        limit = max(minimum or 0, rules.money(q.bid * (1 - slippage / 100), up=False))
        if not limit:
            return
        oid = new_id()
        st.pop("blocked", None)
        st["work"] = {
            "id": oid,
            "cause": cause,
            "qty": amount,
            "price": limit,
            "sent": now.timestamp(),
            "target": target.id if target else None,
            "count": 0,
            "proceeds": 0.0,
            "trigger": rules.floor_price(p.protection, p.high_water) if cause == "floor" else None,
        }
        st["note"] = "Selling " + str(amount) + " shares."
        p.status = "selling"
        await self.save(s, p, ts, "placing")

        def recheck():
            stamp = self.clock().astimezone(rules.ET)
            current = self.engine.quotes.get(p.symbol)
            if (
                not rules.regular(stamp)
                or not self.usable(current, stamp)
                or (target and current.bid < target.price)
                or self._ready(p.portfolio_id, stamp)
                or self.held(p.portfolio_id, p.symbol) < amount
            ):
                raise ValueError("Market or account changed.")

        try:
            await self.engine.orders.place(
                OrderIntent(
                    portfolio_id=p.portfolio_id,
                    symbol=p.symbol,
                    side="SELL",
                    qty=amount,
                    sec_type="STK",
                    order_type="LMT",
                    limit_price=limit,
                    tif="DAY",
                    source="exit_plan",
                    reduce_only=True,
                    tags=["exit:" + p.id, "exit-leg:" + cause],
                ),
                before_submit=recheck,
                exit_order_id=oid,
            )
        except Exception:
            log.exception("Unconfirmed exit order")
            # The durable client ID remains reserved even if the executor never acknowledged.
            await self.attention(s, p, ts, "Sale unconfirmed. Check the broker. No replacement sent.")

"""Read the paired paper connection and monitor ownership, protection and exit deadlines.

No broker mutation here. A released lot remains protected solely by its broker stop.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ...marketstructure.market_calendar import is_trading_day, previous_trading_day, session_close_minutes
from ...models import ManagedPositionRow, ScoutEntry, ScoutState, utcnow
from . import entry as er
from .form4 import ET

log = logging.getLogger(__name__)


def link_issue(engine, pid):
    if not getattr(engine, "_paired", False):
        return None
    if not pid or engine.settings.get("ibkr.paper_portfolio_id") != pid:
        return "Check the IBKR paper portfolio binding"
    broker = engine.paper_ibkr
    if not broker or not broker.connected:
        return (
            "Paper Gateway lost its IBKR server link. Check the paper session"
            if getattr(broker, "_link_down", False)
            else "Check sign-in to IBKR Paper Gateway"
        )
    if not broker.identity_ok():
        return "Paper Gateway identity does not match"
    if not broker.caught_up:
        return "Waiting for paper execution reconciliation"
    if not engine.paper_observation(pid):
        return "Awaiting a fresh paper account sync"
    return None


def retryable(e, now, rule, quote):
    """Only a never-sent same-day paper screen idea can wait for a fresh observation."""
    cfg = e.config or {}
    day = now.astimezone(ET)
    minute = day.hour * 60 + day.minute
    return bool(
        e.book == "paper"
        and e.status == "pending"
        and not e.order_id
        and not e.position_id
        and cfg.get("source") == "paper_screen"
        and cfg.get("paper") is True
        and cfg.get("paperBinding")
        and e.entry_date == str(day.date())
        and is_trading_day(day.date())
        and quote
        and er._minutes(rule.start)
        <= minute
        < min(er._minutes(rule.end), session_close_minutes(day.date()) - 1)
    )


def policy_variant(base, plan, qty, entry):
    """Test a trailing stop after one initial risk unit, entirely on the comparison simulator."""
    risk = entry - float(plan["stop"])
    if risk <= 0 or not math.isfinite(risk):
        return base
    result = {**base, "trailing": {"mode": "atr", "value": 1.0, "atr_abs": risk, "after_r": 1.0}}
    # Never instruct the manager to sell half of an indivisible share.
    targets = (base.get("ladder") or {}).get("targets") or []
    if qty == 1 and targets:
        result["ladder"] = {"targets": targets[:1], "fractions": [1.0]}
    return result


def _valid_num(v):
    return type(v) in (int, float) and math.isfinite(v) and v > 0


async def protection(desk, now=None):
    local = (now or utcnow()).astimezone(ET)
    pid = str(desk.s("paper_portfolio_id", "") or "")
    problem = link_issue(desk.engine, pid)
    observed = desk.engine.paper_observation(pid) if pid and not problem else None
    rows = []
    async with desk.engine.sf() as s:
        items = (
            await s.execute(
                select(ScoutEntry, ManagedPositionRow)
                .outerjoin(ManagedPositionRow, ManagedPositionRow.id == ScoutEntry.position_id)
                .where(ScoutEntry.book == "paper", ScoutEntry.status == "entered")
                .order_by(ScoutEntry.ticker)
            )
        ).all()
        for e, m in items:
            plan = (e.config or {}).get("plan") or {}
            mark = desk._mark(e.ticker)
            mark = mark if _valid_num(mark) else None
            owned = bool(
                m
                and e.portfolio_id == pid == m.portfolio_id
                and m.symbol == e.ticker
                and m.technique == "scout"
            )
            status = m.status if owned else "unverified"
            actual = ((observed or {}).get("holdings") or {}).get(e.ticker, 0) if observed and owned else None
            stops = [x for x in (observed or {}).get("stops") or [] if x.get("ticker") == e.ticker]
            stop = stops[0] if len(stops) == 1 else {}
            verified = bool(
                actual
                and actual > 0
                and stop.get("ownedStop")
                and stop.get("reference")
                and stop.get("remaining") == actual
                and _valid_num(stop.get("price"))
                and stop.get("tif") == "GTC"
                and stop.get("status") in ("PreSubmitted", "Submitted")
            )
            if status == "released":
                verified = verified and bool(await desk._verified_stop(s, e, m))
            price = stop.get("price") if verified else None
            targets = [x for x in plan.get("targets", []) if _valid_num(x)]
            first = e.entry_ts.astimezone(ET).date().isoformat() if e.entry_ts else e.entry_date
            session_day = local.date()
            if not is_trading_day(session_day) or (local.hour, local.minute) < (9, 30):
                session_day = previous_trading_day(session_day)
            elapsed = er.session_index(first, session_day.isoformat(), limit=365)
            horizon = max(1, int(e.hold_sessions or 1))
            due = elapsed is not None and elapsed >= horizon - 1
            reached = sum(mark >= t for t in targets) if mark else 0
            review = None
            if not verified:
                review = "Verify holdings and broker stop"
            elif status == "released":
                review = (
                    "Broker stop only. Review overdue exit"
                    if due
                    else "Broker stop only. Review target"
                    if reached
                    else "Broker stop only"
                )
            elif status not in ("open", "closing"):
                review = "Check position management"
            rows.append(
                {
                    "ticker": e.ticker,
                    "manager": status,
                    "verified": verified,
                    "brokerQty": actual,
                    "mark": mark,
                    "brokerStop": price,
                    "targets": targets,
                    "aboveTargets": reached,
                    "sessions": elapsed + 1 if elapsed is not None else None,
                    "horizon": horizon,
                    "due": due,
                    "review": review,
                    "distanceUsd": round((mark - price) * actual, 2) if price and mark else None,
                }
            )
    return {"issue": problem, "observedAt": (observed or {}).get("syncedAt"), "positions": rows}


class PaperWatch:
    def __init__(self, desk):
        self.desk = desk
        self.task = None
        self.last = None
        self.last_day = None

    def start(self):
        eng = self.desk.engine
        if not getattr(eng, "_paired", False) or getattr(eng, "read_only_preview", False):
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._loop(), name="scout-paper-watch")

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _loop(self):
        while True:
            await asyncio.sleep(45)
            try:
                await self.check(utcnow())
            except Exception:
                log.exception("Scout paper watch failed")

    async def check(self, now):
        day = now.astimezone(ET)
        desk = self.desk
        if not desk.s("paper_enabled", False) or not is_trading_day(day.date()):
            return
        # Observe all the way through a delayed after-close reconnection.
        if not 6 <= day.hour < 21:
            return
        await desk.sync_entries()
        data = await protection(desk, now)
        issue = data["issue"]
        if issue:
            if self.last != issue or self.last_day != day.date():
                await self.alert(day, "gateway", issue)
        elif self.last:
            await self.alert(day, "recovered", "Paper Gateway is connected and synchronized again.")
        self.last = issue
        self.last_day = day.date()
        if not issue:
            for row in data["positions"]:
                if row["review"] and row["manager"] != "closing":
                    code = (
                        "stop"
                        if not row["verified"]
                        else ("deadline" if row["due"] else "target" if row["aboveTargets"] else "released")
                    )
                    await self.alert(day, code + "-" + row["ticker"], row["ticker"] + " · " + row["review"])

    async def alert(self, day, code, message):
        # Once per event class per day across restarts. Include no private account data.
        e = self.desk.engine
        key = f"paper-watch:{day.date()}:{code}"
        async with e.sf() as session, session.begin():
            claim = await session.scalar(
                insert(ScoutState)
                .values(key=key, data={"reason": message})
                .on_conflict_do_nothing(index_elements=["key"])
                .returning(ScoutState.key)
            )
            if not claim:
                return
            event = e.journal.stage(
                session,
                "ScoutPaperWatch",
                {"code": code, "reason": message},
                aggregate_type="scout",
                aggregate_id=key,
                portfolio_id=None,
            )
        e.journal.publish(event)
        if e.push:
            await e.push.send(
                "Scout · paper status",
                message,
                url="/techniques/scout/agent",
                tag="scout-" + code,
                action=code != "recovered",
                level="info" if code == "recovered" else "warning",
            )

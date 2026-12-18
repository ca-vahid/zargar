"""Independent paper planning and strictly simulated research entries.

A shared price history is an input. Neither simulated holdings nor research
verdicts are inputs to the paper selector. No broker or model calls in staging.
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import math
import re

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ... import events as ev
from ...domain import new_id
from ...marketstructure.market_calendar import is_trading_day, previous_trading_day
from ...models import Order, ScoutCandidate, ScoutEntry, ScoutState, utcnow
from . import agent_plan as ap
from . import agent_tools as at
from .form4 import ET
from .lab_skills import plan_fields

PAPER_SOURCE = "paper_screen"
CONTROL = "paper_control"
TRAIL = "paper_trail"
DISCOVERY = {"claude": "discover_claude", "gpt": "discover_gpt"}
SIM_ONLY = (CONTROL, TRAIL, *DISCOVERY.values())
OPEN = ("pending", "ordering", "entered")
WORKING = ("NEW", "SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED", "WORKING", "PENDING_CANCEL")
PICKS = 3
HORIZON = 10


def eligible(svc, symbol, chart, day):
    """Require a completed prior-session chart before freezing any new idea."""
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", symbol):
        return False
    if not chart or chart.get("lastDate") != previous_trading_day(day).isoformat():
        return False
    for field, floor in (("last", svc.s("gate_min_price", 5.0)),
                         ("advUsd20", svc.s("gate_min_adv_usd", 5e6)), ("atr14", 0)):
        value = chart.get(field)
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0 or value < float(floor):
            return False
    return True


def indicators(chart):
    numbers = {k: value for k in ("rsi14", "atrPct", "volRatio5d")
               if type(value := chart.get(k)) in (int, float) and math.isfinite(value)}
    for k in ("20d", "60d"):
        value = (chart.get("vsSpy") or {}).get(k)
        if type(value) in (int, float) and math.isfinite(value):
            numbers["vsSpy" + k[:-1]] = value
    return numbers


def _config(plan):
    # Pin the existing three-picks, ten-session screen sizing independently of
    # settings on the simulator. Paper cash and risk caps still apply at entry.
    return {"plan": plan, "riskPct": 1.0, "maxPositionPct": ap.rolling_position_pct(20, PICKS, HORIZON),
            "minOneShare": True, "bookCash": 10000.0, "study": "separate-v1"}


def stage_idea(session, journal, now, ticker, kind, plan, evidence, *, paper_pid=None, risk=None):
    """A paper candidate and its control share a key, never a position or order."""
    paper = kind == PAPER_SOURCE
    if (paper and not paper_pid) or (not paper and (kind not in DISCOVERY.values() or paper_pid)):
        raise ValueError("Unexpected Scout book")
    cid, day = new_id(), now.astimezone(ET).date().isoformat()
    key = f"{kind}:{day}:{ticker}"
    cfg = _config(plan)
    session.add(ScoutCandidate(id=cid, key=key, kind=kind, ticker=ticker, signal_ts=now, signal_date=day,
                               entry_date=day, status="pass", evidence={**evidence, "plan": plan}, config=cfg))

    def pending(book, config):
        session.add(ScoutEntry(id=new_id(), candidate_id=cid, book=book, ticker=ticker, entry_date=day,
                               hold_sessions=plan["horizon"], status="pending", config=config))

    if paper:
        pending(TRAIL, {**cfg, "paper": False})
        pending("paper", {**cfg, "source": PAPER_SOURCE, "paper": True, "paperBinding": paper_pid,
                          "rank": evidence["screenRank"], "riskPct": risk})
    pending(CONTROL if paper else kind, {**cfg, "paper": False})
    event = journal.stage(session, ev.SCOUT_CANDIDATE_FOUND, {
        "technique": "scout", "candidateId": cid, "key": key, "kind": kind, "ticker": ticker,
        "entryDate": day, "evidence": evidence}, aggregate_type="scout", aggregate_id=cid, portfolio_id=None)
    return cid, event


async def paper_exclusions(session, engine, pid):
    occupied = set(await session.scalars(select(ScoutEntry.ticker).where(
        ScoutEntry.book == "paper", ScoutEntry.status.in_(OPEN))))
    occupied.update(await session.scalars(select(Order.symbol).where(
        Order.portfolio_id == pid, Order.side == "BUY", Order.status.in_(WORKING))))
    occupied.update(p["symbol"] for p in engine.positions.positions_list(pid) if p.get("qty"))
    observed = engine.paper_observation(pid) or {}
    occupied.update(t for t, qty in (observed.get("holdings") or {}).items() if qty)
    return {s.upper() for s in occupied}


class PaperSelector:
    def __init__(self, svc):
        self.svc = svc
        self.clock = utcnow
        self._lock = asyncio.Lock()

    def enabled(self):
        return (self.svc.s("paper_selection", "mirror") == "independent"
                and self.svc.s("daily_enabled", True) is True and self.svc.s("paper_enabled", False) is True
                and self.svc.s("books_enabled", True) is True)

    async def scheduled(self):
        async with self._lock:
            return await self._plan()

    async def _plan(self):
        svc, engine = self.svc, self.svc.engine
        now = self.clock().astimezone(ET)
        if not self.enabled() or not is_trading_day(now.date()) or now.time() >= dt.time(9, 55):
            return {"skipped": "off or outside paper planning window"}
        day = now.date().isoformat()
        pid = str(svc.s("paper_portfolio_id", "") or "")
        book = engine.positions.portfolio(pid)
        if (not book or book.get("kind") != "paper" or book.get("venue") != "ibkr"
                or book.get("archived") or book.get("quarantined")):
            return {"skipped": "paper account unavailable"}
        key = "paper-screen:" + day
        async with engine.sf() as session:
            prior = await session.get(ScoutState, key)
            if prior:
                return {"already": True, **prior.data}
        reads = await svc.agent.reads(day)
        pool = {t: r for t, r in reads.items() if eligible(svc, t, r, day)}
        if not pool:
            return {"errors": ["no fresh paper screen data"]}
        ranked = at.screen(pool, min_price=float(svc.s("gate_min_price", 5.0)),
                           min_adv_usd=float(svc.s("gate_min_adv_usd", 5e6)), top=len(pool))
        events, picked, excluded = [], [], []
        async with engine.sf() as session, session.begin():
            # Claim, plans, controls and receipts commit together. A restart or
            # concurrent scheduler cannot select replacements later in the day.
            owner = await session.scalar(insert(ScoutState).values(key=key, data={})
                                         .on_conflict_do_nothing(index_elements=["key"]).returning(ScoutState.key))
            if not owner:
                return {"skipped": "paper shortlist already recorded"}
            occupied = await paper_exclusions(session, engine, pid)
            state = await session.get(ScoutState, key)
            decision = self.clock().astimezone(ET)
            if (not self.enabled() or svc.s("paper_portfolio_id") != pid
                    or decision.date() != now.date() or decision.time() >= dt.time(9, 55)):
                raise RuntimeError("Paper planning conditions changed")
            risk = float(svc.s("paper_risk_pct", 1.0))
            if not 0 < risk <= 100:
                raise ValueError("Invalid paper risk")
            for rank, row in enumerate(ranked, 1):
                ticker = row["ticker"]
                if ticker in occupied:
                    excluded.append(ticker)
                    continue
                plan = ap.default_plan(pool[ticker], horizon=HORIZON)
                if not plan_fields(plan):
                    continue
                plan["thesis"] = "Paper screen ranked independently of simulated holdings"
                evidence = {"screenRank": rank, "score": row["score"], "indicators": indicators(pool[ticker]),
                            "asOf": pool[ticker]["lastDate"]}
                _, event = stage_idea(session, engine.journal, now, ticker, PAPER_SOURCE, plan, evidence,
                                      paper_pid=pid, risk=risk)
                events.append(event)
                picked.append(ticker)
                if len(picked) == PICKS:
                    break
            state.data = {"day": day, "picked": picked, "excluded": excluded, "ranked": len(ranked)}
            events.append(engine.journal.stage(session, "ScoutPaperScreen", state.data,
                          aggregate_type="scout", aggregate_id=key, portfolio_id=pid))
        for event in events:
            with contextlib.suppress(Exception):
                engine.journal.publish(event)
        for ticker in picked:
            with contextlib.suppress(Exception):
                await engine.ensure_symbol(ticker)
        return state.data

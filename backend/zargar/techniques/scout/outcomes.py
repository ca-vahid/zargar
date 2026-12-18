"""Side-effect-free studies. Reference returns never become orders or fill evidence."""

from __future__ import annotations

import datetime as dt
import math
import re
from collections import defaultdict
from statistics import fmean, stdev

from sqlalchemy import and_, or_, select

from ...marketstructure.market_calendar import is_trading_day, next_trading_day, session_close_minutes
from ...models import BarRow, Execution, Order, Portfolio, ScoutEntry, utcnow
from .form4 import ET
from .selection import CONTROL, TRAIL


def _ms(day, minute):
    return int((dt.datetime.combine(day, dt.time(), ET) + dt.timedelta(minutes=minute)).timestamp() * 1000)


def _return(prices, symbol, a, b):
    start, end = prices.get((symbol, a)), prices.get((symbol, b))
    if not start or not end:
        return None
    return round((end[1] / start[0] - 1) * 100, 3)


def _periods(day):
    dates = [day]
    for _ in range(9):
        dates.append(next_trading_day(dates[-1]))
    return [_ms(dates[i], session_close_minutes(dates[i]) - 1) for i in (0, 4, 9)]


async def followups(session, independent, research, now=None):
    """Follow all recorded ideas. Never use a bar before the actual decision."""
    if not independent["day"]:
        return []
    day = dt.date.fromisoformat(independent["day"])
    if not is_trading_day(day):
        return []
    entries = {}
    for lane, group in independent["discovery"].items():
        for idea in group["ideas"]:
            review = idea["reviews"].get(lane) or {}
            run = next((r for r in independent["runs"] if r["lane"] == lane), {})
            entries[lane + " discovery", idea["ticker"]] = (
                review.get("verdict", "unrated"),
                run.get("completedAt"),
            )
    for p in independent["shortlist"]:
        entries["Paper plan", p["ticker"]] = ("screen", None)
    for item in research.get("candidates", []):
        if item["lane"] in ("claude", "gpt"):
            entries[item["lane"] + " agent", item["ticker"]] = (item["original"], item.get("decisionCutoff"))
    if not entries:
        return []
    moment = int((now or utcnow()).timestamp() * 1000)
    first = _ms(day, 600)
    opening = _ms(day, 570)
    final = _periods(day)
    times = [t for t in (opening, first - 60000, first, *final) if t + 60000 <= moment]
    names = {ticker for _, ticker in entries if re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", ticker)}
    rows = await session.execute(
        select(BarRow.symbol, BarRow.ts, BarRow.open, BarRow.close).where(
            BarRow.tf == "1m",
            BarRow.symbol.in_(names | {"SPY"}),
            BarRow.ts.in_(times),
            BarRow.source == "exchange",
        )
    )
    prices = {
        (t, ts): (op, cl) for t, ts, op, cl in rows if all(x > 0 and math.isfinite(x) for x in (op, cl))
    }
    out = []
    for (lane, ticker), (decision, cutoff) in entries.items():
        if ticker not in names:
            continue
        allowed = lane == "Paper plan"
        if cutoff:
            try:
                instant = dt.datetime.fromisoformat(cutoff)
                allowed = bool(
                    instant.utcoffset() is not None
                    and instant.astimezone(ET).date() == day
                    and instant.timestamp() * 1000 < first
                )
            except (TypeError, ValueError, OverflowError):
                allowed = False
        out.append(
            {
                "lane": lane,
                "ticker": ticker,
                "verdict": decision,
                "timely": allowed,
                "openingPct": _return(prices, ticker, opening, first - 60000),
                "marketPct": _return(prices, "SPY", opening, first - 60000),
                "returns": [_return(prices, ticker, first, t) if allowed else None for t in final],
                "benchmark": [_return(prices, "SPY", first, t) if allowed else None for t in final],
            }
        )
    return out


async def exits(session, lo, hi):
    query = (
        select(
            ScoutEntry.candidate_id,
            ScoutEntry.ticker,
            ScoutEntry.book,
            ScoutEntry.entry_date,
            ScoutEntry.status,
            ScoutEntry.entry_ts,
            ScoutEntry.entry_price,
            ScoutEntry.qty,
            ScoutEntry.exit_price,
            ScoutEntry.net_pnl,
            Portfolio.kind,
            Portfolio.archived,
            Portfolio.quarantined,
        )
        .outerjoin(Portfolio, Portfolio.id == ScoutEntry.portfolio_id)
        .where(ScoutEntry.book.in_((CONTROL, TRAIL)), ScoutEntry.entry_date.between(lo, hi))
    )
    pairs = defaultdict(dict)
    for row in await session.execute(query):
        pairs[row.candidate_id][row.book] = row
    matched, pending, excluded = [], 0, 0
    for pair in pairs.values():
        if len(pair) != 2:  # legacy control without an alternative
            continue
        a, b = pair[CONTROL], pair[TRAIL]
        if any(r.status in ("ordering", "pending", "entered") for r in (a, b)):
            pending += 1
        elif (
            a.ticker == b.ticker
            and a.qty == b.qty
            and a.entry_date == b.entry_date
            and all(
                r.status == "closed"
                and r.kind == "shadow"
                and not r.archived
                and not r.quarantined
                and r.entry_ts
                and str(r.entry_ts.astimezone(ET).date()) == r.entry_date
                and r.entry_price
                and r.exit_price
                and r.net_pnl is not None
                and math.isfinite(r.net_pnl)
                for r in (a, b)
            )
        ):
            matched.append((a.net_pnl, b.net_pnl))
        else:
            excluded += 1
    return {
        "matched": len(matched),
        "unresolved": pending,
        "excluded": excluded,
        "baseline": round(sum(x for x, _ in matched), 2) if matched else None,
        "trailing": round(sum(y for _, y in matched), 2) if matched else None,
    }


def source_stats(rows, fee):
    """Independent flat-to-flat long equity cycles. Exclude carry-ins and mixed attribution."""
    grouped, active = defaultdict(list), {}
    for r in rows:
        key = r.pid, r.symbol
        if key not in active:
            if r.side != "BUY" or r.before != 0:
                continue
            active[key] = [0.0, 0.0, set(), True, r.ts]
        trade = active[key]
        trade[3] &= (
            r.technique == "tip"
            and r.side in ("BUY", "SELL")
            and r.after >= 0
            and all(math.isfinite(v) and v > 0 for v in (r.price, r.qty))
        )
        trade[0 if r.side == "BUY" else 1] += r.price * r.qty
        trade[2].add(r.oid)
        if r.after == 0:
            del active[key]
            if trade[3] and trade[0] > 0:
                pnl = trade[1] - trade[0] - fee * len(trade[2])
                grouped[r.source, r.book].append((pnl / trade[0], trade[4].astimezone(ET).date()))
    result = []
    for (name, book), trades in grouped.items():
        values = [x for x, _ in trades]
        days = defaultdict(list)
        for val, date in trades:
            days[date].append(val)
        daily = [fmean(v) for v in days.values()]
        # A descriptive risk-adjusted score. No assumptions of independent trades.
        vol = stdev(daily) if len(daily) > 1 else 0
        score = fmean(daily) / vol if len(values) >= 10 and len(daily) >= 5 and vol > 0 else None
        result.append(
            {
                "source": name or "Unknown",
                "book": book or "immediate",
                "closed": len(values),
                "days": len(days),
                "meanPct": round(100 * fmean(values), 3),
                "score": round(score, 3) if score is not None else None,
            }
        )
    return sorted(result, key=lambda x: (x["score"] is None, -(x["score"] or 0), -x["closed"], x["source"]))


async def tips(session, lo, hi, fee=1.0):
    from sqlalchemy import case, func

    start = dt.datetime.combine(dt.date.fromisoformat(lo), dt.time(), ET)
    end = dt.datetime.combine(dt.date.fromisoformat(hi) + dt.timedelta(days=1), dt.time(), ET)
    p, o, e = Portfolio, Order, Execution
    delta = case((e.side == "BUY", e.qty), else_=-e.qty)
    balance = func.sum(delta).over(
        partition_by=(e.portfolio_id, e.symbol), order_by=(e.ts, e.id), rows=(None, 0)
    )
    base = (
        select(
            p.id.label("pid"),
            p.source_name.label("source"),
            p.book,
            o.technique,
            o.id.label("oid"),
            e.id,
            e.symbol,
            e.side,
            e.price,
            e.qty,
            e.ts,
            (balance - delta).label("before"),
            balance.label("after"),
        )
        .join_from(e, o, and_(o.id == e.order_id, o.portfolio_id == e.portfolio_id))
        .join_from(e, p, p.id == e.portfolio_id)
        .where(
            p.kind == "shadow",
            p.base_currency == "USD",
            ~p.archived,
            ~p.quarantined,
            or_(p.book.in_(("immediate", "armed")), p.book.is_(None)),
            o.sec_type == "STK",
            e.ts < end,
        )
    ).subquery()
    data = await session.execute(
        select(base).where(base.c.ts >= start).order_by(base.c.pid, base.c.symbol, base.c.ts, base.c.id)
    )
    return source_stats(data, fee)

"""Trade check (2026-12-06, user decision): the odds of a swing buy before it goes in - INFORMATION ONLY, never a gate.

Port of `.claude/skills/trade-check/tradecheck.py` onto the app's own daily bars:
- snapshot: price, the day's move, 1m/3m change, 20-day daily volatility, distance from the 50/200-day averages;
- Monte Carlo: `replays` paths of `days` trading days, each day a whole REAL day of the stock (gap, high, low,
  close relative to the prior close, so an intraday touch of the stop counts; a day touching both stop and target
  counts as stop-first, the honest worst case) - drawn from the full history AND from the last 60 sessions alone
  (when a stock's swings change, the long average understates the risk; the worse of the two leads);
- history: every past day the entry rule held (|day move| <= band, or every day), bought at that close, same
  stop/target, `days` forward;
- news: recent Yahoo headlines (tagged), and the next earnings date when Scout's calendar knows it.

Pure functions take bars with .ts/.open/.high/.low/.close; `run_check` fetches and assembles. Nothing here places,
blocks or changes an order: callers journal the result (TradeCheck) and show it.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
import re
import statistics
import xml.etree.ElementTree as ET_XML
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
VERSION = "trade-check-v1"
RECENT = 60


def _sorted(bars) -> list:
    return sorted([b for b in (bars or []) if b.close and b.close > 0], key=lambda b: b.ts)


def day_shapes(bars) -> list[tuple[float, float, float, float]]:
    b = _sorted(bars)
    return [(x.open / p.close, x.high / p.close, x.low / p.close, x.close / p.close) for p, x in zip(b, b[1:])]


def walk(entry: float, stop: float, target: float | None, days) -> tuple[str, float]:
    px = entry
    for o, h, l, c in days:
        op = px * o
        if op <= stop:
            return "stop", op
        if target and op >= target:
            return "target", op
        if px * l <= stop:
            return "stop", stop
        if target and px * h >= target:
            return "target", target
        px = px * c
    return "open", px


def monte_carlo(shapes, entry: float, stop: float, target: float | None, days: int, n: int = 10000,
                seed: int = 19) -> dict | None:
    if not shapes:
        return None
    rnd = random.Random(seed)
    tally = {"stop": 0, "target": 0, "open": 0}
    rets = []
    for _ in range(n):
        out, px = walk(entry, stop, target, [shapes[rnd.randrange(len(shapes))] for _ in range(days)])
        tally[out] += 1
        rets.append(px / entry - 1)
    rets.sort()
    q = lambda p: round(rets[min(len(rets) - 1, int(p * len(rets)))] * 100, 2)  # noqa: E731
    return {"paths": n, "fromDays": len(shapes), "stopFirst": round(tally["stop"] / n, 4),
            "targetFirst": round(tally["target"] / n, 4), "neither": round(tally["open"] / n, 4),
            "p10": q(0.10), "median": q(0.50), "p90": q(0.90), "meanPct": round(statistics.fmean(rets) * 100, 2)}


def history(bars, stop_pct: float, target_pct: float | None, days: int, band: float | None) -> dict:
    b = _sorted(bars)
    shapes = day_shapes(b)
    tally = {"stop": 0, "target": 0, "open": 0}
    rets = []
    for i in range(1, len(b) - days):
        move = (b[i].close / b[i - 1].close - 1) * 100
        if band is not None and abs(move) > band:
            continue
        entry = b[i].close
        out, px = walk(entry, entry * (1 - stop_pct / 100), entry * (1 + target_pct / 100) if target_pct else None,
                       shapes[i:i + days])
        tally[out] += 1
        rets.append(px / entry - 1)
    n = sum(tally.values())
    if not n:
        return {"entries": 0}
    return {"entries": n, "stopFirst": round(tally["stop"] / n, 4), "targetFirst": round(tally["target"] / n, 4),
            "neither": round(tally["open"] / n, 4), "endedUp": round(sum(1 for r in rets if r > 0) / n, 4),
            "meanPct": round(statistics.fmean(rets) * 100, 2)}


def snapshot(bars) -> dict:
    c = [x.close for x in _sorted(bars)]
    last = c[-1]
    r20 = [c[i] / c[i - 1] - 1 for i in range(max(1, len(c) - 20), len(c))]
    ma = lambda n: round(sum(c[-n:]) / n, 4) if len(c) >= n else None  # noqa: E731
    pct = lambda n: round((last / c[-1 - n] - 1) * 100, 2) if len(c) > n else None  # noqa: E731
    return {"price": round(last, 4), "dayMovePct": pct(1), "m1Pct": pct(21), "m3Pct": pct(63),
            "vol20Pct": round(statistics.pstdev(r20) * 100, 2) if len(r20) > 1 else None,
            "fromHigh1yPct": round((last / max(c[-252:]) - 1) * 100, 2), "ma50": ma(50), "ma200": ma(200)}


_TAGS = [("earnings", r"earnings|results|revenue|guidance|eps\b|quarter"),
         ("analyst", r"upgrade|downgrade|price target|analyst|rating"),
         ("deal", r"merger|acqui|buyout|deal|stake"),
         ("regulatory", r"sec\b|probe|lawsuit|antitrust|export|ban|tariff|investigation"),
         ("macro", r"\bfed\b|fomc|rate (cut|hike|decision)|inflation|cpi|jobs report|futures")]


def tag_headline(title: str) -> list[str]:
    t = title.lower()
    return [name for name, rx in _TAGS if re.search(rx, t)]


def parse_rss(xml_text: str, *, hours: float, now: dt.datetime) -> list[dict]:
    out = []
    try:
        root = ET_XML.fromstring(xml_text)
    except ET_XML.ParseError:
        return out
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        when = item.findtext("pubDate")
        try:
            ts = parsedate_to_datetime(when) if when else None
        except (TypeError, ValueError):
            ts = None
        if not title or ts is None or (now - ts).total_seconds() > hours * 3600:
            continue
        out.append({"at": ts.astimezone(ET).strftime("%m-%d %H:%M ET"), "title": title[:200],
                    "tags": tag_headline(title), "link": (item.findtext("link") or "")[:300]})
    return out[:12]


async def fetch_news(symbol: str, *, hours: float = 72.0) -> list[dict]:
    import httpx
    url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={symbol}&region=US&lang=en-US"
    try:
        async with httpx.AsyncClient(timeout=15, headers={"User-Agent": "Mozilla/5.0"}) as c:
            r = await c.get(url)
        if r.status_code != 200:
            return []
        return parse_rss(r.text, hours=hours, now=dt.datetime.now(dt.timezone.utc))
    except Exception as exc:                                  # noqa: BLE001 - news is optional
        log.info("trade check news %s: %s", symbol, exc)
        return []


def summarize(chk: dict) -> str:
    """One line for a card / push: the worse regime's stop odds, history, events."""
    mc, rc, h = chk.get("monteCarlo") or {}, chk.get("monteCarloRecent") or {}, chk.get("history") or {}
    sp = chk.get("stopPct")
    parts = []
    if mc:
        worst = max(mc.get("stopFirst", 0), rc.get("stopFirst", 0) if rc else 0)
        parts.append(f"{sp:g}% stop hit within {chk.get('days')}d: {worst:.0%}"
                     + (f" (recent {rc['stopFirst']:.0%} / 2y {mc['stopFirst']:.0%})" if rc else ""))
        med = rc.get("median") if rc and rc.get("stopFirst", 0) >= mc.get("stopFirst", 0) else mc.get("median")
        parts.append(f"median {med:+.1f}%")
    if h.get("entries"):
        parts.append(f"history: up {h['endedUp']:.0%} of {h['entries']}")
    if chk.get("earningsInHold"):
        parts.append(f"earnings {chk['earningsInHold']} inside the hold")
    macro = [n for n in chk.get("news") or [] if "macro" in n.get("tags", [])]
    if macro:
        parts.append(f"{len(macro)} macro headline(s)")
    return " · ".join(parts) or "no data"


def assemble(symbol: str, bars, *, stop_pct: float, days: int = 10, band: float | None = None,
             target_pct: float | None = None, entry: float | None = None, replays: int = 10000) -> dict:
    b = _sorted(bars)
    if len(b) < 120:
        return {"symbol": symbol, "error": f"only {len(b)} days of history - too short for honest odds"}
    snap = snapshot(b)
    e = float(entry or snap["price"])
    stop, target = e * (1 - stop_pct / 100), (e * (1 + target_pct / 100) if target_pct else None)
    shapes = day_shapes(b)
    return {"version": VERSION, "symbol": symbol, "entry": round(e, 4), "stop": round(stop, 4),
            "target": round(target, 4) if target else None, "stopPct": stop_pct, "targetPct": target_pct,
            "days": days, "band": band, "snapshot": snap,
            "monteCarlo": monte_carlo(shapes, e, stop, target, days, replays),
            "monteCarloRecent": monte_carlo(shapes[-RECENT:], e, stop, target, days, replays, seed=20)
            if len(shapes) >= RECENT else None,
            "history": history(b, stop_pct, target_pct, days, band)}


async def run_check(engine, symbol: str, *, stop_pct: float, days: int = 10, band: float | None = None,
                    target_pct: float | None = None, entry: float | None = None, with_news: bool = True) -> dict:
    from ..marketstructure.history import fetch_window
    sym = symbol.upper().strip()
    now = dt.datetime.now(ET)
    s_ms = int((now - dt.timedelta(days=740)).timestamp() * 1000)
    e_ms = int(now.timestamp() * 1000)
    try:
        bars = await fetch_window(sym, "1d", s_ms, e_ms)
    except Exception as exc:                                  # noqa: BLE001
        return {"symbol": sym, "error": f"history unavailable: {type(exc).__name__}"}
    # pure CPU (10k x 2 paths): off the event loop
    chk = await asyncio.to_thread(assemble, sym, bars, stop_pct=stop_pct, days=days, band=band,
                                  target_pct=target_pct, entry=entry)
    if chk.get("error"):
        return chk
    if with_news:
        chk["news"] = await fetch_news(sym)
    scout = getattr(engine, "scout_service", None)
    if scout is not None:
        try:
            today = now.date().isoformat()
            dates, src = await asyncio.wait_for(scout.earnings_dates(sym, None, today), timeout=20)
            fut = sorted(d for d in (dates or []) if d >= today)
            chk["nextEarnings"], chk["earningsSource"] = (fut[0] if fut else None), src
            horizon = (now + dt.timedelta(days=int(days * 1.45) + 1)).date().isoformat()
            chk["earningsInHold"] = fut[0] if fut and fut[0] <= horizon else None
        except Exception as exc:                              # noqa: BLE001
            log.info("trade check earnings %s: %s", sym, exc)
    chk["summary"] = summarize(chk)
    chk["at"] = now.isoformat()
    return chk

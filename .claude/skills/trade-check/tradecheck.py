#!/usr/bin/env python3
"""Trade check: the multi-day odds of a swing buy before you risk a dollar (Zargar, 2026-12-06).

The day-trader Time Machine replays the rest of ONE session. The user's buys (TQQQ, NVDA) are held for days
with a percent stop, so this replays the next N trading days instead:

  1. Snapshot  - price, today's move, 1m/3m change, 20-day daily volatility, distance from the 50/200-day average.
  2. Monte Carlo - 10,000 paths of N days, each day a whole real day drawn from the stock's last ~2 years
                   (gap, high, low, close relative to the prior close, so intraday stop touches count; a day
                   that touches both the stop and the target counts as STOP first - the honest worst case).
  3. History   - every past day the entry rule held (or every day), bought at that close, same stop/target,
                 N days forward: how many hit the target, the stop, neither.
  4. Verdict   - plain words, never an order.

Free Yahoo daily bars, standard library only. Usage:
  python tradecheck.py NVDA --stop-pct 15 --days 10
  python tradecheck.py TQQQ --stop-pct 15 --target-pct 20 --days 10 --band 3
  python tradecheck.py NVDA --stop-pct 15 --json
"""
from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import urllib.request

UA = "Mozilla/5.0 (compatible; zargar-trade-check/1.0)"


def fetch_daily(symbol: str, rng: str = "2y") -> list[dict]:
    last_err = None
    for host in ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com"):
        url = f"{host}/v8/finance/chart/{symbol}?range={rng}&interval=1d"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.load(r)["chart"]["result"][0]
            q = res["indicators"]["quote"][0]
            bars = []
            for i, t in enumerate(res["timestamp"]):
                o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
                if None in (o, h, l, c) or c <= 0:
                    continue
                bars.append({"t": t, "o": o, "h": h, "l": l, "c": c})
            return bars
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    raise SystemExit(f"could not fetch {symbol}: {last_err}")


def day_shapes(bars: list[dict]) -> list[tuple[float, float, float, float]]:
    """Each real day as ratios to the PRIOR close: (open, high, low, close)."""
    out = []
    for prev, b in zip(bars, bars[1:]):
        pc = prev["c"]
        out.append((b["o"] / pc, b["h"] / pc, b["l"] / pc, b["c"] / pc))
    return out


def walk(entry: float, stop: float, target: float | None, days) -> tuple[str, float, int]:
    """Follow one path of day shapes. Returns (outcome, exit_price, day_index)."""
    px = entry
    for i, (o, h, l, c) in enumerate(days):
        op, hi, lo, cl = px * o, px * h, px * l, px * c
        if op <= stop:                                   # gapped through the stop: sold at the open
            return "stop", op, i
        if target and op >= target:
            return "target", op, i
        hit_stop, hit_tgt = lo <= stop, bool(target) and hi >= target
        if hit_stop:                                     # both in one day -> stop first (worst case)
            return "stop", stop, i
        if hit_tgt:
            return "target", target, i
        px = cl
    return "open", px, len(days) - 1


def monte_carlo(shapes, entry, stop, target, days, n, seed):
    rnd = random.Random(seed)
    res = {"stop": 0, "target": 0, "open": 0}
    rets = []
    for _ in range(n):
        path = [shapes[rnd.randrange(len(shapes))] for _ in range(days)]
        out, px, _ = walk(entry, stop, target, path)
        res[out] += 1
        rets.append(px / entry - 1)
    rets.sort()
    pct = lambda p: rets[min(len(rets) - 1, int(p * len(rets)))] * 100  # noqa: E731
    return {"n": n, "stopFirst": res["stop"] / n, "targetFirst": res["target"] / n, "neither": res["open"] / n,
            "p10": pct(0.10), "median": pct(0.50), "p90": pct(0.90), "mean": statistics.fmean(rets) * 100}


def history(bars, stop_pct, target_pct, days, band):
    """Every past day the entry rule held: buy at its close, same stop/target, N days forward."""
    shapes = day_shapes(bars)
    tally = {"stop": 0, "target": 0, "open": 0}
    rets = []
    for i in range(1, len(bars) - days):
        move = (bars[i]["c"] / bars[i - 1]["c"] - 1) * 100
        if band is not None and abs(move) > band:
            continue
        entry = bars[i]["c"]
        stop = entry * (1 - stop_pct / 100)
        target = entry * (1 + target_pct / 100) if target_pct else None
        out, px, _ = walk(entry, stop, target, shapes[i:i + days])
        tally[out] += 1
        rets.append(px / entry - 1)
    n = sum(tally.values())
    if not n:
        return {"n": 0}
    return {"n": n, "stopFirst": tally["stop"] / n, "targetFirst": tally["target"] / n, "neither": tally["open"] / n,
            "mean": statistics.fmean(rets) * 100, "winRate": sum(1 for r in rets if r > 0) / n}


def snapshot(bars):
    c = [b["c"] for b in bars]
    last = c[-1]
    rets20 = [c[i] / c[i - 1] - 1 for i in range(len(c) - 20, len(c))]
    ma = lambda n: sum(c[-n:]) / n if len(c) >= n else None  # noqa: E731
    return {"price": last, "dayMove": (last / c[-2] - 1) * 100,
            "m1": (last / c[-22] - 1) * 100 if len(c) > 22 else None,
            "m3": (last / c[-64] - 1) * 100 if len(c) > 64 else None,
            "vol20": statistics.pstdev(rets20) * 100, "fromHigh1y": (last / max(c[-252:]) - 1) * 100,
            "ma50": ma(50), "ma200": ma(200)}


def verdict(mc, hist, stop_pct, target_pct):
    lines = []
    sf, tf = mc["stopFirst"], mc["targetFirst"]
    if target_pct:
        edge = tf * target_pct - sf * stop_pct
        lines.append(f"Simulated odds: target first {tf:.0%}, stop first {sf:.0%}, neither {mc['neither']:.0%}. "
                     f"Expected per trade ~{edge:+.1f}% before costs ({'positive' if edge > 0 else 'negative'}).")
    else:
        lines.append(f"Simulated odds the {stop_pct:g}% stop is hit within the window: {sf:.0%}. "
                     f"Median outcome {mc['median']:+.1f}%, 1-in-10 bad case {mc['p10']:+.1f}%, good case {mc['p90']:+.1f}%.")
    if hist.get("n"):
        lines.append(f"History ({hist['n']} past entries): stop {hist['stopFirst']:.0%}, "
                     + (f"target {hist['targetFirst']:.0%}, " if target_pct else "")
                     + f"ended up {hist['winRate']:.0%} of the time, average {hist['mean']:+.1f}%.")
    if sf >= 0.35:
        lines.append("The stop is likely to be hit in normal swings - it is tight for this stock's volatility.")
    elif sf <= 0.10:
        lines.append("The stop is rarely hit in this window - it mainly guards against a real drop.")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("symbol")
    ap.add_argument("--stop-pct", type=float, required=True)
    ap.add_argument("--target-pct", type=float, default=None)
    ap.add_argument("--days", type=int, default=10, help="trading days to hold (default 10)")
    ap.add_argument("--band", type=float, default=None, help="history: only days whose move was within +-band %%")
    ap.add_argument("--entry", type=float, default=None, help="entry price (default: last close)")
    ap.add_argument("--replays", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=19)
    ap.add_argument("--range", default="2y")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    sym = a.symbol.upper()
    bars = fetch_daily(sym, a.range)
    if len(bars) < 120:
        raise SystemExit(f"{sym}: only {len(bars)} days of history - too short for honest odds")
    snap = snapshot(bars)
    entry = a.entry or snap["price"]
    stop = entry * (1 - a.stop_pct / 100)
    target = entry * (1 + a.target_pct / 100) if a.target_pct else None
    shapes = day_shapes(bars)
    mc = monte_carlo(shapes, entry, stop, target, a.days, a.replays, a.seed)
    # the last ~60 sessions alone: when the stock's swings have changed (NVDA/TQQQ late 2026), the 2-year odds
    # understate the risk - both are shown, the worse one leads the verdict
    recent = monte_carlo(shapes[-60:], entry, stop, target, a.days, a.replays, a.seed + 1) if len(shapes) >= 60 else None
    hist = history(bars, a.stop_pct, a.target_pct, a.days, a.band)
    out = {"symbol": sym, "entry": entry, "stop": stop, "target": target, "days": a.days, "snapshot": snap,
           "monteCarlo": mc, "monteCarloRecent60": recent, "history": hist, "verdict": verdict(max((mc, recent or mc), key=lambda m: m["stopFirst"]), hist, a.stop_pct, a.target_pct),
           "historyDays": len(bars)}
    if a.json:
        print(json.dumps(out, indent=2, default=lambda x: round(x, 4) if isinstance(x, float) else x))
        return
    s = snap
    trend = ("above" if s["ma50"] and s["price"] > s["ma50"] else "below") + " its 50-day avg, " + \
            ("above" if s["ma200"] and s["price"] > s["ma200"] else "below") + " its 200-day avg"
    print(f"== {sym} trade check: buy ~{entry:.2f}, stop {stop:.2f} (-{a.stop_pct:g}%)"
          + (f", target {target:.2f} (+{a.target_pct:g}%)" if target else "") + f", hold up to {a.days} days")
    print(f"Snapshot: last {s['price']:.2f} ({s['dayMove']:+.1f}% on the day), 1m {s['m1']:+.1f}%, 3m {s['m3']:+.1f}%, "
          f"{s['fromHigh1y']:+.1f}% from its 1y high; typical daily move {s['vol20']:.1f}%; {trend}.")
    print(f"Monte Carlo ({mc['n']:,} paths from {len(shapes)} real days): stop first {mc['stopFirst']:.1%}"
          + (f", target first {mc['targetFirst']:.1%}" if target else "") + f", neither {mc['neither']:.1%}; "
          f"outcome p10 {mc['p10']:+.1f}% / median {mc['median']:+.1f}% / p90 {mc['p90']:+.1f}%.")
    if recent:
        print(f"Recent regime (last 60 days only): stop first {recent['stopFirst']:.1%}"
              + (f", target first {recent['targetFirst']:.1%}" if target else "")
              + f"; outcome p10 {recent['p10']:+.1f}% / median {recent['median']:+.1f}% / p90 {recent['p90']:+.1f}%.")
    if hist.get("n"):
        print(f"History ({hist['n']} entries{f' on days within +-{a.band:g}%' if a.band else ''}): "
              f"stop {hist['stopFirst']:.0%}" + (f", target {hist['targetFirst']:.0%}" if target else "")
              + f", neither {hist['neither']:.0%}; ended up {hist['winRate']:.0%}, average {hist['mean']:+.1f}%.")
    print("Verdict: " + " ".join(out["verdict"]))
    print("(Odds from the stock's own past days - not a forecast and not advice.)")


if __name__ == "__main__":
    sys.exit(main())

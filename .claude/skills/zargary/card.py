"""One-call facts for a trade idea: price, setup, odds with a trailing stop, size, cash, rules. Read-only; no orders.

    <backend venv python> card.py AMD --account wealthsimple --money all --hold 15
    <backend venv python> card.py --ideas                 # rank the liquid list when the user has no stock in mind
    <backend venv python> card.py --plan                  # 3 or 4 stocks split over every account; saved for trade.py plan
    <backend venv python> card.py --backtest              # does the "good signs" count mean anything? (research)

Run it from the repo's `backend` folder so the app can be read. Works without the app too (no cash or rules then).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import random
import statistics as st
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tradecheck as tc  # noqa: E402

BASE = "http://127.0.0.1:8420"
GROUPS = {"chips": "NVDA AVGO AMD MU TSM ARM INTC QCOM MRVL SMCI", "software": "MSFT ORCL CRM ADBE PLTR NOW SHOP",
          "security": "CRWD PANW", "AI": "ANT", "phones and devices": "AAPL", "internet": "AMZN GOOGL META NFLX UBER ABNB",
          "cars": "TSLA", "crypto and brokers": "COIN HOOD", "banks": "SOFI JPM GS", "payments": "V MA",
          "health": "LLY UNH JNJ", "food and home": "KO PG PEP", "power": "NEE SO DUK", "shops": "COST WMT HD", "industry": "CAT GE BA", "oil": "XOM CVX", "gold": "GLD"}
GROUP_OF = {x: g for g, names in GROUPS.items() for x in names.split()}
PLAN_FILE = Path(__file__).resolve().parents[3] / "trader" / "zargary-plan.json"      # gitignored: it holds real balances
TECH = {"chips", "software", "security", "AI", "phones and devices", "internet", "cars", "crypto and brokers"}  # fall together
ACCOUNTS = {"webull": ("snaptrade", "Webull (Cash)"), "wealthsimple": ("snaptrade", "Wealthsimple Trade (Personal)"),
            "ibkr": ("ibkr", "Live (IBKR)"), "tfsa": ("snaptrade", "Webull (Tfsa)")}


# ---------------------------------------------------------------- pure maths (tested)
def atr_pct(bars: list[dict], n: int = 14) -> float:
    tr = [max(b["h"], a["c"]) - min(b["l"], a["c"]) for a, b in zip(bars[-n - 1:], bars[-n:])]
    return 100 * st.fmean(tr) / bars[-1]["c"]


def stop_pct(atr: float, hold: int = 15) -> float:
    """Room for normal swings: 2.5 average daily ranges, 6 to 18 %. A same-day trade gets one range, 2 to 10 %."""
    if hold <= 1:
        return float(min(10, max(2, round(atr))))
    return float(min(18, max(6, round(2.5 * atr))))


def trail_walk(days, trail: float) -> tuple[float, float, bool]:
    """(return, best close, stopped). The stop trails the highest CLOSE. A day that touches it sells at the stop,
    or at the open when it gaps through."""
    px, peak = 1.0, 1.0
    for o, _h, low, c in days:
        stop = peak * (1 - trail / 100)
        if px * o <= stop:
            return px * o - 1, peak - 1, True
        if px * low <= stop:
            return stop - 1, peak - 1, True
        px *= c
        peak = max(peak, px)
    return px - 1, peak - 1, False


def simulate(shapes, trail: float, hold: int, n: int = 6000, seed: int = 19) -> dict:
    rnd = random.Random(seed)
    r = [trail_walk(rnd.choices(shapes, k=hold), trail) for _ in range(n)]
    x = sorted(v[0] for v in r)
    at = lambda q: round(100 * x[min(n - 1, int(q * n))], 1)  # noqa: E731
    return {"endsUp": round(sum(v > 0 for v in x) / n, 2), "reaches10": round(sum(v[1] >= .10 for v in r) / n, 2),
            "stopped": round(sum(v[2] for v in r) / n, 2),
            "fullLoss": round(sum(v[2] and v[0] <= .005 - trail / 100 for v in r) / n, 2),      # sold near the first stop
            "soldInProfit": round(sum(v[2] and v[0] > 0 for v in r) / n, 2), "bad": at(.1), "typical": at(.5), "good": at(.8),
            "great": at(.95), "average": round(100 * st.fmean(x), 1)}


def without_trend(shapes: list) -> list:
    """The same days with their average drift taken out. A young stock's first rise must not be projected forward."""
    m = st.geometric_mean([d[3] for d in shapes])
    return [tuple(x / m for x in d) for d in shapes]


def signs(bars: list[dict], index: list[dict]) -> dict:
    """Chart description. A sign is left out when the stock is too young to have it."""
    c, q = [b["c"] for b in bars], [b["c"] for b in index]
    avg = lambda n: st.fmean(c[-n:])  # noqa: E731
    out = {}
    if len(c) >= 20:
        out["above its 20-day average"] = c[-1] > avg(20)
    if len(c) >= 22:
        out["beat the Nasdaq-100 over a month"] = c[-1] / c[-22] > q[-1] / q[-22]
    if len(c) >= 50:
        out["above its 50-day average"] = c[-1] > avg(50)
        out["short trend above long trend"] = avg(20) > avg(50)
    if len(c) >= 63:
        out["within 10% of its 3-month high"] = c[-1] >= .9 * max(c[-63:])
    return out


def edge(recent: dict, long: dict | None, index_avg: float) -> str:
    """Do the simulated averages beat the index by a margin worth mentioning (one point)?"""
    wins = [x["average"] >= index_avg + 1 for x in (recent, long) if x]
    return "yes, in both windows" if len(wins) == 2 and all(wins) else "mixed" if any(wins) else "none"


def pullback(bars: list[dict], atr: float, days: int = 3) -> dict:
    """How often a limit 0.75 of a daily range lower was reached within 3, 5 and 10 sessions, over the last year."""
    k = 1 - .75 * atr / 100
    s = bars[-253:]

    def share(n):
        hit = [min(b["l"] for b in s[i + 1:i + 1 + n]) <= s[i]["c"] * k for i in range(len(s) - n)]
        return round(sum(hit) / len(hit), 2) if hit else None
    odds, best = {}, 0.0
    for n in (3, 5, 10):                    # each wait has fewer start days to count; a longer wait is never less likely
        x = share(n)
        best = max(best, x or 0)
        odds[n] = None if x is None else best
    return {"price": round(bars[-1]["c"] * k, 2), "reached": share(days), "sessions": days, "reachedIn": odds,
            "daysMeasured": len(s)}


def with_session(bars: list[dict], meta: dict) -> list[dict]:
    """Yahoo's daily series can miss the session that just ended: add it from the same reply's regular-session quote."""
    c, h, low, t = (meta.get(k) for k in ("regularMarketPrice", "regularMarketDayHigh", "regularMarketDayLow",
                                          "regularMarketTime"))
    if not (bars and c and h and low and t) or not low <= c <= h or t // 86400 <= bars[-1]["t"] // 86400:
        return bars
    return [*bars, {"t": t, "o": c, "h": h, "l": low, "c": c}]


def daily(sym: str) -> list[dict]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=5d&interval=1d"
    bars = tc.fetch_daily(sym)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": tc.UA}), timeout=15) as f:
            return with_session(bars, json.load(f)["chart"]["result"][0]["meta"])
    except Exception:  # noqa: BLE001 - the plain series still works
        return bars


def shares_for(money: float, price: float) -> int:
    return max(0, math.floor(money / (price * 1.005)))       # room for the 0.5 % limit cushion


def correlation(a: list[dict], b: list[dict], n: int = 60) -> float:
    A = {x["t"] // 86400: x["c"] for x in a}
    B = {x["t"] // 86400: x["c"] for x in b}
    d = sorted(A.keys() & B.keys())[-n - 1:]
    if len(d) < 20:
        return 0.0
    r = lambda s: [s[y] / s[x] - 1 for x, y in zip(d, d[1:])]  # noqa: E731
    return round(st.correlation(r(A), r(B)), 2)


# ---------------------------------------------------------------- the app (read-only)
def _refresh(app) -> None:
    """Ask the app to re-read the brokers once. It changes no order and no money."""
    try:
        req = urllib.request.Request(BASE + "/api/brokerages/refresh", data=b"{}", method="POST",
                                     headers={"Authorization": "Bearer " + app.token, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=60).close()
    except Exception:  # noqa: BLE001 - the card says the cash is unconfirmed
        pass


class App:
    def __init__(self):
        out = subprocess.run([sys.executable, "-m", "zargar.tools.mint_session"], capture_output=True, text=True)
        lines = out.stdout.strip().splitlines()
        self.token = lines[-1].strip() if out.returncode == 0 and lines else ""

    def get(self, path: str):
        req = urllib.request.Request(BASE + path, headers={"Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)


def money_view(app: App) -> dict:
    """USD cash and share positions per real account. A CAD balance is listed, never counted as USD."""
    out = {}
    fx = (app.get("/api/quotes?symbols=USDCAD=X") or {}).get("USDCAD=X") or {}
    usdcad = fx.get("last") or 0
    linked = {a["portfolioId"]: a for p in app.get("/api/brokerages")["providers"] for a in p["accounts"]}
    for p in app.get("/api/portfolios"):
        key = next((k for k, (venue, name) in ACCOUNTS.items() if p["name"] == name and p.get("venue") == venue
                    and p["kind"] == "live"), None)
        if key is None or p.get("archived"):
            continue
        link = linked.get(p["id"])
        if link and p["baseCurrency"] != "CAD":
            continue                                          # Wealthsimple's closed USD twin has the same name
        wallets = {w["currency"]: w["cash"] for w in (link or {}).get("cashBalances") or []}
        confirmed = not link or bool(wallets)
        if link and not wallets:                              # broker not answering: the book's last CAD figure, in USD
            usd = p["cash"] / usdcad if usdcad else 0.0
        else:
            usd = wallets.get("USD", 0.0) if link else (p["cash"] if p["baseCurrency"] == "USD" else 0.0)
        out[key] = {"portfolioId": p["id"], "usd": round(usd, 2), "cad": round(wallets.get("CAD", 0.0), 2),
                    "cashConfirmed": confirmed and not (link or {}).get("stale", False),
                    "holds": {x["symbol"]: {"qty": x["qty"], "usd": round(x["qty"] * (x.get("last") or 0), 2)}
                              for x in p["positions"] if x["secType"] == "STK" and x["qty"] > 0}}
    return out


def spendable(acc: dict, standing: dict, price: float | None = None) -> dict:
    """What can be spent now, per account: US dollars less the buys that are still waiting there."""
    rows = {}
    for name, x in acc.items():
        held = 0.0
        for o in standing["orders"]:
            if o["portfolioId"] != x["portfolioId"] or o["side"] != "BUY" or o["status"] == "draft":
                continue
            left = (o["qty"] or 0) - (o.get("filledQty") or 0)
            held += x["usd"] if o.get("spendAll") else left * o["maxPrice"] if o["qty"] and o["maxPrice"] else o["budget"] or 0
        free = round(max(0.0, x["usd"] - held), 2)
        rows[name] = {"freeUsd": free, "inWaitingBuys": round(min(held, x["usd"]), 2), "cad": x["cad"],
                      "confirmed": x["cashConfirmed"],
                      "needsOwnApproval": not any(d["active"] and x["portfolioId"] in d["portfolioIds"]
                                                  for d in standing["delegations"])}
        if price:
            rows[name]["sharesItBuys"] = shares_for(free, price)
    return {"totalFreeUsd": round(sum(r["freeUsd"] for r in rows.values()), 2),
            "inWaitingBuys": round(sum(r["inWaitingBuys"] for r in rows.values()), 2), "accounts": rows}


def want_money(text: str, usd: float, price: float) -> float:
    t = text.lower().replace(",", "").replace("$", "").strip()
    if t in ("all", "everything", "max"):
        return usd
    if t == "half":
        return usd / 2
    if t.endswith("%"):
        return usd * float(t[:-1]) / 100
    if t.endswith("sh"):
        return float(t[:-2]) * price * 1.0051
    return float(t[:-1]) * 1000 if t.endswith("k") else float(t)


def next_session(now: dt.datetime) -> dict:
    try:
        from zargar.marketstructure.market_calendar import is_trading_day, session_close_minutes
    except ImportError:
        return {}
    d = now.date()
    if not is_trading_day(d) or now.hour * 60 + now.minute >= session_close_minutes(d):
        d += dt.timedelta(days=1)
        while not is_trading_day(d):
            d += dt.timedelta(days=1)
    m = session_close_minutes(d)
    is_open = d == now.date() and 570 <= now.hour * 60 + now.minute < m
    return {"date": d.isoformat(), "weekday": d.strftime("%A"), "closesET": f"{m // 60}:{m % 60:02d}", "openNow": is_open}


def _headlines(sym: str) -> list[dict]:
    try:
        import asyncio
        from zargar.research.trade_check import fetch_news
        return asyncio.run(fetch_news(sym))
    except Exception:  # noqa: BLE001
        return []


def last_hold_day(start: str, hold: int) -> str:
    """The session on which a hold of `hold` sessions ends."""
    from zargar.marketstructure.market_calendar import is_trading_day
    d, left = dt.date.fromisoformat(start), hold
    while True:
        left -= is_trading_day(d)
        if left <= 0:
            return d.isoformat()
        d += dt.timedelta(days=1)


def calendar(start: str, end: str) -> dict:
    """What is unusual between the buy and the end of the hold: closed days, early closes, the quiet week after Christmas."""
    from zargar.marketstructure.market_calendar import is_early_close, is_trading_day
    a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    monday = a - dt.timedelta(days=a.weekday())
    week = [monday + dt.timedelta(days=i) for i in range(5)]
    days = [a + dt.timedelta(days=i) for i in range(max((b - a).days, (week[-1] - a).days) + 1)]
    say = lambda d: f"{d:%a} {d.isoformat()}"
    return {"sessionsInBuyWeek": sum(map(is_trading_day, week)), "sessionsLeftInBuyWeek": sum(is_trading_day(d) for d in week if d >= a),
            "closed": [say(d) for d in days if d.weekday() < 5 and not is_trading_day(d)],
            "closesAt13": [say(d) for d in days if is_early_close(d)],
            "quietYearEnd": a.month == 12 and a.day >= 26}


# ---------------------------------------------------------------- the card
def study(sym: str, bars, index, hold: int, trail: float | None = None) -> dict:
    a = atr_pct(bars)
    t = trail or stop_pct(a, hold)
    sh = tc.day_shapes(bars)
    young = len(bars) < 120
    if young:
        sh = without_trend(sh)
    s = signs(bars, index)
    recent, long = simulate(sh[-60:], t, hold), simulate(sh, t, hold) if not young else None
    base = simulate(tc.day_shapes(index), 99, hold)
    return {"symbol": sym, "lastClose": round(bars[-1]["c"], 2), "dailyRangePct": round(a, 1), "stopPct": t,
            "goodSigns": f"{sum(s.values())} of {len(s)}", "signs": s, "odds60d": recent, "odds2y": long,
            "edgeOverQQQ": edge(recent, long, base["average"]),
            "index": {"symbol": "QQQ", "endsUp": base["endsUp"], "typical": base["typical"], "average": base["average"]},
            "pullback": pullback(bars, a), "high20d": round(max(b["c"] for b in bars[-20:]), 2),
            "month": round(100 * (bars[-1]["c"] / bars[-22]["c"] - 1), 1) if len(bars) >= 22 else None}


def sold_within(bars: list[dict], trail: float, days: int = 5) -> list[int]:
    """[times sold, starts]: a trailing stop started at every close of the last year, on what really happened."""
    s, hits = bars[-253:], 0
    for i in range(len(s) - days):
        top = s[i]["c"]
        for x in s[i + 1:i + 1 + days]:
            if x["l"] <= top * (1 - trail / 100):
                hits += 1
                break
            top = max(top, x["c"])
    return [hits, max(0, len(s) - days)]


def stops(sym: str, bars: list[dict], hold: int, mine: float | None = None) -> dict:
    """Is the stop too wide or too tight? The same trade with several trailing stops."""
    use, sh, young = stop_pct(atr_pct(bars), hold), tc.day_shapes(bars), len(bars) < 120
    if young:
        sh = without_trend(sh)
    dips = [100 * (y["l"] / x["c"] - 1) for x, y in zip(bars[-61:], bars[-61:][1:])]
    keep = lambda r: {k: r[k] for k in ("stopped", "typical", "good", "average")}  # noqa: E731
    return {"symbol": sym, "holdSessions": hold, "dailyRangePct": round(atr_pct(bars), 1), "cardUses": use,
            "daysMeasured": len(bars), "shortHistory": young,
            "dips": {"days": len(dips), "of5pct": sum(d <= -5 for d in dips), "of10pct": sum(d <= -10 for d in dips)},
            "stops": [{"stopPct": t, "soldWithin5": sold_within(bars, t), "odds60d": keep(simulate(sh[-60:], t, hold)),
                       "odds2y": None if young else keep(simulate(sh, t, hold)),
                       "sharesPer100AtSameLoss": round(100 * t / use)} for t in sorted({5, 8, 10, 15, use, *([mine] if mine else [])})]}


def card(a) -> dict:
    from zoneinfo import ZoneInfo
    now = dt.datetime.now(ZoneInfo("America/New_York"))
    sym = a.symbol.upper()
    with ThreadPoolExecutor(2) as ex:
        bars, index = ex.map(daily, (sym, "QQQ"))
    if len(bars) < 16:
        return {"symbol": sym, "error": f"only {len(bars)} days of history: no odds possible"}
    app, quote, problem = None, {}, None
    try:
        app = App()
        quote = (app.get("/api/quotes?symbols=" + sym) or {}).get(sym) or {}
    except Exception as exc:  # noqa: BLE001 - the market half of the card still helps
        app, problem = None, f"{type(exc).__name__}: {str(exc)[:160]}"
    cal = next_session(now)
    out = {"asOfET": now.strftime("%Y-%m-%d %H:%M"), "holdSessions": a.hold, "nextSession": cal,
           **study(sym, bars, index, a.hold, a.trail)}
    if len(bars) < 120:
        out["shortHistory"] = f"only {len(bars)} trading days. The odds use its swings only, with its rise so far taken out"
    if app is None:
        return {**out, "appProblem": problem}
    try:
        price = quote.get("ask") or quote.get("last") or out["lastClose"]
        out["price"], out["session"] = price, quote.get("session") or "last close"
        start = a.on or (cal.get("date") if not cal.get("openNow") else now.date().isoformat())
        out["buyOn"], out["holdEnds"] = start, last_hold_day(start, a.hold)
        out["calendar"] = calendar(start, out["holdEnds"])
        acc = money_view(app)
        name = a.account or max(acc, key=lambda k: acc[k]["usd"])
        if not acc[name]["cashConfirmed"]:
            _refresh(app)
            acc = money_view(app)
        total = sum(x["usd"] + sum(h["usd"] for h in x["holds"].values()) for x in acc.values())
        box = acc[name]
        so = app.get("/api/standing?open_only=true")
        g = next((d for d in so["delegations"] if d["active"] and box["portfolioId"] in d["portfolioIds"]), None)
        cap = float(app.get("/api/settings").get("risk.max_position_notional") or 1e12)
        room = min(g["maxOrderNotional"], g["maxTotalNotional"] - g["committed"]) if g else box["usd"]
        room = min(room, cap - box["holds"].get(sym, {}).get("usd", 0))
        out["canSpend"] = spendable(acc, so, price)
        free = out["canSpend"]["accounts"][name]["freeUsd"]
        asked = min(want_money(a.money, free, price), free)
        n = shares_for(min(asked, room / 1.005), price)
        cost, stop = n * price, round(price * (1 - out["stopPct"] / 100), 2)
        held = {s: h["usd"] for x in acc.values() for s, h in x["holds"].items()}
        same = held.get(sym, 0)
        with ThreadPoolExecutor(6) as ex:
            kin = [(s, correlation(bars, b)) for s, b in zip([s for s in held if s != sym],
                                                             ex.map(daily, [s for s in held if s != sym]))]
        kin = [(s, r) for s, r in kin if r >= .6]
        out["order"] = {"account": name, "portfolioId": box["portfolioId"], "shares": n, "cost": round(cost, 2),
                        "cashLeft": round(free - cost, 2), "stop": stop, "lossAtStop": round(n * (price - stop), 2),
                        "gainIfGood": sorted(round(cost * x["good"] / 100) for x in (out["odds60d"], out["odds2y"]) if x),
                        "limitedByLimit": asked > room / 1.005, "mostInOneStock": cap, "cashConfirmed": box["cashConfirmed"]}
        low = out["pullback"]["price"]
        k, low_stop = shares_for(min(asked, room / 1.005), low), round(low * (1 - out["stopPct"] / 100), 2)
        out["offer"] = {"price": low, "shares": k, "cost": round(k * low, 2), "stop": low_stop,
                        "lossAtStop": round(k * (low - low_stop), 2),
                        "openFor": [{"sessions": s, "until": last_hold_day(start, s), "reached": p}
                                    for s, p in out["pullback"]["reachedIn"].items()]}
        out["money"] = {"totalUsd": round(total, 2), "thisStockPct": round(100 * (cost + same) / total, 1) if total else None,
                        "movesWith": kin, "oneBetPct": round(100 * (cost + same + sum(held[s] for s, _ in kin)) / total, 1)
                        if total else None, "accounts": {k: {"usd": v["usd"], "cad": v["cad"], "holds": v["holds"]}
                                                         for k, v in acc.items()}}
        out["delegation"] = g and {"confirm": g["confirm"], "endsAt": g["endsAt"], "maxOrder": g["maxOrderNotional"],
                                   "room": round(g["maxTotalNotional"] - g["committed"], 2)}
        out["realMoneyOn"] = so["allowLive"]
        out["openOrders"] = [f"{o['side']} {o['qty'] or o['budget']} {o['symbol']} ({o['status']})" for o in so["orders"]
                             if o["symbol"] == sym]
        out["rules"] = app.get("/api/settings").get("trading.house_rules")
        try:
            chk = app.get(f"/api/trade-check/{sym}?stopPct={out['stopPct']}&days={a.hold}")
        except urllib.error.HTTPError:                        # the app has no check for a very young stock
            chk = {"news": _headlines(sym)}
            out["earningsUnknown"] = "the app could not check earnings: look the date up"
        nxt = chk.get("nextEarnings")
        out["earnings"] = {"next": nxt, "insideHold": bool(nxt and start <= nxt <= out["holdEnds"])}
        out["news"] = [f"{x['at']}: {x['title']}" for x in (chk.get("news") or [])[:6]]
    except Exception as exc:  # noqa: BLE001 - the market half of the card still helps
        out["appProblem"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out


def split(stops_: dict[str, float], prices: dict[str, float], free: dict[str, float], money: float,
          cap: float = 1e12, least: float = 500) -> list[dict]:
    """Whole-share orders over the accounts. Every stock gets the same loss at its stop; a small account holds few
    names, and no order is smaller than `least` dollars."""
    inv = {s: 1 / t for s, t in stops_.items()}
    want = {s: min(money * x / sum(inv.values()), cap) for s, x in inv.items()}
    left_money, out = money, []
    for acc in sorted((k for k in free if free[k] > 0), key=lambda k: free[k]):
        cash = min(free[acc], left_money)
        blocked = set()
        while True:
            can = [s for s in want if s not in blocked
                   and max(1, int(min(cash, want[s]) / (prices[s] * 1.01))) * prices[s] * 1.01 <= min(cash, want[s])
                   and int(min(cash, want[s]) / (prices[s] * 1.01)) * prices[s] >= least]
            if not can:
                break
            s = max(can, key=lambda x: want[x])
            n = int(min(cash, want[s]) / (prices[s] * 1.01))             # 1.01: the highest price the order may pay
            used = n * prices[s] * 1.01
            out.append({"account": acc, "symbol": s, "shares": n, "cost": round(n * prices[s], 2)})
            cash, left_money, want[s] = cash - used, left_money - used, want[s] - used
            blocked.add(s)
    return out


def together(shapes: dict[str, list], stops_: dict[str, float], cost: dict[str, float], hold: int, n: int = 4000) -> dict:
    """The whole plan in US dollars. Every draw takes the SAME real day for all stocks, so they fall together as they do."""
    rnd, size = random.Random(19), min(len(x) for x in shapes.values())
    cut, res, full = {s: x[-size:] for s, x in shapes.items()}, [], 0
    for _ in range(n):
        days = rnd.choices(range(size), k=hold)
        r = {s: trail_walk([cut[s][i] for i in days], stops_[s]) for s in cut}
        res.append(sum(cost[s] * r[s][0] for s in cut))
        full += all(r[s][2] and r[s][0] <= .005 - stops_[s] / 100 for s in cut)
    res.sort()
    return {"endsUp": round(sum(x > 0 for x in res) / n, 2), "bad": round(res[int(.1 * n)]), "typical": round(res[n // 2]),
            "good": round(res[int(.8 * n)]), "average": round(st.fmean(res)), "allStoppedInFull": round(full / n, 3)}


def basket(names: list[str], data: dict, n: int = 61) -> list[dict]:
    """The chosen stocks as one series: the average of their daily moves."""
    m = min(n, *(len(data[s]) for s in names))
    cut, px, out = [data[s][-m:] for s in names], 1.0, []
    for i in range(m):
        if i:
            px *= st.fmean(b[i]["c"] / b[i - 1]["c"] for b in cut)
        out.append({"t": cut[0][i]["t"], "c": px})
    return out


def balancer(rows: list[dict], data: dict, chosen: list[dict], skip=lambda s: None) -> dict | None:
    """The stock that moves least with the chosen ones: not tech, another industry, no average loss in either window."""
    if not chosen:
        return None
    used, base = {GROUP_OF[r["symbol"]] for r in chosen}, basket([r["symbol"] for r in chosen], data)
    can = [(correlation(data[r["symbol"]], base), r) for r in rows if GROUP_OF[r["symbol"]] not in used | TECH
           and min(r["odds60d"]["average"], r["odds2y"]["average"]) > 0]
    for c, r in sorted(can, key=lambda x: x[0]):
        if c >= .3:
            return None
        if not skip(r["symbol"]):
            return {**r, "movesWithTheRest": c}
    return None


def pick(rows: list[dict], data: dict, count: int, skip=lambda s: None) -> list[dict]:
    """Strong stocks, at most two of them tech, and the last place for one that moves differently."""
    strong = strongest(rows, data, count, skip)
    if count < 3 or len(strong) < 2:
        return strong
    core = strong[:count - 1]
    extra = balancer(rows, data, core, skip)
    return [*core, extra] if extra else strong


def strongest(rows: list[dict], data: dict, count: int, skip=lambda s: None) -> list[dict]:
    """Strong charts (4 or 5 good signs) that gained on average in both windows and ended higher about half the time or
    more. One per industry, and never two that move together (0.6 or more over 60 days)."""
    order = {"yes, in both windows": 0, "mixed": 1, "none": 2}
    score = lambda r: min(r["odds60d"]["average"], r["odds2y"]["average"]) / r["stopPct"]  # noqa: E731
    fit = lambda r: sum(r["signs"].values()) >= 4 and min(r["odds60d"]["endsUp"], r["odds2y"]["endsUp"]) >= .48  # noqa: E731
    out, used = [], set()
    for r in sorted(rows, key=lambda r: (order[r["edgeOverQQQ"]], -score(r))):
        s = r["symbol"]
        if len(out) == count:
            break
        if r["edgeOverQQQ"] == "none" or not fit(r) or GROUP_OF[s] in used \
                or (GROUP_OF[s] in TECH and sum(GROUP_OF[x["symbol"]] in TECH for x in out) == 2) or score(r) <= 0 or skip(s) \
                or any(correlation(data[s], data[x["symbol"]]) >= .6 for x in out):
            continue
        used.add(GROUP_OF[s])
        out.append(r)
    return out


def plan(a) -> dict:
    """3 or 4 stocks for the next session, sized and spread over every account that can be used."""
    names = [*GROUP_OF, "QQQ"]
    with ThreadPoolExecutor(8) as ex:
        data = {s: b for s, b in zip(names, ex.map(_quiet, names)) if b and len(b) >= 120}
    index, now = data.pop("QQQ"), dt.datetime.now(ZoneInfo("America/New_York"))
    cal = next_session(now)
    start = a.on or (cal["date"] if not cal.get("openNow") else now.date().isoformat())
    end = last_hold_day(start, a.hold)
    app = App()
    acc, so = money_view(app), app.get("/api/standing?open_only=true")
    out = {"madeET": now.strftime("%Y-%m-%d %H:%M"), "buyOn": start, "holdEnds": end, "holdSessions": a.hold,
           "calendar": calendar(start, end),
           "canSpend": spendable(acc, so), "rules": app.get("/api/settings").get("trading.house_rules")}
    grant = next((g for g in so["delegations"] if g["active"]), None)
    free = {k: v["freeUsd"] for k, v in out["canSpend"]["accounts"].items() if not v["needsOwnApproval"]}
    if not grant or not sum(free.values()):
        return {**out, "problem": "no account that is covered by a delegation has US dollars to spend"}
    facts: dict[str, dict] = {}

    def reports_soon(s):                                       # asked only for real candidates: each check takes a second
        try:
            facts[s] = app.get(f"/api/trade-check/{s}?stopPct=10&days={a.hold}")
        except Exception:  # noqa: BLE001
            facts[s] = {}
        nxt = facts[s].get("nextEarnings")
        return bool(nxt and start <= nxt <= end)
    rows = [study(s, b, index, a.hold) for s, b in data.items()]
    held = {s for x in acc.values() for s in x["holds"]}
    chosen = pick([r for r in rows if r["symbol"] not in held], data, max(1, min(6, a.count)), reports_soon)
    if not chosen:
        return {**out, "problem": "no stock on the list has an edge: cash or QQQ is the honest answer"}
    cap = min(grant["maxOrderNotional"], float(app.get("/api/settings").get("risk.max_position_notional") or 1e12))
    money = min(want_money(a.money, sum(free.values()), 1), sum(free.values()), grant["maxTotalNotional"] - grant["committed"])
    by = {r["symbol"]: r for r in chosen}
    stp, px = {s: r["stopPct"] for s, r in by.items()}, {s: r["lastClose"] for s, r in by.items()}
    quotes = app.get("/api/quotes?symbols=" + ",".join(by)) or {}
    for s in px:
        q = quotes.get(s) or {}
        px[s] = (q.get("ask") or q.get("last") or px[s]) if cal.get("openNow") else px[s]
    orders = split(stp, px, free, money, cap)
    for o in orders:
        s = o["symbol"]
        o.update(max=round(px[s] * 1.01, 2), offer=by[s]["pullback"]["price"], stopPct=stp[s])
    cost = {s: sum(o["cost"] for o in orders if o["symbol"] == s) for s in by}
    cost = {s: c for s, c in cost.items() if c}
    out["stocks"] = [{"symbol": s, "industry": GROUP_OF[s], "price": round(px[s], 2), "cost": round(c),
                      "shares": sum(o["shares"] for o in orders if o["symbol"] == s), "stopPct": stp[s],
                      "stop": round(px[s] * (1 - stp[s] / 100), 2), "lossAtStop": round(c * stp[s] / 100),
                      "tech": GROUP_OF[s] in TECH, "movesWithTheRest": by[s].get("movesWithTheRest"),
                      "month": by[s]["month"], "edgeOverQQQ": by[s]["edgeOverQQQ"], "offer": by[s]["pullback"],
                      "odds60d": by[s]["odds60d"], "odds2y": by[s]["odds2y"], "earnings": facts[s].get("nextEarnings"),
                      "earningsKnown": bool(facts[s].get("nextEarnings")),
                      "news": [x["title"] for x in (facts[s].get("news") or [])[:3]]} for s, c in cost.items()]
    out["orders"], spent = orders, sum(cost.values())
    sh, q = {s: tc.day_shapes(data[s]) for s in cost}, tc.day_shapes(index)
    out["whole"] = {"spent": round(spent), "keptInCash": round(sum(free.values()) - spent),
                    "ifEveryStopIsHit": -round(sum(c * stp[s] / 100 for s, c in cost.items())),
                    "last60days": together({s: x[-60:] for s, x in sh.items()}, stp, cost, a.hold),
                    "twoYears": together(sh, stp, cost, a.hold),
                    "sameMoneyInQQQ": {"last60days": together({"QQQ": q[-60:]}, {"QQQ": 99}, {"QQQ": spent}, a.hold),
                                       "twoYears": together({"QQQ": q}, {"QQQ": 99}, {"QQQ": spent}, a.hold)}}
    PLAN_FILE.parent.mkdir(exist_ok=True)
    PLAN_FILE.write_text(json.dumps({k: out[k] for k in ("madeET", "buyOn", "orders")}, indent=1), encoding="utf-8")
    return out


def ideas(a) -> dict:
    names = [*GROUP_OF, "QQQ"]
    with ThreadPoolExecutor(8) as ex:
        data = dict(zip(names, ex.map(_quiet, names)))
    index = data.pop("QQQ")
    rows = [study(s, b, index, a.hold) for s, b in data.items() if b and len(b) >= 120]
    rows.sort(key=lambda r: (sum(r["signs"].values()), r["odds60d"]["average"] + r["odds2y"]["average"]), reverse=True)
    top, used = [], set()
    for x in rows:                                            # one per industry: two card companies are one bet
        g = GROUP_OF[x["symbol"]]
        if g in used:
            continue
        used.add(g)
        row = {"industry": g, **{k: x[k] for k in ("symbol", "lastClose", "goodSigns", "month", "stopPct", "edgeOverQQQ",
                                                    "odds60d", "odds2y", "pullback")}}
        if a.money not in ("all", "half") and not a.money.endswith("%"):
            m = want_money(a.money, 0, x["lastClose"])
            row["shares"] = shares_for(m, x["lastClose"])
            row["cost"] = round(row["shares"] * x["lastClose"], 2)
            row["lossAtStop"] = round(row["cost"] * x["stopPct"] / 100)
        top.append(row)
        if len(top) == 6:
            break
    out = {"holdSessions": a.hold, "checked": len(rows), "index": simulate(tc.day_shapes(index), 99, a.hold), "top": top}
    try:
        app = App()
        out["canSpend"] = spendable(money_view(app), app.get("/api/standing?open_only=true"))
    except Exception as exc:  # noqa: BLE001 - the ideas still help without the balances
        out["appProblem"] = f"{type(exc).__name__}: {str(exc)[:160]}"
    return out


def _quiet(s):
    try:
        return daily(s)
    except SystemExit:
        return None


def backtest(hold: int) -> dict:
    """Return over the hold minus QQQ's, by the number of good signs on the entry day. Today's list, so it flatters."""
    with ThreadPoolExecutor(8) as ex:
        data = dict(zip([*GROUP_OF, "QQQ"], ex.map(_quiet, [*GROUP_OF, "QQQ"])))
    index = data["QQQ"]
    pos = {b["t"] // 86400: i for i, b in enumerate(index)}
    got: dict[int, list] = {}
    for s, b in data.items():
        if not b or s == "QQQ":
            continue
        sh = tc.day_shapes(b)
        for i in range(70, len(b) - hold - 1, 5):
            j = pos.get(b[i]["t"] // 86400)
            if j is None or j < 70 or j + hold >= len(index):
                continue
            n = sum(signs(b[:i + 1], index[:j + 1]).values())
            r = trail_walk(sh[i:i + hold], stop_pct(atr_pct(b[:i + 1])))[0]
            got.setdefault(n, []).append((b[i]["t"] // 86400, r - (index[j + hold]["c"] / index[j]["c"] - 1), r))
    out = {}
    for n, v in sorted(got.items()):
        days: dict[int, list] = {}
        for d, x, _ in v:
            days.setdefault(d, []).append(x)
        means = [st.fmean(x) for x in days.values()]
        out[n] = {"entries": len(v), "days": len(days), "avgReturn": round(100 * st.fmean(x[2] for x in v), 2),
                  "avgVsQQQ": round(100 * st.fmean(x[1] for x in v), 2),
                  "roughError": round(100 * st.pstdev(means) / math.sqrt(max(1, len(means) * 5 / hold)), 2),
                  "beatQQQ": round(sum(x[1] > 0 for x in v) / len(v), 2)}
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("symbol", nargs="?")
    ap.add_argument("--account", choices=sorted(ACCOUNTS))
    ap.add_argument("--money", default="all", help="all | half | 25%% | 5000 | 5k | 10sh")
    ap.add_argument("--hold", type=int, default=15, help="sessions (default 15, about three weeks)")
    ap.add_argument("--on", help="ET date of the buy, for example 2026-12-29 (default: the next open session)")
    ap.add_argument("--trail", type=float, help="trailing stop %% (default from the stock's own swings)")
    ap.add_argument("--stops", action="store_true", help="compare stop sizes for this stock")
    ap.add_argument("--plan", action="store_true", help="3 or 4 stocks split over every account")
    ap.add_argument("--count", type=int, default=4, help="most stocks in a plan (default 4)")
    ap.add_argument("--ideas", action="store_true")
    ap.add_argument("--backtest", action="store_true")
    a = ap.parse_args(argv)
    if a.symbol is None and not (a.ideas or a.backtest or a.plan):
        ap.error("give a symbol, or --ideas")
    if a.stops and a.symbol:
        sym = a.symbol.upper()
        res = stops(sym, daily(sym), a.hold, a.trail)
    else:
        res = backtest(a.hold) if a.backtest else plan(a) if a.plan else ideas(a) if a.ideas else card(a)
    print(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()

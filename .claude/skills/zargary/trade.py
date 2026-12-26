"""Buy, protect, check and sell for the /zargary skill. Shows what it would do; `--go` does it.

Run from the repo's `backend` folder with the backend venv python:

    trade.py buy AMD --account wealthsimple --shares 6 --max 486 --stop-pct 15 [--on 2026-12-29] [--go]
    trade.py buy AMD --account wealthsimple --shares 6 --offer 459 --stop-pct 15 [--days 3 | --until 2027-01-08] [--go]
    trade.py plan [--offers] [--skip GE] [--part 50] [--go]             # every buy of the plan card.py --plan just made
    trade.py cancel AMD --account wealthsimple [--go]                  # take back a buy that is still waiting
    trade.py protect AMD --account wealthsimple --trail 15 [--go]     # trailing stop, resting at the broker
    trade.py status
    trade.py sell AMD --account wealthsimple [--go]

Everything goes through the app: standing orders (delegation, RiskGate) and the position manager. A buy always carries a
stop, so it is protected even if this session closes. `--go` only after the owner said yes to this exact trade.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import card  # noqa: E402

OFFER_SESSIONS = 3                      # the card's odds of a dip are counted over the same three sessions
RESTING = ("SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED")
MANAGED = ("open", "opening", "closing", "attention")


class Api(card.App):
    def post(self, path: str, body: dict):
        req = urllib.request.Request(card.BASE + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise SystemExit(f"The app refused ({e.code}): {e.read().decode()[:300]}") from None


def buy_spec(pid, sym, shares, top, stop_pct, on=None, note="", until=None) -> dict:
    if shares < 1 or top <= 0 or not 0 < stop_pct < 50:
        raise SystemExit("Need at least 1 share, a top price and a stop between 0 and 50 %")
    o = {"portfolioId": pid, "symbol": sym, "side": "BUY", "qty": int(shares), "maxPrice": round(top, 2),
         "trigger": "now", "stopLossPct": stop_pct, "note": note or "zargary skill, owner said yes in chat"}
    if until and not on:
        return {**o, "expiresOn": until}
    return {**o, "startsOn": on, "expiresOn": until or on} if on else o


def offer_until(start: str, days: int, until: str | None, grant_end: str | None) -> str:
    """Last ET day an offer below the price stays open: 3 sessions unless told otherwise, inside the delegation."""
    import datetime as dt
    last = until or card.last_hold_day(start, days or OFFER_SESSIONS)
    dt.date.fromisoformat(last)
    if last < start:
        raise SystemExit(f"The offer would end on {last}, before it starts on {start}")
    if grant_end and last > grant_end:
        raise SystemExit(f"The delegation ends on {grant_end}: choose that day or earlier, or the owner renews it")
    return last


def buy_day(asked: str | None, cal: dict) -> str | None:
    """None = now. With the market closed, a buy without a date would expire unfilled, so it gets the next session."""
    if asked:
        from zargar.marketstructure.market_calendar import is_trading_day
        import datetime as dt
        if not is_trading_day(dt.date.fromisoformat(asked)):
            raise SystemExit(f"{asked} is not a trading day; the next session is {cal.get('date')}")
        return asked
    return None if cal.get("openNow") else cal.get("date")


def plan_specs(saved: dict, books: dict, today: str, offers=False, skip=(), part=100, until=None) -> list[dict]:
    """The saved plan as standing orders. An old plan is refused; `part` shrinks every buy, it never grows one."""
    if saved["buyOn"] < today:
        raise SystemExit(f"This plan was for {saved['buyOn']}. Make a new one: card.py --plan")
    if not 0 < part <= 100:
        raise SystemExit("--part is a percentage up to 100")
    out = []
    for o in saved["orders"]:
        n = int(o["shares"] * part / 100)
        if o["symbol"] in skip or n < 1:
            continue
        out.append(buy_spec(books[o["account"]], o["symbol"], n, o["offer"] if offers else o["max"], o["stopPct"],
                            saved["buyOn"], until=until if offers else None))
    if not out:
        raise SystemExit("Nothing left to buy")
    return out


def rest_specs(sym: str, price: float, stop: float, money: float, free: dict[str, float], on: str, over: float = 1) -> list[dict]:
    """Put `money` in one more stock, over the accounts: `free` is what each still has after the plan's own buys.
    `over` is how far above the last price it may be bought; a stock with big daily swings needs more than 1 %."""
    top, left, out = round(price * (1 + over / 100), 2), int(money / price), []
    for pid in sorted(free, key=free.get):                      # small accounts first: the big one can always take the rest
        n = min(left, int(free[pid] / (top * 1.005)))
        if n * price >= 500:
            out.append(buy_spec(pid, sym, n, top, stop, on))
            left -= n
    if not out:
        raise SystemExit(f"No account has room for {sym} after the plan's own buys")
    return out


def over_limit(cost: float, grant: dict | None) -> str | None:
    if not grant:
        return None
    if cost > grant["maxOrderNotional"]:
        return f"${cost:,.0f} is over the ${grant['maxOrderNotional']:,.0f} limit for one delegated buy"
    room = grant["maxTotalNotional"] - grant["committed"]
    return f"${cost:,.0f} is over the ${room:,.0f} left in the delegation" if cost > room else None


def trail_policy(price: float, trail: float, old_stop: float | None = None) -> dict:
    """Stop `trail` % under the price now, following the highest close up. It never starts below an older stop."""
    stop = round(price * (1 - trail / 100), 2)
    return {"timeframe": "5m", "gap_exit": True, "stop": {"kind": "fixed", "price": max(stop, old_stop or 0)},
            "trailing": {"mode": "pct", "value": trail, "after_r": 0}}


def protection(sym: str, held: float, managed: list[dict], orders: list[dict]) -> dict:
    """Proof, not belief: the app's record AND a live sell stop at the broker for every whole share."""
    stops = [o for o in orders if o["symbol"] == sym and o["side"] == "SELL" and o["orderType"] in ("STP", "STP_LMT")
             and o["status"] in RESTING]
    covered = sum(o["qty"] - (o.get("filledQty") or 0) for o in stops)
    ok = held >= 1 and covered >= int(held) and any(m["symbol"] == sym for m in managed)
    return {"symbol": sym, "held": held, "restingStopShares": covered, "stopPrices": [o.get("stopPrice") for o in stops],
            "appManages": any(m["symbol"] == sym for m in managed), "PROTECTED": ok}


def managed_in(api, pid) -> list[dict]:
    return [m for m in api.get("/api/positions/managed") if m.get("portfolioId") == pid and m.get("status") in MANAGED]


def proof(api, pid, sym) -> dict:
    held = next((p["qty"] for b in api.get("/api/portfolios") if b["id"] == pid for p in b["positions"]
                 if p["symbol"] == sym), 0)
    return protection(sym, held, managed_in(api, pid), api.get(f"/api/orders?portfolio={pid}&limit=100"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=("buy", "plan", "cancel", "protect", "status", "sell"))
    ap.add_argument("symbol", nargs="?")
    ap.add_argument("--account", choices=sorted(card.ACCOUNTS))
    ap.add_argument("--shares", type=int, default=0)
    ap.add_argument("--max", type=float, default=0, help="never pay more than this")
    ap.add_argument("--offer", type=float, default=0, help="wait for this lower price; open for 3 sessions by default")
    ap.add_argument("--days", type=int, default=0, help="sessions an offer stays open (default 3)")
    ap.add_argument("--until", help="ET date an offer stays open to, instead of --days")
    ap.add_argument("--stop-pct", type=float, default=0)
    ap.add_argument("--trail", type=float, default=0)
    ap.add_argument("--on", help="ET date to start and end the buy, for example 2026-12-29")
    ap.add_argument("--offers", action="store_true", help="plan: wait for each stock's lower price")
    ap.add_argument("--skip", default="", help="plan: leave these out, for example GE,V")
    ap.add_argument("--part", type=float, default=100, help="plan: buy this %% of every position")
    ap.add_argument("--rest", help="plan: with --part, put the money of the part left out in this stock, for example ANT")
    ap.add_argument("--over", type=float, default=1, help="plan: %% above the last price the --rest stock may be bought")
    ap.add_argument("--name", help="plan: the bundle's name on the Watch pages")
    ap.add_argument("--go", action="store_true")
    a = ap.parse_args(argv)
    api = Api()
    say = lambda x: print(json.dumps(x, indent=1, default=str))  # noqa: E731
    acc = card.money_view(api)
    if a.action == "status":
        books = {b["id"]: b for b in api.get("/api/portfolios")}
        waiting = api.get("/api/standing?open_only=true")["orders"]
        out = {}
        for k, v in acc.items():
            pos = []
            for x in books[v["portfolioId"]]["positions"]:
                if x["symbol"] in v["holds"]:
                    pos.append({**proof(api, v["portfolioId"], x["symbol"]), "cost": round(x["avgCost"], 2),
                                "price": x.get("last"), "gain": round(x["qty"] * ((x.get("last") or x["avgCost"]) - x["avgCost"]), 2)})
            out[k] = {"usd": v["usd"], "cashConfirmed": v["cashConfirmed"], "positions": pos,
                      "waitingOrders": [f"{o['side']} {o['qty'] or o['budget']:g} {o['symbol']}"
                                        + (f" at {o['maxPrice']} or less" if o["maxPrice"] else "")
                                        + f", open to {o['expiresOn']}: {o['lastError'] or o['status']}"
                                        for o in waiting if o["portfolioId"] == v["portfolioId"]]}
        return say(out)
    if a.action == "plan":
        from datetime import datetime
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        if not card.PLAN_FILE.exists():
            raise SystemExit("No plan yet: card.py --plan")
        saved = json.loads(card.PLAN_FILE.read_text(encoding="utf-8"))
        so = api.get("/api/standing?open_only=true")
        books = {k: v["portfolioId"] for k, v in acc.items()}
        grant = next((d for d in so["delegations"] if d["active"]
                      and {books[o["account"]] for o in saved["orders"]} <= set(d["portfolioIds"])), None)
        if not grant:
            raise SystemExit("No delegation covers these accounts")
        until = offer_until(saved["buyOn"], a.days, a.until, datetime.fromisoformat(grant["endsAt"]).astimezone(et)
                            .date().isoformat()) if a.offers else None
        specs = plan_specs(saved, books, datetime.now(et).date().isoformat(), a.offers,
                           {s.strip().upper() for s in a.skip.split(",")}, a.part, until)
        free = card.spendable(acc, so)["accounts"]
        if a.rest:
            sym = a.rest.upper()
            if a.part >= 100 or sym in {o["symbol"] for o in specs}:
                raise SystemExit("--rest needs --part under 100 and a stock that is not in the plan")
            bars = card.daily(sym)
            q = (api.get("/api/quotes?symbols=" + sym) or {}).get(sym) or {}
            price = q.get("ask") if card.next_session(datetime.now(et)).get("openNow") else None
            px = {o["symbol"]: o["cost"] / o["shares"] for o in saved["orders"]}
            money = sum(o["cost"] for o in saved["orders"]) - sum(o["qty"] * px[o["symbol"]] for o in specs)
            room = {pid: free[k]["freeUsd"] - sum(o["qty"] * o["maxPrice"] for o in specs if o["portfolioId"] == pid)
                    for k, pid in books.items() if pid in grant["portfolioIds"]}
            specs += rest_specs(sym, price or bars[-1]["c"], a.stop_pct or card.stop_pct(card.atr_pct(bars)), money, room,
                                saved["buyOn"], a.over)
        for k, pid in books.items():
            need = sum(o["qty"] * o["maxPrice"] for o in specs if o["portfolioId"] == pid)
            if need > free[k]["freeUsd"]:
                raise SystemExit(f"{k} needs ${need:,.0f} and has ${free[k]['freeUsd']:,.0f} free. Make the plan again.")
        problem = next(filter(None, (over_limit(o["qty"] * o["maxPrice"], grant) for o in specs)), None)
        if problem or sum(o["qty"] * o["maxPrice"] for o in specs) > grant["maxTotalNotional"] - grant["committed"]:
            raise SystemExit(problem or "The plan is over what is left in the delegation")
        name = {v: k for k, v in books.items()}
        show = [f"{name[o['portfolioId']]}: {o['qty']} {o['symbol']} at {o['maxPrice']} or less, stop {o['stopLossPct']:g}%, "
                f"{o['startsOn']} to {o['expiresOn']}" for o in specs]
        if not a.go:
            return say({"wouldBuy": show, "most": round(sum(o["qty"] * o["maxPrice"] for o in specs), 2)})
        p = api.post("/api/standing/plan", {"name": a.name or f"Bundle for {datetime.fromisoformat(saved['buyOn']):%a %b %d}", "orders": specs})
        api.post(f"/api/standing/plan/{p['planId']}/arm", {"confirm": grant["confirm"]})
        time.sleep(3)
        rows = [o for o in api.get("/api/standing")["orders"] if o["planId"] == p["planId"]]
        return say({"armed": sum(o["status"] not in ("draft", "failed", "cancelled") for o in rows), "of": len(specs),
                    "orders": [f"{name[o['portfolioId']]} {o['symbol']} {o['qty']:g}: {o['status']}" for o in rows]})
    if not a.symbol or not a.account:
        ap.error("this needs a symbol and --account")
    sym, box = a.symbol.upper(), acc[a.account]
    pid = box["portfolioId"]
    managed = next((m for m in managed_in(api, pid) if m["symbol"] == sym), None)

    if a.action == "buy":
        from datetime import datetime
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("America/New_York"))
        if bool(a.offer) == bool(a.max) or ((a.days or a.until) and not a.offer) or (a.days and a.until) or a.days < 0:
            ap.error("give --max (buy now) or --offer (wait for a lower price); --days or --until go with --offer")
        a.on = buy_day(a.on, card.next_session(now))
        grant = next((d for d in api.get("/api/standing?open_only=true")["delegations"]
                      if d["active"] and pid in d["portfolioIds"]), None)
        until = None
        if a.offer:
            end = grant and datetime.fromisoformat(grant["endsAt"]).astimezone(ZoneInfo("America/New_York")).date()
            until = offer_until(a.on or now.date().isoformat(), a.days, a.until, end and end.isoformat())
        spec = buy_spec(pid, sym, a.shares, a.offer or a.max, a.stop_pct, a.on, until=until)
        if spec["qty"] * spec["maxPrice"] > box["usd"]:
            raise SystemExit(f"{spec['qty']} x {spec['maxPrice']} is more than the ${box['usd']:.2f} USD in {a.account}")
        problem = over_limit(spec["qty"] * spec["maxPrice"], grant)
        if problem:
            raise SystemExit(problem + ". Fewer shares, or the owner arms it in the app.")
        if not a.go:
            return say({"wouldBuy": spec, "when": a.on or "now", "openUntil": until or a.on or "today",
                        "delegated": bool(grant)})
        plan = api.post("/api/standing/plan", {"name": f"{sym} buy ({a.account})", "orders": [spec]})
        if not grant:
            return say({"drafted": plan["planId"], "next": "No delegation covers this account: the owner arms it on the "
                                                          "Standing orders page."})
        api.post(f"/api/standing/plan/{plan['planId']}/arm", {"confirm": grant["confirm"]})
        for _ in range(1 if a.on or a.offer else 20):
            time.sleep(3)
            o = next(x for x in api.get("/api/standing")["orders"] if x["planId"] == plan["planId"])
            if o["status"] in ("done", "failed", "expired", "cancelled"):
                break
        keep = ("status", "filledQty", "avgFillPrice", "lastError", "startsOn", "expiresOn")
        return say({**{k: o[k] for k in keep}, "protection": proof(api, pid, sym) if o["filledQty"] else "not filled yet"})

    if a.action == "cancel":
        mine = lambda: [o for o in api.get("/api/standing?open_only=true")["orders"]  # noqa: E731
                        if o["portfolioId"] == pid and o["symbol"] == sym and o["side"] == "BUY"]
        rows = mine()
        if not rows:
            raise SystemExit(f"No {sym} buy is waiting in {a.account}")
        if not a.go:
            return say({"wouldCancel": [f"{o['qty'] or o['budget']:g} {sym} at {o['maxPrice']}" for o in rows]})
        for o in rows:
            api.post(f"/api/standing/{o['id']}/cancel", {})
        time.sleep(3)
        return say({"cancelled": len(rows), "stillOpen": len(mine()), "position": proof(api, pid, sym)})

    held = (box["holds"].get(sym) or {}).get("qty", 0)
    if held < 1:
        raise SystemExit(f"No whole {sym} shares in {a.account}")
    if a.action == "protect":
        if not 0 < a.trail < 50:
            ap.error("--trail is needed, for example 15")
        q = (api.get("/api/quotes?symbols=" + sym) or {}).get(sym) or {}
        price = q.get("regPrice") or q.get("last")
        if not price:
            raise SystemExit("No price, nothing changed")
        old = ((managed or {}).get("state") or {}).get("stop") or (managed or {}).get("venueStopAt")
        pol = trail_policy(price, a.trail, old)
        cost = next(p["avgCost"] for b in api.get("/api/portfolios") if b["id"] == pid for p in b["positions"]
                    if p["symbol"] == sym)
        spec = {"portfolioId": pid, "symbol": sym, "direction": "long", "techniqueId": "manual", "entry": cost,
                "risk": round(cost * a.trail / 100, 4), "overnight": "venue_stop", "policy": pol,
                "legs": [{"symbol": sym, "secType": "STK", "qty": int(held), "avgFill": cost, "origin": "adoption"}]}
        if not a.go:
            return say({"wouldUpdate" if managed else "wouldProtect": pol, "shares": int(held)})
        if managed:
            api.post(f"/api/positions/managed/{managed['id']}/policy", pol)
        else:
            api.post("/api/positions/managed/adopt", spec)
        for _ in range(10):
            time.sleep(3)
            p = proof(api, pid, sym)
            if p["PROTECTED"]:
                break
        return say(p if p["PROTECTED"] else {**p, "warning": "NOT PROTECTED: no resting stop found at the broker. Tell the "
                                                            "owner now, and look at the order's rejection reason."})
    # sell
    if not a.go:
        return say({"wouldSell": held, "how": "managed close" if managed else "standing sell at the market's bid"})
    if managed:
        api.post(f"/api/positions/managed/{managed['id']}/close", {})
    else:
        grant = next((d for d in api.get("/api/standing?open_only=true")["delegations"]
                      if d["active"] and pid in d["portfolioIds"]), None)
        plan = api.post("/api/standing/plan", {"name": f"{sym} sell ({a.account})", "orders": [
            {"portfolioId": pid, "symbol": sym, "side": "SELL", "qty": int(held), "trigger": "now",
             "note": "zargary skill, owner said sell in chat"}]})
        if not grant:
            return say({"drafted": plan["planId"], "next": "The owner arms it on the Standing orders page."})
        api.post(f"/api/standing/plan/{plan['planId']}/arm", {"confirm": grant["confirm"]})
    left = held
    for _ in range(20):
        time.sleep(3)
        left = next((p["qty"] for b in api.get("/api/portfolios") if b["id"] == pid for p in b["positions"]
                     if p["symbol"] == sym), 0)
        if left < 1:
            break
    return say({"sold": held - left, "left": left, **({} if left < 1 else {"warning": "NOT SOLD YET: check the orders"})})


if __name__ == "__main__":
    main()

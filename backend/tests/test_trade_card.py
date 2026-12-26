"""The /zargary skill: card maths, order bodies and the proof that a stop really rests. No network."""
import datetime as dt
import importlib.util
from pathlib import Path

SKILL = Path(__file__).resolve().parents[2] / ".claude" / "skills" / "zargary" / "card.py"
spec = importlib.util.spec_from_file_location("trade_card", SKILL)
card = importlib.util.module_from_spec(spec)
spec.loader.exec_module(card)


def bars(closes, wiggle=.01):
    t0 = int(dt.datetime(2026, 1, 5, 14, 30, tzinfo=dt.timezone.utc).timestamp())
    return [{"t": t0 + 86400 * i, "o": c, "h": c * (1 + wiggle), "l": c * (1 - wiggle), "c": c} for i, c in enumerate(closes)]


def test_trailing_stop_follows_closes_only_up_and_a_gap_sells_at_the_open():
    assert card.trail_walk([(1, 1.1, 1, 1.1), (1, 1, .9, .95)], 10) == (1.1 * .9 - 1, 1.1 - 1, True)
    ret, _, stopped = card.trail_walk([(.8, .85, .8, .82)], 10)
    assert stopped and abs(ret + .2) < 1e-9
    ret, peak, stopped = card.trail_walk([(1, 1.02, .99, 1.01)] * 3, 10)
    assert not stopped and ret > 0 and abs(ret - peak) < 1e-9


def test_stop_size_and_share_count_stay_in_bounds():
    assert card.stop_pct(1) == 6 and card.stop_pct(4) == 10 and card.stop_pct(20) == 18
    assert card.shares_for(3000, 481.1) == 6 and card.shares_for(100, 481.1) == 0
    n = card.shares_for(25_000, 97.3)
    assert n * 97.3 * 1.005 <= 25_000


def test_money_words():
    w = card.want_money
    assert w("all", 3000, 10) == 3000 and w("half", 3000, 10) == 1500 and w("25%", 3000, 10) == 750
    assert w("5k", 0, 10) == 5000 and w("$1,200", 0, 10) == 1200
    assert card.shares_for(w("10sh", 0, 33.0), 33.0) == 10


def test_signs_and_simulation_read_a_rising_stock_as_rising():
    up, flat = bars([100 * 1.004 ** i for i in range(140)]), bars([100] * 140)
    assert sum(card.signs(up, flat).values()) == 5 and sum(card.signs(flat, up).values()) <= 1
    odds = card.simulate(card.tc.day_shapes(up), 10, 15, n=200)
    assert odds["endsUp"] == 1 and odds["stopped"] == 0 and odds["bad"] <= odds["typical"] <= odds["good"] <= odds["great"]


def test_the_missing_session_is_added_once():
    b = bars([100, 101])
    meta = {"regularMarketPrice": 105, "regularMarketDayHigh": 106, "regularMarketDayLow": 100, "regularMarketTime": b[-1]["t"] + 86400}
    more = card.with_session(b, meta)
    assert len(more) == 3 and more[-1]["c"] == 105 and card.with_session(more, meta) == more
    assert card.with_session(b, {**meta, "regularMarketTime": b[-1]["t"]}) == b and card.with_session(b, {}) == b


def test_a_young_stock_still_gets_a_card_and_a_same_day_stop_is_tighter():
    s = card.study("NEW", bars([100 + i for i in range(24)]), bars([100] * 140), 15)
    assert s["odds2y"] is None and abs(s["odds60d"]["average"]) < 1 and s["goodSigns"] == "2 of 2" and s["month"] > 0
    assert card.stop_pct(6.2, 1) == 6 and card.stop_pct(6.2, 15) == 16 and card.stop_pct(30, 1) == 10


def test_full_loss_is_counted_apart_from_stops_that_moved_up():
    up_then_down = [(1, 1.3, 1, 1.3), (1, 1, .5, .6)]
    r = card.simulate(up_then_down, 15, 6)
    assert 0 < r["fullLoss"] < r["stopped"] and r["soldInProfit"] > 0 and r["fullLoss"] + r["soldInProfit"] <= 1.01


def test_money_to_spend_leaves_out_what_waiting_buys_need():
    acc = {"webull": {"portfolioId": "w", "usd": 1000.0, "cad": 5.0, "cashConfirmed": True},
           "tfsa": {"portfolioId": "t", "usd": 0.0, "cad": 0.0, "cashConfirmed": True}}
    o = lambda **k: {"portfolioId": "w", "side": "BUY", "status": "armed", "qty": None, "filledQty": 0,  # noqa: E731
                     "maxPrice": None, "budget": None, **k}
    so = {"delegations": [{"active": True, "portfolioIds": ["w"]}],
          "orders": [o(qty=4, filledQty=1, maxPrice=100), o(budget=50), o(qty=9, maxPrice=100, status="draft"),
                     o(qty=9, maxPrice=100, side="SELL")]}
    r = card.spendable(acc, so, 100)
    assert r["totalFreeUsd"] == 650 and r["inWaitingBuys"] == 350
    assert r["accounts"]["webull"]["sharesItBuys"] == 6 and not r["accounts"]["webull"]["needsOwnApproval"]
    assert r["accounts"]["tfsa"]["sharesItBuys"] == 0 and r["accounts"]["tfsa"]["needsOwnApproval"]
    so["orders"].append(o(spendAll=True))
    assert card.spendable(acc, so)["totalFreeUsd"] == 0


def test_edge_needs_a_real_margin():
    f = lambda x: {"average": x}
    assert card.edge(f(2), f(3), .9) == "yes, in both windows" and card.edge(f(1.0), f(1.2), .9) == "none"
    assert card.edge(f(-1.4), f(4.6), .9) == "mixed" and card.edge(f(5), None, .9) == "mixed"


def test_calendar_names_closed_days_and_the_quiet_week():
    c = card.calendar("2026-12-28", "2027-01-19")
    assert c["closed"] == ["Fri 2027-01-01", "Mon 2027-01-18"] and c["closesAt13"] == [] and c["quietYearEnd"]
    assert c["sessionsInBuyWeek"] == c["sessionsLeftInBuyWeek"] == 4
    c = card.calendar("2026-11-25", "2026-11-25")                              # the rest of the buy week counts too
    assert c["closed"] == ["Thu 2026-11-26"] and c["closesAt13"] == ["Fri 2026-11-27"] and not c["quietYearEnd"]
    assert c["sessionsInBuyWeek"] == 4 and c["sessionsLeftInBuyWeek"] == 2


def test_the_rest_of_a_plan_can_go_in_one_stock():
    import pytest
    rows = trade.rest_specs("ANT", 100, 18, 10_000, {"big": 9_000, "small": 1_100, "tiny": 300}, "2026-12-28", over=3)
    assert [(o["portfolioId"], o["qty"]) for o in rows] == [("small", 10), ("big", 86)]       # tiny: under $500, left out
    assert all(o["maxPrice"] == 103 and o["stopLossPct"] == 18 and o["startsOn"] == "2026-12-28" for o in rows)
    assert sum(o["qty"] for o in trade.rest_specs("ANT", 100, 18, 2_000, {"big": 9_000}, "2026-12-28")) == 20
    with pytest.raises(SystemExit):
        trade.rest_specs("ANT", 100, 18, 10_000, {"tiny": 300}, "2026-12-28")


def test_calendar_and_limits():
    import pytest
    assert card.last_hold_day("2026-12-24", 2) == "2026-12-28"                 # Christmas and the weekend do not count
    cal = {"openNow": False, "date": "2026-12-28"}
    assert trade.buy_day(None, cal) == "2026-12-28" and trade.buy_day(None, {"openNow": True}) is None
    assert trade.buy_day("2026-12-29", cal) == "2026-12-29"
    with pytest.raises(SystemExit):
        trade.buy_day("2026-12-25", cal)
    g = {"maxOrderNotional": 25_000, "maxTotalNotional": 30_000, "committed": 10_000}
    assert trade.over_limit(19_000, g) is None and trade.over_limit(21_000, g) and trade.over_limit(26_000, g)


def test_every_listed_stock_has_one_industry():
    names = [x for v in card.GROUPS.values() for x in v.split()]
    assert len(names) == len(set(names)) and "ANT" in names


def test_correlation_spots_the_same_bet():
    import random
    rnd = random.Random(1)
    a, c = [100.0], [100.0]
    for _ in range(80):
        r = rnd.gauss(0, .02)
        a.append(a[-1] * (1 + r)); c.append(c[-1] * (1 + rnd.gauss(0, .02)))
    assert card.correlation(bars(a), bars([x * 2 for x in a])) == 1 and abs(card.correlation(bars(a), bars(c))) < .5


spec2 = importlib.util.spec_from_file_location("trade_tool", SKILL.with_name("trade.py"))
trade = importlib.util.module_from_spec(spec2)
spec2.loader.exec_module(trade)


def test_a_buy_always_has_a_price_cap_and_a_stop():
    import pytest
    o = trade.buy_spec("p", "AMD", 6, 486.004, 15, "2026-12-29")
    assert o["maxPrice"] == 486 and o["stopLossPct"] == 15 and o["startsOn"] == o["expiresOn"] == "2026-12-29"
    for bad in ((0, 486, 15), (6, 0, 15), (6, 486, 0), (6, 486, 60)):
        with pytest.raises(SystemExit):
            trade.buy_spec("p", "AMD", *bad)


def test_an_offer_stays_open_three_sessions_unless_told_otherwise():
    import pytest
    assert trade.offer_until("2026-12-28", 0, None, "2027-01-20") == "2026-12-30"
    assert trade.offer_until("2026-12-31", 0, None, None) == "2027-01-05"      # New Year and the weekend do not count
    assert trade.offer_until("2026-12-28", 5, None, "2027-01-20") == "2027-01-04"
    assert trade.offer_until("2026-12-28", 0, "2027-01-08", "2027-01-20") == "2027-01-08"
    for late in ("2027-01-21", "2026-12-27"):
        with pytest.raises(SystemExit):
            trade.offer_until("2026-12-28", 0, late, "2027-01-20")
    o = trade.buy_spec("p", "ANT", 31, 148.19, 18, "2026-12-28", until="2026-12-30")
    assert (o["startsOn"], o["expiresOn"], o["maxPrice"]) == ("2026-12-28", "2026-12-30", 148.19)
    assert trade.buy_spec("p", "ANT", 31, 148.19, 18, until="2026-12-30")["expiresOn"] == "2026-12-30"


def test_a_longer_wait_never_lowers_the_odds_and_short_history_is_marked():
    p = card.pullback(bars([100 + (i % 7) for i in range(200)]), 4)
    assert p["reachedIn"][3] == p["reached"] <= p["reachedIn"][5] <= p["reachedIn"][10] and p["daysMeasured"] == 200
    assert card.pullback(bars([100] * 8), 4)["reachedIn"][10] is None


def test_stop_comparison_shows_a_tight_stop_is_hit_more_and_sizes_for_the_same_loss():
    b = bars([100 * (1.06 if i % 2 else 1) for i in range(200)], .02)
    r = card.stops("X", b, 15, 18)
    rows = {x["stopPct"]: x for x in r["stops"]}
    assert set(rows) == {5, 8, 10, 15, 18} and r["cardUses"] == 18
    hit = [rows[t]["soldWithin5"][0] for t in (5, 8, 10, 15, 18)]
    assert hit == sorted(hit, reverse=True) and hit[0] > 0 and hit[-1] == 0
    assert rows[10]["sharesPer100AtSameLoss"] == 56 and rows[18]["sharesPer100AtSameLoss"] == 100
    assert r["dips"]["of5pct"] > 0 and rows[5]["odds2y"]
    young = card.stops("X", bars([100, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108], 0), 15, 12)
    assert young["dips"] == {"days": 15, "of5pct": 1, "of10pct": 0}            # measured from the day before
    assert 12 in [x["stopPct"] for x in young["stops"]] and young["stops"][0]["odds2y"] is None


def test_a_plan_is_split_over_accounts_inside_the_cash_and_the_cap():
    stp, px = {"V": 6, "GE": 7, "PANW": 11}, {"V": 447.0, "GE": 360.0, "PANW": 500.0}
    free = {"webull": 25_000.0, "wealthsimple": 3_000.0, "ibkr": 400.0, "tfsa": 0.0}
    o = card.split(stp, px, free, 28_400, 9_000)
    for a, cash in free.items():
        assert sum(x["cost"] for x in o if x["account"] == a) * 1.01 <= cash
    by = {s: sum(x["cost"] for x in o if x["symbol"] == s) for s in stp}
    assert set(by) == set(stp) and max(by.values()) <= 9_000 and all(x["cost"] >= 500 for x in o)
    assert not [x for x in o if x["account"] in ("ibkr", "tfsa")]                       # too little cash for a sensible order
    even = card.split(stp, px, {"webull": 28_400.0}, 28_400)
    loss = [x["cost"] * stp[x["symbol"]] for x in even]
    assert max(loss) / min(loss) < 1.15                                                 # the same loss at every stop


def test_picks_need_strength_in_both_windows_and_different_industries(monkeypatch):
    r = lambda s, edge="mixed", up=.55, avg=2.0, good=5: {  # noqa: E731
        "symbol": s, "edgeOverQQQ": edge, "stopPct": 10, "signs": {i: i < good for i in range(5)},
        "odds60d": {"endsUp": .6, "average": 4.0}, "odds2y": {"endsUp": up, "average": avg}}
    monkeypatch.setattr(card, "correlation", lambda a, b: .9 if {a, b} == {"GE", "XOM"} else 0)
    rows = [r("V"), r("MA", avg=1.9), r("PLTR", up=.41), r("AMZN", "none"), r("LLY", good=2), r("GE", "yes, in both windows"),
            r("XOM"), r("COST")]
    names = {x["symbol"]: x["symbol"] for x in rows}
    got = [x["symbol"] for x in card.strongest(rows, names, 4, lambda s: s == "COST")]
    assert got == ["GE", "V"]
    tech = [r("AVGO"), r("PANW"), r("MSFT"), r("AMZN"), r("GE")]
    got = [x["symbol"] for x in card.strongest(tech, {x["symbol"]: x["symbol"] for x in tech}, 4)]
    assert got == ["AVGO", "PANW", "GE"]                                                # never more than two tech names


def test_the_last_place_goes_to_the_stock_that_moves_least_with_the_rest(monkeypatch):
    r = lambda s, good=5, avg=2.0: {"symbol": s, "edgeOverQQQ": "mixed", "stopPct": 10,  # noqa: E731
                                    "signs": {i: i < good for i in range(5)},
                                    "odds60d": {"endsUp": .6, "average": 4.0}, "odds2y": {"endsUp": .55, "average": avg}}
    with_base = {"KO": -.4, "SO": -.6, "LLY": .1, "MSFT": -.9, "XOM": .5}
    monkeypatch.setattr(card, "basket", lambda names, data: "BASE")
    monkeypatch.setattr(card, "correlation", lambda a, b: with_base.get(a, .9) if b == "BASE" else 0)
    strong = [r("AVGO"), r("PANW"), r("GE"), r("V")]
    d = lambda rows: {x["symbol"]: x["symbol"] for x in rows}  # noqa: E731
    rows = [*strong, r("KO", 1), r("SO", 1, avg=-.1), r("LLY", 2), r("MSFT", 1), r("XOM", 1)]
    got = card.pick(rows, d(rows), 4)
    assert [x["symbol"] for x in got] == ["AVGO", "PANW", "GE", "KO"] and got[-1]["movesWithTheRest"] == -.4
    assert [x["symbol"] for x in card.pick(rows, d(rows), 4, lambda s: s == "KO")][-1] == "LLY"   # KO reports soon
    rows = [*strong, r("XOM", 1)]
    assert [x["symbol"] for x in card.pick(rows, d(rows), 4)][-1] == "V"                # nothing moves differently: no filler
    monkeypatch.undo()
    a = bars([100 + i for i in range(80)])
    assert card.correlation(card.basket(["A", "B"], {"A": a, "B": a}), a) == 1


def test_the_whole_plan_falls_together_when_the_stocks_do():
    up, down = (1, 1.04, 1, 1.04), (1, 1, .96, .96)
    same = card.together({"A": [up, down] * 30, "B": [up, down] * 30}, {"A": 90, "B": 90}, {"A": 1000, "B": 1000}, 10)
    split_ = card.together({"A": [up, down] * 30, "B": [down, up] * 30}, {"A": 90, "B": 90}, {"A": 1000, "B": 1000}, 10)
    assert same["bad"] < split_["bad"] < 0


def test_plan_command_checks_then_arms_every_buy_at_once(monkeypatch, tmp_path, capsys):
    import json
    import pytest
    calls = []

    class Fake:
        def get(self, path):
            if "open_only" in path:
                return {"orders": [], "delegations": [{"active": True, "portfolioIds": ["w", "i"], "confirm": "DELEGATED x",
                        "endsAt": "2099-02-01T21:15:00+00:00", "maxOrderNotional": 9000, "maxTotalNotional": 9000, "committed": 0}]}
            return {"orders": [{"planId": "p1", "portfolioId": o["portfolioId"], "symbol": o["symbol"], "qty": o["qty"],
                                "status": "armed"} for o in calls[0][1]["orders"]]}

        def post(self, path, body):
            calls.append((path, body))
            return {"planId": "p1"}
    f = tmp_path / "plan.json"
    monkeypatch.setattr(card, "PLAN_FILE", f)
    monkeypatch.setattr(trade.card, "PLAN_FILE", f)
    monkeypatch.setattr(trade, "Api", Fake)
    monkeypatch.setattr(trade.time, "sleep", lambda s: None)
    cash = {"w": 5000.0}
    monkeypatch.setattr(trade.card, "money_view", lambda api: {k: {"portfolioId": p, "usd": cash.get(p, 3000.0), "cad": 0,
                        "cashConfirmed": True, "holds": {}} for k, p in (("webull", "w"), ("ibkr", "i"))})
    o = lambda a, s, n, m: {"account": a, "symbol": s, "shares": n, "max": m, "offer": m - 10, "stopPct": 7}  # noqa: E731
    f.write_text(json.dumps({"buyOn": "2098-12-29", "orders": [o("webull", "GE", 10, 360), o("ibkr", "V", 5, 450)]}))
    trade.main(["plan"])
    assert not calls and "10 GE at 360" in capsys.readouterr().out                      # without --go nothing is sent
    trade.main(["plan", "--go"])
    assert [c[0] for c in calls] == ["/api/standing/plan", "/api/standing/plan/p1/arm"] and calls[1][1] == {"confirm": "DELEGATED x"}
    assert [(x["qty"], x["maxPrice"], x["stopLossPct"]) for x in calls[0][1]["orders"]] == [(10, 360, 7), (5, 450, 7)]
    capsys.readouterr()
    trade.main(["plan", "--offers", "--skip", "V", "--part", "50"])
    out = capsys.readouterr().out
    assert "5 GE at 350" in out and " V " not in out
    cash["w"] = 100.0
    with pytest.raises(SystemExit, match="webull needs"):
        trade.main(["plan", "--go"])
    f.write_text(json.dumps({"buyOn": "2020-01-02", "orders": [o("ibkr", "V", 1, 450)]}))
    with pytest.raises(SystemExit, match="new one"):
        trade.main(["plan", "--go"])
    assert len(calls) == 2


def test_the_trailing_stop_never_starts_below_the_old_one():
    assert trade.trail_policy(100, 15)["stop"]["price"] == 85
    assert trade.trail_policy(100, 15, old_stop=92)["stop"]["price"] == 92


def test_protected_needs_a_live_stop_for_every_share_and_the_app_record():
    stop = {"symbol": "AMD", "side": "SELL", "orderType": "STP", "status": "ACCEPTED", "qty": 6, "stopPrice": 409}
    m = [{"symbol": "AMD"}]
    assert trade.protection("AMD", 6, m, [stop])["PROTECTED"]
    for orders, managed in (([], m), ([stop], []), ([{**stop, "status": "REJECTED"}], m), ([{**stop, "qty": 5}], m),
                            ([{**stop, "orderType": "LMT"}], m), ([{**stop, "symbol": "NVDA"}], m)):
        assert not trade.protection("AMD", 6, managed, orders)["PROTECTED"]


async def test_the_policy_rests_a_real_stop_and_moves_it_up(fresh_db):
    """Through the real engine and simulator: adopt, prove the stop, then a higher price lifts it."""
    from zargar.engine import Engine
    from zargar.signals.service import attach_signal_layer
    from .conftest import make_test_config, wait_for
    from .test_tip_geometry_wiring import _quote
    eng = Engine(make_test_config())
    await eng.start()
    await attach_signal_layer(eng)
    try:
        mgr, q = eng.position_manager, await _quote(eng, "ZRGY")
        pid = next(p["id"] for p in eng.positions.portfolios() if p["kind"] == "sim")
        await eng.positions.apply_fill(pid, "ZRGY", "STK", "BUY", 6, float(q.last), 0.0)
        pol = trade.trail_policy(float(q.last), 15)
        pos = await mgr.adopt({"portfolioId": pid, "symbol": "ZRGY", "direction": "long", "techniqueId": "manual",
                               "entry": q.last, "risk": q.last * .15, "overnight": "venue_stop", "policy": pol,
                               "legs": [{"symbol": "ZRGY", "secType": "STK", "qty": 6, "avgFill": q.last, "origin": "adoption"}]})

        async def proof():
            r = trade.protection("ZRGY", 6, [m for m in mgr.positions() if m["status"] == "open"],
                                 await eng.orders.list_orders(pid))
            return r if r["PROTECTED"] else None
        first = await wait_for(proof, timeout=10)
        await mgr.set_policy(pos["id"], trade.trail_policy(float(q.last) * 1.1, 15, first["stopPrices"][0]))

        async def higher():
            r = await proof()
            return r if r and r["stopPrices"] and min(r["stopPrices"]) > first["stopPrices"][0] else None
        assert (await wait_for(higher, timeout=10))["restingStopShares"] == 6
    finally:
        await eng.stop()


def test_the_skill_text_has_no_amount_the_loader_would_replace():
    import re
    assert not re.findall(r"\$\d(?!\d)", SKILL.with_name("SKILL.md").read_text(encoding="utf-8"))

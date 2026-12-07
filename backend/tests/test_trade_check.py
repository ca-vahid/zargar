"""2026-12-06: the trade check - odds of a swing buy before it goes in, information only, never a gate."""
import datetime as dt
import random
from types import SimpleNamespace

import httpx
import pytest

from zargar.research import trade_check as tc

from .test_standing_orders import ET, _sim_pid, rig  # noqa: F401 (fixture)


def bars(n=400, vol=0.02, seed=3, start=100.0):
    rnd = random.Random(seed)
    out, px = [], start
    t0 = int(dt.datetime(2025, 1, 2, tzinfo=dt.timezone.utc).timestamp() * 1000)
    for i in range(n):
        o = px * (1 + rnd.gauss(0, vol / 3))
        c = o * (1 + rnd.gauss(0, vol))
        h, l = max(o, c) * (1 + abs(rnd.gauss(0, vol / 2))), min(o, c) * (1 - abs(rnd.gauss(0, vol / 2)))
        out.append(SimpleNamespace(ts=t0 + i * 86_400_000, open=o, high=h, low=l, close=c))
        px = c
    return out


def test_walk_counts_gaps_and_intraday_touches():
    assert tc.walk(100, 90, None, [(0.85, 0.9, 0.84, 0.88)])[0] == "stop"           # gapped through: sold at the open
    assert tc.walk(100, 90, 110, [(1.0, 1.12, 0.89, 1.0)]) == ("stop", 90)          # both in one day -> stop first
    assert tc.walk(100, 90, 110, [(1.0, 1.12, 0.95, 1.1)]) == ("target", 110)
    assert tc.walk(100, 90, None, [(1.0, 1.02, 0.99, 1.01)])[0] == "open"


def test_wider_stops_are_hit_less_and_wilder_stocks_more():
    calm, wild = bars(vol=0.01), bars(vol=0.05)
    a = tc.assemble("CALM", calm, stop_pct=5, days=10, replays=2000)
    b = tc.assemble("CALM", calm, stop_pct=15, days=10, replays=2000)
    w = tc.assemble("WILD", wild, stop_pct=15, days=10, replays=2000)
    assert a["monteCarlo"]["stopFirst"] > b["monteCarlo"]["stopFirst"]
    assert w["monteCarlo"]["stopFirst"] > b["monteCarlo"]["stopFirst"]
    assert w["monteCarloRecent"] and w["history"]["entries"] > 100
    assert "stop hit within 10d" in tc.summarize(w)


def test_recent_regime_is_measured_apart_from_the_long_history():
    b = bars(vol=0.01) + bars(n=60, vol=0.08, seed=9, start=bars(vol=0.01)[-1].close)
    for i, x in enumerate(b):
        x.ts = i * 86_400_000
    chk = tc.assemble("SHIFT", b, stop_pct=15, days=10, replays=2000)
    assert chk["monteCarloRecent"]["stopFirst"] > chk["monteCarlo"]["stopFirst"] + 0.1


def test_short_history_is_refused_and_news_is_tagged():
    assert "too short" in tc.assemble("NEW", bars(n=50), stop_pct=10)["error"]
    rss = ('<rss><channel><item><title>Fed rate decision looms as futures slip</title>'
           '<pubDate>Mon, 07 Dec 2026 01:00:00 +0000</pubDate><link>x</link></item>'
           '<item><title>Old story</title><pubDate>Mon, 01 Dec 2026 01:00:00 +0000</pubDate></item></channel></rss>')
    items = tc.parse_rss(rss, hours=72, now=dt.datetime(2026, 12, 7, 3, 0, tzinfo=dt.timezone.utc))
    assert len(items) == 1 and "macro" in items[0]["tags"]


async def test_api_and_the_armed_buy_get_a_check_that_never_blocks(rig, monkeypatch):  # noqa: F811
    eng, svc = rig

    async def fake_fetch(sym, tf, s, e):
        return bars()

    async def no_news(sym, hours=72.0):
        return []
    monkeypatch.setattr("zargar.marketstructure.history.fetch_window", fake_fetch)
    monkeypatch.setattr(tc, "fetch_news", no_news)
    from zargar.api.app import create_app
    from .conftest import make_test_config
    app = create_app(make_test_config(), eng)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/trade-check/xyz?stopPct=15&days=10&band=3")
        assert r.status_code == 200, r.text
        assert r.json()["symbol"] == "XYZ" and r.json()["monteCarlo"]["paths"] == 10000
        assert (await c.get("/api/trade-check/XYZ?stopPct=0")).status_code == 400

    from zargar.execution.standing import confirm_phrase
    d = await svc.create({"portfolioId": _sim_pid(eng), "symbol": "XYZ", "side": "BUY", "qty": 1,
                          "stopLossPct": 15, "expiresOn": "2099-01-01"})
    armed = await svc.arm(d["id"], confirm_phrase(d["id"]))
    assert armed["status"] == "armed"                                # the check never delays the arm
    import asyncio
    for t in list(getattr(svc, "_checks", ())):
        await asyncio.wait_for(t, timeout=20)
    row = await svc.get(d["id"])
    assert row["status"] == "armed" and row["tradeCheck"]["summary"] and row["tradeCheck"]["stopPct"] == 15

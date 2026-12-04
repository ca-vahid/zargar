"""2026-12-03: POST /api/positions/managed/adopt puts shares a book ALREADY holds under managed exits (the user's
"set B" - a 12% trailing stop on ANT). Never more than held, shares only, one exit authority per symbol."""
import httpx

from zargar.api.app import create_app
from zargar.engine import Engine
from zargar.signals.service import attach_signal_layer

from .conftest import make_test_config
from .test_position_venue_stop_resize import _quote


async def test_adopt_a_held_position_with_a_trailing_stop(fresh_db):
    cfg = make_test_config()
    eng = Engine(cfg)
    await eng.start()
    await attach_signal_layer(eng)
    try:
        q = await _quote(eng, "HELD")
        pid = next(p["id"] for p in eng.positions.portfolios() if p["kind"] == "sim")
        await eng.positions.apply_fill(pid, "HELD", "STK", "BUY", 20.0, float(q.last), 0.0)
        floor = round(q.last * 0.88, 2)
        spec = {"portfolioId": pid, "symbol": "held", "direction": "long", "entry": q.last, "risk": 1.0,
                "legs": [{"symbol": "HELD", "secType": "STK", "qty": 20, "avgFill": q.last}],
                "overnight": "venue_stop",
                "policy": {"timeframe": "5m", "stop": {"kind": "fixed", "price": floor},
                           "trailing": {"mode": "pct", "value": 12, "after_r": 0}, "gap_exit": True}}
        app = create_app(cfg, eng)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            too_many = {**spec, "legs": [{**spec["legs"][0], "qty": 21}]}
            r = await c.post("/api/positions/managed/adopt", json=too_many)
            assert r.status_code == 400 and "holds 20" in r.text
            r = await c.post("/api/positions/managed/adopt", json=spec)
            assert r.status_code == 200, r.text
            d = r.json()
            assert d["symbol"] == "HELD" and d["status"] == "open"
            p = eng.position_manager.get(d["id"])
            assert p.venue_stop_order_id                       # the stop rests at the venue
            r = await c.post("/api/positions/managed/adopt", json=spec)
            assert r.status_code == 400 and "already managed" in r.text
            opt = {**spec, "legs": [{**spec["legs"][0], "secType": "OPT"}]}
            assert (await c.post("/api/positions/managed/adopt", json=opt)).status_code == 400
    finally:
        await eng.stop()

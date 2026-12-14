"""2026-12-06: trigger=conditions - the user's buy rules ("in +-1% buy; up too much wait; down and falling wait; down
then up 2% off the low buy"), Monday only between 09:45 and 15:30 ET, else the order expires unbought."""
import datetime as dt
from types import SimpleNamespace

import pytest

from zargar.execution.standing import confirm_phrase, conditions_met, normalize_conditions

from .test_standing_orders import ET, _quote, _sim_pid, rig  # noqa: F401 (fixture)

NOW = dt.datetime(2026, 12, 7, 10, 0, tzinfo=ET)
C = normalize_conditions({"bandPct": 3, "maxUpPct": 3, "reboundPct": 6})


def q(last, prev=100.0, low=None):
    return SimpleNamespace(last=last, bid=last - 0.01, ask=last + 0.01, prev_close=prev, day_low=low or last)


@pytest.mark.parametrize("last,low,fires", [
    (101.0, None, True),     # +1%: inside the band -> buy
    (97.5, None, True),      # -2.5%: inside the band
    (104.0, None, False),    # +4%: too far up -> wait
    (95.0, 95.0, False),     # -5% at the low: down and falling -> wait
    (95.0, 90.0, False),     # -5%, 5.6% off the low: not enough rebound
    (96.0, 90.0, True),      # -4%, 6.7% off the low: rebound -> buy
])
def test_the_rules(last, low, fires):
    ok, why = conditions_met(C, q(last, low=low), NOW)
    assert ok is fires, why


def test_bad_specs_are_refused():
    for bad in ({"bandPct": 0}, {"bandPct": 3, "maxUpPct": 2}, {"notBefore": "09:00"}, {"notBefore": "15:00", "until": "14:00"}):
        with pytest.raises(ValueError):
            normalize_conditions(bad)


async def test_a_conditions_buy_waits_then_fires_and_expires_after_the_window(rig, monkeypatch):  # noqa: F811
    # The scenario uses a historical session. Arm and tick against the same date.
    monkeypatch.setattr("zargar.execution.standing.today_et", lambda now=None: NOW.date().isoformat())
    eng, svc = rig
    await _quote(eng, "CND")
    move = {"pct": 0.0}
    real_get = eng.quotes.get

    def get(sym):
        qt = real_get(sym)
        if sym == "CND" and qt is not None:
            qt.prev_close = qt.last / (1 + move["pct"] / 100.0)   # the scenario's move vs the previous close
            qt.day_low = min(qt.last, qt.day_low or qt.last)
        return qt
    monkeypatch.setattr(eng.quotes, "get", get)
    pid = _sim_pid(eng)
    d = await svc.create({"portfolioId": pid, "symbol": "CND", "side": "BUY", "qty": 1, "slippagePct": 2,
                          "trigger": "conditions", "expiresOn": "2026-12-07",
                          "conditions": {"bandPct": 3, "maxUpPct": 3, "reboundPct": 6}})
    assert d["conditions"]["bandPct"] == 3
    await svc.arm(d["id"], confirm_phrase(d["id"]))
    await svc.tick(now=dt.datetime(2026, 12, 7, 9, 40, tzinfo=ET))
    assert "waiting for 09:45" in (await svc.get(d["id"]))["lastError"]
    # too far up: the live quote is 5% over the previous close
    move["pct"] = 5.0
    await svc.tick(now=NOW)
    r = await svc.get(d["id"])
    assert r["status"] == "armed" and "waiting" in r["lastError"], r
    # back inside the band -> it buys
    move["pct"] = 1.0
    await svc.tick(now=NOW)
    r = await svc.get(d["id"])
    assert r["status"] in ("placing", "working", "done"), r
    # a second order that never meets its rules expires at the end of the window
    e = await svc.create({"portfolioId": pid, "symbol": "CND", "side": "BUY", "qty": 1,
                          "trigger": "conditions", "expiresOn": "2026-12-07",
                          "conditions": {"bandPct": 1, "maxUpPct": 1, "reboundPct": 2}})
    await svc.arm(e["id"], confirm_phrase(e["id"]))
    await svc.tick(now=dt.datetime(2026, 12, 7, 15, 31, tzinfo=ET))
    r = await svc.get(e["id"])
    assert r["status"] == "expired" and "window over" in (r["lastError"] or r.get("note") or ""), r

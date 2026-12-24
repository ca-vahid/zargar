"""Exercise the engine's real order manager and simulator without a wall-clock market."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from zargar.brokers.base import ExecReport
from zargar.domain import Quote, new_id
from zargar.execution import exit_rules as rules
from zargar.execution.exit_plans import Conflict, ExitPlans
from zargar.models import Order

from .test_standing_orders import OPEN_NOW, _sim_pid, rig  # noqa: F401


@pytest.fixture
async def desk(rig, monkeypatch):  # noqa: F811
    eng, standing = rig
    pid = _sim_pid(eng)
    svc = standing.exit_plans
    await eng.positions.apply_fill(pid, "ANT", "STK", "BUY", 100, 145, 0)
    d = NS(eng=eng, pid=pid, svc=svc, now=OPEN_NOW, standing=standing)
    svc.clock = lambda: d.now
    monkeypatch.setattr(eng, "ensure_symbol", AsyncMock())
    monkeypatch.setattr(eng.orders, "_ensure_symbol", AsyncMock())
    monkeypatch.setattr(eng.sim_executor, "clock", lambda: int(d.now.timestamp() * 1000))
    monkeypatch.setattr(eng.sim_executor, "_latency_ms", 0)

    def quote(bid=150, advance=0, halt=False):
        d.now += dt.timedelta(seconds=advance)
        q = Quote("ANT", bid=bid, ask=bid + 0.01, last=bid, ts=int(d.now.timestamp() * 1000), halted=halt)
        eng.quotes._quotes["ANT"] = q
        return q

    d.quote = quote
    quote()
    d.spec = {
        "portfolioId": pid,
        "symbol": "ANT",
        "qty": 100,
        "targets": [{"price": 154, "qty": "half"}, {"price": 160}],
        "protection": {"kind": "floor", "price": 148},
        "timedExit": {"minutesBeforeClose": 4},
        "ends": "today",
    }

    async def create(**kw):
        d.spec.update(kw)
        d.plan = await d.svc.create(d.spec, "key")
        d.key = d.plan["id"]

    d.create = create

    async def tick(bid=None, advance=0, fill=False):
        if bid is not None:
            quote(bid, advance)
        await d.svc.tick(d.key)
        if fill:
            await eng.sim_executor.on_quote(eng.quotes.get("ANT"))
            await d.svc.tick(d.key)
        return await d.svc.get(d.key)

    d.tick = tick

    async def orders():
        async with eng.sf() as s:
            return list(
                await s.scalars(select(Order).where(Order.symbol == "ANT").order_by(Order.created_at))
            )

    d.orders = orders
    return d


async def test_targets_then_finish_and_duplicate_start(desk):
    d = desk
    p = await d.svc.preview(d.spec)
    assert p["profitAtTargets"] == 1200 and p["profitAtFloor"] == 300
    assert not await d.orders()
    await d.create()
    assert (await d.svc.create(d.spec, "key"))["id"] == d.key
    assert (await d.tick(155, 1, True))["remaining"] == 50
    assert (await d.tick(161, 1, True))["status"] == "finished"
    first, second = await d.orders()
    assert first.limit_price >= 154 and second.limit_price >= 160
    assert first.filled_qty == second.filled_qty == 50
    assert d.svc.held(d.pid, "ANT") == 0


async def test_two_distinct_quotes_and_only_remaining(desk):
    d = desk
    await d.create()
    await d.tick(155, 1, True)
    await d.tick(147, 1)
    await d.tick()
    await d.tick(147, 0.5)
    assert len(await d.orders()) == 1
    await d.tick(150, 1)
    await d.tick(146, 1)
    assert len(await d.orders()) == 1
    assert (await d.tick(145, 1, True))["status"] == "finished"
    assert [o.qty for o in await d.orders()] == [50, 50]


async def test_floor_before_timed_before_target_and_lower_bound(desk):
    d = desk
    d.now = OPEN_NOW.replace(hour=15, minute=55, second=59)
    await d.create(protection={"kind": "floor", "price": 158, "limit": 156})
    await d.tick(155)
    assert not await d.orders()
    await d.tick(155, 1)
    (o,) = await d.orders()
    assert "exit-leg:floor" in o.tags and o.qty == 100 and o.limit_price >= 156
    await d.tick(146, 6)
    await d.tick()
    await d.tick(143, 1)
    assert (await d.orders())[-1].limit_price >= 156


@pytest.mark.parametrize("timed", [True, False])
async def test_reprice_only_after_cancel_and_restart(desk, timed):
    d = desk
    await d.create()
    if timed:
        d.now = OPEN_NOW.replace(hour=15, minute=56)
        await d.tick(161)
    else:
        await d.tick(147, 1)
        await d.tick(147, 1)
    d.svc = ExitPlans(d.standing)
    d.svc.clock = lambda: d.now
    await d.tick(145, 3)
    assert len(await d.orders()) == 1
    for bid in [144, 143]:
        await d.tick(bid, 6)
        await d.tick()
        await d.tick(bid, 1)
    rows = await d.orders()
    assert [o.status for o in rows] == ["CANCELLED", "CANCELLED", "ACCEPTED"]
    assert rows[2].limit_price < rows[1].limit_price < rows[0].limit_price
    assert rows[2].qty == 100
    assert ("exit-leg:timed" if timed else "exit-leg:floor") in rows[0].tags


async def test_partial_during_cancel_is_counted_before_replacement(desk, monkeypatch):
    d = desk
    await d.create()
    await d.tick(155)
    assert len(await d.orders()) == 1
    original = d.eng.sim_executor.cancel

    async def late(oid):
        await d.eng.orders.on_report(
            ExecReport(
                kind="fill",
                order_id=oid,
                exec_id=new_id(),
                fill_qty=18,
                fill_price=154.5,
                ts=int(d.now.timestamp() * 1000),
            )
        )
        return await original(oid)

    monkeypatch.setattr(d.eng.sim_executor, "cancel", late)
    await d.tick(146, 1)
    await d.tick(146, 1)
    d.svc = ExitPlans(d.standing)
    d.svc.clock = lambda: d.now
    assert (await d.tick())["remaining"] == 82
    await d.tick(146, 1, True)
    a, b = await d.orders()
    assert a.filled_qty == 18 and b.filled_qty == 82 and d.svc.held(d.pid, "ANT") == 0


async def test_edit_pause_resume_undo_and_double_tap(desk):
    d = desk
    await d.create()
    v = await d.tick(155)
    updated = await d.svc.change(
        d.key, "edit", {"version": v["version"], "protection": {"kind": "floor", "price": 149}}
    )
    assert updated["working"]
    with pytest.raises(Conflict):
        await d.svc.change(d.key, "edit", {"version": v["version"]})
    await d.svc.change(d.key, "pause", {})
    await d.tick()
    assert (await d.tick())["status"] == "paused"
    await d.svc.change(d.key, "resume", {})
    await d.svc.change(d.key, "stop", {})
    assert (await d.svc.change(d.key, "undo", {}))["status"] == "active"
    await asyncio.gather(*(d.svc.change(d.key, "sell-now", {"qty": "25%"}, "same") for _ in range(2)))
    assert (await d.tick(150, 1, True))["remaining"] == 75
    assert len(await d.orders()) == 2


async def test_reduction_external_and_no_auto_growth(desk):
    d = desk
    await d.create()
    await d.eng.positions.apply_fill(d.pid, "ANT", "STK", "SELL", 20, 150, 0)
    assert (await d.tick())["remaining"] == 80
    await d.eng.positions.apply_fill(d.pid, "ANT", "STK", "BUY", 15, 145, 0)
    v = await d.tick()
    assert v["remaining"] == 80 and v["extra"] == 15


async def test_stale_one_sided_and_halt(desk):
    d = desk
    await d.create()
    d.quote(161)
    d.now += dt.timedelta(hours=1)
    await d.tick()
    d.quote(161).ask = 0
    await d.tick()
    d.quote(161, halt=True)
    assert (await d.tick())["status"] == "needs_attention"
    assert not await d.orders()


async def test_disconnect_alert_and_recovery(desk, monkeypatch):
    d = desk
    await d.create()
    notify = AsyncMock()
    monkeypatch.setattr(d.standing, "_push", notify)
    monkeypatch.setattr(d.svc, "_ready", lambda *args: "Broker disconnected")
    await d.tick(160)
    await d.tick(160, 61)
    await d.tick(160, 3)
    assert not await d.orders()
    monkeypatch.setattr(d.svc, "_ready", lambda *args: None)
    await d.tick(150, 1)
    await d.svc.get(d.key)
    assert notify.await_count == 2


async def test_unknown_attempt_never_resends(desk, monkeypatch):
    d = desk
    await d.create()
    monkeypatch.setattr(d.eng.orders, "place", AsyncMock(side_effect=TimeoutError))
    assert (await d.tick(155))["status"] == "needs_attention"
    await d.tick(156, 10)
    d.eng.orders.place.assert_awaited_once()


async def test_edited_target_cannot_resurrect(desk):
    d = desk
    await d.create()
    await d.svc.change(d.key, "edit", {"version": 1, "targets": [{"price": 165}]})
    await d.tick(155)
    assert not await d.orders()
    assert (await d.tick(166, 1, True))["sold"] == 100


async def test_restart_after_intent_before_order(desk, monkeypatch):
    d = desk
    await d.create()
    with monkeypatch.context() as m:
        m.setattr(d.eng.orders, "place", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await d.tick(155)
    d.svc = ExitPlans(d.standing)
    d.svc.clock = lambda: d.now
    await d.tick()
    assert not await d.orders()
    assert (await d.tick(156, 1, True))["remaining"] == 50
    assert len(await d.orders()) == 1


async def test_reconnect_requires_new_quote(desk, monkeypatch):
    d = desk
    await d.create()
    with monkeypatch.context() as m:
        m.setattr(d.svc, "_ready", lambda *args: "Broker disconnected")
        await d.tick(156)
    await d.tick()
    await d.tick()
    assert not await d.orders()
    assert (await d.tick(156, 1, True))["sold"] == 50


async def test_manual_sale_then_edit_and_add(desk):
    d = desk
    await d.create()
    await d.svc.change(d.key, "sell-now", {"qty": "25%"}, "sale")
    v = await d.tick(150, 1, True)
    assert sum(t["qty"] - t["filledQty"] for t in v["targets"]) <= 75
    await d.svc.change(
        d.key, "edit", {"version": v["version"], "protection": {"kind": "floor", "price": 149}}
    )
    assert (await d.tick(161, 1, True))["remaining"] == 25


async def test_trailing_and_gap(desk):
    d = desk
    await d.create(
        targets=[],
        timedExit=None,
        protection={"kind": "trailing", "value": 5, "unit": "percent"},
        ends="until_stopped",
    )
    assert (await d.tick(160))["floor"] == 152
    d.now = OPEN_NOW.replace(day=11, hour=9, minute=30)
    # The first opening quote is already actionable on a gap. A further
    # drop below its limit must wait for a confirmed cancel and reprice.
    assert (await d.tick(140))["working"]
    assert (await d.tick(138, 1, True))["status"] == "selling"
    await d.tick(138, 6)
    await d.tick()
    assert (await d.tick(138, 1, True))["status"] == "finished"
    assert [o.status for o in await d.orders()] == ["CANCELLED", "FILLED"]


async def test_early_close_real_sim_and_price(desk):
    d = desk
    d.now = OPEN_NOW.replace(year=2026, month=11, day=27, hour=12, minute=55, second=59)
    await d.create()
    assert d.plan["effectiveTime"] == "12:56"
    assert not (await d.tick(150))["working"]
    assert (await d.tick(150, 1, True))["status"] == "finished"
    (order,) = await d.orders()
    assert "exit-leg:timed" in order.tags and order.qty == 100


async def test_undo_stopped_requires_sole_authority(desk):
    from zargar.execution.standing import confirm_phrase

    d = desk
    await d.create()
    await d.svc.change(d.key, "stop", {})
    old = await d.standing.create(
        {"portfolioId": d.pid, "symbol": "ANT", "side": "SELL", "qty": 40, "minPrice": 159}
    )
    await d.standing.arm(old["id"], confirm_phrase(old["id"]))
    with pytest.raises(Conflict):
        await d.svc.change(d.key, "undo", {})
    assert not await d.orders()


async def test_restart_with_cancel_already_sent(desk):
    d = desk
    await d.create()
    await d.tick(155)
    await d.svc.change(d.key, "stop", {})
    await d.tick()
    d.svc = ExitPlans(d.standing)
    d.svc.clock = lambda: d.now
    assert (await d.tick(162, 2))["status"] == "stopped"
    assert not await d.svc.listing()
    assert [o.status for o in await d.orders()] == ["CANCELLED"]


async def test_exit_owns_stock_until_released(desk):
    d = desk
    await d.create()
    d.eng.standing_orders = d.standing
    from zargar.execution.positions import PositionManager

    mgr = PositionManager(d.eng)
    with pytest.raises(ValueError, match="Exit Plan"):
        await mgr._claim_exits(NS(portfolio_id=d.pid), {"legs": [{"symbol": "ANT"}]})


async def test_runner_works_without_browser(desk, monkeypatch):
    d = desk
    monkeypatch.delenv("ZARGAR_EXIT_HEARTBEAT_URL", raising=False)
    await d.create()
    # Observe the two specified latency budgets directly. Polling Postgres
    # here competed with the runner and measured a separate reader's latency.
    loop = asyncio.get_running_loop()
    decision = loop.create_future()
    submitted = loop.create_future()
    send = d.svc._send
    submit = d.eng.sim_executor.submit

    async def observe_decision(*args):
        decision.set_result(loop.time())
        return await send(*args)

    async def observe_submit(order):
        submitted.set_result(loop.time())
        return await submit(order)

    monkeypatch.setattr(d.svc, "_send", observe_decision)
    monkeypatch.setattr(d.eng.sim_executor, "submit", observe_submit)
    await d.svc.start()
    try:
        start = loop.time()
        d.quote(155, 1)
        chosen = await asyncio.wait_for(decision, 3)
        sent = await asyncio.wait_for(submitted, 3)
        assert chosen - start <= 1
        assert sent - chosen <= 1
        await d.svc.running[d.key]
        (order,) = await d.orders()
        assert order.status == "ACCEPTED"
    finally:
        await d.svc.stop()


async def test_high_water_at_creation_and_paused_sell(desk):
    d = desk
    await d.create(protection={"kind": "trailing", "value": 2, "unit": "dollars"})
    assert d.plan["highWater"] == 150
    await d.svc.change(d.key, "pause", {})
    await d.svc.change(d.key, "sell-now", {"qty": 10}, "manual")
    v = await d.tick(160, 1, True)
    assert v["remaining"] == 90 and v["status"] == "paused"
    await d.tick(161, 1)
    assert len(await d.orders()) == 1


async def test_timeout_cannot_reuse_old_bid(desk):
    d = desk
    await d.create()
    q = d.quote(156)
    q.quote_ts = q.ts - 60_000
    q.last_ts = q.ts
    await d.tick()
    assert not await d.orders()


async def test_broker_disconnect_alert_throttle_and_preopen(desk, monkeypatch):
    d = desk
    d.now = OPEN_NOW.replace(hour=9, minute=15)
    await d.create()
    notify = AsyncMock()
    monkeypatch.setattr(d.standing, "_push", notify)
    with monkeypatch.context() as m:
        m.setattr(d.svc, "_ready", lambda *args: "Disconnected")
        await d.tick(150)
        await d.tick(150, 899)
        assert notify.await_count == 1
        await d.tick(150, 1)
        assert notify.await_count == 2
    await d.tick(150, 1)
    await d.tick(150, 1)
    assert notify.await_count == 3


async def test_takeover_releases_simulated_stop_before_plan(rig, monkeypatch):  # noqa: F811
    from .test_position_venue_stop_resize import _adopt

    eng, standing = rig
    svc = standing.exit_plans
    svc.clock = lambda: OPEN_NOW
    adopted = await _adopt(eng, "AUTH", qty=10, stop=1)
    old = eng.position_manager.get(adopted["id"])
    stop_id = old.venue_stop_order_id
    assert stop_id
    spec = {"portfolioId": old.portfolio_id, "symbol": "AUTH", "protection": {"kind": "floor", "price": 1.5}}
    assert (await svc.preview(spec))["managedBy"] == ["tip"]
    with pytest.raises(Conflict):
        await svc.create(spec, "unauthorized")
    assert await eng.orders.sell_available(old.portfolio_id, "AUTH") == 0
    # The plan clock is a fixed trading day. Do not surrender a resting
    # stop when the simulated feed is reporting a different day.
    with pytest.raises(Conflict, match="fresh bid"):
        await svc.create({**spec, "takeOver": True}, "without-prices")
    original = eng.quotes.get
    q = Quote("AUTH", bid=150, ask=150.01, last=150, ts=int(OPEN_NOW.timestamp() * 1000))
    monkeypatch.setattr(eng.quotes, "get", lambda symbol: q if symbol == "AUTH" else original(symbol))
    result = await svc.create({**spec, "takeOver": True}, "authorized")
    assert result["status"] == "active"
    async with eng.sf() as s:
        assert (await s.get(Order, stop_id)).status == "CANCELLED"
    assert await eng.orders.sell_available(old.portfolio_id, "AUTH") == 10


async def test_undo_does_not_reinstate_shares_sold_during_edit(desk):
    d = desk
    await d.create()
    await d.svc.change(d.key, "edit", {"version": 1, "targets": [{"price": 151, "qty": 20}, {"price": 170}]})
    assert (await d.tick(152, 1, True))["remaining"] == 80
    v = await d.svc.change(d.key, "undo", {})
    assert v["remaining"] == 80
    assert [(t["price"], t["qty"]) for t in v["targets"] if t["status"] == "pending"] == [
        (154, 30),
        (160, 50),
    ]
    assert (await d.tick(161, 1, True))["remaining"] == 50


async def test_shares_added_on_request_and_removed_on_undo(desk):
    d = desk
    await d.create()
    await d.eng.positions.apply_fill(d.pid, "ANT", "STK", "BUY", 20, 145, 0)
    v = await d.tick()
    assert v["extra"] == 20
    more = await d.svc.change(d.key, "edit", {"version": v["version"], "addShares": 20})
    assert more["remaining"] == 120 and more["extra"] == 0
    prior = await d.svc.change(d.key, "undo", {})
    assert prior["remaining"] == 100 and prior["extra"] == 20


async def test_no_extended_hours_or_unverified_stop(desk):
    d = desk
    for option in ("afterHours", "backupStop"):
        with pytest.raises(ValueError):
            await d.svc.preview({**d.spec, option: True})
    d.now = OPEN_NOW.replace(hour=17)
    await d.create(ends="until_stopped")
    await d.tick(165)
    with pytest.raises(Conflict):
        await d.svc.change(d.key, "sell-now", {"qty": 50}, "after")
    assert not await d.orders()


async def test_stop_after_interrupted_submit_without_order_row(desk, monkeypatch):
    d = desk
    await d.create()
    with monkeypatch.context() as m:
        m.setattr(d.eng.orders, "place", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await d.tick(155)
    d.svc = ExitPlans(d.standing)
    d.svc.clock = lambda: d.now
    with monkeypatch.context() as m:
        m.setattr(d.svc, "_ready", lambda *args: "Disconnected")
        assert (await d.tick())["coverage"] == "Not protected"
    await d.svc.change(d.key, "stop", {})
    assert (await d.tick(156, 1))["status"] == "stopped"
    assert not await d.svc.listing()
    assert not await d.orders()


def test_time_and_percent():
    assert rules.clock({"minutesBeforeClose": 4}, dt.date(2026, 11, 27)) == "12:56"
    assert rules.clock({"minutesBeforeClose": 4}, dt.date(2026, 11, 30)) == "15:56"
    assert rules.price("+2%", 150) == 153 and rules.price("-5%", 150) == 142.5
    assert rules.shares("all", 100, 20) == 20

"""Incident regressions for price, order and account recovery on held stock."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

from zargar.brokers.base import ExecReport
from zargar.brokers.snaptrade import SnapTradeSync
from zargar.domain import new_id
from zargar.models import Execution, Order, StandingOrder

from .test_exit_engine import desk  # noqa: F401
from .test_standing_orders import _delegate, rig  # noqa: F401


async def test_refresh_after_short_outage_requires_proof_and_fresh_prices(desk, monkeypatch):  # noqa: F811
    d = desk
    await d.create(timedExit=None)
    broker = NS(connected=False)
    account = {"portfolioId": d.pid, "syncedAt": d.now.isoformat(), "stale": False}
    sync = NS(
        request_refresh=Mock(), payload=lambda: {"providers": [{"type": "trade", "accounts": [account]}]}
    )

    class Books:
        def portfolio(self, _):
            return {"kind": "live", "venue": "snaptrade"}

        def __getattr__(self, k):
            return getattr(d.eng.positions, k)

    class Engine:
        positions = Books()
        snaptrade_sync = sync

        def executor_for(self, _):
            return broker

        def __getattr__(self, k):
            return getattr(d.eng, k)

    monkeypatch.setattr(d.svc, "engine", Engine())
    monkeypatch.setattr(d.standing, "s", lambda *_: True)
    await d.tick(150, 1)
    broker.connected = True
    await d.tick(140, 1)
    sync.request_refresh.assert_called_once()
    await d.tick(140, 1)
    await d.tick(140, 5)
    assert sync.request_refresh.call_count == 2 and not await d.orders()
    # Complete holdings arrived, even though conversion of the USD wallet is pending.
    account.update(stale=True, syncedAt=None, positionsSyncedAt=d.now.isoformat(), cashPendingFx=True)
    await d.tick()
    assert not await d.orders()
    await d.tick(140, 1)
    assert (await d.tick(140, 1, True))["status"] == "finished"


async def test_slow_venue_quotes_and_missing_preview(desk):  # noqa: F811
    d = desk
    d.quote(150).last_ts = int(d.now.timestamp() * 1000)
    v = await d.svc.preview(d.spec)
    assert v["bid"] is None and "fresh" in v["issue"]
    await d.create(timedExit=None)
    await d.tick(140, 1)
    d.now += dt.timedelta(seconds=11)
    await d.tick()
    assert not await d.orders()
    assert (await d.tick(140, 1, True))["sold"] == 100


async def test_no_prices_notify_repeat_recover_once(desk, monkeypatch):  # noqa: F811
    d = desk
    await d.create(timedExit=None)
    push = AsyncMock()
    monkeypatch.setattr(d.standing, "_push", push)
    d.quote(150).ask = 0
    for seconds, expected in [(0, 0), (59, 0), (1, 1), (899, 1), (1, 2)]:
        d.now += dt.timedelta(seconds=seconds)
        await d.tick()
        assert push.await_count == expected
    await d.tick(150, 1)
    await d.tick(150, 1)
    assert push.await_count == 3
    assert not await d.orders()


async def test_refusal_retries_capped_and_delayed(desk, monkeypatch):  # noqa: F811
    d = desk
    await d.create(timedExit=None)

    async def refuse(order):
        await d.eng.sim_executor.emit(
            ExecReport(kind="rejected", order_id=order.id, reason="temporarily unavailable")
        )

    monkeypatch.setattr(d.eng.sim_executor, "submit", refuse)
    await d.tick(140, 1)
    await d.tick(140, 1)
    for i, delay in enumerate((5, 10, 20), start=1):
        await d.tick()
        await d.tick(140, delay - 1)
        assert len(await d.orders()) == i
        await d.tick(140, 1)
    assert (await d.tick())["status"] == "needs_attention"
    await d.tick(140, 100)
    assert len(await d.orders()) == 4


async def test_failed_target_never_delays_a_floor(desk, monkeypatch):  # noqa: F811
    d = desk
    await d.create(timedExit=None)
    submit = d.eng.sim_executor.submit

    async def refusal(order):
        await d.eng.sim_executor.emit(ExecReport(kind="rejected", order_id=order.id, reason="temporary"))

    with monkeypatch.context() as m:
        m.setattr(d.eng.sim_executor, "submit", refusal)
        await d.tick(155)
        assert (await d.tick())["status"] == "active"
    assert d.eng.sim_executor.submit == submit
    await d.tick(140, 1)
    assert (await d.tick(140, 1, True))["sold"] == 100
    assert [o.status for o in await d.orders()] == ["REJECTED", "FILLED"]


async def test_timed_order_does_not_roll_overnight(desk):  # noqa: F811
    d = desk
    d.now = d.now.replace(hour=15, minute=56)
    d.quote(150)
    await d.create(ends="until_stopped")
    await d.tick(150)
    d.now = d.now.replace(hour=16, minute=1)
    await d.tick()
    d.now = (d.now + dt.timedelta(days=1)).replace(hour=9, minute=31)
    await d.tick(150)
    await d.tick(150, 1)
    assert [o.status for o in await d.orders()] == ["CANCELLED"]
    d.now = d.now.replace(hour=15, minute=56)
    assert (await d.tick(150, 1, True))["status"] == "finished"


async def test_protected_standing_buy_and_plan_are_mutually_exclusive(desk):  # noqa: F811
    from zargar.execution.standing import confirm_phrase

    d = desk
    buy = await d.standing.create(
        {"portfolioId": d.pid, "symbol": "ANT", "side": "BUY", "qty": 4, "maxPrice": 151, "stopLossPct": 5}
    )
    await d.create()
    with pytest.raises(ValueError, match="exit plan"):
        await d.standing.arm(buy["id"], confirm_phrase(buy["id"]))
    await d.svc.change(d.key, "stop", {})
    await d.standing.arm(buy["id"], confirm_phrase(buy["id"]))
    with pytest.raises(ValueError, match="standing buy"):
        await d.svc.create(d.spec, "new-plan")
    with pytest.raises(ValueError, match="exit"):
        await d.svc.change(d.key, "undo", {})


async def test_bracket_reserves_one_leg_and_unknown_is_separate(desk):  # noqa: F811
    d = desk
    async with d.eng.sf() as s, s.begin():
        for kind, amount in [("STP", 50), ("LMT", 45)]:
            s.add(
                Order(
                    id=new_id(),
                    portfolio_id=d.pid,
                    symbol="ANT",
                    sec_type="STK",
                    side="SELL",
                    qty=amount,
                    order_type=kind,
                    status="ACCEPTED",
                    source="bracket",
                    oca_group="pair",
                )
            )
    assert await d.eng.orders.sell_available(d.pid, "ANT") == 50
    async with d.eng.sf() as s, s.begin():
        leg = await s.scalar(select(Order).where(Order.order_type == "LMT"))
        leg.status = "UNKNOWN"
    assert await d.eng.orders.sell_available(d.pid, "ANT") == 5


async def test_same_investment_survives_renewal_and_synced_sales(desk):  # noqa: F811
    d = desk
    initial = await _delegate(d.standing, d.pid)
    buy = await d.standing.create(
        {"portfolioId": d.pid, "symbol": "BBB", "side": "BUY", "qty": 10, "maxPrice": 100}
    )
    await d.standing.arm(buy["id"], initial["confirm"])

    async def fill(side, qty, px):
        async with d.eng.sf() as s, s.begin():
            oid = new_id()
            s.add(
                Order(
                    id=oid,
                    portfolio_id=d.pid,
                    symbol="BBB",
                    side=side,
                    sec_type="STK",
                    qty=qty,
                    filled_qty=qty,
                    avg_fill_price=px,
                    order_type="LMT",
                    status="FILLED",
                )
            )
            await s.flush()
            s.add(
                Execution(
                    id=new_id(), portfolio_id=d.pid, symbol="BBB", side=side, qty=qty, price=px, order_id=oid
                )
            )
            if side == "BUY":
                row = await s.get(StandingOrder, buy["id"])
                row.order_ids = [oid]
                row.filled_qty = qty
                row.avg_fill_price = px
                row.status = "done"

    await fill("BUY", 10, 100)
    await d.standing.revoke_delegation(initial["id"])
    renewed = await _delegate(d.standing, d.pid)

    async def sync(n):
        await d.eng.positions.sync_portfolio_state(
            d.pid, cash=5000, positions=[{"symbol": "BBB", "qty": n, "avgCost": 80}] if n else []
        )

    assert await d.standing._committed(renewed["id"]) == 1000
    await sync(60)
    await fill("SELL", 10, 115)
    assert await d.standing._committed(renewed["id"]) == 1000
    await sync(6)
    assert await d.standing._committed(renewed["id"]) == 600
    await sync(0)
    assert await d.standing._committed(renewed["id"]) == 0


async def test_recovery_signal_interrupts_15_minute_timer():
    sync = SnapTradeSync(None, None, None, None, {}, None, None)
    first, second = asyncio.Event(), asyncio.Event()

    async def read():
        (second if first.is_set() else first).set()

    sync.sync_once = read
    task = asyncio.create_task(sync.run())
    try:
        await asyncio.wait_for(first.wait(), 1)
        sync.request_refresh()
        await asyncio.wait_for(second.wait(), 7)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

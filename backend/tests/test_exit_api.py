"""Authenticated API, delegation cost, overrides and concurrent sell safety."""

import asyncio
import datetime as dt

import httpx
import pytest
from sqlalchemy import select

from zargar.api.app import create_app
from zargar.domain import new_id
from zargar.models import Execution, Order, StandingOrder
from zargar.orders import OrderIntent

from .test_exit_engine import desk  # noqa: F401
from .test_standing_orders import _delegate, rig  # noqa: F401


async def test_exit_api_idempotency_preview_conflict_and_ws(desk):  # noqa: F811
    d = desk
    api = create_app(d.eng.config, d.eng)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as c:
        path = "/api/exit-plans"
        spec = {**d.spec, "targets": [{"price": "-2%", "qty": "50%"}, {"price": "160", "qty": "all"}]}
        preview = await c.post(path + "/preview", json=spec)
        assert preview.status_code == 200 and preview.json()["immediateQty"] == 50
        assert not (await c.get(path)).json()
        async with d.eng.bus.subscription("exit_plan") as q:
            h = {"Idempotency-Key": "one"}
            first = (await c.post(path, json=spec, headers=h)).json()
            assert first["status"] == "active" and (await asyncio.wait_for(q.get(), 1))["id"] == first["id"]
        assert (await c.post(path, json=spec, headers=h)).json()["id"] == first["id"]
        assert (await c.post(path, json={**spec, "ends": "until_stopped"}, headers=h)).status_code == 409
        url = path + "/" + first["id"]
        assert (await c.patch(url, json={"protection": {"kind": "floor", "price": 140}})).status_code == 409
        res = await c.patch(
            url, json={"version": first["version"], "protection": {"kind": "floor", "price": 140}}
        )
        assert res.status_code == 200 and res.json()["floor"] == 140
        for action in ("pause", "resume", "stop", "undo"):
            assert (await c.post(url + "/" + action, json={})).status_code == 200
        assert (await c.post(url + "/sell-now", json={"qty": "half"}, headers=h)).status_code == 200
        assert not await d.orders()


async def test_all_sources_reserve_and_uncertain_retains_room(desk, monkeypatch):  # noqa: F811
    d = desk

    async def attempt(source):
        return await d.eng.orders.place(
            OrderIntent(
                portfolio_id=d.pid,
                symbol="ANT",
                side="SELL",
                qty=70,
                limit_price=162,
                source=source,
                reduce_only=True,
            )
        )

    results = await asyncio.gather(*(attempt(source) for source in ("manual", "technique")))
    assert sorted(o["status"] for o in results) == ["REJECTED_RISK", "SUBMITTED"]
    assert await d.eng.orders.sell_available(d.pid, "ANT") == 30
    async with d.eng.sf() as s, s.begin():
        o = await s.scalar(select(Order).where(Order.status == "ACCEPTED"))
        o.status = "UNKNOWN"
    assert await d.eng.orders.sell_available(d.pid, "ANT") == 30


async def test_delegation_releases_confirmed_cost_only(desk):  # noqa: F811
    d = desk
    delegation = await _delegate(d.standing, d.pid)
    did = delegation["id"]
    original = await d.standing.create(
        {"portfolioId": d.pid, "symbol": "BBB", "side": "BUY", "qty": 10, "maxPrice": 100}
    )
    await d.standing.arm(original["id"], delegation["confirm"])
    assert await d.standing._committed(did) == 1000
    async with d.eng.sf() as s, s.begin():
        row = await s.get(StandingOrder, original["id"])
        row.status = "done"
        row.avg_fill_price = 90
        row.filled_qty = 10
        for i, (side, qty, price) in enumerate([("BUY", 10, 90), ("SELL", 4, 120)]):
            oid = new_id()
            if side == "BUY":
                row.order_ids = [oid]
            s.add(
                Order(
                    id=oid,
                    portfolio_id=d.pid,
                    symbol="BBB",
                    sec_type="STK",
                    side=side,
                    qty=qty,
                    filled_qty=qty,
                    avg_fill_price=price,
                    order_type="LMT",
                    status="FILLED",
                )
            )
            await s.flush()
            s.add(
                Execution(
                    id=new_id(),
                    order_id=oid,
                    portfolio_id=d.pid,
                    symbol="BBB",
                    side=side,
                    qty=qty,
                    price=price,
                    ts=d.now + dt.timedelta(minutes=i),
                )
            )
    assert await d.standing._committed(did) == 540
    # Two shares still working at a $100 maximum after 10 cheaper fills.
    async with d.eng.sf() as s, s.begin():
        row = await s.get(StandingOrder, original["id"])
        row.qty = 12
        row.status = "working"
    assert await d.standing._committed(did) == 740


async def test_start_requires_explicit_conversion(desk):  # noqa: F811
    from zargar.execution.standing import confirm_phrase

    d = desk
    old = await d.standing.create(
        {"portfolioId": d.pid, "symbol": "ANT", "side": "SELL", "qty": 40, "minPrice": 159}
    )
    await d.standing.arm(old["id"], confirm_phrase(old["id"]))
    with pytest.raises(ValueError):
        await d.create()
    await d.create(convertStandingIds=[old["id"]])
    assert (await d.standing.get(old["id"]))["status"] == "cancelled"
    assert not await d.orders()

"""A missing trade in a local session is not proof of cancellation at the venue."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from zargar import events as ev
from zargar.brokers.base import ExecReport
from zargar.domain import new_id
from zargar.models import Event, Order, Portfolio


@pytest.mark.parametrize("kind, status", [("paper", "ACCEPTED"), ("live", "PARTIALLY_FILLED")])
async def test_missing_broker_stop_waits_for_authoritative_report(engine, monkeypatch, kind, status):
    pid, oid = new_id(), new_id()
    book = Portfolio(id=pid, name="Synthetic " + kind, kind=kind, cash=1000, starting_cash=1000)
    filled = 1 if status == "PARTIALLY_FILLED" else 0
    async with engine.sf() as s:
        s.add(book)
        await s.flush()
        s.add(Order(id=oid, portfolio_id=pid, symbol="EXAMPLE", side="SELL", qty=4, filled_qty=filled,
                    status=status, order_type="STP", stop_price=10, tif="GTC", source="technique"))
        await s.commit()
    engine.positions.register_portfolio(book)
    executor = SimpleNamespace(cancel=AsyncMock(return_value=False))
    monkeypatch.setattr(engine.orders, "_executor_for", lambda _: executor)
    response = await engine.orders.cancel(oid)
    assert response["status"] == status and response["cancelWarning"]
    executor.cancel.assert_awaited_once_with(oid)
    async with engine.sf() as s:
        row = await s.get(Order, oid)
        assert row.status == status and row.filled_qty == filled
        recorded = (await s.execute(select(Event.type).where(Event.aggregate_id == oid))).scalars().all()
        assert recorded == [ev.ORDER_CANCEL_UNCONFIRMED]
    await engine.orders.on_report(ExecReport(kind="cancelled", order_id=oid, reason="broker confirmed"))
    async with engine.sf() as s:
        assert (await s.get(Order, oid)).status == "CANCELLED"
        recorded = (await s.execute(select(Event.type).where(Event.aggregate_id == oid))).scalars().all()
        assert recorded.count(ev.ORDER_CANCELLED) == 1

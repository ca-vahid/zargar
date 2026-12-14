"""Proof of paper holdings is distinct from the engine's memory of an order."""
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from zargar.domain import new_id
from zargar.models import ManagedPositionRow, Order, ScoutEntry
from zargar.techniques.scout.service import ScoutService
from .test_ibkr_adapter import FakeIB, _broker
from .test_position_venue_stop_resize import _adopt
from .test_scout_recovery import plan
from .test_v09_live_safety import _book


async def test_stop_snapshot_is_account_scoped_and_read_only():
    fake = FakeIB()
    gateway, reports = await _broker(fake)
    try:
        def trade(account, side="SELL", sec="STK"):
            return NS(contract=NS(symbol="XYZ", secType=sec), order=NS(
                action=side, account=account, orderType="STP", orderRef="sample", tif="GTC",
                totalQuantity=5, auxPrice=12.34), orderStatus=NS(status="PreSubmitted", filled=1))
        fake._open = [trade("DU123"), trade("DU555"), trade("DU123", "BUY"), trade("DU123", sec="OPT")]
        assert gateway.observed_stops("DU123") == [
            {"reference": "sample", "ticker": "XYZ", "price": 12.34, "remaining": 4.0,
             "tif": "GTC", "status": "PreSubmitted"}]
        assert not fake.cancelled and not fake.placed and not reports
        fake.disconnect()
        assert gateway.observed_stops("DU123") is None
    finally:
        await gateway.stop()


async def test_released_holding_shows_broker_stop_without_treating_it_as_a_new_fill(engine, monkeypatch):
    pid = await _book(engine)
    svc = ScoutService(engine)
    oid = new_id()
    await engine.settings.set("techniques.scout.paper_portfolio_id", pid)
    await engine.settings.set("ibkr.portfolio_id", pid)
    mp = ManagedPositionRow(id=new_id(), technique="scout", portfolio_id=pid, symbol="AAA", status="released")
    entry = plan("2026-11-05", "AAA", book="paper", status="entered", portfolio_id=pid,
                 position_id=mp.id, qty=4, entry_price=50)
    async with engine.sf() as session:
        session.add_all([mp, entry, Order(id=oid, portfolio_id=pid, symbol="AAA", side="SELL",
            qty=4, order_type="STP", status="CANCELLED", stop_price=45, technique="scout")])
        await session.commit()
    assert engine.paper_observation(pid) is None
    account = NS(connected=True, caught_up=True, account_kind=lambda: "paper", stop=AsyncMock())
    monkeypatch.setattr(engine, "ibkr", account)
    now = dt.datetime.now(dt.timezone.utc)
    engine._gateway_snapshots[False] = (now, True, {"portfolioId": pid})
    engine._paper_observation = {"portfolioId": pid, "holdings": {"AAA": 4}, "syncedAt": now.isoformat(),
        "stops": [{"ticker": "AAA", "price": 45, "reference": oid,
                   "remaining": 4, "status": "PreSubmitted", "tif": "GTC"}]}
    async def review():
        book = next(x for x in await svc.desk.lanes() if x["lane"] == "paper")
        assert book["totalNet"] is None and book["unresolved"] == 1
        return book["unresolvedTrades"][0]
    item = await review()
    [stop] = item["observedStops"]
    assert item["brokerQty"] == 4 and stop["localStatus"] == "CANCELLED"
    assert stop["remaining"] == 4 and stop["status"] == "PreSubmitted"
    assert "reference" not in stop
    engine._paper_observation.update(holdings={}, stops=[])
    assert (await review())["brokerQty"] == 0
    assert await svc.desk.sync_entries() == 0
    async with engine.sf() as session:
        assert (await session.get(ScoutEntry, entry.id)).status == "entered"
        assert (await session.get(Order, oid)).status == "CANCELLED"
    account.connected = False
    assert (await review())["brokerQty"] is None
    account.connected = True
    stale = now - dt.timedelta(hours=3)
    engine._paper_observation.update(syncedAt=stale.isoformat())
    engine._gateway_snapshots[False] = (stale, True, {"portfolioId": pid})
    assert (await review())["observedStops"] is None
    engine._gateway_snapshots[False] = (now, True, {"portfolioId": pid})
    engine._paper_observation.update(syncedAt=now.isoformat())
    await engine.settings.set("ibkr.portfolio_id", "other-account")
    assert (await review())["brokerQty"] is None


async def test_broker_release_cannot_claim_an_unconfirmed_cancellation(engine, monkeypatch):
    from zargar.signals.service import attach_signal_layer
    await attach_signal_layer(engine)
    mgr = engine.position_manager
    created = await _adopt(engine, "TEST", qty=2, stop=1)
    held = mgr.get(created["id"])
    stop = held.venue_stop_order_id
    assert stop
    monkeypatch.setattr(mgr, "_real_book", lambda _: True)
    cancel = AsyncMock(return_value={"id": stop, "status": "ACCEPTED"})
    monkeypatch.setattr(engine.orders, "cancel", cancel)
    monkeypatch.setattr(engine.orders, "account_mismatch", lambda _: "wrong account")
    with pytest.raises(ValueError, match="wrong account"):
        await mgr.release(held.id)
    cancel.assert_not_called()
    monkeypatch.setattr(engine.orders, "account_mismatch", lambda _: None)
    monkeypatch.setattr(mgr, "_await_cancels", AsyncMock(return_value={stop: "PENDING"}))
    with pytest.raises(ValueError, match="not released"):
        await mgr.release(held.id)
    assert held.venue_stop_order_id == stop and held.status != "released"
    async with engine.sf() as session:
        assert (await session.get(ManagedPositionRow, held.id)).status != "released"
        assert (await session.scalars(select(Order).where(Order.id == stop))).one().status != "CANCELLED"


async def test_simulated_scorecard_respects_both_sample_boundaries(engine):
    svc = ScoutService(engine)
    await engine.settings.set("techniques.scout.agent_sample_start", "2026-11-12")
    async with engine.sf() as session:
        for day in ("2026-11-11", "2026-11-12", "2026-11-13", "2026-11-14"):
            session.add(plan(day, "XYZ", status="closed", net_pnl=3, qty=1, stop_price=20, entry_price=22))
        await session.commit()
    card = await svc.agent.scorecard("2026-11-13")
    assert card["lanes"]["agent_claude"]["closed"] == 2
    assert card["gate"]["agent"]["netPnl"] == 6


async def test_retirement_suppresses_restored_sim_entries_but_keeps_protective_sells(engine):
    pid = await _book(engine, "sim")
    paper = await _book(engine, "paper")
    await engine.positions.apply_fill(pid, "HOLD", "STK", "BUY", 2, 100, 0)
    engine.orders.retired = {"enhanced_market"}
    restoring = AsyncMock()
    engine.sim_executor.restore = restoring
    orders = []
    for book, symbol, side in [(pid, "NEW", "BUY"), (pid, "HOLD", "SELL"), (paper, "PAPER", "BUY")]:
        orders.append(Order(id=new_id(), portfolio_id=book, symbol=symbol, side=side,
                            technique="enhanced_market", status="ACCEPTED", qty=2, sec_type="STK",
                            order_type="LMT" if side == "BUY" else "STP", limit_price=90, stop_price=75))
    async with engine.sf() as session:
        session.add_all(orders)
        await session.commit()
    result = await engine.orders.restore_sim_book()
    assert result == {"restored": [orders[1].id], "cancelled": [orders[0].id]}
    assert restoring.await_count == 1 and restoring.await_args.args[0].symbol == "HOLD"
    async with engine.sf() as session:
        assert (await session.get(Order, orders[2].id)).status == "ACCEPTED"


async def test_verified_carried_paper_stops(engine, monkeypatch):
    pid = await _book(engine)
    svc = ScoutService(engine)
    stop_id, buy, mp_id = new_id(), new_id(), new_id()
    await engine.settings.set("techniques.scout.paper_portfolio_id", pid)
    await engine.settings.set("ibkr.paper_portfolio_id", pid)
    entry = plan("2026-11-01", "AAA", book="paper", status="entered", portfolio_id=pid,
                 position_id=mp_id, qty=4, entry_price=50, order_id=buy, stop_price=45)
    mp = ManagedPositionRow(id=mp_id, technique="scout", portfolio_id=pid, symbol="AAA", status="released",
                            legs=[dict(qty=4, entryOrderId=buy, symbol="AAA", secType="STK")])
    order = Order(id=stop_id, portfolio_id=pid, symbol="AAA", side="SELL", qty=4, order_type="STP",
                  status="ACCEPTED", stop_price=45, technique="scout", tif="GTC",
                  tags=["scout:paper", "scout:broker-held", "candidate:" + entry.candidate_id])
    async with engine.sf() as s:
        s.add_all([mp, entry, order])
        await s.commit()
    stop = dict(ticker="AAA", reference=stop_id, price=45, remaining=4, tif="GTC",
                status="PreSubmitted", ownedStop=True)
    now = dt.datetime.now(dt.timezone.utc)
    obs = dict(portfolioId=pid, holdings={"AAA": 4}, syncedAt=now.isoformat(), stops=[stop])
    broker = NS(connected=True, caught_up=True, account_kind=lambda: "paper", stop=AsyncMock(),
                identity_ok=lambda: True, expected_account="DU123", observed_stops=lambda account: obs["stops"])
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(engine, "paper_ibkr", broker)
    monkeypatch.setattr(engine, "_paper_observation", obs)
    engine._gateway_snapshots[True] = (now, True, {"portfolioId": pid})
    async with engine.sf() as s:
        assert await svc.desk._paper_unresolved(s) == {entry.id: "released"}
        protected = {}
        assert not await svc.desk._paper_unresolved(s, protected=protected)
        svc.desk._check_carried_stops(pid, protected)
        loaded = await s.get(Order, stop_id)
        original = loaded.tags
        loaded.tags = ["scout:paper", "scout:broker-held", "candidate:wrong"]
        assert await svc.desk._paper_unresolved(s, protected={})
        loaded.tags = original
        for k, bad in (("status", "PendingCancel"), ("reference", new_id()), ("ownedStop", False),
                       ("price", 46), ("remaining", 3), ("tif", "DAY")):
            obs["stops"] = [{**stop, k: bad}]
            assert await svc.desk._paper_unresolved(s, protected={})
            with pytest.raises(ValueError):
                svc.desk._check_carried_stops(pid, protected)
        for missing in ([], [stop, stop], None):
            obs["stops"] = missing
            assert await svc.desk._paper_unresolved(s, protected={})
        obs["stops"] = [stop]
        obs["holdings"] = {"AAA": 3}
        assert await svc.desk._paper_unresolved(s, protected={})
        obs["holdings"] = {"AAA": 4}
    lane = next(l for l in await svc.desk.lanes() if l["lane"] == "paper")
    assert lane["unresolved"] == 0 and lane["open"] == 1 and lane["closed"] == 0
    assert len(lane["brokerHeld"]) == 1 and "reference" not in lane["brokerHeld"][0]
    broker.connected = False
    async with engine.sf() as s:
        assert await svc.desk._paper_unresolved(s, protected={})
        assert (await s.get(ManagedPositionRow, mp_id)).status == "released"
        assert (await s.get(Order, stop_id)).status == "ACCEPTED"

    from zargar.models import Execution, ExecutionEvidence
    broker.connected = True
    original_cash = engine.positions.portfolio(pid)["cash"]
    async with engine.sf() as s, s.begin():
        sell = await s.get(Order, stop_id)
        sell.status, sell.filled_qty = "FILLED", 4
        s.add(Order(id=buy, portfolio_id=pid, symbol="AAA", side="BUY", qty=4, filled_qty=4,
                    order_type="LMT", status="FILLED", technique="scout"))
        await s.flush()
        for side, price, ref, ago in (("BUY", 50, buy, 200), ("SELL", 44, stop_id, 3)):
            fill = Execution(id=new_id(), order_id=ref, portfolio_id=pid, symbol="AAA", side=side,
                             price=price, qty=4, commission=1.01, ts=now-dt.timedelta(seconds=ago))
            s.add(fill)
            await s.flush()
            s.add(ExecutionEvidence(execution_id=fill.id, evidence={"account": "DU123", "venue": "ibkr"}))
    assert not await svc.desk._settle_carried_stop(entry.id)
    obs.update(holdings={}, stops=[])
    broker.expected_account = "DU999"
    assert not await svc.desk._settle_carried_stop(entry.id)
    broker.expected_account = "DU123"
    assert await svc.desk.sync_entries() == 1
    assert not await svc.desk._settle_carried_stop(entry.id)
    async with engine.sf() as s:
        done = await s.get(ScoutEntry, entry.id)
        assert done.status == "closed" and done.net_pnl == pytest.approx(-26.02)
        assert (await s.get(ManagedPositionRow, mp_id)).legs[0]["qty"] == 0
    assert original_cash == engine.positions.portfolio(pid)["cash"]


async def test_scout_only_paper_mode(engine, monkeypatch):
    pid = await _book(engine)
    paper = engine.positions.portfolio(pid)
    await engine.settings.set("trading.paper_mode", "scout")
    await engine.settings.set("techniques.scout.paper_enabled", True)
    await engine.settings.set("ibkr.paper_portfolio_id", pid)
    await engine.settings.set("techniques.scout.paper_portfolio_id", pid)
    assert engine.orders.entry_block(paper, "scout")
    monkeypatch.setattr(engine.orders, "paired", True)
    monkeypatch.setattr(engine.orders, "gateway_block", lambda p: None)
    for mode in ("practice", "live"):
        await engine.settings.set("trading.mode", mode)
        assert not engine.orders.entry_block(paper, "scout")
        for sources in ((), (None,), ("tip",), ("standing",), ("scout", "tip")):
            assert engine.orders.entry_block(paper, *sources)
        assert engine.orders.entry_block({"id": pid, "kind": "live"}, "scout")
        assert engine.orders.entry_block({**paper, "id": new_id()}, "scout")
    await engine.settings.set("techniques.scout.paper_enabled", False)
    assert engine.orders.entry_block(paper, "scout")

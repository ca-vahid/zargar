"""No broker or model calls. Exercise real Scout jobs against synthetic entries."""
import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

from zargar.domain import new_id
from zargar.models import ManagedPositionRow, ScoutEntry
from zargar.techniques.scout import desk as desk_module
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.service import ScoutService


def plan(day, ticker, kind="limit", book="agent_claude", **kw):
    kw.setdefault("status", "pending")
    return ScoutEntry(id=new_id(), candidate_id=new_id(), entry_date=day, ticker=ticker,
                      hold_sessions=10, book=book, config={"paper": book == "paper",
                      "plan": {"entry": {"kind": kind, "limit": 85.0}}}, **kw)


async def test_registered_jobs_ignore_catch_up_and_stop_at_early_close(engine, monkeypatch):
    desk = ScoutService(engine).desk
    desk.start()
    now = dt.datetime(2026, 11, 27, 12, 45, 10, tzinfo=ET)
    clock = SimpleNamespace(now=lambda zone: now)
    monkeypatch.setattr(desk_module, "dt", SimpleNamespace(datetime=clock))
    attempt = AsyncMock(return_value={})
    monkeypatch.setattr(desk, "attempt_entries", attempt)
    jobs = engine.scheduler._jobs
    await asyncio.gather(*(job.fn() for name, job in jobs.items()
                           if name.startswith(("scout_entry_", "scout_limit_")) and job.at <= "12:45"))
    attempt.assert_awaited_once_with(now, limits_only=True)
    now = now.replace(hour=13, minute=0)
    await jobs["scout_limit_1300"].fn()
    assert attempt.await_count == 1
    now = now.replace(day=30, hour=15, minute=30)
    await jobs["scout_limit_1530"].fn()
    assert attempt.await_count == 2
    now = now.replace(hour=11, minute=30)
    await jobs["scout_entry_1130"].fn()
    attempt.assert_awaited_with(now, limits_only=False)
    desk.stop()


async def test_only_limits_get_afternoon_checks_and_they_expire_with_evidence(engine):
    desk = ScoutService(engine).desk
    desk.quote_of = AsyncMock(return_value={"bid": 100, "ask": 100.01})
    # Wed + Fri (early close after Thanksgiving) + Mon.
    limit = plan("2026-11-25", "AAA")
    ordinary = plan("2026-11-27", "BBB", "now")
    async with engine.sf() as session:
        session.add_all([limit, ordinary])
        await session.commit()
    for dd, hour, minute in [(27, 12, 45), (27, 13, 0), (30, 15, 30)]:
        await desk.attempt_entries(dt.datetime(2026, 11, dd, hour, minute, tzinfo=ET), limits_only=True)
    async with engine.sf() as session:
        row = await session.get(ScoutEntry, limit.id)
        assert row.status == "skipped" and row.reason.startswith("level_not_reached")
        assert len(row.attempts) == 2 and "carried" in row.attempts[0]["reason"]
        assert (await session.get(ScoutEntry, ordinary.id)).attempts == []
    assert desk.quote_of.await_count == 2


async def test_restarted_limit_keeps_last_attempt_instead_of_claiming_no_check(engine):
    desk = ScoutService(engine).desk
    desk.quote_of = AsyncMock()
    expired = plan("2026-11-16", "AAA", attempts=[{"at": "2026-11-18T11:30", "reason": "level_not_reached"}])
    async with engine.sf() as session:
        session.add(expired)
        await session.commit()
    await desk.attempt_entries(dt.datetime(2026, 11, 19, 10, tzinfo=ET))
    async with engine.sf() as session:
        row = await session.get(ScoutEntry, expired.id)
        assert row.status == "skipped" and row.reason.startswith("limit_expired:")
        assert "level_not_reached" in row.reason and len(row.attempts) == 1
    desk.quote_of.assert_not_awaited()


async def test_release_does_not_fabricate_profit_or_free_a_paper_slot(engine, monkeypatch):
    svc = ScoutService(engine)
    desk = svc.desk
    pid = new_id()
    await engine.settings.set("techniques.scout.paper_enabled", True)
    await engine.settings.set("techniques.scout.paper_portfolio_id", pid)
    original = engine.positions.portfolio
    monkeypatch.setattr(engine.positions, "portfolio", lambda key: {"kind": "paper"} if key == pid else original(key))
    position = ManagedPositionRow(id=new_id(), technique="scout", symbol="AAA", portfolio_id=pid, status="released")
    prior = plan("2026-11-03", "AAA", book="paper", status="entered", position_id=position.id,
                 portfolio_id=pid, qty=2, entry_price=50)
    next_plan = plan("2026-12-04", "BBB", book="paper")
    closed = plan("2026-11-02", "CCC", book="paper", status="closed", net_pnl=-4.25)
    async with engine.sf() as session:
        session.add_all([position, prior, next_plan, closed])
        await session.commit()
    desk._mark = lambda symbol: 500
    place = AsyncMock()
    monkeypatch.setattr(engine.orders, "place", place)
    assert await desk.sync_entries() == 0
    paper = next(b for b in await desk.lanes() if b["lane"] == "paper")
    assert paper["open"] == 0 and paper["unresolved"] == 1 and paper["openTrades"] == []
    assert paper["unresolvedTrades"][0]["reason"] == "released"
    assert paper["realizedNet"] == -4.25 and paper["totalNet"] is None and paper["openNet"] is None
    assert await svc.agent._paper_holds("AAA")
    assert await desk._enter(next_plan.id, {}, 0.1, dt.datetime(2026, 12, 4, 10, tzinfo=ET)) == "skipped"
    place.assert_not_awaited()
    async with engine.sf() as session:
        assert "reconciled" in (await session.get(ScoutEntry, next_plan.id)).reason
        assert (await session.get(ScoutEntry, prior.id)).status == "entered"
        assert (await session.get(ManagedPositionRow, position.id)).status == "released"
        held = await session.get(ManagedPositionRow, position.id)
        held.status = "closed"
        held.state = {"exits": [{"filledQty": 1, "price": 45}], "realizedPnl": -5}
        await session.commit()
    assert await desk.sync_entries() == 0
    async with engine.sf() as session:
        held = await session.get(ManagedPositionRow, position.id)
        held.state = {"exits": [{"filledQty": 2, "price": 45}], "realizedPnl": -10}
        await session.commit()
    assert await desk.sync_entries() == 1
    assert await desk.sync_entries() == 0
    paper = next(b for b in await desk.lanes() if b["lane"] == "paper")
    assert paper["unresolved"] == 0 and paper["closed"] == 2 and paper["totalNet"] == -16.25


async def test_verified_results_use_recorded_commissions_and_withhold_unknowns(engine):
    from zargar.models import Execution, ExecutionEvidence, Order
    from .test_v09_live_safety import _book
    pid = await _book(engine)
    desk = ScoutService(engine).desk
    opening, closing = new_id(), new_id()
    position = ManagedPositionRow(id=new_id(), technique="scout", symbol="XYZ", portfolio_id=pid,
        status="closed", state={"exits": [{"orderId": closing, "filledQty": 1}]})
    row = plan("2026-10-30", "XYZ", book="paper", status="closed", position_id=position.id,
               portfolio_id=pid, qty=1, order_id=opening, net_pnl=8.0)
    async with engine.sf() as s:
        s.add_all([position, row])
        for side, oid, px in [("BUY", opening, 40), ("SELL", closing, 50)]:
            s.add(Order(id=oid, symbol="XYZ", side=side, portfolio_id=pid, technique="scout",
                        qty=1, filled_qty=1, order_type="LMT", status="FILLED"))
            await s.flush()
            x = Execution(id="ibkr:" + new_id(), order_id=oid, symbol="XYZ", side=side,
                          portfolio_id=pid, qty=1, price=px, commission=1.25)
            s.add(x)
            await s.flush()
            proof = ExecutionEvidence(execution_id=x.id, evidence={"account": "DU123", "venue": "ibkr"})
            s.add(proof)
        await s.commit()
        verified = await desk._paper_results(s, [row])
        assert verified["closedNet"] == 7.50 and verified["commissions"] == 2.50
        assert verified["wins"] == 1 and verified["closedDrawdown"] == 0
        lane = next(r for r in await desk.lanes() if r["lane"] == "paper")
        assert lane["realizedNet"] == 7.50 and not lane["realizedEstimated"]
        assert lane["closedTrades"][0]["fees"] == 2.50
        proof.evidence = {"account": "DU123", "venue": "ibkr", "commission": "unknown"}
        await s.commit()
        assert (await desk._paper_results(s, [row]))["closedNet"] is None

"""End-to-end shadow stop accounting against the isolated test database."""

import datetime as dt

import pytest
from sqlalchemy import func, select

from zargar.domain import new_id
from zargar.models import (
    Event,
    Execution,
    ExecutionEvidence,
    ManagedPositionRow,
    Order,
    Portfolio,
    ScoutEntry,
    utcnow,
)
from zargar.techniques.scout.accounting import audit_missing, reconcile_shadow
from zargar.techniques.scout.service import ScoutService


async def seed(engine, *, closed=True):
    pid, entry, sale, eid, mid, cid = (new_id() for _ in range(6))
    t = utcnow() - dt.timedelta(days=3)
    async with engine.sf() as s, s.begin():
        s.add(
            Portfolio(
                id=pid,
                kind="shadow",
                book="scout",
                name="case",
                base_currency="USD",
                cash=4000,
                starting_cash=5000,
            )
        )
        await s.flush()
        for oid, side, px, delta in [(entry, "BUY", 100, 0), (sale, "SELL", 92, 1)]:
            s.add(
                Order(
                    id=oid,
                    portfolio_id=pid,
                    symbol="AAA",
                    sec_type="STK",
                    side=side,
                    qty=10,
                    filled_qty=10,
                    avg_fill_price=px,
                    status="FILLED",
                    order_type="STP" if delta else "LMT",
                    stop_price=95,
                    tif="GTC",
                    technique="scout",
                    tags=["scout", "scout:agent_gpt", f"candidate:{cid}"],
                )
            )
            await s.flush()
            for piece in range(2):
                fid = new_id()
                s.add(
                    Execution(
                        id=fid,
                        order_id=oid,
                        portfolio_id=pid,
                        symbol="AAA",
                        side=side,
                        qty=5,
                        price=px,
                        ts=t + dt.timedelta(days=delta, seconds=piece),
                    )
                )
                await s.flush()
                s.add(ExecutionEvidence(execution_id=fid, evidence={"feed": "synthetic"}))
        s.add(
            ManagedPositionRow(
                id=mid,
                technique="scout",
                symbol="AAA",
                portfolio_id=pid,
                status="closed",
                legs=[{"entryOrderId": entry, "symbol": "AAA", "secType": "STK", "qty": 0}],
                state={"realizedPnl": 0.0, "exits": [], "closeReason": "venue already flat"},
            )
        )
        s.add(
            ScoutEntry(
                id=eid,
                candidate_id=cid,
                position_id=mid,
                book="agent_gpt",
                portfolio_id=pid,
                ticker="AAA",
                entry_date=str(t.date()),
                entry_ts=t,
                entry_price=100,
                qty=10,
                stop_price=95,
                status="closed" if closed else "entered",
                order_id=entry,
                fees=1,
                orders_filled=1,
                gross_pnl=0,
                net_pnl=-1,
                exit_ts=t + dt.timedelta(days=2) if closed else None,
            )
        )
    return eid, sale, pid, mid


async def test_repair_is_atomic_repeatable_and_has_no_balance_effect(engine):
    eid, sale, pid, mid = await seed(engine)
    async with engine.sf() as s, s.begin():
        result = await audit_missing(s, 1.0)
        assert result["matched"] == result["missing"] == 1
        assert (await s.get(ScoutEntry, eid)).net_pnl == -1
    with pytest.raises(ValueError):
        async with engine.sf() as s, s.begin():
            await audit_missing(s, 1.0, apply_digest="changed")
    async with engine.sf() as s, s.begin():
        assert (await s.get(ScoutEntry, eid)).net_pnl == -1
        assert await audit_missing(s, 1.0, apply_digest=result["digest"]) == result
    async with engine.sf() as s:
        e = await s.get(ScoutEntry, eid)
        assert (e.gross_pnl, e.fees, e.net_pnl, e.exit_price, e.orders_filled) == (-80, 2, -82, 92, 2)
        assert (await s.get(ManagedPositionRow, mid)).state["exits"][0]["orderId"] == sale
        assert (await s.get(Portfolio, pid)).cash == 4000
        assert (await audit_missing(s, 1.0))["missing"] == 0
        assert (
            await s.scalar(
                select(func.count()).select_from(Event).where(Event.type == "ScoutShadowReconciled")
            )
            == 1
        )
        assert await s.scalar(select(func.count()).select_from(Execution)) == 4


async def test_manager_flat_without_complete_evidence_stays_unscored(engine):
    eid, sale, _pid, _mid = await seed(engine, closed=False)
    svc = ScoutService(engine)
    async with engine.sf() as s, s.begin():
        order = await s.get(Order, sale)
        original = order.tags
        order.tags = ["scout:agent_gpt"]
    assert await svc.desk.sync_entries() == 0
    async with engine.sf() as s, s.begin():
        assert (await s.get(ScoutEntry, eid)).status == "entered"
        (await s.get(Order, sale)).tags = original
    assert await svc.desk.sync_entries() == 1
    assert await svc.desk.sync_entries() == 0
    async with engine.sf() as s:
        assert (await s.get(ScoutEntry, eid)).net_pnl == -82


async def test_shadow_repair_refuses_real_or_untrusted_books(engine):
    eid, sale, pid, _mid = await seed(engine)
    async with engine.sf() as s, s.begin():
        book = await s.get(Portfolio, pid)
        for kind in ("paper", "live", "sim"):
            book.kind = kind
            assert not await reconcile_shadow(s, eid, 1.0)
        book.kind = "shadow"
        book.quarantined = True
        assert not await reconcile_shadow(s, eid, 1.0)
        book.quarantined = False
        (await s.get(Order, sale)).filled_qty = 9
        assert not await reconcile_shadow(s, eid, 1.0)

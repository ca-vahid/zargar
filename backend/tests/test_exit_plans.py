"""Stock exits on the real engine, isolated Postgres and SimExecutor."""

from sqlalchemy import select

from zargar.domain import Quote
from zargar.execution.standing import confirm_phrase
from zargar.models import Order

from .test_standing_orders import OPEN_NOW, _quote, _sim_pid, rig  # noqa: F401


async def test_standing_sells_share_one_hundred_shares(rig, monkeypatch):  # noqa: F811
    eng, svc = rig
    pid = _sim_pid(eng)
    await _quote(eng, "ANT")
    await eng.positions.apply_fill(pid, "ANT", "STK", "BUY", 100, 75, 0)
    # Keep the first order accepted while the second decision is made.
    monkeypatch.setattr(eng.sim_executor, "_latency_ms", 600000)
    monkeypatch.setattr(eng.sim_executor, "clock", lambda: int(OPEN_NOW.timestamp() * 1000))
    for qty in (50, 100):
        plan = await svc.create({"portfolioId": pid, "symbol": "ANT", "side": "SELL", "qty": qty})
        await svc.arm(plan["id"], confirm_phrase(plan["id"]))
    await svc.tick(now=OPEN_NOW)
    async with eng.sf() as session:
        sells = list(
            await session.scalars(
                select(Order).where(
                    Order.symbol == "ANT",
                    Order.side == "SELL",
                    Order.status.in_(("SUBMITTED", "ACCEPTED", "FILLED")),
                )
            )
        )
        assert sum(s.qty for s in sells) == 100, [(s.qty, s.status) for s in sells]
    # Advance only the simulator past its latency window, with a price
    # executable for every accepted slice, and verify the actual fills.
    stamp = int(OPEN_NOW.timestamp() * 1000)
    bid = max(s.limit_price for s in sells) + 1
    monkeypatch.setattr(eng.sim_executor, "clock", lambda: stamp + 700000)
    await eng.sim_executor.on_quote(Quote("ANT", bid=bid, ask=bid + 0.01, last=bid, ts=stamp + 700000))
    async with eng.sf() as session:
        filled = list(await session.scalars(select(Order).where(Order.id.in_([s.id for s in sells]))))
        assert sum(o.filled_qty for o in filled) == 100
    assert eng.positions.position_qty(pid, "ANT", "STK") == 0

"""2026-12-04 (ANT, Wealthsimple): a full close fired while the venue stop's cancel was still unconfirmed sent 0 of 22
("already working at the venue"); when the cancel confirmed nothing re-sent the sell. The confirmation now re-sends
the close for the uncovered quantity - bounded by the same clamp, so it can never oversell."""
from sqlalchemy import select, update

from zargar.engine import Engine
from zargar.models import Order
from zargar.signals.service import attach_signal_layer

from .conftest import make_test_config
from .test_position_venue_stop_resize import _adopt


async def _sells(eng, sym):
    async with eng.sf() as s:
        return (await s.execute(select(Order).where(Order.symbol == sym, Order.side == "SELL",
                                                    Order.order_type != "STP"))).scalars().all()


async def test_close_is_resent_when_the_stops_cancel_confirms_late(fresh_db, monkeypatch):
    eng = Engine(make_test_config())
    await eng.start()
    await attach_signal_layer(eng)
    try:
        mgr = eng.position_manager
        pos = await _adopt(eng, "RSND", qty=22, stop=1.0)
        p = mgr.get(pos["id"])
        stop_id = p.venue_stop_order_id
        assert stop_id
        # a real book whose venue confirms cancels late: the stop keeps working through the close's wait
        monkeypatch.setattr(mgr, "_real_book", lambda _p: True)
        real_cancel = eng.orders.cancel

        async def slow_cancel(oid, *a, **k):
            if oid == stop_id:
                return None                                   # the venue has not confirmed yet
            return await real_cancel(oid, *a, **k)
        monkeypatch.setattr(eng.orders, "cancel", slow_cancel)
        await eng.settings.set("execution.cancel_confirm_seconds", 0.2) if hasattr(eng.settings, "set") else None
        await mgr.close(p.id, fraction=1.0, reason="target", kind="trim", force_market=True)
        assert await _sells(eng, "RSND") == []                # clamped to 0: the stop still "covers" it
        assert p.status == "closing"
        # the venue now confirms the cancel
        async with eng.sf() as s:
            await s.execute(update(Order).where(Order.id == stop_id).values(status="CANCELLED"))
            await s.commit()
        await mgr.on_order_update({"id": stop_id, "status": "CANCELLED", "symbol": "RSND"})
        sells = await _sells(eng, "RSND")
        assert len(sells) == 1 and abs(float(sells[0].qty) - 22) < 1e-9   # re-sent for the full uncovered qty
        # a second confirmation (duplicate report) never sends again
        await mgr.on_order_update({"id": stop_id, "status": "CANCELLED", "symbol": "RSND"})
        assert len(await _sells(eng, "RSND")) == 1
    finally:
        await eng.stop()

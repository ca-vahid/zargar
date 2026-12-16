"""Authority is explicit and time-limited. The only execution transport here is a stub."""
import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from zargar.api.app import create_app
from zargar.execution.scout_permission import ET, PHRASE
from zargar.execution.standing import StandingOrderService
from zargar.techniques.scout.service import ScoutService
from .test_v09_live_safety import _book
from .conftest import make_test_config


async def test_no_activation_by_anonymous_session_or_mobile(engine):
    app = create_app(make_test_config(), engine)
    body = {"portfolioId": "unverified", "lane": "claude", "cap": 20, "risk": 2, "confirm": PHRASE}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for device in ("phone", "desktop"):
            response = await client.post("/api/scout/permission", headers={"X-Zargar-Client": device}, json=body)
            assert response.status_code == 403
    assert engine.scout_permission.status() is None


async def test_one_permission_never_replays_or_survives_revocation(engine, monkeypatch):
    permit = engine.scout_permission
    pid = await _book(engine, "live")
    today = dt.datetime(2026, 12, 14, 7, tzinfo=ET)
    monkeypatch.setattr(permit, "now", lambda: today)
    # The draft and permission must observe the same simulated ET date, even after that date passes.
    monkeypatch.setattr("zargar.execution.standing.today_et", lambda now=None: (now or today).date().isoformat())
    with pytest.raises(ValueError):
        await permit.authorize(pid, "claude", 20, 2, PHRASE)
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(engine, "ibkr_settled_known", True, raising=False)
    monkeypatch.setattr(engine, "gateway_block", lambda pf: None)
    monkeypatch.setattr(engine.config, "quote_source", "alpaca")
    # The test uses a fake data source. Never enable a broker connection.
    monkeypatch.setattr(engine, "feed", SimpleNamespace(stop=engine.feed.stop))
    await engine.settings.set("trading.mode", "live")
    await engine.settings.set("execution.standing_orders.allow_live", True)
    engine.scout_service = ScoutService(engine)
    service = StandingOrderService(engine)
    engine.standing_orders = service
    service.start = lambda: None
    monkeypatch.setattr(service, "_spawn_check", lambda row: None)
    monkeypatch.setattr(service, "_push", AsyncMock())
    monkeypatch.setattr(engine, "ensure_symbol", AsyncMock())
    monkeypatch.setattr(engine.orders, "place", AsyncMock())
    for cap, risk, confirm in [(20, 2, ""), (float("inf"), 2, PHRASE), (20, 0, PHRASE)]:
        with pytest.raises(ValueError):
            await permit.authorize(pid, "claude", cap, risk, confirm)
    await permit.authorize(pid, "claude", 20, 2, PHRASE)
    plan = {"entry": {"kind": "limit", "limit": 18}, "stop": 17, "targets": [22]}
    later = today + dt.timedelta(minutes=30)
    await permit.offer("old", "claude", "AAA", plan, today)
    await permit.offer("wrong", "gpt", "AAA", plan, later)
    await permit.offer("too-risky", "claude", "AAA", {**plan, "stop": 15}, later)
    assert not await service.list()
    await asyncio.gather(*(permit.offer(str(i), "claude", "AAA", plan, later) for i in range(2)))
    [s] = await service.list()
    assert s["status"] == "armed" and s["maxPrice"] == 18 and s["qty"] == 1
    row = await service._load(s["id"])
    permit.validate(row)
    today = today.replace(hour=10)
    monkeypatch.setattr(engine.quotes, "get", lambda sym: SimpleNamespace(bid=17.97, ask=18.00))
    monkeypatch.setattr(engine.quotes, "age_seconds", lambda sym: 0.1)
    permit.validate(row, 18)
    with pytest.raises(ValueError):
        permit.validate(row, 19)
    monkeypatch.setattr(engine.quotes, "age_seconds", lambda sym: 10000)
    with pytest.raises(ValueError, match="Quote expired"):
        permit.validate(row, 18)
    await permit.revoke()
    with pytest.raises(ValueError):
        permit.validate(row)
    await service.tick(later)
    assert (await service.get(row.id))["status"] == "expired"
    engine.orders.place.assert_not_awaited()


async def test_paper_ledger_in_practice_does_not_count_live_or_sim(engine):
    from zargar.desk import attach_desk
    attach_desk(engine)
    await _book(engine, "paper", 800)
    await _book(engine, "live", 2000)
    result = await engine.desk.ledger(workspace="practice", scope="paper", currency="USD")
    assert result["scope"] == "paper" and result["workspace"] == "practice"
    assert result["total"] == 800 and result["startingCash"] is None


async def test_no_direct_scout_real_entry_and_no_cross_bound_paper(engine, monkeypatch):
    live = await _book(engine, "live")
    paper = await _book(engine, "paper")
    await engine.settings.set("trading.mode", "live")
    monkeypatch.setattr(engine.config, "broker", "ibkr")
    await engine.settings.set("ibkr.portfolio_id", live)
    assert "directly" in engine.orders.entry_block(engine.positions.portfolio(live), "scout")
    assert "not bound" in engine.orders.entry_block(engine.positions.portfolio(paper), "scout")
    assert not engine.orders.entry_block(engine.positions.portfolio(live), "tip")


async def test_scout_standing_claim_is_unique_and_disarmed_draft_cannot_be_reclaimed(engine, monkeypatch):
    from zargar.models import StandingOrder
    from zargar.domain import new_id

    pid = await _book(engine, "live")
    svc = StandingOrderService(engine)
    svc._push = AsyncMock()
    permit = engine.scout_permission
    monkeypatch.setattr(permit, "validate", lambda *args: None)
    place = AsyncMock(return_value={"id": new_id(), "status": "SUBMITTED"})
    monkeypatch.setattr(engine.orders, "place", place)
    quote = SimpleNamespace(bid=17.98, ask=18)
    async with engine.sf() as session:
        first, second = [StandingOrder(id=new_id(), portfolio_id=pid, symbol=ticker, side="BUY", qty=1,
                         max_price=18, stop_loss_pct=2, status="armed", armed_by="scout:fixture",
                         expires_on="2099-01-01", trigger="at", not_before="10:00") for ticker in ("AAA", "BBB")]
        session.add_all([first, second])
        await session.commit()
    await asyncio.gather(svc._place(first, 1, 18, quote), svc._place(first, 1, 18, quote))
    assert place.await_count == 1
    assert (await svc.get(first.id))["status"] == "working"
    permit.current = {"id": "fixture", "orderId": second.id, "portfolioId": pid}
    await svc.disarm(second.id)
    assert permit.current is None
    await svc._place(second, 1, 18, quote)
    assert place.await_count == 1 and (await svc.get(second.id))["status"] == "cancelled"

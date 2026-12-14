"""Separate synthetic sessions, no network connections or real credentials."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from zargar.brokers.base import ExecReport
from zargar.brokers.ibkr import IBKRBroker
from zargar.brokers.pair import gateway_bindings, bind
from zargar.domain import new_id
from zargar.models import Order
from .test_v09_live_safety import _book
from .test_ibkr_adapter import FakeIB, _order
from .conftest import make_test_config


def test_config_rejects_ambiguous_gateway_pair():
    cfg = make_test_config(broker="ibkr", ibkr_port=4001, ibkr_paper_port=4002,
                           ibkr_live_account="U101", ibkr_paper_account="DU201")
    books = {"a": {"kind": "live"}, "b": {"kind": "paper"}}
    settings = {"ibkr.portfolio_id": "a", "ibkr.paper_portfolio_id": "b"}
    engine = SimpleNamespace(config=cfg, positions=SimpleNamespace(portfolio=books.get), settings=settings)
    assert gateway_bindings(engine)["paper"] == ("b", "DU201")
    for key, bad in [("ibkr_paper_port", 4001), ("ibkr_paper_account", "U201"),
                     ("ibkr_live_account", ""), ("ibkr_host", "other"), ("ibkr_client_id", 0)]:
        old = getattr(cfg, key)
        setattr(cfg, key, bad)
        with pytest.raises(ValueError):
            gateway_bindings(engine)
        setattr(cfg, key, old)
    settings["ibkr.paper_portfolio_id"] = "a"
    with pytest.raises(ValueError):
        gateway_bindings(engine)


async def test_pinned_gateway_refuses_the_wrong_login_and_rechecks_after_qualifying():
    fake = FakeIB()
    broker = IBKRBroker("localhost", 4002, 17, None, ib_factory=lambda: fake)
    broker.expected_account = "DU456"
    broker.bound_portfolio = "paper-test"
    with pytest.raises(RuntimeError):
        await broker._connect()
    assert not broker.connected and not fake.placed
    broker.expected_account = "DU123"
    broker.on_report = AsyncMock()
    await broker.start()
    try:
        order = _order()
        order.portfolio_id = "paper-test"
        await broker.submit(order)
        assert fake.placed[0].order.account == "DU123"
        def revoked():
            raise ValueError("revoked while qualifying")
        order.preflight = revoked
        await broker.submit(order)
        assert len(fake.placed) == 1
        assert "revoked" in broker.on_report.await_args.args[0].reason
        order.preflight = None
        async def swap(contract):
            fake.managedAccounts = lambda: ["U101"]
            return [contract]
        fake.qualifyContractsAsync = swap
        await broker.submit(order)
        assert len(fake.placed) == 1
        assert broker.on_report.await_args.args[0].kind == "rejected"
        assert await broker.cancel(order.id) is False
    finally:
        await broker.stop()


async def test_concurrent_broker_sync_isolation_and_fail_closed(engine, monkeypatch):
    live, paper = await _book(engine, "live"), await _book(engine, "paper")
    for key, val in [("ibkr.portfolio_id", live), ("ibkr.paper_portfolio_id", paper)]:
        await engine.settings.set(key, val, journal=False)
    monkeypatch.setattr(engine, "_paired", True)
    def gateway(kind, pid, account, cash):
        return SimpleNamespace(bound_portfolio=pid, expected_account=account, connected=True, caught_up=True, stop=AsyncMock(),
            identity_ok=lambda: True, account_kind=lambda: kind, account_state=AsyncMock(return_value={
                "cash": cash, "cashByCurrency": {"USD": cash}, "settledCash": cash, "account": account,
                "positions": []}))
    a = gateway("live", live, "U100", 304)
    b = gateway("paper", paper, "DU123", 9487)
    monkeypatch.setattr(engine, "ibkr", a)
    monkeypatch.setattr(engine, "paper_ibkr", b)
    lp, pp = engine.positions.portfolio(live), engine.positions.portfolio(paper)
    assert "real market data" in engine.gateway_block(pp)
    monkeypatch.setattr(engine.config, "quote_source", "yahoo")
    monkeypatch.setattr(engine, "feed", SimpleNamespace(stop=engine.feed.stop))
    assert engine.executor_for(lp) is a and engine.executor_for(pp) is b
    assert engine.executor_for({"id": "wrong", "kind": "paper"}) is None
    assert engine.gateway_block(pp)
    await engine.settings.set("ibkr.cash_currency", "CAD")
    await engine.settings.set("ibkr.paper_cash_currency", "USD")
    await asyncio.gather(engine.sync_ibkr_account(), engine.sync_ibkr_account(paper=True))
    a.account_state.assert_awaited_once_with(cash_currency="CAD")
    b.account_state.assert_awaited_once_with(cash_currency="USD")
    assert engine.positions.portfolio(live)["cash"] == 304
    assert engine.positions.portfolio(paper)["cash"] == 9487
    assert engine.ibkr_view["portfolioId"] == live and len(engine._gateway_cash) == 2
    assert not engine.gateway_block(lp) and not engine.gateway_block(pp)
    await engine.settings.set("trading.mode", "practice")
    await engine.settings.set("trading.paper_mode", "on")
    assert not engine.orders.entry_block(pp, "scout") and engine.orders.entry_block(lp, "tip")
    await engine.settings.set("trading.mode", "live")
    await engine.settings.set("trading.paper_mode", "off")
    assert engine.orders.entry_block(pp, "scout") and not engine.orders.entry_block(lp, "tip")
    b.connected = False
    assert engine.gateway_block(pp) and not engine.gateway_block(lp)
    assert engine.executor_for(pp) is b
    await engine.settings.set("ibkr.paper_portfolio_id", "invalid")
    assert await engine.sync_ibkr_account(paper=True) is None
    assert engine.positions.portfolio(live)["cash"] == 304


async def test_session_reports_cannot_cross_books(engine, monkeypatch):
    pid = await _book(engine, "paper")
    oid = new_id()
    async with engine.sf() as session:
        session.add(Order(id=oid, portfolio_id=pid, symbol="TEST", side="BUY", qty=1, order_type="LMT",
                          limit_price=1, status="ACCEPTED"))
        await session.commit()
    report = AsyncMock()
    monkeypatch.setattr(engine.orders, "on_report", report)
    paper, live = SimpleNamespace(), SimpleNamespace()
    bind(engine, paper, pid, "DU1")
    bind(engine, live, "elsewhere", "U1")
    await live.on_report(ExecReport(kind="cancelled", order_id=oid))
    await paper.on_report(ExecReport(kind="fill", order_id=oid, evidence={"account": "U1"}))
    report.assert_not_awaited()
    await paper.on_report(ExecReport(kind="cancelled", order_id=oid))
    report.assert_awaited_once()


async def test_retired_techniques_have_no_jobs_or_new_entries_and_writes_return_409(fresh_db):
    import httpx
    from zargar.api.app import create_app
    from zargar.engine import Engine
    cfg = make_test_config(scout_tips_only=True)
    eng = Engine(cfg)
    app = create_app(cfg, eng)
    async with app.router.lifespan_context(app):
        jobs = [j["name"] for j in eng.scheduler.status()]
        assert "scout_agent" in jobs and eng.tip_runner
        assert not [j for j in jobs if j.startswith(("em_", "team2_", "cartel_", "flow_scan"))]
        for name in ("enhanced_market", "team2", "flow", "options_cartel"):
            assert eng.orders.entry_block({"kind": "sim"}, name)
        assert not eng.orders.entry_block({"kind": "sim"}, "tip")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            registry = (await client.get("/api/techniques")).json()
            assert {t["id"] for t in registry if not t["retired"]} == {"tip", "scout"}
            assert (await client.post("/api/technique/analyze", json={})).status_code == 409
            assert (await client.post("/api/technique/walkforward/fixture/promote", json={})).status_code == 409
            assert (await client.post("/api/technique/runs/fixture/arm", json={})).status_code == 409
            history = await client.get("/api/techniques/archive")
            assert history.status_code == 200
            assert {item["id"] for item in history.json()} == eng.retired
            assert all(item["recordCount"] == 0 for item in history.json())
            assert (await client.post("/api/flow/scan", json={})).status_code == 409
            assert (await client.post("/api/options-cartel/preparation/run", json={})).status_code == 409
            assert (await client.get("/api/scout/agent")).status_code == 200


async def test_full_engine_owns_both_sessions_and_stops_them(fresh_db, monkeypatch):
    from zargar.engine import Engine
    cfg = make_test_config()
    setup = Engine(cfg)
    await setup.start()
    live, paper = await _book(setup, "live"), await _book(setup, "paper")
    await setup.settings.set("ibkr.portfolio_id", live)
    await setup.settings.set("ibkr.paper_portfolio_id", paper)
    await setup.stop()
    cfg = make_test_config(broker="ibkr", ibkr_port=4001, ibkr_paper_port=4002,
                           ibkr_live_account="U101", ibkr_paper_account="DU201")
    connections = {}
    def stub(broker):
        fake = FakeIB()
        account = "DU201" if broker._port == 4002 else "U101"
        fake.managedAccounts = lambda: [account]
        fake.positions = lambda: []
        fake.accountSummaryAsync = AsyncMock(return_value=[SimpleNamespace(account=account, tag="CashBalance",
            currency="USD", value="1000" if account == "DU201" else "500")])
        connections[broker._port] = fake
        return fake
    monkeypatch.setattr(IBKRBroker, "_new_ib", stub)
    app = Engine(cfg)
    await app.start()
    try:
        from .conftest import wait_for
        await wait_for(lambda: len(app._gateway_snapshots) == 2, timeout=15)
        assert app.positions.portfolio(paper)["cash"] == 1000
        assert app.positions.portfolio(live)["cash"] == 500
        assert app.orders.entry_block(app.positions.portfolio(paper), "scout")
        await app.settings.set("trading.paper_mode", "on")
        assert "real market data" in app.orders.entry_block(app.positions.portfolio(paper), "scout")
        # Production does not use random quotes to enter a broker account.
        # This test supplies the feed interface without connecting to a vendor.
        with monkeypatch.context() as isolated:
            isolated.setattr(app.config, "quote_source", "yahoo")
            isolated.setattr(app, "feed", SimpleNamespace())
            assert not app.orders.entry_block(app.positions.portfolio(paper), "scout")
        assert any(t.get_name() == "ibkr-paper-start" for t in app._tasks)
        assert app.orders.entry_block(app.positions.portfolio(live), "tip")
        assert app.broker_state()["paperGateway"]["connected"]
    finally:
        await app.stop()
    assert len(connections) == 2 and not any(f.isConnected() for f in connections.values())

"""Regression probes for the 0.9.79 review. No broker or delivery integrations."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from zargar.brokers.base import ExecReport
from zargar.brokers.ibkr import IBKRBroker
from zargar.domain import new_id
from zargar.models import Event, Execution, ExecutionEvidence, Order, Portfolio, Position
from zargar.portfolio import PositionKeeper
from .test_ibkr_adapter import FakeIB, _broker, _fill
from .test_v09_live_safety import _book


async def test_a10_commit_failure_then_restart_and_duplicate_replay(engine, monkeypatch):
    pid = await _book(engine, "paper", 1000)
    await engine.positions.apply_fill(pid, "QST", "STK", "BUY", 2, 40, 0)
    oid = new_id()
    async with engine.sf() as s, s.begin():
        s.add(
            Order(
                id=oid,
                portfolio_id=pid,
                symbol="QST",
                side="SELL",
                qty=2,
                status="ACCEPTED",
                order_type="LMT",
            )
        )
    report = ExecReport(
        kind="fill",
        exec_id=new_id(),
        order_id=oid,
        fill_price=50,
        fill_qty=1,
        commission=0.25,
        evidence={"venue": "ibkr", "account": "DU123"},
    )
    commit = AsyncSession.commit

    async def fail_after_flush(s):
        await s.flush()
        if await s.get(Execution, report.exec_id) is not None:
            assert (await s.get(Portfolio, pid)).cash == 969.75
            assert engine.positions.portfolio(pid)["cash"] == 920
            raise RuntimeError("injected order commit failure")
        await commit(s)

    async def verify(expected_qty, cash, pnl, n):
        async with engine.sf() as s:
            assert (await s.get(Portfolio, pid)).cash == cash
            pos = await s.scalar(select(Position).where(Position.portfolio_id == pid))
            assert (pos.qty, pos.realized_pnl) == (expected_qty, pnl)
            assert (await s.get(Order, oid)).filled_qty == n
            assert bool(await s.get(Execution, report.exec_id)) == bool(n)
            assert bool(await s.get(ExecutionEvidence, report.exec_id)) == bool(n)
            events = (
                await s.scalars(select(Event).where(Event.type == "OrderFill", Event.aggregate_id == oid))
            ).all()
            assert len(events) == n
        assert engine.orders._positions.portfolio(pid)["cash"] == cash
        assert engine.orders._positions.position_qty(pid, "QST", "STK") == expected_qty

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", fail_after_flush)
        with pytest.raises(RuntimeError, match="injected order commit failure"):
            await engine.orders.on_report(report)
    await verify(2, 920, 0, 0)
    for _ in range(2):
        rebuilt = PositionKeeper(engine.sf, engine.bus, engine.journal, engine.quotes)
        await rebuilt.load()
        monkeypatch.setattr(engine.orders, "_positions", rebuilt)
        await asyncio.gather(engine.orders.on_report(report), engine.orders.on_report(report))
        await verify(1, 969.75, 10, 1)
        assert rebuilt.positions_list(pid)[0]["feesPaid"] == 0.25


async def test_a10_adapter_does_not_mark_failed_dispatch_delivered():
    b, _ = await _broker(FakeIB())
    try:
        b.on_report = AsyncMock(side_effect=[RuntimeError("rollback"), None])
        fill = _fill("test-retry", commission=1)
        with pytest.raises(RuntimeError):
            await b._emit_fill("o1", fill)
        assert await b._emit_fill("o1", fill)
        assert not await b._emit_fill("o1", fill)
        assert b.on_report.await_count == 2
    finally:
        await b.stop()


async def test_a1_refuse_swapped_and_multiple_accounts_alert_once_per_episode(engine, monkeypatch):
    alert = AsyncMock()
    monkeypatch.setattr("zargar.desk_alert.escalate", alert)
    monkeypatch.setattr(engine, "_paired", True)
    for paper, expected, wrong in ((True, "DU123", "U101"), (False, "U101", "DU123")):
        fake = FakeIB()
        fake.managedAccounts = lambda: [wrong]
        b = IBKRBroker(
            "localhost",
            4002 if paper else 4001,
            17,
            None,
            ib_factory=lambda: fake,
            on_state=lambda kind, data: engine._ibkr_state(kind, data, paper=paper),
        )
        b.expected_account = expected
        monkeypatch.setattr(engine, "paper_ibkr" if paper else "ibkr", b)
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await b._connect()
        assert not b.connected and not fake.placed
        fake.managedAccounts = lambda: [expected]
        await b._connect()
        await b.stop()
        fake.managedAccounts = lambda: [expected, wrong]
        with pytest.raises(RuntimeError):
            await b._connect()
        assert not b.connected
    assert alert.await_count == 4
    async with engine.sf() as s:
        rows = (await s.scalars(select(Event).where(Event.type == "GatewayIdentityRefused"))).all()
        assert sorted(r.payload["gateway"] for r in rows) == ["live", "live", "paper", "paper"]
        assert all(set(r.payload) == {"gateway", "port"} for r in rows)


async def test_a2_named_summary_rejects_bad_and_duplicate_cash():
    fake = FakeIB()
    b, _ = await _broker(fake)

    def row(tag, value, currency="USD"):
        return NS(tag=tag, value=value, currency=currency, account="DU123")

    try:
        for bad in ("inf", "-Inf", "nan", "bad", None, "1e900"):
            for tag in ("CashBalance", "$LEDGER-CashBalance", "SettledCash", "$LEDGER-SettledCash"):
                fake.accountSummaryAsync = AsyncMock(
                    return_value=[row("CashBalance", 20, "CAD"), row(tag, bad)]
                )
                assert await b.account_state() is None
        for tag in ("CashBalance", "SettledCash"):
            fake.accountSummaryAsync = AsyncMock(
                return_value=[row("CashBalance", 20, "CAD"), row(tag, 500), row("$LEDGER-" + tag, 500, "usd")]
            )
            assert await b.account_state() is None
        fake.accountSummaryAsync = AsyncMock(
            return_value=[row("CashBalance", -1.25), row("CashBalance", 10, "CAD")]
        )
        assert (await b.account_state())["cashByCurrency"] == {"USD": -1.25, "CAD": 10}
    finally:
        await b.stop()


async def test_b1_stale_one_side_reconnect_and_invalid_sync_isolation(engine, monkeypatch):
    live, paper = await _book(engine, "live"), await _book(engine, "paper")
    await engine.settings.set("ibkr.portfolio_id", live)
    await engine.settings.set("ibkr.paper_portfolio_id", paper)
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(engine.config, "quote_source", "yahoo")
    monkeypatch.setattr(engine, "feed", NS(stop=engine.feed.stop))
    monkeypatch.setattr("zargar.desk_alert.escalate", AsyncMock())
    for is_paper, pid in ((False, live), (True, paper)):
        account = "DU123" if is_paper else "U100"
        gateway = NS(
            bound_portfolio=pid,
            expected_account=account,
            connected=True,
            caught_up=True,
            identity_ok=lambda: True,
            account_kind=lambda k=is_paper: "paper" if k else "live",
            stop=AsyncMock(),
            catch_up=AsyncMock(return_value={"ok": True}),
            account_state=AsyncMock(
                return_value=dict(
                    cash=234, account=account, positions=[], settledCash=234, cashByCurrency={"USD": 234}
                )
            ),
        )
        monkeypatch.setattr(engine, "paper_ibkr" if is_paper else "ibkr", gateway)
        assert await engine.sync_ibkr_account(paper=is_paper)
    for is_paper, pid, other in ((False, live, paper), (True, paper, live)):
        broker = engine.paper_ibkr if is_paper else engine.ibkr
        pf = engine.positions.portfolio(pid)
        other_pf = engine.positions.portfolio(other)
        stamp, settled, view = engine._gateway_snapshots[is_paper]
        engine._gateway_snapshots[is_paper] = (stamp - dt.timedelta(hours=8), settled, view)
        assert "stale" in engine.gateway_block(pf)
        assert not engine.gateway_block(other_pf)
        await engine._ibkr_state("link_lost", {"code": 1100}, paper=is_paper)
        assert not broker.caught_up and engine.gateway_block(pf)
        assert not engine.gateway_block(other_pf)
        await engine._ibkr_state("link_restored", {"code": 1102}, paper=is_paper)
        assert broker.caught_up and not engine.gateway_block(pf)
        assert not engine.gateway_block(other_pf)
        broker.account_state.return_value["cashByCurrency"]["USD"] = float("inf")
        assert await engine.sync_ibkr_account(paper=is_paper) is None
        assert engine.gateway_block(pf) and not engine.gateway_block(other_pf)
        assert pf["cash"] == 234
        broker.account_state.return_value["cashByCurrency"]["USD"] = 234
        assert await engine.sync_ibkr_account(paper=is_paper)


async def test_a3_late_report_replay_after_rebind_only_books_once(engine):
    from zargar.brokers.pair import bind

    paper = await _book(engine, "paper", 200)
    live = await _book(engine, "live", 800)
    oid = new_id()
    async with engine.sf() as session, session.begin():
        session.add(
            Order(
                id=oid,
                portfolio_id=paper,
                symbol="RST",
                side="BUY",
                qty=1,
                order_type="LMT",
                status="ACCEPTED",
            )
        )
    gateway = NS()
    bind(engine, gateway, paper, "DU123")
    delayed_callback = gateway.on_report
    bind(engine, gateway, live, "U123")
    fill = ExecReport(
        kind="fill",
        order_id=oid,
        exec_id=new_id(),
        fill_qty=1,
        fill_price=10,
        commission=1,
        evidence={"account": "DU123", "venue": "ibkr"},
    )
    await gateway.on_report(fill)
    assert engine.positions.portfolio(paper)["cash"] == 200
    bind(engine, gateway, paper, "DU123")
    await asyncio.gather(gateway.on_report(fill), delayed_callback(fill))
    assert engine.positions.portfolio(paper)["cash"] == 189
    assert engine.positions.portfolio(live)["cash"] == 800
    async with engine.sf() as s:
        assert len((await s.scalars(select(Execution).where(Execution.order_id == oid))).all()) == 1


async def test_a5_scout_paper_route_rejects_manual_and_accepts_reduction(engine, monkeypatch):
    from zargar.orders import OrderIntent
    from zargar.domain import Quote

    pid = await _book(engine, "paper", 2000)
    for name, value in (
        ("ibkr.paper_portfolio_id", pid),
        ("techniques.scout.paper_portfolio_id", pid),
        ("techniques.scout.paper_enabled", True),
        ("trading.paper_mode", "scout"),
    ):
        await engine.settings.set(name, value)
    await engine.positions.apply_fill(pid, "QST", "STK", "BUY", 1, 10, 0)
    engine.quotes.on_quote(Quote(symbol="QST", bid=9.99, ask=10, last=10, bid_size=500, ask_size=500))
    monkeypatch.setattr(engine.orders, "_ensure_symbol", AsyncMock())
    monkeypatch.setattr(engine.orders, "paired", True)
    monkeypatch.setattr(engine.orders, "gateway_block", lambda p: None)
    venue = NS(connected=True, account_kind=lambda: "paper", submit=AsyncMock())
    monkeypatch.setattr(engine.orders, "_executor_for", lambda p: venue)
    base = dict(portfolio_id=pid, symbol="QST", sec_type="STK", qty=1, order_type="LMT", limit_price=10)
    denied = await engine.orders.place(OrderIntent(**base, side="BUY", source="manual"))
    assert denied["status"] == "REJECTED_RISK" and "restricted to Scout" in denied["rejectReason"]
    assert venue.submit.await_count == 0
    out = await engine.orders.place(OrderIntent(**base, side="SELL", reduce_only=True))
    assert out["status"] == "SUBMITTED"
    assert venue.submit.await_count == 1 and venue.submit.await_args.args[0].preflight is None


async def test_a10_duplicate_without_evidence_uses_one_fill(engine, monkeypatch):
    pid = await _book(engine, "sim", 500)
    oid = new_id()
    async with engine.sf() as s, s.begin():
        s.add(Order(id=oid, symbol="NOS", side="BUY", qty=2, order_type="LMT",
                    portfolio_id=pid, status="ACCEPTED"))
    report = ExecReport(kind="fill", order_id=oid, exec_id=new_id(), fill_price=12, fill_qty=2, commission=1)
    await asyncio.gather(engine.orders.on_report(report), engine.orders.on_report(report))
    assert engine.positions.position_qty(pid, "NOS", "STK") == 2
    assert engine.positions.portfolio(pid)["cash"] == 475
    async with engine.sf() as s:
        assert (await s.get(Order, oid)).filled_qty == 2
        assert (await s.get(Portfolio, pid)).cash == 475
        assert await s.get(ExecutionEvidence, report.exec_id) is None
        assert len((await s.scalars(select(Event).where(Event.type == "OrderFilled",
                                                      Event.aggregate_id == oid))).all()) == 1

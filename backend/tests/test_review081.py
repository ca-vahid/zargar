"""Independent 0.9.80 review reproductions. Local stubs and disposable Postgres only."""

import asyncio
import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from zargar.brokers.ibkr import IBKRBroker
from zargar.brokers.snaptrade import _Tracked
from zargar.models import Event, Execution, Order, Portfolio
from .snaptrade_stub import StubSnapTrade
from .test_ibkr_adapter import FakeIB
from .test_snaptrade_executor import make_broker, seed_order
from .test_v09_live_safety import _book


async def test_a2_duplicate_balance_alerts_once_per_book_and_recovers(engine, monkeypatch):
    alert = AsyncMock(return_value={"toast": True, "push": True, "telegram": False})
    monkeypatch.setattr("zargar.desk_alert.escalate", alert)
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(engine.config, "quote_source", "yahoo")
    monkeypatch.setattr(engine, "feed", NS(stop=engine.feed.stop))
    books = {}
    for paper, kind, account in [(False, "live", "U101"), (True, "paper", "DU101")]:
        pid = await _book(engine, kind, 123)
        books[paper] = pid
        await engine.settings.set("ibkr.paper_portfolio_id" if paper else "ibkr.portfolio_id", pid)
        fake = FakeIB()
        fake.managedAccounts = lambda a=account: [a]
        fake.positions = lambda: []
        fake.accountSummaryAsync = AsyncMock(
            return_value=[NS(account=account, tag="CashBalance", currency="USD", value="500")]
        )
        b = IBKRBroker("localhost", 4002 if paper else 4001, 17, None, ib_factory=lambda f=fake: f)
        b.bound_portfolio, b.expected_account = pid, account
        monkeypatch.setattr(engine, "paper_ibkr" if paper else "ibkr", b)
        await b.start()
        assert await engine.sync_ibkr_account(paper=paper)
    for paper in (False, True):
        b = engine.paper_ibkr if paper else engine.ibkr
        b._ib.accountSummaryAsync.return_value.append(
            NS(account=b.expected_account, tag="$LEDGER-CashBalance", currency="usd", value="500")
        )
        for _ in range(2):
            assert await engine.sync_ibkr_account(paper=paper) is None
            assert paper not in engine._gateway_snapshots
            pf = engine.positions.portfolio(books[paper])
            assert pf["cash"] == 500 and engine.gateway_block(pf)
        if not paper:
            assert not engine.gateway_block(engine.positions.portfolio(books[True]))
    assert alert.await_count == 2
    assert {x.kwargs["tag"] for x in alert.await_args_list} == {"ibkr-live-sync", "ibkr-paper-sync"}
    async with engine.sf() as s:
        events = (await s.scalars(select(Event).where(Event.type == "IbkrSyncSkipped"))).all()
        assert len(events) == 4
        for event in events:
            assert event.payload["portfolioId"] == event.portfolio_id
            assert "duplicate" in event.payload["reason"] and "U101" not in str(event.payload)
    engine.ibkr._ib.accountSummaryAsync.return_value.pop()
    assert await engine.sync_ibkr_account()
    assert not engine.ibkr.last_sync_refusal
    assert not engine.gateway_block(engine.positions.portfolio(books[False]))
    monkeypatch.setattr(engine, "_ibkr_unreflected_buys", AsyncMock(return_value=float("nan")))
    assert await engine.sync_ibkr_account() is None
    assert alert.await_count == 3
    assert "unreflected" in alert.await_args.args[2]
    assert await engine.sync_ibkr_account(paper=True) is None
    assert alert.await_count == 3


async def test_a1_failed_identity_notification_is_retried():
    fake = FakeIB()
    notify = AsyncMock(side_effect=[RuntimeError("temporary"), None])
    b = IBKRBroker("localhost", 4001, 17, None, ib_factory=lambda: fake, on_state=notify)
    b.expected_account = "U101"
    for _ in range(3):
        with pytest.raises(RuntimeError):
            await b._connect()
    assert notify.await_count == 2 and not b.connected
    await b.stop()


async def test_a2_failed_delivery_does_not_mute_episode(engine, monkeypatch):
    pid = await _book(engine, "paper")
    # During startup a configured Telegram bot may not be attached yet.
    monkeypatch.setattr(engine.config, "telegram_bot_token", "fixture")
    monkeypatch.setattr(engine.config, "telegram_chat_id", "fixture")
    await engine.settings.set("telegram.enabled", True)
    escalate = AsyncMock(side_effect=[
        RuntimeError("failed"),
        {"toast": True, "push": False, "telegram": False},
        {"toast": True, "push": False, "telegram": True},
    ])
    monkeypatch.setattr("zargar.desk_alert.escalate", escalate)
    for _ in range(4):
        await engine._sync_refused(True, pid, "invalid cash snapshot")
    assert escalate.await_count == 3


async def test_a2_no_remote_can_latch_a_toast_without_promising_retained_cash(engine, monkeypatch):
    pid = await _book(engine, "paper")
    alert = AsyncMock(return_value={"toast": True, "push": False, "telegram": False})
    monkeypatch.setattr("zargar.desk_alert.escalate", alert)
    for _ in range(2):
        await engine._sync_refused(True, pid, "account changed during level-set")
    assert alert.await_count == 1
    message = alert.await_args.args[2].lower()
    assert "account changed during level-set" in message and "retained" not in message


async def test_a2_push_retries_failed_ticket_and_rearms_before_generic_dedupe_expires(engine, monkeypatch):
    pid = await _book(engine, "paper")
    post = AsyncMock(side_effect=[[{"status": "error"}], [{"status": "ok"}], [{"status": "ok"}]])
    monkeypatch.setattr(engine.push, "_post_expo", post)
    await engine.settings.set("mobile.push_subscriptions", [
        {"kind": "expo", "endpoint": "fixture", "token": "fixture"}
    ], journal=False)
    await engine._sync_refused(True, pid, "invalid cash snapshot")
    assert True not in engine._sync_alerted
    for _ in range(2):
        await engine._sync_refused(True, pid, "invalid cash snapshot")
    assert post.await_count == 2 and True in engine._sync_alerted
    monkeypatch.setattr(engine, "_sync_gateway", AsyncMock(return_value={"cash": 50}))
    assert await engine.sync_ibkr_account(paper=True)
    await engine._sync_refused(True, pid, "invalid cash snapshot")
    assert post.await_count == 3


async def test_a2_telegram_needs_transport_and_api_acceptance():
    import httpx

    from zargar.approvals.telegram import TelegramBot
    from zargar.desk_alert import escalate

    eng = NS(bus=NS(publish=lambda *_: None))
    eng.telegram = TelegramBot(eng, "fixture", "fixture")
    eng.telegram._client = NS(post=AsyncMock(side_effect=[
        httpx.ReadTimeout("offline"),
        httpx.Response(503, json={"ok": True}),
        httpx.Response(200, json={"ok": False}),
        httpx.Response(200, text="unavailable"),
        httpx.Response(200, json={"ok": True}),
    ]))
    for accepted in [False, False, False, False, True]:
        sent = await escalate(eng, "IBKR paper sync refused", "invalid cash snapshot", tag="ibkr-paper-sync")
        assert sent == {"toast": True, "push": False, "telegram": accepted}


async def test_a2_transient_grace_only_delays_paging_and_resets_per_gateway(engine, monkeypatch):
    pid = await _book(engine, "paper")
    live = await _book(engine, "live")
    await engine.settings.set("ibkr.paper_portfolio_id", pid)
    monkeypatch.setattr(engine.config, "quote_source", "yahoo")
    monkeypatch.setattr(engine, "feed", NS(stop=engine.feed.stop))
    monkeypatch.setattr(engine, "_paired", True)
    broker = NS(
        connected=True, caught_up=True, bound_portfolio=pid, expected_account="DU101",
        account_kind=lambda: "paper", identity_ok=lambda: True, stop=AsyncMock(),
        account_state=AsyncMock(), last_sync_refusal="account summary timed out",
    )
    monkeypatch.setattr(engine, "paper_ibkr", broker)
    alert = AsyncMock(return_value={"toast": True, "push": True, "telegram": False})
    monkeypatch.setattr("zargar.desk_alert.escalate", alert)
    for episode in range(2):
        broker.account_state.return_value = {"account": "DU101", "cash": 500, "positions": []}
        assert await engine.sync_ibkr_account(paper=True)
        assert not engine.gateway_block(engine.positions.portfolio(pid))
        broker.account_state.return_value = None
        assert await engine.sync_ibkr_account(paper=True) is None
        assert True not in engine._gateway_snapshots and engine.gateway_block(engine.positions.portfolio(pid))
        async with engine.sf() as s:
            skipped = (await s.scalars(select(Event).where(
                Event.type == "IbkrSyncSkipped", Event.portfolio_id == pid
            ))).all()
            assert len(skipped) == 4 * episode + 1
        await engine._sync_refused(False, live, "account summary unavailable")
        assert await engine.sync_ibkr_account(paper=True) is None
        assert alert.await_count == episode
        assert await engine.sync_ibkr_account(paper=True) is None
        assert alert.await_count == episode + 1
        assert alert.await_args.kwargs["tag"] == "ibkr-paper-sync"
        assert alert.await_args.kwargs["level"] == "critical"
        assert await engine.sync_ibkr_account(paper=True) is None
        assert alert.await_count == episode + 1
    await engine._sync_refused(False, live, "account summary unavailable")
    assert alert.await_count == 3 and alert.await_args.kwargs["tag"] == "ibkr-live-sync"


async def test_b1_snapshot_boundaries_and_future_clock(engine, monkeypatch):
    pid = await _book(engine, "paper")
    pf = engine.positions.portfolio(pid)
    await engine.settings.set("ibkr.paper_portfolio_id", pid)
    monkeypatch.setattr(engine.config, "quote_source", "yahoo")
    monkeypatch.setattr(engine, "feed", NS(stop=engine.feed.stop))
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(
        engine,
        "paper_ibkr",
        NS(
            connected=True,
            caught_up=True,
            bound_portfolio=pid,
            account_kind=lambda: "paper",
            identity_ok=lambda: True,
            stop=AsyncMock(),
        ),
    )
    for interval, ttl in [(30, 120), (90, 180)]:
        await engine.settings.set("ibkr.sync_seconds", interval)
        for age in (ttl - 1, ttl + 1, -10):
            ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=age)
            engine._gateway_snapshots[True] = (ts, True, {"portfolioId": pid})
            engine._paper_observation = {"portfolioId": pid, "syncedAt": ts.isoformat()}
            assert (engine.gateway_block(pf) is None) == (age == ttl - 1)
            assert (engine.paper_observation(pid) is not None) == (age == ttl - 1)


async def test_a10_snaptrade_retry_identical_executed_row(engine):
    b, _, _ = make_broker(engine.sf, StubSnapTrade())
    t = _Tracked("test", "fixture", "client", broker_order_id="bo-1")
    b._tracked[t.order_id] = t
    b.on_report = AsyncMock(side_effect=[RuntimeError("order commit failed"), None])
    row = {"status": "EXECUTED", "filled_quantity": 2, "execution_price": 105}
    with pytest.raises(RuntimeError):
        await b._apply_row(t, row)
    assert (t.cum, t.avg) == (0, 0) and t.order_id in b._tracked
    await b._apply_row(t, row)
    fills = [c.args[0] for c in b.on_report.await_args_list]
    assert len(fills) == 2 and fills[0].exec_id == fills[1].exec_id
    assert (t.cum, t.avg) == (2, 105) and t.order_id not in b._tracked


async def test_a10_snaptrade_commit_failure_then_larger_poll(engine, monkeypatch):
    b, _, _ = make_broker(engine.sf, StubSnapTrade())
    pid = await _book(engine, "live", 1000)
    await seed_order(engine.sf, "example", pid, broker_order_id="bo-2")
    t = _Tracked("example", "fixture", "client", broker_order_id="bo-2")
    b._tracked[t.order_id] = t
    b.on_report = engine.orders.on_report
    first = {"status": "PARTIAL", "filled_quantity": 1, "execution_price": 100}
    final = {"status": "EXECUTED", "filled_quantity": 2, "execution_price": 105}

    async def abort(s):
        await s.flush()
        raise RuntimeError("before commit")

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", abort)
        with pytest.raises(RuntimeError, match="before commit"):
            await b._apply_row(t, first)
    assert t.cum == 0 and engine.positions.portfolio(pid)["cash"] == 1000
    await b._apply_row(t, final)
    async with engine.sf() as session:
        fills = (await session.scalars(select(Execution).where(Execution.order_id == "example"))).all()
        assert sorted((r.qty, r.price) for r in fills) == [(1, 100), (1, 110)]
        assert (await session.get(Portfolio, pid)).cash == 790
        assert (await session.get(Order, "example")).status == "FILLED"
    assert not b._tracked


async def test_a10_snaptrade_terminal_cancel_waits_for_ack(engine):
    b, _, _ = make_broker(engine.sf, StubSnapTrade())
    t = _Tracked("test", "fixture", "client", broker_order_id="bo-1")
    b._tracked[t.order_id] = t
    b.on_report = AsyncMock(side_effect=[None, RuntimeError("failed"), None])
    row = {"status": "PARTIAL_CANCELED", "filled_quantity": 1, "execution_price": 10}
    with pytest.raises(RuntimeError):
        await b._apply_row(t, row)
    assert t.cum == 1 and t.order_id in b._tracked
    await b._apply_row(t, row)
    assert [a.args[0].kind for a in b.on_report.await_args_list] == ["fill", "cancelled", "cancelled"]
    assert not b._tracked


async def test_a10_retry_survives_missing_next_row_and_poll_backoff(engine):
    stub = StubSnapTrade()
    b, _, _ = make_broker(engine.sf, stub)
    t = _Tracked("test", "acct-1", "client", broker_order_id="bo-1")
    b._tracked[t.order_id] = t
    b.on_report = AsyncMock(side_effect=[RuntimeError("receiver failed"), None])
    stub.recent_orders["acct-1"] = [
        dict(brokerage_order_id="bo-1", status="EXECUTED", filled_quantity=2, execution_price=100)
    ]
    with pytest.raises(RuntimeError):
        await b.poll_once()
    assert t.cum == 0 and t.order_id in b._tracked
    stub.recent_orders["acct-1"] = []
    b._poll_not_before["acct-1"] = float("inf")
    await b.poll_once()
    assert not b._tracked and t.cum == 2 and t.avg == 100
    assert b.on_report.await_count == 2
    assert b.on_report.await_args_list[0].args == b.on_report.await_args_list[1].args


async def test_a10_concurrent_snaptrade_rows_only_advance_once(engine):
    b, _, _ = make_broker(engine.sf, StubSnapTrade())
    t = _Tracked("test", "fixture", "client", broker_order_id="bo-1")
    b._tracked[t.order_id] = t
    started = asyncio.Event()
    release = asyncio.Event()
    observed = []

    async def sink(report):
        observed.append(report)
        started.set()
        await release.wait()

    b.on_report = sink
    row = dict(status="EXECUTED", filled_quantity=2, execution_price=42)
    first = asyncio.create_task(b._apply_row(t, row))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert t.cum == t.avg == 0 and t.order_id in b._tracked
        second = asyncio.create_task(b._apply_row(t, row))
    finally:
        release.set()
    await asyncio.gather(first, second)
    assert len(observed) == 1 and t.cum == 2 and not b._tracked


async def test_a10_snaptrade_restart_restores_average_and_refuses_incomplete_execution(engine):
    from zargar.domain import new_id

    b, collector, _ = make_broker(engine.sf, StubSnapTrade())
    oid = new_id()
    pid = await _book(engine, "live", 1000)
    await seed_order(
        engine.sf,
        oid,
        pid,
        status="PARTIALLY_FILLED",
        filled_qty=1.0,
        avg_fill_price=100.0,
        broker_order_id="bo-3",
    )
    await b._resume_tracking()
    t = b._tracked[oid]
    assert (t.cum, t.avg) == (1.0, 100.0)
    for quantity, price in [(0, 0), (2, "nan"), (2, 0), ("bad", 10), (2, 5)]:
        await b._apply_row(t, dict(status="EXECUTED", filled_quantity=quantity, execution_price=price))
        assert (t.cum, t.avg) == (1.0, 100.0) and b._tracked[oid] is t and not collector.fills()
    await b._apply_row(t, dict(status="EXECUTED", filled_quantity=2.0, execution_price=105.0))
    assert [(f.fill_qty, f.fill_price) for f in collector.fills()] == [(1, 110)]
    assert oid not in b._tracked


async def test_a2_configured_gateway_losing_its_portfolio_is_not_a_probe(engine, monkeypatch):
    pid = await _book(engine, "paper", 123)
    b = NS(connected=True, bound_portfolio=pid, caught_up=True, stop=AsyncMock())
    monkeypatch.setattr(engine, "_paired", True)
    monkeypatch.setattr(engine, "paper_ibkr", b)
    notify = AsyncMock(return_value={"toast": True, "push": True, "telegram": False})
    monkeypatch.setattr("zargar.desk_alert.escalate", notify)
    await engine.settings.set("ibkr.paper_portfolio_id", "")
    assert await engine.sync_ibkr_account(paper=True) is None
    assert notify.await_count == 1
    assert "missing or invalid portfolio binding" in notify.await_args.args[2]
    b.bound_portfolio = ""
    engine._sync_alerted.clear()
    assert await engine.sync_ibkr_account(paper=True) is None
    assert notify.await_count == 1

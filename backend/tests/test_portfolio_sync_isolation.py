"""Broker projection regressions. Deterministic interleavings, fake Gateways, disposable DB."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from zargar import events as ev
from zargar.engine import Engine
from zargar.models import Event, Execution, Portfolio, Position

from .conftest import make_test_config
from .test_v09_live_safety import _book


@pytest.fixture
async def rig(fresh_db, monkeypatch):
    # No engine startup, background tasks, transports or actual broker orders.
    e = Engine(make_test_config(ibkr_paper_port=4002))
    monkeypatch.setattr("zargar.desk_alert.escalate", AsyncMock(return_value={"toast": True}))
    try:
        live, paper = await _book(e, "live", 1000), await _book(e, "paper", 1000)
        await e.settings.set("ibkr.portfolio_id", live, journal=False)
        await e.settings.set("ibkr.paper_portfolio_id", paper, journal=False)
        for pid, role, account in [(live, "live", "U100"), (paper, "paper", "DU101")]:
            await e.positions.day_start_equity(pid)
            gateway = NS(bound_portfolio=pid, expected_account=account, connected=True, caught_up=True,
                         identity_ok=lambda: True, account_kind=lambda kind=role: kind,
                         account_state=AsyncMock(return_value={
                             "cash": 1000, "cashByCurrency": {"USD": 1000}, "account": account,
                             "settledCash": 1000, "positions": []}))
            if role == "live":
                e.ibkr = gateway
            else:
                e.paper_ibkr = gateway
        yield e, live, paper
    finally:
        await e.db.dispose()


def holding(symbol, qty=2):
    return {"symbol": symbol, "secType": "STK", "qty": qty, "avgCost": 20.0, "price": 20.0, "currency": "USD"}


async def stored(e, pid):
    async with e.sf() as s:
        cash = (await s.get(Portfolio, pid)).cash
        positions = (await s.scalars(select(Position).where(Position.portfolio_id == pid))).all()
        events = (await s.scalars(select(Event.type).where(Event.portfolio_id == pid))).all()
    return cash, {p.symbol: p.qty for p in positions}, sorted(events)


async def test_new_position_in_another_book_during_sync_does_not_break_projection(rig, monkeypatch):
    e, live, paper = rig
    pk = e.positions
    original = AsyncSession.execute
    reached, resume = asyncio.Event(), asyncio.Event()

    async def interleave(s, statement, *args, **kw):
        rows = await original(s, statement, *args, **kw)
        if not reached.is_set() and statement.column_descriptions[0].get("entity") is Position:
            reached.set()
            await asyncio.wait_for(resume.wait(), 5)
        return rows

    monkeypatch.setattr(AsyncSession, "execute", interleave)
    e.paper_ibkr.account_state.return_value["positions"] = [holding("ALFA")]
    task = asyncio.create_task(e.sync_ibkr_account(paper=True))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        # A different book must be able to fill while the paper DB transaction is suspended.
        await asyncio.wait_for(pk.apply_fill(live, "BRVO", "STK", "BUY", 1, 25, 0), 5)
    finally:
        resume.set()
        await task
    assert (await stored(e, live))[:2] == (975, {"BRVO": 1})
    assert (await stored(e, paper))[:2] == (1000, {"ALFA": 2})
    assert pk.position_qty(live, "ALFA") == pk.position_qty(paper, "BRVO") == 0
    assert e.paper_observation(paper)["holdings"] == {"ALFA": 2}


async def test_failed_commit_keeps_previous_balance_positions_and_anchor_and_retry_applies_once(rig, monkeypatch):
    e, _, pid = rig
    pk = e.positions
    await pk.sync_portfolio_state(pid, cash=960, positions=[holding("ALFA")])
    before = await stored(e, pid)
    original = AsyncSession.commit
    observed = []

    async def fail_once(s):
        if not observed:
            await s.flush()
            observed.append((pk.portfolio(pid)["cash"], pk.position_qty(pid, "ALFA"), pk.position_qty(pid, "NEW")))
            raise RuntimeError("injected commit failure")
        await original(s)

    monkeypatch.setattr(AsyncSession, "commit", fail_once)
    with pytest.raises(RuntimeError, match="injected"):
        await pk.sync_portfolio_state(pid, cash=1010, positions=[holding("NEW")])
    assert observed == [(960, 2, 0)]
    assert pk.portfolio(pid)["cash"] == 960
    assert pk.position_qty(pid, "ALFA") == 2 and pk.position_qty(pid, "NEW") == 0
    assert await pk.day_start_equity(pid) == 1000
    assert await stored(e, pid) == before
    for _ in range(2):
        await pk.sync_portfolio_state(pid, cash=1010, positions=[holding("NEW")])
    cash, positions, events = await stored(e, pid)
    assert cash == 1010 and positions == {"ALFA": 0, "NEW": 2}
    assert events.count(ev.DAY_ANCHOR_SHIFTED) == 1 and events.count(ev.BROKER_SYNC) == 2
    assert await pk.day_start_equity(pid) == pytest.approx(1050)


async def test_uncommitted_position_change_cannot_escape_a_failed_journal_stage(rig, monkeypatch):
    e, _, pid = rig
    pk = e.positions
    before = await stored(e, pid)
    stage = e.journal.stage

    def fail(s, name, *args, **kwargs):
        if name == ev.POSITION_RECONCILED:
            raise RuntimeError("injected journal failure")
        return stage(s, name, *args, **kwargs)

    monkeypatch.setattr(e.journal, "stage", fail)
    with pytest.raises(RuntimeError, match="injected journal"):
        await pk.sync_portfolio_state(pid, cash=950, positions=[holding("NEW")])
    assert await stored(e, pid) == before
    assert pk.position_qty(pid, "NEW") == 0 and pk.portfolio(pid)["cash"] == 1000
    assert await pk.day_start_equity(pid) == 1000


async def test_fill_while_gateway_reads_discards_older_snapshot_and_preserves_other_side(rig):
    e, live, paper = rig
    await e.sync_ibkr_account()
    await e.sync_ibkr_account(paper=True)
    old = e.paper_ibkr.account_state.return_value
    live_snapshot = e._gateway_snapshots[False]
    prior = e._gateway_cash[paper]

    async def stale(**kwargs):
        await e.positions.apply_fill(paper, "NEW", "STK", "BUY", 2, 20, 0)
        return {**old, "cashByCurrency": {"USD": 900}, "cash": 900, "settledCash": 900}

    e.paper_ibkr.account_state.side_effect = stale
    assert await e.sync_ibkr_account(paper=True) is None
    assert (await stored(e, paper))[:2] == (960, {"NEW": 2})
    assert e.positions.portfolio(paper)["cash"] == 960 and e.positions.position_qty(paper, "NEW") == 2
    assert e._gateway_cash[paper] == prior
    assert e.paper_observation(paper) is None and True not in e._gateway_snapshots
    assert e._gateway_snapshots[False] == live_snapshot and live_snapshot[2]["portfolioId"] == live
    e.paper_ibkr.account_state.side_effect = None
    e.paper_ibkr.account_state.return_value = {
        **old, "cashByCurrency": {"USD": 960}, "cash": 960, "settledCash": 960, "positions": [holding("NEW")]}
    assert (await e.sync_ibkr_account(paper=True))["spendable"] == 960
    assert e.paper_observation(paper)["holdings"] == {"NEW": 2}


async def test_unknown_debit_read_cannot_validate_a_fresh_gateway_snapshot(rig, monkeypatch):
    e, _, pid = rig
    await e.sync_ibkr_account(paper=True)
    original = AsyncSession.execute

    async def fail(s, stmt, *args, **kw):
        if stmt.column_descriptions[0].get("entity") is Execution:
            raise RuntimeError("simulated ledger outage")
        return await original(s, stmt, *args, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "execute", fail)
        assert await e.sync_ibkr_account(paper=True) is None
        assert True not in e._gateway_snapshots
        assert e.positions.portfolio(pid)["cash"] == 1000
        async with e.sf() as s:
            skipped = await s.scalar(select(Event).where(Event.type == "IbkrSyncSkipped"))
        assert skipped.payload["reason"] == "execution ledger unavailable"
    assert (await e.sync_ibkr_account(paper=True))["spendable"] == 1000


async def test_a_rebind_before_commit_rejects_the_snapshot(rig, monkeypatch):
    e, _, pid = rig
    await e.sync_ibkr_account(paper=True)
    before = await stored(e, pid)
    mark = e._gateway_cash[pid]
    session_read = AsyncSession.execute

    async def change_account(session, statement, *args, **kwargs):
        result = await session_read(session, statement, *args, **kwargs)
        if statement.column_descriptions[0].get("entity") is Position:
            e.paper_ibkr.identity_ok = lambda: False
        return result

    e.paper_ibkr.account_state.return_value.update(
        cash=500, cashByCurrency={"USD": 500}, positions=[holding("NEW")])
    monkeypatch.setattr(AsyncSession, "execute", change_account)
    assert await e.sync_ibkr_account(paper=True) is None
    assert (await stored(e, pid))[:2] == before[:2]
    assert e.positions.portfolio(pid)["cash"] == 1000
    assert e.positions.position_qty(pid, "NEW") == 0
    assert e._gateway_cash[pid] == mark and not e.paper_observation(pid)


async def test_broker_stream_reports_real_sync_and_refusals_independently(rig):
    from zargar import bus as topics

    e, _, _ = rig
    queue, done = e.bus.subscribe(topics.SYSTEM)
    try:
        await e.sync_ibkr_account()
        await e.sync_ibkr_account(paper=True)
        e.ibkr.account_state.return_value["cash"] = float("nan")
        assert await e.sync_ibkr_account() is None
        changes = []
        while not queue.empty():
            msg = queue.get_nowait()
            if msg["kind"] == "broker":
                changes.append(msg["broker"])
        assert changes[0]["ibkr"]["syncedAt"] and changes[0]["paperGateway"]["syncedAt"] is None
        assert changes[1]["paperGateway"]["syncedAt"]
        assert changes[-1]["ibkr"] is None and changes[-1]["ibkrConnected"]
        assert changes[-1]["paperGateway"] == changes[1]["paperGateway"]
    finally:
        done()


async def test_post_commit_subscriber_failure_keeps_new_book_and_audit(rig, monkeypatch):
    e, _, pid = rig

    def bad_subscriber(*args, **kw):
        raise RuntimeError("subscriber offline")

    monkeypatch.setattr(e.bus, "publish", bad_subscriber)
    diff = await e.positions.sync_portfolio_state(pid, cash=975, positions=[holding("NEW")])
    assert diff["cashAfter"] == 975 and e.positions.position_qty(pid, "NEW") == 2
    cash, positions, events = await stored(e, pid)
    assert (cash, positions) == (975, {"NEW": 2})
    assert set(events) == {ev.BROKER_SYNC, ev.POSITION_RECONCILED, ev.DAY_ANCHOR_SHIFTED}

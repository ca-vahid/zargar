"""Post-commit isolation, simulator replay and option expiry regression coverage."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from zargar import bus as topics
from zargar.brokers.base import ExecReport
from zargar.models import Event, Execution, Order, Portfolio
from .test_sim_executor import make_executor, quote, order


async def test_sim_retry_keeps_original_quote_execution_and_oca_sibling():
    sim, collector = make_executor()
    await sim.submit(order(id="one", oca_group="group"))
    await sim.submit(order(id="two", oca_group="group"))
    fail = AsyncMock(side_effect=RuntimeError("commit failed"))
    sim.on_report = fail
    with pytest.raises(RuntimeError, match="commit failed"):
        await sim.on_quote(quote())
    assert sim.working_count == 2 and fail.await_count == 1
    pending = fail.await_args.args[0]
    assert pending.kind == "fill" and pending.order_id == "one"
    sim.on_report = collector
    await asyncio.gather(sim.on_quote(quote(ask=105)), sim.on_quote(quote(ask=106)))
    assert collector.fills() == [pending] and pending.fill_price == 100.02
    assert [r.order_id for r in collector.cancelled()] == ["two"]
    assert not sim.working_count and not sim._oca


async def test_sim_failed_sibling_cancel_does_not_repeat_winner():
    sim, collector = make_executor()
    for name in ("a", "b"):
        await sim.submit(order(id=name, oca_group="bracket"))

    async def sink(report):
        if report.kind == "cancelled":
            raise RuntimeError("no cancel ack")
        await collector(report)

    sim.on_report = sink
    with pytest.raises(RuntimeError):
        await sim.on_quote(quote())
    assert len(collector.fills()) == sim.working_count == 1
    sim.on_report = collector
    await sim.on_quote(quote())
    assert len(collector.fills()) == len(collector.cancelled()) == 1
    assert sim.working_count == 0


async def test_expiry_rollback_replay_and_concurrent_settlement(engine, monkeypatch):
    pid = next(p["id"] for p in engine.positions.portfolios() if p["kind"] == "sim")
    symbol = "XYZ200117C00090000"
    monkeypatch.setattr(engine.options, "_spot", AsyncMock(return_value=100))
    await engine.positions.apply_fill(pid, symbol, "OPT", "BUY", 1, 5, 0)
    before = engine.positions.portfolio(pid)["cash"]
    original = AsyncSession.commit

    async def fail_settlement(s):
        await s.flush()
        if await s.scalar(select(Order).where(Order.source == "settle")):
            assert await s.scalar(select(Execution).where(Execution.symbol == symbol))
            assert (await s.get(Portfolio, pid)).cash == before + 1000
            raise RuntimeError("rollback expiry")
        await original(s)

    with monkeypatch.context() as m:
        m.setattr(AsyncSession, "commit", fail_settlement)
        with pytest.raises(RuntimeError, match="rollback expiry"):
            await engine.options.settle_expired()
    assert engine.positions.position_qty(pid, symbol, "OPT") == 1
    assert engine.positions.portfolio(pid)["cash"] == before
    async with engine.sf() as s:
        assert not await s.scalar(select(Order).where(Order.source == "settle"))
        assert not await s.scalar(select(Event).where(Event.type == "OptionExpired"))
        assert (await s.get(Portfolio, pid)).cash == before
    results = await asyncio.gather(engine.options.settle_expired(), engine.options.settle_expired())
    assert sum(map(len, results)) == 1
    assert await engine.options.settle_expired() == []
    assert engine.positions.position_qty(pid, symbol, "OPT") == 0
    assert engine.positions.portfolio(pid)["cash"] == before + 1000
    async with engine.sf() as s:
        assert len((await s.scalars(select(Execution).where(Execution.symbol == symbol))).all()) == 1
        assert len((await s.scalars(select(Event).where(Event.type == "OptionExpired"))).all()) == 1


async def test_post_commit_publication_failure_preserves_memory_and_other_notifications(engine, monkeypatch):
    pid = next(p["id"] for p in engine.positions.portfolios() if p["kind"] == "sim")
    before = engine.positions.portfolio(pid)["cash"]
    async with engine.sf() as s, s.begin():
        s.add(
            Order(
                id="committed",
                portfolio_id=pid,
                symbol="ABC",
                side="BUY",
                qty=1,
                order_type="LMT",
                status="ACCEPTED",
            )
        )
    monkeypatch.setattr(engine.positions, "publish_fill", Mock(side_effect=RuntimeError("bus fault")))
    original = engine.bus.publish
    pushed = []

    def publish(topic, data):
        if topic in (topics.EXECUTIONS, topics.ORDERS):
            pushed.append(topic)
        return original(topic, data)

    monkeypatch.setattr(engine.bus, "publish", publish)
    report = ExecReport(kind="fill", order_id="committed", fill_qty=1, fill_price=20, commission=1)
    await engine.orders.on_report(report)
    await engine.orders.on_report(report)
    assert engine.positions.portfolio(pid)["cash"] == before - 21
    assert engine.positions.position_qty(pid, "ABC", "STK") == 1
    assert pushed == [topics.EXECUTIONS, topics.ORDERS]
    async with engine.sf() as s:
        assert (await s.get(Order, "committed")).status == "FILLED"
        assert await s.get(Execution, report.exec_id)
        assert (await s.get(Portfolio, pid)).cash == before - 21


async def test_a8_duplicate_query_groups_legacy_and_reexport(engine):
    from pathlib import Path
    from sqlalchemy import text
    from .test_v09_live_safety import _book

    pid = await _book(engine)
    data = dict(source="ibkr_statement", effectiveDate="2000-03-14", symbol="XYZ", cashDelta=0.25)
    async with engine.sf() as s, s.begin():
        s.add(
            Event(type="PortfolioAdjusted", portfolio_id=pid, payload={**data, "statementSha256": "a" * 64})
        )
    await engine.journal.append("PortfolioAdjusted", {**data, "statementSha256": "b" * 64}, portfolio_id=pid)
    path = Path(__file__).resolve().parents[2] / "docs/techniques/scout/verify-statement-repair.sql"
    sql = path.read_text(encoding="utf-8")
    repeated = sql[sql.index("SELECT count(*) AS repeated_distribution_groups") :].split(";")[0]
    async with engine.sf() as s:
        assert await s.scalar(text(repeated)) == 1

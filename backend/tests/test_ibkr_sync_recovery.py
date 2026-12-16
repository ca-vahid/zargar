"""No network. Synthetic IBKR replay, transport and position responses only."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from .test_ibkr_adapter import FakeIB, _broker, _fill


async def test_failed_execution_lookup_cannot_finish_replay_or_forget_omitted_execution():
    pending = _fill("offline", commission=1.0)
    fake = FakeIB(executions=[pending])
    seen = AsyncMock(side_effect=[RuntimeError("ledger temporarily offline"), False])
    broker, reports = await _broker(fake, seen=seen)
    try:
        assert not reports and not broker.caught_up
        assert broker._catch_up_task and not broker._catch_up_task.done()
        fake._executions = []
        assert (await broker.catch_up())["ok"] is False
        fake._executions = [pending]
        assert (await broker.catch_up())["replayed"] == 1
        assert (await broker.catch_up())["replayed"] == 0
        assert [r.exec_id for r in reports] == ["ibkr:offline"]
    finally:
        await broker.stop()


async def test_live_callback_failure_blocks_fresh_sync_then_replays_once(monkeypatch):
    fake = FakeIB()
    broker, reports = await _broker(fake)
    try:
        fill = _fill("delayed", commission=1)
        fake._executions = [fill]
        retry = broker._schedule_catch_up_retry
        monkeypatch.setattr(broker, "_schedule_catch_up_retry", lambda: retry(every_s=0.04))
        notified = asyncio.Event()
        on_report = broker.on_report

        async def notify(kind, payload):
            if kind == "replay_pending":
                notified.set()

        failed = False

        async def report(event):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError("rollback")
            await on_report(event)

        broker._on_state = notify
        broker.on_report = report
        broker._pending["delayed"] = ("o1", fill)
        broker._on_commission(None, fill, fill.commissionReport)
        await asyncio.wait_for(notified.wait(), 1)
        assert not broker.caught_up and not reports
        await asyncio.wait_for(broker._catch_up_task, 2)
        assert broker.caught_up and [r.exec_id for r in reports] == ["ibkr:delayed"]
        assert (await broker.catch_up())["replayed"] == 0
    finally:
        await broker.stop()


async def test_replaced_gateway_cannot_complete_a_previous_execution_read():
    fake = FakeIB()
    broker, reports = await _broker(fake)
    try:
        async def swap():
            broker._ib = FakeIB()
            broker._ib._connected = True
            return [_fill("old-session", commission=1)]
        fake.reqExecutionsAsync = swap
        assert (await broker.catch_up())["ok"] is False
        assert not reports
    finally:
        await broker.stop()


@pytest.mark.parametrize("problem", ["missing", "duplicate", "nonfinite", "empty symbol", "unknown quantity"])
async def test_malformed_positions_never_replace_the_saved_book(problem):
    fake = FakeIB()
    broker, _ = await _broker(fake)
    try:
        positions = fake.positions()
        if problem == "missing":
            positions = None
        elif problem == "duplicate":
            positions.append(positions[0])
        elif problem == "nonfinite":
            positions[0].avgCost = float("inf")
        elif problem == "empty symbol":
            positions[0].contract.symbol = ""
        else:
            positions[0].position = None
        fake.positions = lambda: positions
        assert await broker.account_state() is None
        assert broker.last_sync_refusal == "invalid position snapshot"
        fake.positions = list
        assert (await broker.account_state())["positions"] == []
    finally:
        await broker.stop()

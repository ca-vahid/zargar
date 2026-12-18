"""Timing, data boundaries and notification idempotence. No real provider calls."""

import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from sqlalchemy import func, select

from zargar.domain import new_id
from zargar.models import BarRow, Event, ManagedPositionRow, Order, ScoutEntry
from zargar.techniques.scout import outcomes
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.protection import protection

from .test_scout_discovery import NOW, paired  # noqa: F401


async def test_declines_use_only_post_decision_exchange_prices(engine):
    d = dt.date(2026, 12, 14)
    now = dt.datetime.combine(d, dt.time(16, 3), ET)
    independent = {
        "day": str(d),
        "shortlist": [],
        "discovery": {
            "gpt": {"ideas": [{"ticker": "AAA", "reviews": {"gpt": {"verdict": "pass"}}}]},
            "claude": {"ideas": [{"ticker": "AAA", "reviews": {"claude": {"verdict": "uncertain"}}}]},
        },
        "runs": [
            {"lane": "gpt", "completedAt": "2026-12-14T08:45:00-05:00"},
            {"lane": "claude", "completedAt": "2026-12-14T10:01:00-05:00"},
        ],
    }
    async with engine.sf() as session, session.begin():
        for ticker, minute, px in [
            ("AAA", 570, 98),
            ("AAA", 599, 99),
            ("AAA", 600, 100),
            ("AAA", 959, 101),
            ("SPY", 600, 50),
            ("SPY", 959, 51),
        ]:
            session.add(
                BarRow(
                    symbol=ticker,
                    source="exchange",
                    provider="fixture",
                    ts=outcomes._ms(d, minute),
                    tf="1m",
                    open=px,
                    close=px,
                    high=px,
                    low=px,
                    volume=10,
                )
            )
        await session.flush()
        rows = await outcomes.followups(session, independent, {}, now)
        assert rows[0]["returns"] == [1.0, None, None] and rows[0]["benchmark"][0] == 2
        assert rows[0]["openingPct"] > 0 and rows[1]["returns"] == [None] * 3
        early = await outcomes.followups(session, independent, {}, now.replace(hour=15, minute=59))
        assert early[0]["returns"][0] is None
        assert await session.scalar(select(func.count()).select_from(Order)) == 0


def test_tips_exclude_carry_in_mixed_or_incomplete_cycles():
    def fill(symbol, side, before, after, px, technique="tip"):
        return NS(
            pid="p",
            source="source",
            book="armed",
            oid=new_id(),
            symbol=symbol,
            side=side,
            qty=abs(after - before),
            technique=technique,
            price=px,
            before=before,
            after=after,
            ts=NOW,
        )

    rows = [
        fill("OLD", "SELL", 1, 0, 12),
        fill("NEW", "BUY", 0, 1, 50),
        fill("OK", "BUY", 0, 2, 100),
        fill("OK", "SELL", 2, 1, 105),
        fill("OK", "SELL", 1, 0, 110),
        fill("MIX", "BUY", 0, 3, 10),
        fill("MIX", "SELL", 3, 0, 110, "other"),
    ]
    (score,) = outcomes.source_stats(rows, 1.0)
    assert score["closed"] == 1 and score["score"] is None and score["meanPct"] == 6.0


async def test_watch_has_no_order_path_and_reports_released_target_once(paired, engine, monkeypatch):  # noqa: F811
    svc, pid = paired
    order = AsyncMock()
    monkeypatch.setattr(engine.orders, "place", order)
    monkeypatch.setattr(engine, "push", None)
    monkeypatch.setattr(svc.desk, "_mark", lambda _: 115)
    monkeypatch.setattr(svc.desk, "_verified_stop", AsyncMock(return_value={"price": 90}))
    monkeypatch.setattr(
        engine,
        "paper_observation",
        lambda _: {
            "holdings": {"TEST": 4},
            "syncedAt": NOW.isoformat(),
            "stops": [
                {
                    "ticker": "TEST",
                    "price": 90,
                    "remaining": 4,
                    "ownedStop": True,
                    "reference": "test",
                    "status": "PreSubmitted",
                    "tif": "GTC",
                }
            ],
        },
    )
    async with engine.sf() as session, session.begin():
        mid = new_id()
        session.add(
            ManagedPositionRow(id=mid, portfolio_id=pid, symbol="TEST", status="released", technique="scout")
        )
        session.add(
            ScoutEntry(
                id=new_id(),
                portfolio_id=pid,
                position_id=mid,
                book="paper",
                candidate_id=new_id(),
                ticker="TEST",
                qty=4,
                entry_date="2026-11-10",
                entry_price=100,
                status="entered",
                hold_sessions=10,
                config={"plan": {"targets": [105, 110]}},
            )
        )
    (row,) = (await protection(svc.desk, NOW))["positions"]
    assert row["due"] and row["aboveTargets"] == 2 and row["distanceUsd"] == 100
    await svc.paper_watch.check(NOW)
    await svc.paper_watch.check(NOW)
    async with engine.sf() as session:
        assert (
            await session.scalar(
                select(func.count()).select_from(Event).where(Event.type == "ScoutPaperWatch")
            )
            == 1
        )
    order.assert_not_awaited()

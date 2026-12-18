"""Recovery, retry boundaries and shadow exit tests with synthetic gateways."""

from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from sqlalchemy import select

from zargar.brokers.ibkr import IBKRBroker
from zargar.models import ScoutEntry
from zargar.techniques.scout import agent_plan, entry
from zargar.techniques.scout.protection import policy_variant, retryable
from zargar.techniques.scout.selection import TRAIL

from .test_scout_discovery import DAY, NOW, paired  # noqa: F401


def test_recovery_does_not_reset_server_link_or_reconnect_live():
    broker = IBKRBroker("127.0.0.1", 4002, 1, lambda *_: None)
    broker.bound_portfolio = "paper"
    broker._schedule_reconnect = Mock()
    broker._schedule_catch_up_retry = Mock()
    broker.expected_account = "Ufixture"
    assert broker.recover_paper() == "inactive"
    broker._schedule_reconnect.assert_not_called()
    broker.expected_account = "DUfixture"
    assert broker.recover_paper() == "reconnecting"
    broker._schedule_reconnect.assert_called_once()
    broker._ib = NS(isConnected=lambda: True, managedAccounts=lambda: ["DUfixture"])
    broker._link_down = True
    assert broker.recover_paper() == "server_offline" and not broker.connected
    broker._link_down = False
    assert broker.recover_paper() == "replaying"
    broker._schedule_catch_up_retry.assert_called_once()
    broker.caught_up = True
    assert broker.recover_paper() == "ready"
    broker._ib.managedAccounts = lambda: ["Ufixture"]
    assert broker.recover_paper() == "identity" and not broker.caught_up


def test_only_unsent_same_day_regular_screen_can_wait():
    row = NS(
        book="paper",
        status="pending",
        order_id=None,
        position_id=None,
        entry_date=DAY,
        config={"source": "paper_screen", "paper": True, "paperBinding": "fixture"},
    )

    def allowed(at):
        return retryable(row, at, entry.EntryRule(), {"ask": 10})

    now = NOW.replace(hour=10, minute=0)
    assert allowed(now)
    assert not allowed(now.replace(hour=11, minute=30))
    assert not allowed(now + timedelta(days=1))
    row.order_id = "prior"
    assert not allowed(now)
    row.order_id = None
    row.status = "ordering"
    assert not allowed(now)
    row.status = "pending"
    row.config["source"] = "discover_gpt"
    assert not allowed(now)


def test_trail_policy_is_separate_and_one_share_is_indivisible():
    plan = {"stop": 95, "horizon": 10}
    original = agent_plan.policy(plan, stop=95, targets=[110, 115])
    trail = policy_variant(original, plan, 1, 100)
    assert "trailing" not in original and original["ladder"]["targets"] == [110, 115]
    assert trail["trailing"]["after_r"] == 1 and trail["trailing"]["atr_abs"] == 5
    assert trail["ladder"] == {"targets": [110], "fractions": [1.0]}
    assert policy_variant(original, plan, 4, 100)["ladder"]["fractions"] == [0.5, 0.5]


async def test_recovery_waits_for_fresh_quote_without_replaying_sent_plans(paired, engine, monkeypatch):  # noqa: F811
    svc, pid = paired
    await svc.paper_selector.scheduled()
    now = NOW.replace(hour=10, minute=0)
    quote = {"ask": 100, "bid": 99.99, "ts": now.timestamp() * 1000}
    monkeypatch.setattr(svc.desk, "quote_of", AsyncMock(return_value=quote))
    monkeypatch.setattr("zargar.techniques.scout.desk.link_issue", lambda *_: "offline")
    monkeypatch.setattr(svc.desk, "_atr", AsyncMock(return_value=2))
    orders = []

    async def capture(intent, **kw):
        orders.append(intent)
        return {"status": "REJECTED", "id": "declined"}

    monkeypatch.setattr(engine.orders, "place", capture)
    await svc.desk.attempt_entries(now)
    assert not [o for o in orders if o.portfolio_id == pid]
    async with engine.sf() as s:
        planned = list(await s.scalars(select(ScoutEntry).where(ScoutEntry.book == "paper")))
        assert all(e.status == "pending" and e.reason.startswith("paper_wait:") for e in planned)
        shadow = list(await s.scalars(select(ScoutEntry).where(ScoutEntry.book == TRAIL)))
        assert len(shadow) == 3 and all(e.portfolio_id != pid for e in shadow)
    monkeypatch.setattr("zargar.techniques.scout.desk.link_issue", lambda *_: None)
    await svc.desk.attempt_entries(now + timedelta(minutes=15))
    assert not [o for o in orders if o.portfolio_id == pid]
    quote["ts"] = (now + timedelta(minutes=30)).timestamp() * 1000
    await svc.desk.attempt_entries(now + timedelta(minutes=30))
    assert len([o for o in orders if o.portfolio_id == pid]) == 3
    await svc.desk.attempt_entries(now + timedelta(minutes=45))
    assert len([o for o in orders if o.portfolio_id == pid]) == 3

"""Regression cases for the first prospective session. All data is synthetic."""

import datetime as dt
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from zargar.techniques.scout import outcomes
from zargar.techniques.scout.form4 import ET
from zargar.techniques.scout.protection import PaperWatch
from zargar.techniques.tip.intake_liveness import liveness
from zargar.tools import discord_gateway


def arm(**fields):
    t = dt.datetime(2026, 12, 18, 10, 0, tzinfo=ET)
    return NS(
        **{
            "status": "entered",
            "portfolio_id": "sim-left",
            "ticker": "AA",
            "entry_date": "2026-12-18",
            "kind": "shadow",
            "archived": False,
            "quarantined": False,
            "entry_ts": t,
            "qty": 1,
            "entry_price": 40,
            "exit_ts": t + dt.timedelta(hours=2),
            "exit_price": 44,
            "net_pnl": 2,
            **fields,
        }
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "skipped"},
        {"status": "unfilled"},
        {"qty": 2},
        {"kind": "paper"},
        {"entry_date": "2026-12-17"},
        {"ticker": "BB"},
        {"quarantined": True},
        {"archived": True},
        {"qty": float("nan")},
        {"status": "closed", "exit_price": None},
        {"status": "closed", "net_pnl": float("inf")},
        {"entry_price": 0},
        {"portfolio_id": "sim-left"},
    ],
)
def test_unmatchable_leg_never_remains_pending(fields):
    assert outcomes.classify_pair(arm(), arm(**{"portfolio_id": "sim-right", **fields}))[0] == "excluded"


def test_only_eligible_round_trips_enter_the_comparison():
    b = arm(status="closed", portfolio_id="sim-right")
    assert outcomes.classify_pair(arm(), b)[0] == "unresolved"
    assert outcomes.classify_pair(arm(status="pending"), b)[0] == "unresolved"
    assert outcomes.classify_pair(arm(status="closed"), b)[0] == "matched"


async def test_missing_gateway_alert_is_renewed_next_trading_day(monkeypatch):
    desk = NS(s=lambda *a: True, sync_entries=AsyncMock())
    watch = PaperWatch(desk)
    outcome = AsyncMock(return_value={"issue": "offline", "positions": []})
    watch.alert = AsyncMock()
    monkeypatch.setattr("zargar.techniques.scout.protection.protection", outcome)
    friday = dt.datetime(2026, 12, 18, 7, 5, tzinfo=ET)
    for off in (0, 0, 1, 2, 3, 3):
        await watch.check(friday + dt.timedelta(days=off))
    assert watch.alert.await_count == 2
    assert desk.sync_entries.await_count == 4


async def test_refused_login_stops_instead_of_retrying(monkeypatch):
    import websockets

    connection = Mock(side_effect=RuntimeError("received 4004 private-detail"))
    monkeypatch.setattr(websockets, "connect", connection)
    gateway = object.__new__(discord_gateway.Gateway)
    gateway._reconnects = 0
    gateway._write_status = Mock()
    await gateway.run()
    assert connection.call_count == 1
    gateway._write_status.assert_called_once()
    assert gateway._write_status.call_args.kwargs["state"] == "auth-failed"
    assert "private-detail" not in gateway._write_status.call_args.kwargs["note"]


async def test_refusal_keeps_actionable_reason_when_status_writer_stops(tmp_path, engine):
    stamp = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat()
    (tmp_path / "gateway_status.json").write_text(
        json.dumps({"state": "auth-failed", "at": stamp, "lastFrameAt": stamp, "note": "private-detail"}),
        encoding="utf-8",
    )
    report = await liveness(engine, base=tmp_path)
    assert not report["ok"] and report["state"] == "stalled"
    assert "private-detail" not in str(report)
    assert len(report["reasons"]) == 1 and "Manual tip" in report["reasons"][0]

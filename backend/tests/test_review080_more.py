"""Reproduction tests for the independent 0.9.79 review, part two."""

import datetime as dt
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock


from zargar.domain import new_id
from zargar.models import DiscordMessage, Order, StandingOrder
from zargar.ops import restart_state, compare_states, readiness_from_state
from zargar.execution.standing import StandingOrderService
from .test_v09_live_safety import _book
from .test_tip_eod_20260914_followup import _status
from .test_deployment_lock import _ps


async def test_b6_delayed_latest_watched_message_then_recovery(engine, tmp_path):
    from zargar.techniques.tip.intake_liveness import liveness

    now = dt.datetime.now(dt.timezone.utc)
    _status(tmp_path, at=now, frame=now)
    await engine.settings.set("techniques.tip.discord.watch", [{"id": "watched", "name": "Fixture"}])

    async def message(ago, lag, channel="watched"):
        at = now - dt.timedelta(seconds=ago)
        async with engine.sf() as s, s.begin():
            s.add(
                DiscordMessage(
                    id=new_id(), channel_id=channel, received_at=at, posted_at=at - dt.timedelta(seconds=lag)
                )
            )

    await message(90, 1)
    await message(1, 1300, "ignored")
    assert (await liveness(engine, base=tmp_path, now=now))["state"] == "live"
    await message(20, 1200)
    result = await liveness(engine, base=tmp_path, now=now)
    assert result["state"] == "delayed" and result["ok"] and result["warnings"]
    assert next(c for c in result["channels"] if c["watched"])["lastLagS"] == 1200
    quiet = now + dt.timedelta(minutes=20)
    _status(tmp_path, at=quiet, frame=quiet)
    assert (await liveness(engine, base=tmp_path, now=quiet))["state"] == "delayed"
    _status(tmp_path, at=now, frame=now - dt.timedelta(minutes=8))
    assert (await liveness(engine, base=tmp_path, now=now))["state"] == "stalled"
    await message(1, 1)
    _status(tmp_path, at=now, frame=now)
    recovered = await liveness(engine, base=tmp_path, now=now)
    assert recovered["state"] == "live" and recovered["warnings"]


async def test_b8_restart_inventory_past_500_and_unavailable(engine):
    pid = await _book(engine, "paper")
    async with engine.sf() as s, s.begin():
        s.add_all(
            [
                Order(
                    id=new_id(),
                    symbol="QST",
                    portfolio_id=pid,
                    side="SELL",
                    qty=1,
                    order_type="LMT",
                    status="ACCEPTED",
                )
                for _ in range(507)
            ]
        )
    state = await restart_state(engine)
    assert len(state["restingOrders"]) == 507
    assert state["inventoryComplete"]
    lost = dict(state, restingOrders=state["restingOrders"][1:])
    assert not compare_states(state, lost)["ok"]
    incomplete = dict(state, inventoryComplete=False)
    assert not compare_states(state, incomplete)["ok"]
    assert not compare_states(incomplete, state)["ok"]
    assert not readiness_from_state(incomplete)["safe"]


def test_b8_verified_receipt_needs_all_proof(tmp_path):
    out = _ps(
        tmp_path,
        """
        $start = [DateTimeOffset]::UtcNow.AddMinutes(-1)
        $target = 'a'*40
        $digest = 'b'*64
        $h = [pscustomobject]@{target=$target;expectedVersion='0.9.80';artifactManifestSha256=$digest;artifactFileCount=2}
        $health = [pscustomobject]@{build=$target;version='0.9.80';ok=$true;started=$true}
        $i = [pscustomobject]@{head=$target;root=$Root;at=[DateTimeOffset]::UtcNow.ToString('o');clean=$true;artifactFileCount=2;artifactManifestSha256=$digest}
        $file = [pscustomobject]@{ManifestSha256=$digest;FileCount=2}
        $b = [pscustomobject]@{armed=@(); openTrades=@(); workingEntries=@(); pendingExits=@(); inflightOrders=@();
           managedPositions=@('mp1'); managedOpen=1; restingOrders=@('o1'); inventoryError=$null}
        Assert-ZargarVerifiedRelease $h $health $i $file $b 'ok' $start $Root
        function Reject([scriptblock]$Check) {
           try { & $Check } catch { return }
           throw 'Incomplete deployment was accepted'
        }
        Reject { Assert-ZargarVerifiedRelease $h $health $null $file $b 'ok' $start $Root }
        Reject { Assert-ZargarVerifiedRelease $h $health $i $file $null 'ok' $start $Root }
        Reject { Assert-ZargarVerifiedRelease $h $health $i $file $b 'skipped-no-baseline' $start $Root }
        $health.build='wrong'
        Reject { Assert-ZargarVerifiedRelease $h $health $i $file $b 'ok' $start $Root }
        $health.build=$target
        $b.restingOrders=@('o1')*500
        Reject { Assert-ZargarInventoryEvidence $b }
        $b | Add-Member -NotePropertyName inventoryComplete -NotePropertyValue $true
        Assert-ZargarInventoryEvidence $b
        $i.at=$start.AddMinutes(-10).ToString('o')
        Reject { Assert-ZargarVerifiedRelease $h $health $i $file $b 'ok' $start $Root }
        $i.at=[DateTimeOffset]::UtcNow.ToString('o')
        $file.ManifestSha256='wrong'
        Reject { Assert-ZargarVerifiedRelease $h $health $i $file $b 'ok' $start $Root }
        Write-Output 'validators passed'
    """,
    )
    assert out.returncode == 0 and "validators passed" in out.stdout, out.stderr


async def test_a9_unknown_submit_and_unconfirmed_cancel_retry(engine, monkeypatch):
    service = StandingOrderService(engine)
    pid = await _book(engine, "live")
    now = dt.datetime.now(dt.timezone.utc)
    row = StandingOrder(
        id=new_id(),
        portfolio_id=pid,
        symbol="XYZ",
        side="BUY",
        qty=1,
        max_price=18,
        stop_loss_pct=2,
        status="armed",
        armed_by="scout:fixture",
        expires_on="2099-01-01",
        trigger="at",
        not_before="10:00",
    )
    async with engine.sf() as s, s.begin():
        s.add(row)
    monkeypatch.setattr(engine.scout_permission, "validate", lambda *args: None)
    oid = new_id()

    async def lost(*args, **kwargs):
        async with engine.sf() as s, s.begin():
            s.add(
                Order(
                    id=oid,
                    portfolio_id=pid,
                    symbol="XYZ",
                    side="BUY",
                    qty=1,
                    status="ACCEPTED",
                    order_type="LMT",
                    tags=["standing:" + row.id],
                )
            )
        raise TimeoutError("no response")

    submit = AsyncMock(side_effect=lost)
    monkeypatch.setattr(engine.orders, "place", submit)
    await service._place(row, 1, 18, NS(bid=17.98, ask=18))
    async with engine.sf() as s:
        placing = await s.get(StandingOrder, row.id)
    assert placing.status == "placing"
    await service._reconcile_placing(placing)
    async with engine.sf() as s:
        working = await s.get(StandingOrder, row.id)
    assert working.order_id == oid and working.status == "working"
    cancel = AsyncMock(side_effect=[{"cancelWarning": "unknown"}, {"status": "ACCEPTED"}])
    monkeypatch.setattr(engine.orders, "cancel", cancel)
    await service.cancel(working.id)
    async with engine.sf() as s:
        retry = await s.get(StandingOrder, row.id)
    assert retry.last_error.startswith("Cancellation uncertain") and retry.status == "working"
    await service._check_working(retry, now)
    assert cancel.await_count == 1
    service._cancel_retry["old-fixture"] = 0
    service._cancel_retry[oid] = 0
    await service._check_working(retry, now)
    async with engine.sf() as s:
        sent = await s.get(StandingOrder, row.id)
    assert sent.last_error.startswith("Cancellation requested") and sent.status == "working"
    assert cancel.await_count == 2 and submit.await_count == 1
    assert "old-fixture" not in service._cancel_retry


async def test_a8_b3_distribution_replay_and_fx_precision(engine, monkeypatch):
    from zargar.desk import attach_desk

    attach_desk(engine)
    pid = await _book(engine, "paper")
    monkeypatch.setattr(engine.positions.fx, "rate", lambda *a, **kw: 1.5)
    day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).date().isoformat()
    data = dict(
        source="ibkr_statement",
        symbol="EX",
        cashDelta=0.014,
        effectiveDate=day,
        statementSha256="a" * 64,
        reason="distribution",
    )
    for _ in range(2):
        await engine.journal.append("PortfolioAdjusted", data, portfolio_id=pid)
    result = await engine.desk.ledger(days=10, scope="paper", currency="CAD")
    assert result["realized"] == result["banked"] == 0.02
    assert sum(len(d["adjustments"]) for d in result["days"]) == 1
    assert (await engine.desk.ledger(days=1, scope="paper", currency="CAD"))["realized"] == 0

async def test_a8_reexport_and_legacy_income_match_without_file_hash(engine):
    from zargar.desk import attach_desk
    from zargar.models import Event

    attach_desk(engine)
    pid = await _book(engine, "paper")
    data = dict(source="ibkr_statement", effectiveDate=dt.date.today().isoformat(), symbol="XYZ",
                statementSha256="a"*64, cashDelta=0.25)
    async with engine.sf() as s, s.begin():
        s.add(Event(type="PortfolioAdjusted", portfolio_id=pid, payload=data))
    for digest in ("b", "c"):
        receipt = await engine.journal.append("PortfolioAdjusted",
            {**data, "statementSha256": digest*64}, portfolio_id=pid)
        assert receipt["payload"]["incomeKey"].endswith("|XYZ|USD|0.25")
    result = await engine.desk.ledger(scope="paper", currency="USD")
    assert result["realized"] == 0.25
    await engine.journal.append("PortfolioAdjusted", {**data, "incomeKey": "separate-payment"}, portfolio_id=pid)
    assert (await engine.desk.ledger(scope="paper", currency="USD"))["realized"] == 0.50
    assert "incomeKey" not in data


def test_b8_force_cold_recovery_does_not_authorize_verification(tmp_path):
    result = _ps(tmp_path, '''
        if (-not (Test-ZargarOfflineRecovery $true $false 0 0)) {throw "offline recovery missing"}
        if (Test-ZargarOfflineRecovery $false $false 0 0) {throw "normal deployment must refuse"}
        if (Test-ZargarOfflineRecovery $true $true 0 0) {throw "active service"}
        if (Test-ZargarOfflineRecovery $true $false 1 0) {throw "active process"}
        if (Test-ZargarOfflineRecovery $true $false 0 1) {throw "port active"}
        if (Test-ZargarOfflineRecovery $true $false $null 0) {throw "unknown process count"}
        $refused = $false
        try { Assert-ZargarInventoryEvidence $null } catch { $refused = $true }
        if (-not $refused) { throw "missing baseline accepted" }
        $tokens=$null; $errors=$null
        $null=[System.Management.Automation.Language.Parser]::ParseFile(
            (Join-Path $Scripts 'restart.ps1'),[ref]$tokens,[ref]$errors)
        if ($errors.Count) { throw "invalid script" }
        Write-Output 'safe cold start policy'
    ''')
    assert result.returncode == 0 and "safe cold start policy" in result.stdout, result.stderr

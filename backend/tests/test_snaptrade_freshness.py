"""Read-only provider vs. active broker projection behavior, with fake transports."""
import pytest
from sqlalchemy import select

from zargar.db import make_engine, make_session_factory
from zargar.domain import Quote
from zargar.models import BrokerageAccount, Event

from .conftest import TEST_DB_URL
from .snaptrade_stub import StubSnapTrade, stub_account, stub_connection
from .test_snaptrade_sync import make_sync, tsx_position


@pytest.fixture
async def books(fresh_db):
    db = make_engine(TEST_DB_URL)
    sf = make_session_factory(db)
    stub = StubSnapTrade()
    stub.connections = [stub_connection("one", broker="Reader", ctype="read"), stub_connection("two")]
    stub.accounts = [stub_account("a", conn="one"), stub_account("b", conn="two")]
    stub.balances = {key: [{"currency": {"code": "CAD"}, "cash": 500}] for key in ("a", "b")}
    stub.positions = {"a": [tsx_position()], "b": []}
    sync, positions, _, client, _ = make_sync(sf, stub)
    try:
        await sync.sync_once()
        yield sf, stub, sync, positions, sync._account_to_portfolio["a"], sync._account_to_portfolio["b"]
    finally:
        await client.aclose()
        await db.dispose()


async def test_missing_rate_defers_us_fill_until_wallet_sync(books):
    _, stub, sync, pk, a, _ = books
    await pk.apply_fill(a,"USX","STK","BUY",2,25,0)
    assert pk.portfolio(a)["cash"] == 500
    assert not pk.valuation_ready(a)
    assert await pk.daily_loss_pct(a) is None
    # A known wallet and FX conversion settle the pending cost once.
    stub.balances["a"][0]["cash"]=437.50
    stub.positions["a"].append({
        "symbol":{"symbol":{"symbol":"USX","exchange":{"code":"NASDAQ"},"currency":{"code":"USD"}}},
        "units":2,"average_purchase_price":25,"price":25})
    pk._quotes.on_quote(Quote("USDCAD=X",bid=1.25,ask=1.25,last=1.25))
    await sync.sync_once()
    assert pk.valuation_ready(a)
    assert pk.portfolio(a)["cash"] == 437.50
    assert pk.position_qty(a,"USX")==2
    await sync.sync_once()
    assert pk.portfolio(a)["cash"] == 437.50


async def test_disabled_connection_retains_local_holdings_and_logs_only_transitions(books):
    sf, stub, sync, pk, a, b = books
    async with sf() as s:
        before = (await s.get(BrokerageAccount, "a")).last_synced_at
    stub.connections[0]["disabled"] = True
    stub.balances["a"][0]["cash"] = 999
    stub.balances["b"][0]["cash"] = 720
    stub.positions["a"] = []
    stub.requests.clear()
    for _ in range(2):
        data = await sync.sync_once()
        disabled, active = data["providers"]
        assert disabled["disabled"] and not active["disabled"]
        cached, = disabled["accounts"]
        assert cached["portfolioId"] == a and cached["equity"] > 500 and cached["syncedAt"] is None
        assert cached["positions"][0]["qty"] == 5
        assert active["accounts"][0]["cash"] == 720 and pk.portfolio(b)["cash"] == 720
    assert not any("/accounts/a/" in url for _, url, *_ in stub.requests)
    assert pk.portfolio(a)["cash"] == 500 and pk.position_qty(a, "SHOP.TO") == 5
    async with sf() as s:
        assert (await s.get(BrokerageAccount, "a")).last_synced_at == before
        assert len((await s.scalars(select(Event).filter_by(type="BrokerDisconnected"))).all()) == 1

    # The connection can recover, then fail again. Neither side depends on UI polling.
    stub.connections[0]["disabled"] = False
    data = await sync.sync_once()
    assert data["providers"][0]["accounts"][0]["syncedAt"]
    assert pk.position_qty(a, "SHOP.TO") == 0 and pk.portfolio(a)["cash"] == 999
    stub.connections[0]["disabled"] = True
    await sync.sync_once()
    async with sf() as s:
        assert len((await s.scalars(select(Event).filter_by(type="BrokerDisconnected"))).all()) == 2
        assert len((await s.scalars(select(Event).filter_by(type="BrokerConnected"))).all()) == 1


async def test_disabled_authorization_without_account_response_survives_restart(books):
    sf, stub, _, _, a, _ = books
    stub.connections[0]["disabled"] = True
    stub.accounts = [stub.accounts[1]]
    sync, positions, _, client, _ = make_sync(sf, stub)
    try:
        await positions.load()
        await sync.load_links()
        data = await sync.sync_once()
        row, = data["providers"][0]["accounts"]
        assert row["portfolioId"] == a and row["syncedAt"] is None
        assert row["positions"][0]["qty"] == 5 and row["cash"] == 500
    finally:
        await client.aclose()


async def test_newer_fill_skips_only_its_stale_account_and_next_account_refreshes(books, monkeypatch):
    _, stub, sync, pk, a, b = books
    stub.balances["b"][0]["cash"] = 715
    pk._quotes.on_quote(Quote("USDCAD=X", bid=1.25, ask=1.25, last=1.25))
    original = sync._fetch_positions

    async def read(aid):
        rows = await original(aid)
        if aid == "a":
            await pk.apply_fill(a, "TST", "STK", "BUY", 2, 25, 0)
        return rows

    monkeypatch.setattr(sync, "_fetch_positions", read)
    data = await sync.sync_once()
    assert pk.position_qty(a, "TST") == 2 and pk.portfolio(a)["cash"] == 437.50
    assert pk.portfolio(b)["cash"] == 715
    assert data["providers"][0]["accounts"][0]["syncedAt"] is None


@pytest.mark.parametrize("balances", [[], [{"currency": "CAD", "cash": "NaN"}],
                                      [{"currency": "CAD", "cash": 10}, {"currency": "USD", "cash": None}]])
async def test_no_wallet_proof_never_credits_account_equity_as_cash(books, balances):
    _, stub, sync, pk, a, _ = books
    # The account summary's total includes positions. A missing wallet must not be
    # replaced by that total or by a partial sum of the parseable currencies.
    stub.balances["a"] = balances
    result = await sync.sync_once()
    assert pk.portfolio(a)["cash"] == 500
    assert pk.position_qty(a, "SHOP.TO") == 5
    assert result["providers"][0]["accounts"][0]["syncedAt"] is None


@pytest.mark.parametrize("malformed", [None, {}, [None], [{}],
                                        [{"instrument": {"kind": "stock", "symbol": "XYZ"}, "units": "bad"}]])
async def test_malformed_position_reply_is_not_a_flat_account(books, malformed):
    _, stub, sync, pk, a, _ = books
    stub.unified_positions = {"a": malformed, "b": []}
    data = await sync.sync_once()
    assert pk.position_qty(a, "SHOP.TO") == 5
    assert data["providers"][0]["accounts"][0]["syncedAt"] is None

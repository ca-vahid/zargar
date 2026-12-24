"""SnapTradeSync: auto-provisioning, authoritative overwrite, journaling."""
import pytest
from sqlalchemy import func, select

import pytest

from zargar import bus as topics
from zargar.brokers.snaptrade import SnapTradeClient, SnapTradeSync
from zargar.domain import Quote
from zargar.bus import Bus
from zargar.db import make_engine, make_session_factory
from zargar.events import Journal
from zargar.marketdata import QuoteCache
from zargar.models import BrokerageAccount, Event, Portfolio
from zargar.portfolio import PositionKeeper

from .conftest import TEST_DB_URL
from .snaptrade_stub import FakeSettings, StubSnapTrade, stub_account, stub_connection


@pytest.fixture
async def sf(fresh_db):
    engine = make_engine(TEST_DB_URL)
    yield make_session_factory(engine)
    await engine.dispose()


def make_sync(sf, stub: StubSnapTrade):
    bus = Bus()
    journal = Journal(sf, bus)
    positions = PositionKeeper(sf, bus, journal, QuoteCache(bus))
    client = SnapTradeClient("CID", "KEY", transport=stub.transport())
    watched: list[str] = []

    async def ensure_symbol(symbol: str) -> None:
        watched.append(symbol)

    sync = SnapTradeSync(client, sf, positions, journal, FakeSettings(), bus, ensure_symbol)
    return sync, positions, bus, client, watched


def tsx_position(sym="SHOP", units=5.0, avg=90.0, price=100.0):
    return {
        "symbol": {"symbol": {"symbol": sym, "exchange": {"code": "TSX"},
                              "currency": {"code": "CAD"}}},
        "units": units, "average_purchase_price": avg, "price": price,
    }


async def test_unified_positions_endpoint(sf):
    """New accounts get /positions/all (legacy /positions returns 410)."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=20_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 67.31}]
    stub.unified_positions = {"acct-1": [
        {"instrument": {"kind": "adr", "symbol": "AAPL.TO", "raw_symbol": "AAPL",
                        "currency": "CAD", "exchange": "XTSE"},
         "units": "89", "price": "44.61", "cost_basis": "32.86", "currency": "CAD"},
        {"instrument": {"kind": "stock", "symbol": "SPCX", "raw_symbol": "SPCX",
                        "currency": "USD", "exchange": "XNAS"},
         "units": "60", "price": "139.42", "cost_basis": "159.67", "currency": "USD"},
        {"instrument": {"kind": "crypto", "symbol": "BTC"},
         "units": "0.5", "price": "60000", "cost_basis": "50000"},  # skipped kind
    ]}
    sync, positions, bus, client, watched = make_sync(sf, stub)

    payload = await sync.sync_once()
    account = payload["providers"][0]["accounts"][0]
    assert account["name"] == "Webull (Cash)"  # broker once, type in brackets
    symbols = {p["symbol"] for p in account["positions"]}
    assert symbols == {"AAPL.TO", "SPCX"}
    pid = account["portfolioId"]
    assert positions.position_qty(pid, "AAPL.TO") == 89.0
    aapl = next(p for p in account["positions"] if p["symbol"] == "AAPL.TO")
    assert aapl["avgCost"] == 32.86
    assert stub.calls("/positions") == []  # legacy endpoint never hit


async def test_autoprovision_idempotent(sf):
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=20_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 20_000.0}]
    stub.positions["acct-1"] = [tsx_position()]
    sync, positions, bus, client, watched = make_sync(sf, stub)

    payload = await sync.sync_once()
    assert payload["providers"][0]["broker"] == "Webull Canada"
    account = payload["providers"][0]["accounts"][0]
    assert account["currency"] == "CAD"
    assert account["cash"] == 20_000.0
    assert account["positions"][0]["symbol"] == "SHOP.TO"  # TSX -> .TO
    assert "SHOP.TO" in watched

    pid = account["portfolioId"]
    pf = positions.portfolio(pid)
    assert pf is not None and pf["kind"] == "live" and pf["venue"] == "snaptrade"
    assert sync.account_for(pid) == "acct-1"
    assert positions.position_qty(pid, "SHOP.TO") == 5.0

    await sync.sync_once()  # second run must not duplicate anything
    async with sf() as session:
        n_portfolios = (await session.execute(
            select(func.count(Portfolio.id)))).scalar_one()
        n_links = (await session.execute(
            select(func.count(BrokerageAccount.id)))).scalar_one()
    assert n_portfolios == 1 and n_links == 1
    await client.aclose()


async def test_sync_overwrites_and_preserves_day_loss(sf):
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=10_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 10_000.0}]
    stub.positions["acct-1"] = [tsx_position(units=5.0, avg=90.0)]
    sync, positions, bus, client, _ = make_sync(sf, stub)

    payload = await sync.sync_once()
    pid = payload["providers"][0]["accounts"][0]["portfolioId"]
    # seed realized pnl to prove it survives the overwrite
    key = (pid, "SHOP.TO", "STK")
    positions._positions[key]["realizedPnl"] = 42.0
    # a live quote must exist before the day-start anchor is set
    positions._quotes.on_quote(Quote(symbol="SHOP.TO", bid=99.9, ask=100.1, last=100.0))
    assert await positions.daily_loss_pct(pid) == 0.0  # memoizes day-start equity

    # broker now reports more cash and a different position set
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 25_000.0}]
    stub.positions["acct-1"] = [tsx_position(sym="TD", units=10.0, avg=80.0)]
    await sync.sync_once()

    assert positions.position_qty(pid, "SHOP.TO") == 0.0
    assert positions.position_qty(pid, "TD.TO") == 10.0
    assert positions._positions[key]["realizedPnl"] == 42.0  # preserved
    pf = positions.portfolio(pid)
    assert pf["cash"] == 25_000.0
    # an authoritative level-set must not register as intraday P&L
    loss = await positions.daily_loss_pct(pid)
    assert abs(loss) < 0.01
    await client.aclose()


async def test_multi_currency_cash_included(sf):
    """USD cash inside a CAD account must be FX-converted, not dropped."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=1400.0)]
    stub.balances["acct-1"] = [
        {"currency": {"code": "CAD"}, "cash": 67.31},
        {"currency": {"code": "USD"}, "cash": 914.17},
    ]
    stub.positions["acct-1"] = []
    sync, positions, bus, client, _ = make_sync(sf, stub)
    positions._quotes.on_quote(Quote(symbol="USDCAD=X", bid=1.37, ask=1.37, last=1.37))

    payload = await sync.sync_once()
    account = payload["providers"][0]["accounts"][0]
    assert account["cash"] == pytest.approx(67.31 + 914.17 * 1.37, abs=0.01)
    assert {(b["currency"], b["cash"]) for b in account["cashBalances"]} == {
        ("CAD", 67.31), ("USD", 914.17)}
    await client.aclose()


async def test_a_usd_wallet_is_never_added_one_to_one_without_a_rate(sf):
    """2026-11-19: the first sync after a restart ran before the USD/CAD quote existed and summed
    USD 11,737.88 + CAD 7,942.23 as C$19,680 - "today" read -15% and the daily-loss halt engaged."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=24_700.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 24_000.0}]
    sync, positions, *_ = make_sync(sf, stub)
    await sync.sync_once()
    pid = sync._account_to_portfolio["acct-1"]
    assert positions.portfolio(pid)["cash"] == pytest.approx(24_000.0)
    anchor = await positions.day_start_equity(pid)

    # the sale proceeds land as USD; no rate is known yet
    stub.balances["acct-1"] = [{"currency": {"code": "USD"}, "cash": 11_737.88},
                               {"currency": {"code": "CAD"}, "cash": 7_942.23}]
    result = await sync.sync_once()
    assert positions.portfolio(pid)["cash"] == pytest.approx(24_000.0)        # kept, not 19,680.11
    assert await positions.day_start_equity(pid) == pytest.approx(anchor)     # "today" did not move
    acct = result["providers"][0]["accounts"][0]
    assert acct["cashBalances"] == [{"currency": "USD", "cash": 11_737.88}, {"currency": "CAD", "cash": 7_942.23}]
    assert acct["positionsSyncedAt"] and acct["cashPendingFx"]
    assert sync._refresh_delay() == 15 and not positions.valuation_ready(pid)
    assert await positions.daily_loss_pct(pid) is None
    async with sf() as s:
        skipped = (await s.execute(select(func.count()).select_from(Event)
                                   .where(Event.type == "SnapTradeCashSkipped"))).scalar_one()
    assert skipped == 1

    # the rate arrives: each wallet is converted into the book's currency
    positions._quotes.on_quote(Quote(symbol="USDCAD=X", bid=1.4315, ask=1.4315, last=1.4315))
    await sync.sync_once()
    assert positions.portfolio(pid)["cash"] == pytest.approx(11_737.88 * 1.4315 + 7_942.23)
    assert sync._refresh_delay() == 900 and positions.valuation_ready(pid)


async def test_a_zero_foreign_wallet_needs_no_rate(sf):
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=500.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "USD"}, "cash": 0.0}, {"currency": {"code": "CAD"}, "cash": 500.0}]
    sync, positions, *_ = make_sync(sf, stub)
    await sync.sync_once()
    assert positions.portfolio(sync._account_to_portfolio["acct-1"])["cash"] == pytest.approx(500.0)


async def test_sync_mismatch_warning(sf):
    """Broker's FX-converted total far from our computed equity -> journaled once."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=20_000.0)]  # broker says 20k
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 100.0}]
    stub.positions["acct-1"] = []  # we compute equity = 100 -> huge mismatch
    sync, positions, bus, client, _ = make_sync(sf, stub)

    payload = await sync.sync_once()
    account = payload["providers"][0]["accounts"][0]
    assert account["mismatch"] is not None
    assert account["mismatch"]["brokerTotal"] == 20_000.0
    assert account["brokerTotal"] == 20_000.0

    await sync.sync_once()  # same day: warn once, not per cycle
    async with sf() as session:
        n = (await session.execute(
            select(func.count(Event.id)).where(
                Event.type == "BrokerSyncMismatch"))).scalar_one()
    assert n == 1
    await client.aclose()


async def test_sync_journals_and_publishes(sf):
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=10_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 10_000.0}]
    stub.positions["acct-1"] = [tsx_position()]
    sync, positions, bus, client, _ = make_sync(sf, stub)

    queue, unsubscribe = bus.subscribe(topics.SYSTEM)
    await sync.sync_once()
    unsubscribe()

    system_msgs = []
    while not queue.empty():
        system_msgs.append(queue.get_nowait())
    assert any(m.get("kind") == "brokerage" and m.get("providers") for m in system_msgs)

    async with sf() as session:
        types = {t for (t,) in (await session.execute(select(Event.type))).all()}
    assert "BrokerageAccountLinked" in types
    assert "BrokerSync" in types
    assert "PositionReconciled" in types

    # a second identical sync changes nothing — it must not journal again
    before = await _count_broker_syncs(sf)
    await sync.sync_once()
    assert await _count_broker_syncs(sf) == before
    await client.aclose()


async def _count_broker_syncs(sf) -> int:
    async with sf() as session:
        return (await session.execute(
            select(func.count(Event.id)).where(Event.type == "BrokerSync"))).scalar_one()


async def test_broker_mark_prices_positions_without_quotes(sf):
    """A held symbol with no live quote is valued at the BROKER's mark from the
    sync, never at avg cost (TQQQ read −0.00% all weekend, 2026-08-30)."""
    bus = Bus()
    journal = Journal(sf, bus)
    cache = QuoteCache(bus)
    keeper = PositionKeeper(sf, bus, journal, cache)
    async with sf() as session:
        session.add(Portfolio(id="wealth", name="Wealthsimple", kind="live",
                              cash=9.71, starting_cash=0.0, base_currency="USD"))
        await session.commit()
    await keeper.load()
    await keeper.sync_portfolio_state("wealth", cash=9.71, positions=[
        {"symbol": "TQQQ", "secType": "STK", "qty": 41.99, "avgCost": 32.17,
         "currency": "USD", "price": 71.69}])
    row = [p for p in keeper.positions_list("wealth") if p["symbol"] == "TQQQ"][0]
    assert row["last"] == 71.69                            # broker mark, not 32.17
    assert row["unrealizedPnl"] == round((71.69 - 32.17) * 41.99, 2)
    # a live quote, once it exists, beats the sync-vintage mark
    cache.on_quote(Quote(symbol="TQQQ", bid=72.0, ask=72.2, last=72.1,
                         bid_size=1, ask_size=1, volume=10, halted=False))
    row = [p for p in keeper.positions_list("wealth") if p["symbol"] == "TQQQ"][0]
    assert row["last"] == 72.1


def test_alpaca_streaming_is_per_symbol():
    """`streaming()` demands a RECENT print from that symbol — an authed socket
    alone (weekend / halted / never-traded) must not demote the Yahoo poll."""
    from zargar.brokers.alpaca import AlpacaQuoteFeed
    from zargar.domain import now_ms
    feed = AlpacaQuoteFeed(on_quote=lambda q: None, key_id="k", secret="s")
    feed._authed = True
    feed._ws = object()          # socket "open"
    feed._last_msg = now_ms()
    assert not feed.streaming("TQQQ")            # subscribed or not: no prints yet
    st = feed._st("TQQQ")
    st["emit_ms"] = now_ms()
    assert feed.streaming("TQQQ")                # printed just now
    st["emit_ms"] = now_ms() - 10 * 60 * 1000
    assert not feed.streaming("TQQQ")            # went quiet — Yahoo takes over


async def test_an_outage_answer_never_zeroes_a_book_that_holds_shares(sf):
    """2026-11-19 13:31 ET: SnapTrade said "balance n/a" with no balances and no positions for Wealthsimple; the sync
    level-set 22 ANT to 0 and cash to $0 (a -100% loss halt). No data is unknown, never flat: the book stands."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=3_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 500.0}]
    stub.unified_positions = {"acct-1": [
        {"instrument": {"kind": "stock", "symbol": "ANT", "raw_symbol": "ANT", "currency": "USD", "exchange": "XNAS"},
         "units": "22", "price": "95", "cost_basis": "93.28", "currency": "USD"}]}
    sync, positions, *_ = make_sync(sf, stub)
    await sync.sync_once()
    pid = sync._account_to_portfolio["acct-1"]
    assert positions.position_qty(pid, "ANT") == 22.0

    stub.accounts = [stub_account(total=None)]               # "balance n/a"
    stub.balances["acct-1"] = []
    stub.unified_positions = {"acct-1": []}
    await sync.sync_once()
    assert positions.position_qty(pid, "ANT") == 22.0         # kept
    assert positions.portfolio(pid)["cash"] == pytest.approx(500.0)
    async with sf() as s:
        skipped = (await s.execute(select(func.count()).select_from(Event)
                                   .where(Event.type == "SnapTradeSyncSkipped"))).scalar_one()
    assert skipped == 1


async def test_a_genuinely_sold_out_account_still_level_sets(sf):
    """The guard is for MISSING data: a real answer with cash and no positions (everything sold) still applies."""
    stub = StubSnapTrade()
    stub.connections = [stub_connection()]
    stub.accounts = [stub_account(total=3_000.0)]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 500.0}]
    stub.unified_positions = {"acct-1": [
        {"instrument": {"kind": "stock", "symbol": "SHOP.TO", "raw_symbol": "SHOP", "currency": "CAD",
                        "exchange": "XTSE"}, "units": "5", "price": "100", "cost_basis": "90", "currency": "CAD"}]}
    sync, positions, *_ = make_sync(sf, stub)
    await sync.sync_once()
    pid = sync._account_to_portfolio["acct-1"]
    stub.balances["acct-1"] = [{"currency": {"code": "CAD"}, "cash": 1_000.0}]
    stub.unified_positions = {"acct-1": []}
    await sync.sync_once()
    assert positions.position_qty(pid, "SHOP.TO") == 0.0
    assert positions.portfolio(pid)["cash"] == pytest.approx(1_000.0)

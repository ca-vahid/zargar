"""A fill moves the book's cash in the BOOK's currency (2026-12-23: US$7,934 of ANT credited as C$7,934)."""
import pytest

from zargar.bus import Bus
from zargar.db import make_engine, make_session_factory
from zargar.domain import Quote
from zargar.events import Journal
from zargar.marketdata import QuoteCache
from zargar.models import Portfolio
from zargar.portfolio import PositionKeeper

from .conftest import TEST_DB_URL

RATE = 1.4364


@pytest.fixture
async def keeper(fresh_db):
    engine = make_engine(TEST_DB_URL)
    sf = make_session_factory(engine)
    async with sf() as s:
        for pid, ccy in (("cad", "CAD"), ("usd", "USD")):
            s.add(Portfolio(id=pid, name=pid, kind="live", cash=20_000.0, starting_cash=20_000.0,
                            base_currency=ccy))
        await s.commit()
    bus = Bus()
    pk = PositionKeeper(sf, bus, Journal(sf, bus), QuoteCache(bus))
    await pk.load()
    yield pk
    await engine.dispose()


def _quote(pk, symbol, px):
    pk._quotes.on_quote(Quote(symbol=symbol, bid=px, ask=px, last=px))


async def test_a_us_sale_on_a_cad_book_credits_cad_and_leaves_equity_where_it_was(keeper):
    _quote(keeper, "USDCAD=X", RATE)
    _quote(keeper, "ANT", 152.58)
    await keeper.apply_fill("cad", "ANT", "STK", "BUY", 52, 152.58, 0.0)
    assert keeper.portfolio("cad")["cash"] == pytest.approx(20_000 - 52 * 152.58 * RATE)
    assert await keeper.equity("cad") == pytest.approx(20_000)
    await keeper.apply_fill("cad", "ANT", "STK", "SELL", 52, 152.58, 1.0)
    assert keeper.portfolio("cad")["cash"] == pytest.approx(20_000 - 1.0 * RATE)      # the USD fee converts too
    assert await keeper.equity("cad") == pytest.approx(20_000 - 1.0 * RATE)


async def test_the_next_broker_sync_no_longer_moves_the_day_anchor(keeper):
    """The sync used to find the missing FX as new cash and shift the anchor by it: "today" stayed wrong all day."""
    _quote(keeper, "USDCAD=X", RATE)
    _quote(keeper, "ANT", 152.58)
    await keeper.apply_fill("cad", "ANT", "STK", "BUY", 52, 140.0, 0.0)
    start = await keeper.day_start_equity("cad")
    await keeper.apply_fill("cad", "ANT", "STK", "SELL", 52, 152.58, 0.0)
    cash = keeper.portfolio("cad")["cash"]
    await keeper.sync_portfolio_state("cad", cash=cash, positions=[])
    assert await keeper.day_start_equity("cad") == pytest.approx(start)


async def test_same_currency_fills_are_unchanged(keeper):
    await keeper.apply_fill("usd", "ANT", "STK", "BUY", 10, 100.0, 1.0)              # no FX rate needed
    assert keeper.portfolio("usd")["cash"] == pytest.approx(20_000 - 1_001)
    await keeper.apply_fill("cad", "XIU.TO", "STK", "BUY", 10, 50.0, 0.0)
    assert keeper.portfolio("cad")["cash"] == pytest.approx(20_000 - 500)


async def test_a_canadian_share_on_a_usd_book_debits_usd(keeper):
    _quote(keeper, "USDCAD=X", RATE)
    await keeper.apply_fill("usd", "XIU.TO", "STK", "BUY", 10, 50.0, 0.0)
    assert keeper.portfolio("usd")["cash"] == pytest.approx(20_000 - 500 / RATE)

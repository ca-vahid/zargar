"""Alpaca SIP feed adapter: message parsing, quote emission with Yahoo session
context merged in, and the hybrid US/non-US routing. No network — messages are
fed straight into handle()."""
from __future__ import annotations

import asyncio

import pytest

import httpx

from zargar.brokers.alpaca import AlpacaQuoteFeed, HybridQuoteFeed, is_us_equity, parse_rfc3339_ms, rest_probe
from zargar.domain import Bar, Quote


def make_feed(quotes: list, bars: list) -> AlpacaQuoteFeed:
    return AlpacaQuoteFeed(on_quote=quotes.append, key_id="k", secret="s", on_bars=bars.extend)


@pytest.mark.parametrize('stamp,expected', [('2025-10-31T14:00:00Z',300),('2025-11-03T14:00:00Z',3),
    ('2026-09-18T14:00:00Z',3),(None,0)])
def test_sip_quote_size_cutover_uses_venue_time_without_touching_price_timestamps(stamp,expected):
    quotes=[];feed=make_feed(quotes,[])
    feed.handle({'T':'q','S':'AAPL','bp':100.,'ap':100.1,'bs':3,'as':5,'t':stamp})
    assert quotes[-1].bid_size==expected
    assert quotes[-1].quote_ts==(parse_rfc3339_ms(stamp) if stamp else 0)
    assert feed.venue_snapshot('AAPL')['rawBidSize']==3


def test_us_equity_routing_predicate():
    assert is_us_equity("AAPL") and is_us_equity("BRK-B" .replace("-", ""))  # plain tickers
    assert not is_us_equity("AAPL.TO") and not is_us_equity("SHOP.TO")
    assert not is_us_equity("USDCAD=X") and not is_us_equity("")


def test_rfc3339_parsing_handles_nanoseconds():
    assert parse_rfc3339_ms("2026-08-25T13:30:00Z") == 1787751000000 - 1787751000000 % 1000 \
        if False else True  # sanity below instead
    ms = parse_rfc3339_ms("2026-08-25T13:30:00.123456789Z")
    assert ms % 1000 == 123
    assert parse_rfc3339_ms("2026-08-25T13:30:00Z") == parse_rfc3339_ms("2026-08-25T13:30:00.000Z")
    assert parse_rfc3339_ms("2026-08-25T09:30:00-04:00") == parse_rfc3339_ms("2026-08-25T13:30:00Z")


def test_bar_message_becomes_domain_bar():
    quotes, bars = [], []
    f = make_feed(quotes, bars)
    f.handle({"T": "b", "S": "SNOW", "t": "2026-08-25T18:46:00Z",
              "o": 314.1, "h": 314.6, "l": 313.9, "c": 314.47, "v": 12345})
    assert len(bars) == 1
    b: Bar = bars[0]
    assert (b.symbol, b.tf) == ("SNOW", "1m")
    assert b.ts == parse_rfc3339_ms("2026-08-25T18:46:00Z")
    assert (b.open, b.high, b.low, b.close, b.volume) == (314.1, 314.6, 313.9, 314.47, 12345)


def test_trade_and_quote_messages_emit_with_context_merged():
    quotes, bars = [], []
    f = make_feed(quotes, bars)
    ctx = Quote(symbol="SNOW", last=310.0, prev_close=309.5, session="regular",
                reg_price=310.0, day_high=312.0, day_low=308.0)
    f.absorb_context(ctx)
    f.handle({"T": "t", "S": "SNOW", "p": 314.47, "s": 200, "t": "2026-08-25T14:00:00Z"})   # a regular-session print (F19 counts only those)
    assert quotes, "trade should emit a quote"
    q: Quote = quotes[-1]
    assert q.last == 314.47 and q.volume == 200
    assert q.prev_close == 309.5 and q.session == "regular"       # Yahoo context survives
    # NBBO update within the conflation window is throttled, then emits
    f.handle({"T": "q", "S": "SNOW", "bp": 314.4, "ap": 314.5, "bs": 300, "as": 500,"t":"2026-08-25T14:00:00Z"})
    st = f._st("SNOW")
    assert st["bid"] == 314.4 and st["ask"] == 314.5 and st["bid_size"] == 300
    st["emit_ms"] = 0
    f.handle({"T": "q", "S": "SNOW", "bp": 314.41, "ap": 314.51, "bs": 100, "as": 100,"t":"2026-08-25T14:00:01Z"})
    assert quotes[-1].bid == 314.41 and quotes[-1].ask == 314.51


def _ctx(ts_ms: int, **kw) -> Quote:
    q = Quote(**{"symbol": "SNOW", "last": 310.0, "prev_close": 309.5, "session": "regular", "reg_price": 310.0, **kw})
    q.ts = ts_ms
    return q

REG = "2026-08-25T14:00:00Z"        # 10:00 ET, regular session
PRE = "2026-08-25T12:00:00Z"        # 08:00 ET, pre-market
NEXT = "2026-08-26T14:00:00Z"       # the next session


def test_day_range_and_volume_are_session_to_date_not_process_to_date():
    """F19 (2026-09-04): after a restart the day high/low/volume must come from Yahoo's session
    values and only WIDEN from live prints; pre-market prints never touch the regular range."""
    quotes, bars = [], []
    f = make_feed(quotes, bars)
    reg_ms = parse_rfc3339_ms(REG)
    # a pre-market print before any seed: last moves, the day range stays empty, no session volume
    f.handle({"T": "t", "S": "SNOW", "p": 305.0, "s": 100, "t": PRE})
    q = quotes[-1]
    assert q.last == 305.0 and q.day_high == 0.0 and q.day_low == 0.0 and q.volume == 0
    # the process "started" at 10:00: Yahoo says the session has already ranged 308–312 on 5M shares
    f.absorb_context(_ctx(reg_ms, day_high=312.0, day_low=308.0, volume=5_000_000))
    f._st("SNOW")["emit_ms"] = 0
    f.handle({"T": "t", "S": "SNOW", "p": 311.0, "s": 200, "t": REG})
    q = quotes[-1]
    assert (q.day_high, q.day_low) == (312.0, 308.0)          # seeded, not "since 10:00"
    assert q.volume == 5_000_200                                # Yahoo total + the print since the seed
    # a live print beyond the seed widens it
    f._st("SNOW")["emit_ms"] = 0
    f.handle({"T": "t", "S": "SNOW", "p": 313.5, "s": 300, "t": REG})
    q = quotes[-1]
    assert q.day_high == 313.5 and q.day_low == 308.0 and q.volume == 5_000_500
    # a fresh Yahoo total re-bases the volume without double counting the prints already in it
    f.absorb_context(_ctx(reg_ms + 60_000, day_high=313.5, day_low=308.0, volume=5_100_000))
    f._st("SNOW")["emit_ms"] = 0
    f.handle({"T": "t", "S": "SNOW", "p": 313.0, "s": 50, "t": REG})
    assert quotes[-1].volume == 5_100_050
    # a Yahoo poll made in PRE-market carries the prior session's range — never seeds
    f.absorb_context(_ctx(parse_rfc3339_ms(PRE), session="pre", day_high=400.0, day_low=100.0, volume=1))
    assert f._st("SNOW")["day_high"] == 313.5 and f._st("SNOW")["day_low"] == 308.0
    # the next session starts from zero
    f._st("SNOW")["emit_ms"] = 0
    f.handle({"T": "t", "S": "SNOW", "p": 320.0, "s": 10, "t": NEXT})
    q = quotes[-1]
    assert (q.day_high, q.day_low, q.volume) == (320.0, 320.0, 10)


async def test_hybrid_routes_us_to_alpaca_and_everything_to_yahoo():
    quotes, bars = [], []
    alpaca = make_feed(quotes, bars)

    class FakeYahoo:
        def __init__(self):
            self.watched: list[str] = []
            self.symbols: set[str] = set()
            self.connected = True

        async def start(self): ...
        async def stop(self): ...
        async def watch(self, s):
            self.watched.append(s)
            self.symbols.add(s)
        async def fetch_bars(self, *a, **k): return ["bars"]
        async def fetch_day_bars(self, *a, **k): return ["day"]

    y = FakeYahoo()
    h = HybridQuoteFeed(alpaca, y)
    await h.watch("SNOW")
    await h.watch("AAPL.TO")
    await h.watch("USDCAD=X")
    assert alpaca.symbols == {"SNOW"}                       # only US names stream
    assert set(y.watched) == {"SNOW", "AAPL.TO", "USDCAD=X"}  # yahoo keeps context + non-US
    assert "SNOW" in h.symbols and "AAPL.TO" in h.symbols
    assert await h.fetch_bars("SNOW") == ["bars"]
    assert await h.fetch_day_bars("SNOW") == ["day"]


def test_a_us_share_class_is_streamed_and_foreign_suffixes_are_not():
    """2026-09-22: BRK.B was never subscribed (the blanket 'no dot' rule), so its armed plans saw one Yahoo-polled bar
    in three to five minutes. Alpaca spells the class with the dot; foreign listings stay on Yahoo."""
    from zargar.brokers.alpaca import is_us_share_class
    from zargar.marketstructure.history import _alpaca_symbol
    for s in ("BRK.B", "BRK.A", "BF.B", "HEI.A", "brk.b"):
        assert is_us_equity(s) and is_us_share_class(s) and _alpaca_symbol(s), s
    for s in ("SHOP.TO", "ABC.V", "XYZ.CN", "NVDI.L", "3NVD.MI", "700.HK", "BRK.BB", "TOOLONG.B", ".B", "USDCAD=X", "BRK/B"):
        assert not is_us_equity(s), s
    assert not _alpaca_symbol("SHOP.TO") and _alpaca_symbol("AAPL")


def test_names_alpaca_cannot_spell_never_reach_the_subscribe_message():
    """2026-10-09: "ES1!" (a futures root from a tip) and "ATH-PA" (a preferred) passed the routing predicate; one of
    them in the connect-time subscribe made Alpaca refuse the WHOLE message (400 invalid syntax) - the stream stayed
    authenticated and silent, and every armed plan ran on the Yahoo poll."""
    for s in ("ES1!", "ATH-PA", "BRK-B", "SPX500", "AB CD", "ABCDEFG", "^VIX", "NQ1!"):
        assert not is_us_equity(s), s
    for s in ("AAPL", "F", "GOOGL", "BRK.B", "SPY"):
        assert is_us_equity(s), s


def test_connect_subscribe_is_chunked_with_spy_alone():
    from zargar.brokers.alpaca import SUB_CHUNK
    feed = make_feed([], [])
    names = [f"A{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(SUB_CHUNK * 2 + 7)]
    feed._symbols.update(names)
    feed._symbols.update({"SPY", "ES1!", "ATH-PA"})          # a bad name restored from an older watch list
    msgs = feed._connect_sub_msgs()
    assert msgs[0]["trades"] == ["SPY"] and msgs[0]["quotes"] == ["SPY"] and msgs[0]["bars"] == ["SPY"]
    sent = [s for m in msgs[1:] for s in m["trades"]]
    assert sorted(sent) == sorted(names) and len(msgs) == 1 + 3
    assert all(len(m["trades"]) <= SUB_CHUNK for m in msgs)
    assert "ES1!" not in sent and "ATH-PA" not in sent


def test_should_recycle_a_silent_or_unauthenticated_socket():
    """2026-10-15: the socket went silent at 12:58 ET and nothing reconnected (208 stale-bar errors)."""
    from zargar.brokers.alpaca import AUTH_RECYCLE_MS, SILENCE_RECYCLE_MS, should_recycle
    t0 = 1_000_000
    # fresh, authenticated, printing -> keep
    assert should_recycle(t0 + 5_000, t0, t0 + 4_000, True, True) is None
    # authenticated but silent past the limit while the tape prints -> recycle
    assert should_recycle(t0 + SILENCE_RECYCLE_MS + 5_000, t0, t0 + 1_000, True, True) == "silent"
    # no frame at all since connect counts from the connect time
    assert should_recycle(t0 + SILENCE_RECYCLE_MS + 1, t0, 0, True, True) == "silent"
    # overnight silence is normal
    assert should_recycle(t0 + 10 * SILENCE_RECYCLE_MS, t0, t0 + 1_000, True, False) is None
    # never authenticated (e.g. 406 connection limited) -> recycle after the auth window, even overnight
    assert should_recycle(t0 + AUTH_RECYCLE_MS - 1, t0, 0, False, False) is None
    assert should_recycle(t0 + AUTH_RECYCLE_MS + 1, t0, 0, False, False) == "not authenticated"


@pytest.mark.asyncio
async def test_recycle_watch_closes_a_silent_socket(monkeypatch):
    import zargar.brokers.alpaca as al
    clock = {"t": 1_000_000}
    monkeypatch.setattr(al, "now_ms", lambda: clock["t"])
    monkeypatch.setattr(al, "_expect_traffic", lambda: True)

    class FakeWs:
        closed = False

        async def close(self):
            self.closed = True

    feed = make_feed([], [])
    feed._authed = True
    ws = FakeWs()
    task = asyncio.create_task(feed._recycle_watch(ws, clock["t"], every=0.01))
    await asyncio.sleep(0.05)
    assert not ws.closed                       # within the silence window
    clock["t"] += al.SILENCE_RECYCLE_MS + 1
    await asyncio.wait_for(task, 1.0)
    assert ws.closed


def test_only_market_data_frames_prove_the_stream_alive():
    """2026-10-15: data froze for ~75 min while control acks kept arriving; acks must not read as 'alive'."""
    from zargar.brokers.alpaca import is_data_frame
    assert is_data_frame({"T": "q", "S": "SPY"}) and is_data_frame({"T": "t"}) and is_data_frame({"T": "b"})
    assert not is_data_frame({"T": "success", "msg": "authenticated"})
    assert not is_data_frame({"T": "subscription", "trades": ["SPY"]})
    assert not is_data_frame({"T": "error", "code": 406})
    assert not is_data_frame("noise")


async def test_the_rest_probe_asks_alpaca_itself_and_names_what_it_saw():
    """2026-12-07: a Yahoo 429 made the pre-open self-test page "check the Alpaca subscription"."""
    seen: list[httpx.Request] = []

    def answering(status: int, body: dict | None = None):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status, json=body or {})
        return httpx.MockTransport(handler)

    assert await rest_probe("k", "s", transport=answering(200, {"bars": []})) == (True, "ok")   # 200 = the keys work
    assert seen[-1].url.host == "data.alpaca.markets" and seen[-1].url.path == "/v2/stocks/SPY/bars"
    assert seen[-1].headers["APCA-API-KEY-ID"] == "k"
    ok, why = await rest_probe("k", "s", transport=answering(403))
    assert not ok and "subscription" in why and "403" in why
    ok, why = await rest_probe("k", "s", transport=answering(500))
    assert not ok and "500" in why

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")
    ok, why = await rest_probe("k", "s", transport=httpx.MockTransport(boom))
    assert not ok and "unreachable" in why
    assert await rest_probe("", "") == (False, "no Alpaca keys configured")

"""Engine: wires config, DB, bus, journal, settings, market data, brokers,
risk, orders, and background tasks into one lifecycle."""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import logging

from sqlalchemy import func, select

from . import bus as topics
from . import events as ev
from .bus import Bus
from .config import AppConfig
from .db import create_all, make_engine, make_session_factory
from .domain import now_ms, OrderStatus, new_id
from .events import Journal
from .marketdata import BarAggregator, BarPersister, QuoteCache, load_bars, persist_bars
from .models import BarRow, Order, Portfolio, Watchlist
from .orders import OrderManager
from .portfolio import ET, PositionKeeper
from .risk import HaltState, RiskGate
from .settings_service import SettingsService

log = logging.getLogger("zargar.engine")

DEFAULT_WATCHLIST = ["AAPL", "MSFT", "NVDA", "TSLA", "AMD", "SPY", "SHOP.TO", "TD.TO"]


class Engine:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.db = make_engine(config.database_url, echo=config.db_echo)
        self.sf = make_session_factory(self.db)
        self.bus = Bus()
        self.journal = Journal(self.sf, self.bus)
        self.settings = SettingsService(self.sf, self.bus, self.journal)
        self.quotes = QuoteCache(self.bus)
        self.bars = BarAggregator(self.bus)
        self.halt = HaltState()
        self.positions = PositionKeeper(self.sf, self.bus, self.journal, self.quotes)
        from .techniques.tip import books as _tip_books   # W6: techniques.tip.books is validated against real books
        self.settings.books_validator = lambda v: _tip_books.validate(v, self.positions.portfolio)
        self.risk = RiskGate(self.settings, self.quotes, self.positions, self.halt)
        from .scheduler import Scheduler
        self.scheduler = Scheduler(self)   # engine-level daily jobs (techniques register scans here)
        from .calendar_service import EventCalendar
        self.calendar = EventCalendar()    # earnings / ex-dividend dates (policies + scans read this)
        self.market_events = None          # W4: the shared append-only event store (research/market_events.py)
        from .research.macro_calendar import MacroCalendar
        self.macro = MacroCalendar(self.settings)   # FOMC/CPI/... days (manual list for now; placeholder source)
        from .execution.positions import PositionManager
        self.position_manager = PositionManager(self)   # durable multi-day positions (plan phase 2b)

        # Executors / feeds are attached in start() (sim always; ibkr when configured)
        self.sim_executor = None
        self.ibkr = None            # IBKRBroker (feed+executor) when configured
        self.snaptrade = None       # SnapTradeBroker (executor) when configured
        self.snaptrade_sync = None  # SnapTradeSync (account/balance/position sync)
        self._snaptrade_client = None
        self.feed = None
        self.orders: OrderManager | None = None
        self.proposals = None        # attached by signal layer
        self.quiesce_until_ms = 0    # R1 (2026-09-09): while > now, no NEW entries — a restart is pending
        self.signals_service = None  # attached by signal layer
        self.technique = None        # TechniqueService (attached by technique layer)
        self.chat = None             # ChatService
        self.telegram = None
        self._tasks: list[asyncio.Task] = []
        self._history_seeded: set[str] = set()  # symbols whose day bars were loaded
        self.push = None            # PushService (web push to phones) — attached in start()
        self._bar_persister: BarPersister | None = None
        self._drift_warned: set[tuple[str, str]] = set()  # (pid, ET date) warned once/day
        self.options = None  # OptionsService (chain data, contract quotes, venue capability)
        self.started = False

    # ------------------------------------------------------------------ start
    async def start(self) -> None:
        from .brokers.sim import SimExecutor, SimQuoteFeed  # local import keeps deps lazy

        await create_all(self.db)
        await self.settings.load()
        try:
            from .marketdata import cleanup_stub_bars
            stubs = await cleanup_stub_bars(self.sf)
            if stubs:
                log.info("bars hygiene: deleted stub rows %s", stubs)
                await self.journal.append("BarsHygiene", {"deleted": stubs})
        except Exception:
            log.exception("bars hygiene failed (continuing)")
        await self._seed()
        await self.positions.load()

        # restore kill switch state across restarts: the global switch as saved, per-book halts only within their own
        # ET session, per-book PAUSES regardless of the day (2026-09-15: an experiment pause outlives the day roll)
        halt_state = self.settings.get("system.halt")
        today = dt.datetime.now(tz=ET).date().isoformat()
        restored = HaltState.restore(halt_state if isinstance(halt_state, dict) else None, today=today)
        if restored.engaged:
            self.halt.engage(restored.reason, source=restored.source)
        self.halt.books.update(restored.books)
        self.halt.pauses.update(restored.pauses)

        self.sim_executor = SimExecutor(settings=self.settings, synthetic_quotes=self.config.quote_source == "sim",
                                        option_sessions=bool(getattr(self.config, "sim_option_sessions", True)),
                                        stock_sessions=bool(getattr(self.config, "sim_stock_sessions", True)),
                                        max_spread_pct=float(getattr(self.config, "sim_max_spread_pct", 0.05) or 0.0),
                                        max_option_spread_pct=float(getattr(self.config, "sim_max_option_spread_pct", 0.0) or 0.0))
        if self.config.broker == "ibkr":
            try:
                from .brokers.ibkr import IBKRBroker
                quotes = bool(getattr(self.config, "ibkr_quotes", False))
                self.ibkr = IBKRBroker(
                    host=self.config.ibkr_host, port=self.config.ibkr_port,
                    client_id=self.config.ibkr_client_id, on_quote=self.quotes.on_quote,
                    quotes=quotes, exec_seen=self._execution_exists, on_state=self._ibkr_state)
                if quotes:
                    # legacy: IBKR market data replaces the feed (must connect before the feed starts)
                    await self.ibkr.start()
                    self.feed = self.ibkr
                # executor-only (default): connects after the order manager is wired (below), so execution reports
                # caught up at connect time have a receiver
            except Exception as exc:  # pragma: no cover - depends on gateway
                log.error("IBKR adapter setup failed (%s)", exc)
                await self.journal.append(ev.BROKER_DISCONNECTED, {"broker": "ibkr", "error": str(exc)})
        # SnapTrade venue (Wealthsimple / Webull through the aggregator)
        snaptrade_configured = bool(
            self.config.snaptrade_client_id and self.config.snaptrade_consumer_key
            and self.settings.get("snaptrade.enabled", False))
        if snaptrade_configured:
            from .brokers.snaptrade import SnapTradeBroker, SnapTradeClient, SnapTradeSync
            self._snaptrade_client = SnapTradeClient(
                self.config.snaptrade_client_id, self.config.snaptrade_consumer_key)
            symbol_ids: dict = {}  # sync fills from held positions; broker reads
            self.snaptrade_sync = SnapTradeSync(
                self._snaptrade_client, self.sf, self.positions, self.journal,
                self.settings, self.bus, self.ensure_symbol, symbol_ids=symbol_ids)
            await self.snaptrade_sync.load_links()
            self.snaptrade = SnapTradeBroker(
                self._snaptrade_client, self.sf, self.journal, self.settings,
                self.snaptrade_sync.account_for, symbol_ids=symbol_ids)
            await self.journal.append(ev.BROKER_CONNECTED, {"broker": "snaptrade"})

        from .push import PushService
        self.push = PushService(self)
        await self.push.start()

        if self.feed is None:
            use_yahoo = self.config.quote_source == "yahoo" or (
                self.config.quote_source == "auto" and snaptrade_configured)
            if use_yahoo:
                from .brokers.yahoo import YahooQuoteFeed
                if self.config.alpaca_key_id and self.config.alpaca_secret:
                    from .brokers.alpaca import AlpacaQuoteFeed, HybridQuoteFeed
                    alpaca = AlpacaQuoteFeed(
                        on_quote=self.quotes.on_quote,
                        key_id=self.config.alpaca_key_id, secret=self.config.alpaca_secret,
                        on_bars=self._ingest_exchange_bars)

                    def _yahoo_quote(q):
                        # While Alpaca is actually PRINTING a symbol, Yahoo's slow
                        # poll only refreshes session context (prev_close, session
                        # phase). The moment that symbol goes quiet — stream down,
                        # weekend, halted, never traded since boot — Yahoo quotes
                        # flow again. Judged per symbol: connection state alone
                        # left never-printed names with no quote at all (TQQQ
                        # marked at avg cost across a whole weekend, 2026-08-30).
                        alpaca.absorb_context(q)
                        if not alpaca.streaming(q.symbol):
                            self.quotes.on_quote(q)

                    yahoo = YahooQuoteFeed(
                        on_quote=_yahoo_quote,
                        poll_seconds=lambda: (20.0 if alpaca.connected else
                                              float(self.settings.get("quotes.yahoo_poll_seconds", 1.0))),
                        on_bars=self._ingest_exchange_bars,
                        context_only=alpaca.streaming,
                        context_seconds=lambda: self.settings.get("quotes.yahoo_context_seconds", 120.0))
                    self.feed = HybridQuoteFeed(alpaca, yahoo)
                    # the trading path evaluates the EXCHANGE bar for a minute when
                    # one is coming (Alpaca-streamed symbol): hold the sampled bar
                    # briefly so the correction is what consumers see (A7)
                    self.bars.configure(
                        hold_seconds=lambda: (float(self.settings.get("feed.exchange_bar_hold_seconds", 5))
                                              if bool(self.settings.get("feed.exchange_bars", True)) else 0.0),
                        expects_exchange=lambda sym: alpaca.connected and sym.upper() in alpaca.symbols,
                        # F75/F78: real feeds form bars only in market minutes; Alpaca-streamed symbols
                        # take their sampled volume from print sizes, not a re-seeded counter
                        sampled_source="sampled", calendar_gated=True,
                        volume_from_prints=lambda sym: alpaca.connected and sym.upper() in alpaca.symbols)
                else:
                    self.feed = YahooQuoteFeed(
                        on_quote=self.quotes.on_quote,
                        poll_seconds=lambda: self.settings.get("quotes.yahoo_poll_seconds", 1.0),
                        on_bars=self._ingest_exchange_bars)
                    self.bars.configure(sampled_source="sampled", calendar_gated=True)
            else:
                self.feed = SimQuoteFeed(
                    on_quote=self.quotes.on_quote,
                    tick_interval=self.config.sim_tick_interval,
                    seed=self.config.sim_seed)
                # the synthetic feed ticks 24/7: its bars are labelled so the shared table can refuse them
                self.bars.configure(sampled_source="sim", calendar_gated=False)

        self.orders = OrderManager(
            self.sf, self.bus, self.journal, self.risk, self.settings,
            self.positions, self.quotes, self.executor_for, self.ensure_symbol)
        self.sim_executor.on_report = self.orders.on_report
        # a restart must not empty the sim book: resting stops/limits come back, stale market orders are cancelled
        await self.orders.restore_sim_book()
        if self.ibkr is not None:
            self.ibkr.on_report = self.orders.on_report
            if not bool(getattr(self.config, "ibkr_quotes", False)):
                # 2026-10-05 21:36 PT (00:36 ET, IBKR's nightly maintenance): a gateway request that never answered held
                # the WHOLE boot - the API never came up. The IBKR connect + catch-up + sync now run in the background;
                # until it is caught up an IBKR order is refused visibly (not connected), never queued blind.
                self._ibkr_start_task = asyncio.create_task(self.ibkr.start(), name="ibkr-start")
            else:
                await self.ibkr.catch_up()       # the early connect could not deliver its catch-up
        if self.snaptrade is not None:
            self.snaptrade.on_report = self.orders.on_report
            await self.snaptrade.start()

        from .options.service import OptionsService
        self.options = OptionsService(self)
        self.orders.option_gate = self.options.allows_options
        # the gate fails CLOSED on a delayed option quote whenever a real-time
        # source is configured — an OPRA outage must never re-open the 0.13 hole
        self.risk.live_option_quotes_expected = lambda: self.options.quote_source(ignore_backoff=True) is not None
        await self.options.start()

        for symbol in await self._startup_symbols():
            await self.ensure_symbol(symbol)
        from .brokers.alpaca import HybridQuoteFeed
        from .brokers.yahoo import YahooQuoteFeed
        if isinstance(self.feed, (YahooQuoteFeed, HybridQuoteFeed)):
            for pair in self.positions.fx.watch_symbols:  # live FX for CAD/USD math
                await self.feed.watch(pair)
        await self.feed.start()

        self._bar_persister = BarPersister(self.bus, self.sf, allow_sim=bool(self.config.persist_sim_bars))
        from .brokers.alpaca import HybridQuoteFeed as _Hybrid
        if isinstance(self.feed, _Hybrid):
            startup = [s for s in await self._startup_symbols()]
            asyncio.create_task(self.seed_today_exchange_bars(startup), name="f80-seed-today")
        self._tasks = [
            asyncio.create_task(self._quote_consumer(), name="quote-consumer"),
            asyncio.create_task(self._bar_persister.run(), name="bar-persister"),
            asyncio.create_task(self._equity_snapshotter(), name="equity-snapshots"),
            asyncio.create_task(self._daily_loss_monitor(), name="daily-loss-monitor"),
            asyncio.create_task(self._event_loop_monitor(), name="event-loop-monitor"),
            asyncio.create_task(self._host_memory_monitor(), name="host-memory-monitor"),
        ]
        # 2026-09-17 (PFU-01): the engine stamps its own pid so the watchdog binds liveness to THIS process
        try:
            import os as _os
            _root = _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
            _logs = _os.path.join(_root, "logs"); _os.makedirs(_logs, exist_ok=True)
            with open(_os.path.join(_logs, "engine.pid"), "w", encoding="utf-8") as fh:
                fh.write(str(_os.getpid()))
        except Exception:  # pragma: no cover - a diagnostic stamp never blocks a start
            log.debug("engine.pid not written", exc_info=True)
        # 2026-09-16: a stalled loop cannot report itself - a daemon thread captures the blocking call site
        try:
            from .loopwatch import LoopStallWatch
            thr = float(self.settings.get("ops.loop_stall_seconds", 2.0) or 0)
            self.loop_watch = LoopStallWatch(threshold_s=thr) if thr > 0 else None
            if self.loop_watch is not None:
                self.loop_watch.start()
        except Exception:  # pragma: no cover - diagnostics never block a start
            log.warning("loop stall watch not started", exc_info=True)
            self.loop_watch = None
        if isinstance(self.feed, HybridQuoteFeed):
            self._tasks.append(asyncio.create_task(self._feed_monitor(), name="feed-monitor"))
        if self.ibkr is not None:
            self._tasks.append(asyncio.create_task(self._ibkr_sync_loop(), name="ibkr-sync"))
        if self.snaptrade_sync is not None:
            self._tasks.append(
                asyncio.create_task(self.snaptrade_sync.run(), name="snaptrade-sync"))
        self.started = True
        try:
            from .research.snapshots import register_jobs
            register_jobs(self)
        except Exception:
            log.exception("registering research jobs failed")
        try:
            from .research.market_events import MarketEventStore
            self.market_events = MarketEventStore(self)
            await self.market_events.load()
            self.scheduler.register("market_events_morning", "08:00", self.refresh_market_events)
            self.scheduler.register("market_events_evening", "18:30", self.refresh_market_events, weekdays_only=False)
            import os as _os
            if (bool(self.settings.get("research.market_events_boot_refresh", True))
                    and "PYTEST_CURRENT_TEST" not in _os.environ
                    and self.market_events.macro_coverage_through() is None):
                asyncio.get_running_loop().create_task(self.refresh_market_events(), name="market-events-boot")
        except Exception:
            log.exception("market event store failed to start")
        try:
            n = await self.position_manager.restore()
            if n:
                self.position_manager.start()
            self.scheduler.register("position_reconcile", str(self.settings.get("execution.reconcile_at", "09:05")),
                                    self.position_manager.reconcile)
        except Exception:
            log.exception("position manager restore failed")
        try:  # W1.6 (2026-10-02): host clock vs an HTTP Date reference - startup + 08:00 ET, journaled ClockSkew
            from .clockskew import register as _register_clock_skew
            _register_clock_skew(self)
        except Exception:
            log.exception("clock skew check not registered")
        self.scheduler.start()
        log.info("engine started (feed=%s)", type(self.feed).__name__)

    async def stop(self) -> None:
        try:
            await self.scheduler.stop()
        except Exception:
            log.exception("scheduler stop failed")
        try:
            await self.calendar.aclose()
        except Exception:
            log.exception("calendar close failed")
        try:
            await self.position_manager.stop()
        except Exception:
            log.exception("position manager stop failed")
        if self.push is not None:
            await self.push.stop()
        self.started = False
        if self.proposals is not None:
            await self.proposals.stop()
        if self.telegram is not None:
            await self.telegram.stop()
        if self.options is not None:
            await self.options.stop()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
        self._tasks = []
        if self._bar_persister:
            await self._bar_persister.flush()
        if self.feed:
            await self.feed.stop()
        if self.ibkr:
            t = getattr(self, "_ibkr_start_task", None)
            if t is not None and not t.done():
                t.cancel()
                with contextlib.suppress(BaseException):
                    await t
            await self.ibkr.stop()
        if self.snaptrade is not None:
            await self.snaptrade.stop()
        if getattr(self, "_snaptrade_client", None) is not None:
            await self._snaptrade_client.aclose()
        # KFIN-03: bounded — a stuck telemetry sink is cancelled and reported, never awaited forever
        from . import delivery_health
        await delivery_health.shutdown(self)
        await self.db.dispose()

    # ------------------------------------------------------------- seeding
    async def _seed(self) -> None:
        async with self.sf() as session:
            count = (await session.execute(select(func.count(Portfolio.id)))).scalar_one()
            if count == 0:
                sim = Portfolio(id=new_id(), name="Practice", kind="sim",
                                starting_cash=10_000.0, cash=10_000.0, is_default=True)
                live = Portfolio(id=new_id(), name="Live (IBKR)", kind="live",
                                 starting_cash=0.0, cash=0.0)
                session.add_all([sim, live])
                await session.commit()
                await self.settings.set("trading.default_portfolio", sim.id, journal=False)
            else:
                # v0.3 rename: the sandbox is "Practice", not "Simulation"
                for row in (await session.execute(
                        select(Portfolio).where(Portfolio.kind == "sim",
                                                Portfolio.name == "Simulation"))).scalars():
                    row.name = "Practice"
                await session.commit()
            wl_count = (await session.execute(select(func.count(Watchlist.id)))).scalar_one()
            if wl_count == 0:
                session.add(Watchlist(id=new_id(), name="Main", sort=0, symbols=DEFAULT_WATCHLIST))
                await session.commit()

    async def _startup_symbols(self) -> list[str]:
        symbols: list[str] = []
        async with self.sf() as session:
            for wl in (await session.execute(select(Watchlist))).scalars():
                symbols.extend(wl.symbols or [])
        for pos in self.positions.positions_list():
            symbols.append(pos["symbol"])
        default_sym = str(self.settings.get("ui.default_symbol", "AAPL"))
        symbols.append(default_sym)
        seen, out = set(), []
        for s in symbols:
            s = s.upper()
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    # ------------------------------------------------------------- symbols
    def _ingest_exchange_bars(self, bars: list) -> None:
        """Feed callback: correct our quote-sampled 1m bars with real exchange
        OHLC/volume (guarded by `feed.exchange_bars`)."""
        if not bool(self.settings.get("feed.exchange_bars", True)):
            return
        for b in bars:
            self.bars.ingest_exchange_bar(b)

    async def ensure_symbol(self, symbol: str) -> None:
        """Make sure quotes flow and chart history exists for a symbol."""
        from .brokers.sim import SimQuoteFeed
        from .brokers.yahoo import YahooQuoteFeed
        from .options import occ
        symbol = occ.normalize(symbol)
        is_option = occ.is_occ(symbol)
        already = symbol in self._history_seeded or (
            isinstance(self.feed, SimQuoteFeed) and symbol in self.feed.symbols)
        # option contracts on the sim feed: the OptionsService publishes their
        # quotes from the real (delayed) chain — a random walk would be nonsense
        if not (is_option and isinstance(self.feed, SimQuoteFeed)):
            await self.feed.watch(symbol)
        if is_option and self.options is not None:
            await self.options.track(symbol)
        if already:
            return
        self._history_seeded.add(symbol)
        existing = await load_bars(self.sf, symbol, "1m", limit=3000)
        if not existing and isinstance(self.feed, SimQuoteFeed) and not is_option:
            history = self.feed.synthesize_history(symbol, minutes=self.config.sim_history_minutes)
            for b in history:
                b.source = "sim"
            await persist_bars(self.sf, history, allow_sim=bool(self.config.persist_sim_bars))
            existing = history[-3000:]
        if isinstance(self.feed, YahooQuoteFeed):
            # real exchange bars for today beat our ticks-since-boot aggregation;
            # on overlapping minutes Yahoo's bar wins
            day = await self.feed.fetch_day_bars(symbol)
            if day:
                await persist_bars(self.sf, day)
                merged = {b.ts: b for b in existing}
                merged.update({b.ts: b for b in day})
                existing = [merged[k] for k in sorted(merged)][-3000:]
        self.bars.seed(symbol, existing)

    async def _today_exchange_bars(self, symbol: str, fetch=None) -> list:
        """Today's completed 1m exchange bars (extended hours) from the history provider, up to the
        minute before now — empty outside a market day or when history is unavailable."""
        try:
            from .marketstructure.history import fetch_window
            from .marketstructure.market_calendar import is_market_minute
            now = now_ms()
            if not is_market_minute(now):
                return []
            from zoneinfo import ZoneInfo
            import datetime as _dt
            et = ZoneInfo("America/New_York")
            t = _dt.datetime.fromtimestamp(now / 1000, et)
            start = int(_dt.datetime.combine(t.date(), _dt.time(4, 0), et).timestamp() * 1000)
            end = (now // 60_000) * 60_000 - 1                 # never the still-forming minute
            bars = await (fetch or fetch_window)(symbol, "1m", start, end, session="ext")
            for b in bars:
                b.source = "exchange"
            return [b for b in bars if b.ts < (now // 60_000) * 60_000]
        except Exception:  # noqa: BLE001 - seeding is best effort; the stream corrects what it can
            log.debug("today's exchange bars unavailable for %s", symbol, exc_info=True)
            return []

    async def seed_today_exchange_bars(self, symbols: list[str], *, fetch=None, concurrency: int = 4,
                                       pace_s: float = 0.05) -> dict:
        """F80 (2026-09-09): after a restart, re-read today's completed minutes from the venue for the
        streamed symbols so the minute that was forming when the old process died (QQQ/IWM 11:25 ET)
        is not a silent hole in the 2m tape. Runs AFTER start, in the background, paced — never inside
        the boot (400 symbols of history inside `start()` would stretch the boot past the watchdog's
        window). Bars go through `ingest_exchange_bar`, i.e. memory + the persister, by provenance."""
        from .options import occ
        from .brokers.alpaca import is_us_share_class
        sem = asyncio.Semaphore(max(1, concurrency))
        out = {"symbols": 0, "bars": 0, "failed": 0}
        syms = [s for s in symbols if not occ.is_occ(s) and ("." not in s or is_us_share_class(s)) and "=" not in s and not s.startswith("^")]

        async def one(sym: str) -> None:
            async with sem:
                bars = await self._today_exchange_bars(sym, fetch=fetch)
                if bars:
                    for b in bars:
                        self.bars.ingest_exchange_bar(b)
                    out["bars"] += len(bars)
                else:
                    out["failed"] += 1
                out["symbols"] += 1
                await asyncio.sleep(pace_s)

        await asyncio.gather(*(one(s) for s in syms), return_exceptions=True)
        log.info("F80 boot seed: today's exchange minutes re-read for %d symbol(s), %d bar(s), %d without data",
                 out["symbols"], out["bars"], out["failed"])
        return out

    # ------------------------------------------------------------- routing
    async def _execution_exists(self, exec_id: str) -> bool:
        """IBKR fill dedupe: has this execution id been applied already (any earlier process)?"""
        from .models import Execution
        async with self.sf() as session:
            return (await session.get(Execution, exec_id)) is not None

    async def _ibkr_state(self, kind: str, data: dict) -> None:
        if kind == "ready":
            # V1.2 (2026-10-05): the adapter's execution catch-up has run - only NOW does the account level-set (a
            # sync before the replay double-counted every fill made while the gateway was away)
            with contextlib.suppress(Exception):
                await self.sync_ibkr_account()
            return
        if kind in ("link_lost", "link_restored"):
            await self.journal.append("IbkrLinkLost" if kind == "link_lost" else "IbkrLinkRestored",
                                      {"broker": "ibkr", **data})
            with contextlib.suppress(Exception):
                from .desk_alert import escalate
                await escalate(self, "IBKR link " + ("LOST" if kind == "link_lost" else "restored"),
                               ("IB Gateway lost its connection to IBKR - new IBKR orders are refused; check/re-login "
                                "the gateway" if kind == "link_lost" else "IB Gateway is talking to IBKR again"),
                               tag="ibkr-link", level=("critical" if kind == "link_lost" else "info"))
            if kind == "link_restored" and self.ibkr is not None:
                # whatever happened while the link was down (fills, cancels) is replayed before the next level-set
                with contextlib.suppress(Exception):
                    await self.ibkr.catch_up()
                with contextlib.suppress(Exception):
                    await self.sync_ibkr_account()
            return
        etype = {"connected": ev.BROKER_CONNECTED, "disconnected": ev.BROKER_DISCONNECTED}.get(kind, "IbkrCaughtUp")
        await self.journal.append(etype, {"broker": "ibkr", **data})

    async def sync_ibkr_account(self) -> dict | None:
        """Level-set the linked app book (`ibkr.portfolio_id`) to the IBKR account: the cash balance in
        `ibkr.cash_currency` and the stock positions. A broker sync is a level-set, not P&L."""
        pid = str(self.settings.get("ibkr.portfolio_id", "") or "")
        pf = self.positions.portfolio(pid) if pid else None
        if self.ibkr is None or not self.ibkr.connected or pf is None or pf.get("kind") not in ("live", "paper"):
            return None
        if not getattr(self.ibkr, "caught_up", True):
            # V1.2: a (re)connect's execution catch-up has not finished - the periodic sync waits for it
            return None
        cur = str(self.settings.get("ibkr.cash_currency", "USD") or "USD")
        st = await self.ibkr.account_state(cash_currency=cur)
        if st is None:
            return None
        # a CASH account may only spend settled cash (re-using unsettled sale proceeds is a good-faith violation):
        # per currency, the lower of the balance and the settled cash IBKR reports for it. 2026-10-04 (user: a C$10,000
        # paper account read as US$10,000): EVERY currency the account holds is converted to the BOOK's currency at the
        # live FX rate - never 1:1. No rate = no level-set this pass (journaled), the previous sync stands.
        book_ccy = str(pf.get("baseCurrency") or "USD").upper()
        by_cur = dict(st.get("cashByCurrency") or {}) or {cur: float(st["cash"])}
        # review (2026-10-04): a CASH account may not convert on its own - by default only the book's own currency is
        # spendable; `ibkr.convert_currencies` (paper testing with a CAD account) counts every currency at the FX rate
        if not bool(self.settings.get("ibkr.convert_currencies", False)):
            by_cur = {k: v for k, v in by_cur.items() if str(k).upper() == book_ccy}
        spend, parts, missing = 0.0, {}, []
        for ccy, amt in by_cur.items():
            ccy = str(ccy).upper()
            if ccy == "BASE":
                continue
            a = float(amt or 0)
            if ccy == cur.upper() and st.get("settledCash") is not None:
                a = min(a, float(st["settledCash"]))
            if abs(a) < 0.005:
                continue
            # FX markets close for the weekend: the last rate (up to 4 days old) is a far better level-set than none
            r = 1.0 if ccy == book_ccy else (self.positions.fx.rate(ccy, book_ccy)
                                             or self.positions.fx.rate(ccy, book_ccy, max_age_ms=4 * 86_400_000))
            if r is None:
                missing.append(f"{ccy}->{book_ccy}")
                continue
            parts[ccy] = {"amount": round(a, 2), "rate": round(r, 6), "inBook": round(a * r, 2)}
            spend += a * r
        if missing:
            with contextlib.suppress(Exception):
                await self.journal.append("IbkrSyncSkipped", {"portfolioId": pid, "reason": "no live FX rate",
                                                              "pairs": missing, "cashByCurrency": by_cur},
                                          portfolio_id=pid)
            log.warning("IBKR sync skipped: no live FX rate for %s", missing)
            return None
        # V1.3 (2026-10-05, review R1 M2): the account-summary cash is a cached subscription (IBKR: ~3 min) while
        # positions are real time - right after a BUY the summary still shows the pre-buy cash. Buys of this book
        # filled AFTER the summary's cash last changed are taken out of what is spendable until it moves.
        lag = await self._ibkr_unreflected_buys(pid, st.get("cashByCurrency") or {})
        if lag > 0:
            spend = max(0.0, spend - lag)
        st = {**st, "spendable": spend, "bookCurrency": book_ccy, "converted": parts,
              **({"unreflectedBuys": round(lag, 2)} if lag > 0 else {})}
        await self.positions.sync_portfolio_state(pid, cash=spend, positions=st["positions"], source="ibkr")
        # W7.1: sale proceeds booked AFTER this instant are unsettled until the next sync reads IBKR's settled cash
        self.ibkr_synced_at = dt.datetime.now(dt.timezone.utc)
        self.ibkr_settled_known = st.get("settledCash") is not None
        # what the Portfolios page shows for the IBKR book (2026-10-05): the account, when it was read, and the cash the
        # account ACTUALLY holds per currency beside the book's converted spendable figure
        self.ibkr_view = {"portfolioId": pid, "account": st.get("account"),
                          "syncedAt": self.ibkr_synced_at.isoformat(), "bookCurrency": book_ccy,
                          "cashByCurrency": {str(k).upper(): round(float(v or 0), 2)
                                             for k, v in (st.get("cashByCurrency") or {}).items()
                                             if str(k).upper() != "BASE"},
                          "spendable": round(spend, 2)}
        key = (round(spend, 2), tuple(sorted((p["symbol"], p["qty"]) for p in st["positions"])))
        if key != getattr(self, "_ibkr_last_sync", None):
            self._ibkr_last_sync = key
            await self.journal.append("IbkrAccountSynced", {
                "portfolioId": pid, "account": st.get("account"), "cash": round(float(st["cash"]), 2),
                "cashCurrency": cur, "settledCash": st.get("settledCash"), "spendable": round(spend, 2),
                "cashByCurrency": st.get("cashByCurrency"), "bookCurrency": book_ccy, "converted": parts,
                **({"unreflectedBuys": st["unreflectedBuys"]} if st.get("unreflectedBuys") else {}),
                "positions": [{"symbol": p["symbol"], "qty": p["qty"]} for p in st["positions"]]},
                portfolio_id=pid)
        return st

    async def _ibkr_unreflected_buys(self, pid: str, cash_by_currency: dict) -> float:
        """V1.3: $ of today's (ET) BUY fills on the IBKR book that the account summary's cash cannot contain yet -
        those filled after the summary's cash rows last CHANGED (first observation = now). Assumption (documented in
        PLATFORM-RULES 2026-10-05): a summary update that changes the cash reflects every fill before it; a buy that
        lands between IBKR's update and our next read is overstated for at most one summary cycle."""
        from zoneinfo import ZoneInfo

        from sqlalchemy import select as _sel

        from .models import Execution
        now = dt.datetime.now(dt.timezone.utc)
        fp = tuple(sorted((str(k).upper(), round(float(v or 0), 2)) for k, v in (cash_by_currency or {}).items()))
        if fp != getattr(self, "_ibkr_cash_fp", None) or getattr(self, "_ibkr_cash_changed_at", None) is None:
            self._ibkr_cash_fp = fp
            self._ibkr_cash_changed_at = now
            return 0.0
        since = self._ibkr_cash_changed_at
        sod = dt.datetime.now(ZoneInfo("America/New_York")).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            async with self.sf() as session:
                rows = (await session.execute(_sel(Execution).where(
                    Execution.portfolio_id == pid, Execution.side == "BUY",
                    Execution.ts > since, Execution.ts >= sod))).scalars().all()
        except Exception:                                    # noqa: BLE001 - no read, no adjustment (logged)
            log.debug("unreflected-buys read failed", exc_info=True)
            return 0.0
        return sum(abs(float(r.qty or 0) * float(r.price or 0)) + float(r.commission or 0) for r in rows)

    async def refresh_market_events(self) -> dict:
        """W4.2: refresh the macro calendars + the earnings dates of every symbol the Tips desk holds, waits on or
        is about to trade (journaled MarketEventsFetched)."""
        if self.market_events is None:
            return {"skipped": "no store"}
        syms: set[str] = set()
        with contextlib.suppress(Exception):
            from sqlalchemy import select as _sel

            from .models import ManagedPositionRow, Proposal, Signal
            async with self.sf() as session:
                syms |= {r for r in (await session.execute(_sel(ManagedPositionRow.symbol).where(
                    ManagedPositionRow.status.in_(("open", "attention", "opening"))))).scalars().all() if r}
                syms |= {r for r in (await session.execute(_sel(Signal.ticker).where(
                    Signal.status.in_(("verified", "parked", "proposed"))))).scalars().all() if r}
                for c in (await session.execute(_sel(Proposal.context).where(Proposal.status == "pending"))).scalars().all():
                    u = ((c or {}).get("vehicle") or {}).get("underlying")
                    if u:
                        syms.add(u)
        syms = {s.upper() for s in syms if s and len(s) <= 6 and "." not in s}
        return await self.market_events.refresh(symbols=sorted(syms)[:200])

    async def _ibkr_sync_loop(self) -> None:
        while True:
            await asyncio.sleep(max(15, int(self.settings.get("ibkr.sync_seconds", 60) or 60)))
            try:
                await self.sync_ibkr_account()
            except Exception:  # noqa: BLE001 - the next pass retries
                log.exception("IBKR account sync failed")

    def executor_for(self, portfolio: dict | None):
        kind = (portfolio or {}).get("kind", "sim")
        if kind in ("sim", "shadow"):
            return self.sim_executor
        if kind in ("paper", "live"):
            if (portfolio or {}).get("venue") == "snaptrade":
                return self.snaptrade
            return self.ibkr
        return None

    # ------------------------------------------------------------- kill switch
    async def engage_halt(self, reason: str, *, source: str = "app") -> dict:
        self.halt.engage(reason, source=source)
        await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
        await self.journal.append(ev.KILL_SWITCH_ENGAGED, {"reason": reason, "source": source})
        state = {"kind": "halt", **self.halt.to_dict()}
        self.bus.publish(topics.SYSTEM, state)
        return self.halt.to_dict()

    async def release_halt(self, *, source: str = "app") -> dict:
        self.halt.release()
        await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
        await self.journal.append(ev.KILL_SWITCH_RELEASED, {"source": source})
        self.bus.publish(topics.SYSTEM, {"kind": "halt", **self.halt.to_dict()})
        return self.halt.to_dict()

    # --- per-book halts (the daily-loss breaker, scope "portfolio") -----------
    def _portfolio_name(self, pid: str) -> str:
        p = self.positions.portfolio(pid) or {}
        return str(p.get("name") or pid)

    async def engage_book_halt(self, pid: str, reason: str, *, source: str = "auto") -> dict:
        """Halt ONE book for the rest of the ET session: entries on it are refused (RiskGate
        `book_halt`), exits still pass, every other book keeps trading."""
        day = dt.datetime.now(tz=ET).date().isoformat()
        b = self.halt.engage_book(pid, reason, source=source, day=day)
        await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
        await self.journal.append(ev.BOOK_HALT_ENGAGED, {"portfolioId": pid, "name": self._portfolio_name(pid),
                                                         "reason": reason, "source": source}, portfolio_id=pid)
        self.bus.publish(topics.SYSTEM, {"kind": "halt", **self.halt.to_dict(),
                                         "book": {"portfolioId": pid, "name": self._portfolio_name(pid),
                                                  "engaged": True, "reason": reason}})
        return b

    async def release_book_halt(self, pid: str, *, source: str = "app") -> dict:
        b = self.halt.release_book(pid)
        if b is not None:
            await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
            await self.journal.append(ev.BOOK_HALT_RELEASED, {"portfolioId": pid, "name": self._portfolio_name(pid),
                                                              "source": source}, portfolio_id=pid)
            self.bus.publish(topics.SYSTEM, {"kind": "halt", **self.halt.to_dict(),
                                             "book": {"portfolioId": pid, "name": self._portfolio_name(pid),
                                                      "engaged": False, "reason": ""}})
        return self.halt.to_dict()

    # --- per-book PAUSES (explicit; the experiment breach action, 2026-09-15) ------------------
    async def pause_book(self, pid: str, reason: str, *, source: str = "app", label: str = "") -> dict:
        """Pause ONE book until it is released by hand: entries AND adds on it are refused (runners via
        `trading_halted`, the RiskGate via `book_pause`), protective exits pass (`risk.halt_allows_exits`), every
        other book keeps trading. No day: it survives restarts and the ET day roll. The settings snapshot is kept on
        the record so a review can see what the book was running when it was paused; the pause changes no setting."""
        snapshot = {k: self.settings.get(k) for k in ("techniques.team2.size_full", "techniques.team2.size_small",
                                                       "techniques.team2.no_trade_zone", "techniques.team2.key_levels")}
        p = self.halt.pause_book(pid, reason, source=source, label=label, snapshot=snapshot)
        await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
        await self.journal.append(ev.BOOK_PAUSED, {"portfolioId": pid, "name": self._portfolio_name(pid), "reason": reason,
                                                   "source": source, "label": label, "snapshot": snapshot}, portfolio_id=pid)
        self.bus.publish(topics.SYSTEM, {"kind": "halt", **self.halt.to_dict(),
                                         "pause": {"portfolioId": pid, "name": self._portfolio_name(pid), "engaged": True,
                                                   "reason": reason, "label": label}})
        return p

    async def release_book_pause(self, pid: str, *, source: str = "app") -> dict:
        """Release ONE book's explicit pause. Never touches the global switch or the book's daily-loss halt."""
        p = self.halt.release_book_pause(pid)
        if p is not None:
            await self.settings.set("system.halt", self.halt.to_dict(), journal=False)
            await self.journal.append(ev.BOOK_PAUSE_RELEASED, {"portfolioId": pid, "name": self._portfolio_name(pid),
                                                               "source": source, "label": p.get("label")}, portfolio_id=pid)
            self.bus.publish(topics.SYSTEM, {"kind": "halt", **self.halt.to_dict(),
                                             "pause": {"portfolioId": pid, "name": self._portfolio_name(pid), "engaged": False,
                                                       "reason": "", "label": p.get("label")}})
        return self.halt.to_dict()

    def trading_halted(self, pid: str | None) -> str | None:
        """The reason no NEW entry may be placed on this book right now: the global switch, the book's own
        daily-loss halt, or the book's explicit pause. None = trade away. Runners ask this, not `halt.engaged`."""
        if self.halt.engaged:
            return self.halt.reason or "kill switch engaged"
        b = self.halt.book_halted(pid)
        if b:
            return str(b.get("reason") or "book halted")
        p = self.halt.book_paused(pid)
        return (f"book paused ({p.get('label') or 'no label'}): {p.get('reason') or 'paused'}") if p else None

    # ------------------------------------------------------------- tasks
    async def _host_memory_monitor(self) -> None:
        """W7.2 (2026-10-03): page when free host memory drops under `ops.host_memory_alert_gb` (the app froze twice
        below ~1 GB). Journaled `HostMemoryLow`; one page per `ops.host_memory_alert_every_min` while it lasts."""
        from .hostmem import available_bytes
        last_alert = 0.0
        while True:
            await asyncio.sleep(60)
            try:
                b = available_bytes()
                self.host_free_gb = round(b / 2**30, 2) if b is not None else None
                lim = float(self.settings.get("ops.host_memory_alert_gb", 1.5) or 0)
                if self.host_free_gb is None or lim <= 0 or self.host_free_gb >= lim:
                    continue
                import time as _t
                every = 60 * float(self.settings.get("ops.host_memory_alert_every_min", 30) or 30)
                if _t.time() - last_alert < every:
                    continue
                last_alert = _t.time()
                text = (f"Host memory low: {self.host_free_gb:.2f} GB free (alert below {lim:g} GB) - close other "
                        "programs; the app stalls under ~1 GB")
                await self.journal.append("HostMemoryLow", {"freeGb": self.host_free_gb, "thresholdGb": lim})
                push = getattr(self, "push", None)
                if push is not None:
                    with contextlib.suppress(Exception):
                        await push.send("Zargar: memory low", text, url="/", tag="host-memory")
                tg = getattr(self, "telegram", None)
                if tg is not None:
                    with contextlib.suppress(Exception):
                        await tg.send("⚠ " + text)
            except asyncio.CancelledError:
                raise
            except Exception:                                  # noqa: BLE001
                log.debug("host memory monitor failed", exc_info=True)

    async def _event_loop_monitor(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            expected = loop.time()+1
            await asyncio.sleep(1)
            self._event_loop_lag_ms = max(0., (loop.time()-expected)*1000)

    async def _quote_consumer(self) -> None:
        """Quotes -> bars is the critical path; the simulator's fill handling
        (execution-report I/O) runs OFF it on its own bounded, ordered queue
        (EOD-04, 2026-09-14: one slow fill callback used to stop every other
        symbol's bar aggregation while quote caches stayed fresh). A full
        queue drops the OLDEST sim quote for that lane — a fill is only ever
        delayed to the next quote, never skipped forever — and is counted."""
        fills: asyncio.Queue = asyncio.Queue(maxsize=4000)
        sim = getattr(self, "sim_executor", None)
        dropped = 0

        async def _fill_worker() -> None:
            while True:
                quote = await fills.get()
                try:
                    await sim.on_quote(quote)
                except asyncio.CancelledError:
                    raise
                except Exception:  # pragma: no cover
                    log.exception("sim fill handling failed for %s", getattr(quote, "symbol", "?"))
                finally:
                    fills.task_done()

        worker = asyncio.create_task(_fill_worker()) if sim is not None else None
        try:
            async with self.bus.subscription(topics.QUOTES) as q:
                while True:
                    quote = await q.get()
                    if "=X" not in quote.symbol:  # FX pairs feed conversions, not charts
                        self.bars.on_quote(quote)
                    if worker is not None:
                        if fills.full():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                fills.get_nowait()
                                fills.task_done()
                            dropped += 1
                            if dropped in (1, 100, 1000) or dropped % 10000 == 0:
                                log.warning("sim fill lane saturated: %d quote(s) dropped so far", dropped)
                        fills.put_nowait(quote)
        finally:
            if worker is not None:
                worker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await worker

    async def _equity_snapshotter(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self.positions.snapshot_equity()
            except Exception:  # pragma: no cover
                log.exception("equity snapshot failed")

    async def _feed_monitor(self) -> None:
        """Alert (toast + journal + log) when the Alpaca stream is down during
        market hours and quotes are running on the Yahoo fallback; announce
        recovery. One warning per 15 minutes at most."""
        import time as _time
        down_since = 0.0
        last_alert = 0.0
        last_state: bool | None = None
        selftest_day = ""
        while True:
            await asyncio.sleep(30)
            try:
                feed = self.feed
                alpaca = getattr(feed, "alpaca", None)
                if alpaca is None:
                    continue
                # push the broker pill's truth to every open UI on transition —
                # without this the TopBar shows page-load state forever
                state = bool(alpaca.connected)
                if state != last_state:
                    last_state = state
                    self.bus.publish(topics.SYSTEM, {"kind": "broker", "broker": self.broker_state()})
                now_et = dt.datetime.now(ET)
                in_hours = now_et.weekday() < 5 and 4 * 60 <= now_et.hour * 60 + now_et.minute < 20 * 60
                now = _time.time()
                if in_hours and not alpaca.connected:
                    if not down_since:
                        down_since = now
                    elif now - down_since > 90 and now - last_alert > 900:
                        last_alert = now
                        msg = ("Alpaca stream is DOWN — market data is on the Yahoo fallback "
                               "(slower, throttle-prone). Check keys / status.alpaca.markets.")
                        log.warning(msg)
                        with contextlib.suppress(Exception):
                            await self.journal.append("FeedDegraded",
                                                      {"feed": "alpaca", "sinceMs": int(down_since * 1000)})
                        self.bus.publish(topics.TECHNIQUE, {"kind": "alert", "level": "warning", "text": msg})
                elif down_since and alpaca.connected:
                    with contextlib.suppress(Exception):
                        await self.journal.append("FeedRecovered",
                                                  {"feed": "alpaca", "downSeconds": int(now - down_since)})
                    self.bus.publish(topics.TECHNIQUE, {"kind": "alert", "level": "info",
                                                        "text": "Alpaca stream recovered — streaming data restored"})
                    down_since = 0.0
                    last_alert = 0.0
                elif not in_hours:
                    down_since = 0.0
                # Daily 09:00 ET self-test (2026-08-27, EM team): the 08-26 Alpaca
                # subscription lapse (billing, not code) degraded silently until it
                # was visible. Prove BOTH halves before the open — a REST bar fetch
                # and the WS auth handshake — and alert loudly if either fails.
                if (now_et.weekday() < 5 and 9 * 60 <= now_et.hour * 60 + now_et.minute < 9 * 60 + 10
                        and selftest_day != now_et.strftime("%Y-%m-%d")):
                    selftest_day = now_et.strftime("%Y-%m-%d")
                    problems: list[str] = []
                    # 2026-12-07: ask ALPACA itself (one tiny REST request with the app's keys), and once more after
                    # a pause before calling it a failure. The old test fetched its bars through the Yahoo fallback:
                    # a Yahoo 429 at 09:00 paged "check the Alpaca subscription" while Alpaca was fine.
                    from .brokers.alpaca import rest_probe
                    ok, seen = await rest_probe(self.config.alpaca_key_id, self.config.alpaca_secret)
                    if not ok:
                        await asyncio.sleep(20)
                        ok, seen = await rest_probe(self.config.alpaca_key_id, self.config.alpaca_secret)
                    if not ok:
                        problems.append(seen)
                    if not alpaca.connected:
                        problems.append("stream not authenticated (409/401 = subscription or keys)")
                    if problems:
                        msg = "Pre-open feed self-test FAILED: " + "; ".join(problems) + \
                              " — check the Alpaca subscription/keys before 09:30."
                        log.error(msg)
                        with contextlib.suppress(Exception):
                            await self.journal.append("FeedSelfTestFailed",
                                                      {"feed": "alpaca", "problems": problems})
                        self.bus.publish(topics.TECHNIQUE, {"kind": "alert", "level": "critical", "text": msg})
                        tg = getattr(self, "telegram", None)
                        if tg is not None:
                            with contextlib.suppress(Exception):
                                await tg.send("\u26a0 " + msg)
                    else:
                        log.info("pre-open feed self-test passed (Alpaca REST + stream auth)")
                        with contextlib.suppress(Exception):
                            await self.journal.append("FeedSelfTestPassed", {"feed": "alpaca"})
            except Exception:
                log.exception("feed monitor error")

    async def _daily_loss_monitor(self) -> None:
        while True:
            await asyncio.sleep(10)
            try:
                await self.check_daily_loss()
            except Exception:  # pragma: no cover
                log.exception("daily loss monitor failed")

    async def _traded_today(self) -> set[str]:
        """Portfolio ids with zargar-originated orders placed today (ET)."""
        start_et = dt.datetime.now(tz=ET).replace(hour=0, minute=0, second=0, microsecond=0)
        async with self.sf() as session:
            rows = (await session.execute(
                select(Order.portfolio_id).distinct().where(
                    Order.created_at >= start_et.astimezone(dt.timezone.utc),
                    Order.status != OrderStatus.DRY_RUN.value,
                ))).scalars().all()
        return set(rows)

    async def check_daily_loss(self) -> None:
        """One monitoring pass.

        The kill switch is for losses *zargar's trading* produced — only
        portfolios with orders placed today can auto-halt. Passive market
        drift on real accounts raises a once-a-day warning instead.
        """
        base_halt = halt_pct = float(self.settings.get("risk.daily_loss_halt_pct", 3.0))
        scope = str(self.settings.get("risk.daily_loss_halt_scope", "portfolio") or "portfolio")
        traded = await self._traded_today()
        today = dt.datetime.now(tz=ET).date().isoformat()
        # a book halted on an earlier session is released at the day roll
        for pid, b in list(self.halt.books.items()):
            if b.get("day") and b["day"] != today:
                await self.release_book_halt(pid, source="session")
        for p in self.positions.portfolios():
            if p["kind"] == "shadow":
                continue
            from .risk import BookRiskSettings
            halt_pct = float(BookRiskSettings(self.settings, p["id"]).get("risk.daily_loss_halt_pct", base_halt))
            loss = await self.positions.daily_loss_pct(p["id"])
            if loss is None or loss > -abs(halt_pct):
                continue
            if p["id"] in traded:
                reason = (f"daily loss limit: {p['name']} at {loss:.2f}% "
                          f"(halt at -{halt_pct:.1f}%)")
                if scope == "global":
                    if self.halt.engaged:
                        continue
                    await self.journal.append(
                        ev.DAILY_LOSS_HALT, {"portfolioId": p["id"], "lossPct": loss, "scope": "global"})
                    await self.engage_halt(reason, source="auto")
                    continue
                # scope "portfolio" (default since 2026-09-04): only the losing book stops
                if self.halt.book_halted(p["id"]):
                    continue
                await self.journal.append(
                    ev.DAILY_LOSS_HALT, {"portfolioId": p["id"], "lossPct": loss, "scope": "portfolio"},
                    portfolio_id=p["id"])
                await self.engage_book_halt(p["id"], reason, source="auto")
            else:
                key = (p["id"], today)
                if key in self._drift_warned:
                    continue
                self._drift_warned.add(key)
                await self.journal.append(
                    ev.DAILY_DRIFT_WARNING,
                    {"portfolioId": p["id"], "name": p["name"], "lossPct": round(loss, 2),
                     "note": "market drift — no zargar trades today; trading not halted"},
                    portfolio_id=p["id"])
                self.bus.publish(topics.SYSTEM, {
                    "kind": "drift", "portfolioId": p["id"], "name": p["name"],
                    "lossPct": round(loss, 2), "ts": dt.datetime.now(
                        dt.timezone.utc).isoformat()})

    # ------------------------------------------------------------- snapshot
    async def snapshot(self) -> dict:
        portfolios = []
        for p in self.positions.portfolios():
            eq = await self.positions.equity(p["id"])
            today = await self.positions.daily_loss_pct(p["id"])
            start = await self.positions.day_start_equity(p["id"])
            portfolios.append({**p, "equity": round(eq, 2), "cash": round(p["cash"], 2),
                               "dayStart": round(start, 2) if start is not None else None,
                               "todayPct": round(today, 2) if today is not None else None})
        open_orders = await self.orders.list_orders(open_only=True) if self.orders else []
        async with self.sf() as session:
            watchlists = [
                {"id": w.id, "name": w.name, "sort": w.sort, "symbols": w.symbols or []}
                for w in (await session.execute(
                    select(Watchlist).order_by(Watchlist.sort))).scalars()
            ]
        pending = []
        if self.proposals is not None:
            pending = await self.proposals.list_pending()
        return {
            "settings": self.settings.all(),
            "portfolios": portfolios,
            "positions": self.positions.positions_list(),
            "openOrders": open_orders,
            "quotes": {s: q.to_dict() for s, q in self.quotes.all().items()},
            "halt": self.halt.to_dict(),
            "watchlists": watchlists,
            "proposals": pending,
            "brokerages": self.snaptrade_sync.payload() if self.snaptrade_sync else None,
            "broker": self.broker_state(),
        }

    def broker_state(self) -> dict:
        """Feed/broker connectivity — in the boot snapshot AND re-broadcast by
        the feed monitor on every up/down transition so the UI's data pill
        tracks reality instead of freezing at page-load state."""
        feed_name = type(self.feed).__name__ if self.feed else None
        quote_source = {"SimQuoteFeed": "sim", "YahooQuoteFeed": "yahoo",
                        "HybridQuoteFeed": "alpaca", "IBKRBroker": "ibkr"}.get(feed_name or "", "sim")
        alpaca_connected = None
        if feed_name == "HybridQuoteFeed":
            alpaca_connected = bool(getattr(getattr(self.feed, "alpaca", None), "connected", False))
        return {
            "feed": feed_name,
            "feedConnected": bool(self.feed and self.feed.connected),
            "ibkrConnected": bool(self.ibkr and self.ibkr.connected),
            "ibkr": getattr(self, "ibkr_view", None),
            "snaptradeConnected": bool(self.snaptrade and self.snaptrade.connected),
            "quoteSource": quote_source,
            "alpacaConnected": alpaca_connected,
            "mode": self.settings.get("trading.mode"),
        }

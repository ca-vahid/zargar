"""Runtime-tunable settings, persisted in the DB and editable from the UI.

Flat dot-notation keys over a typed defaults map. Every change is journaled.
"""
from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from . import bus as topics
from . import events as ev
from .bus import Bus
from .events import Journal
from .models import Setting
from .technique.universe import CORE_UNIVERSE

# Historical trading.mode values fold into the two-mode model: practice
# (simulated fills, incl. the old dry_run/sim rungs — per-order dry runs are
# a ticket checkbox now) and live (real orders to any connected venue).
MODE_ALIASES = {"dry_run": "practice", "sim": "practice", "paper": "live"}

DEFAULTS: dict[str, Any] = {
    # Options Cartel owns these switches; research registration does not start a runner.
    "techniques.options_cartel.enabled": True,
    "techniques.options_cartel.paused": False,
    "techniques.options_cartel.scan_enabled": False,
    "techniques.options_cartel.scan_symbols": [],
    "techniques.options_cartel.scan_profile": "september_2026",
    "techniques.options_cartel.scan_direction": "long",
    "techniques.options_cartel.recovery_enabled": False,
    "techniques.options_cartel.record_option_quotes": False,
    "techniques.options_cartel.intraday_research": False,  # non-executing Practice observations only
    "techniques.options_cartel.reselect_wide_contract": True,  # bounded spread-only alternative, automatic Practice only
    "techniques.options_cartel.verified_intervals": False,  # Practice only: verified SIP non-emission evidence, not synthetic candles
    "techniques.options_cartel.profitability_research": False,  # prospective Practice studies, never orders
    "techniques.options_cartel.method_lab": False,  # opt-in, non-ordering Practice experiments
    "techniques.options_cartel.profitability_research.candidate_cap": 50,
    "techniques.options_cartel.profitability_research.bearish_enabled": True,
    # Cartel's own lane (practice | live). Live additionally needs trading.mode=live and allow_live_auto; another
    # desk's "real orders" switch must never move Cartel between lanes (2026-10-12).
    "techniques.options_cartel.workspace": "practice",
    "techniques.options_cartel.preparation": {},
    "techniques.options_cartel.preparation_live": {},
    "techniques.options_cartel.allow_live_auto": False,
    "techniques.options_cartel.daily_loss_halt_pct": 0.0,  # optional technique limit; auto still requires the book loss halt
    # --- trading / routing -------------------------------------------------
    "trading.mode": "practice",             # practice | live
    "trading.default_portfolio": "",        # filled at seed time
    "trading.default_qty": 10,
    # --- risk gate ---------------------------------------------------------
    "risk.max_position_notional": 1000.0,   # per symbol, $
    "risk.max_position_pct": 10.0,          # per symbol, % of equity
    "risk.max_position_pct_by_portfolio": {},  # {portfolioId: pct} beats the global cap for that book (user-set)
    "risk.max_gross_exposure_pct": 100.0,
    "risk.price_collar_pct": 5.0,           # limit/market sanity vs last quote
    "risk.sim_require_cash": True,        # Practice (sim) buys must fit the cash on hand (2026-09-04: the book went to -$5k)
    "risk.max_orders_per_minute": 10,
    "risk.max_day_notional_per_technique": 0.0,  # $ BUY notional per technique per ET day (0 = off; EM team B3)
    # --- research feeds (nightly jobs on the engine scheduler; research B4/B5) ---
    "execution.min_dte": 1,                     # NEVER hold an option to expiry: platform floor for dte_close (techniques may only raise it)
    "execution.reconcile_at": "09:05",          # daily pre-open reconciliation pass (positions vs the broker)
    "execution.exit_inflight_ttl_seconds": 900, # an unfilled exit order older than this stops suppressing new exits (zombie guard)
    "execution.premium_mark_max_age_seconds": 90,  # a premium exit needs a mark this fresh (Codex 1B 2026-09-10: SPCX stopped on an hour-stale 0.97 while trading 2.02)
    "execution.persist_floor_seconds": 300,  # armed-plan state: a bar that changes only the bar counters skips the write, at least one write per this many seconds (0 = write every bar; 2026-10-05 loop saturation)
    "execution.premium_stop_confirm_window_seconds": 45,  # tick premium stop needs 2 DISTINCT fresh observations inside this window (DAL flash print, 2026-09-11)
    # --- the morning desk surface (POST-SOAK Phase 1) ---
    "desk.morning_at": "08:25",             # ET; the one-glance morning report (push + Telegram + Dashboard)
    "desk.morning_push": True,              # off = compose on demand only (GET /api/desk/morning)
    "desk.morning_push_until": "10:30",     # ET; past this a late (re)deploy composes without pushing
    "desk.roll_watchdog_at": "09:00",       # ET; rolls any plan the close missed (restart inside the close window)
    "desk.soak_at": "17:30",                # ET; nightly practice-soak scorecard (journaled, feeds the morning report)
    "signals.recovery_interval_seconds": 900,  # cold-park re-verify + error-content retry sweep cadence
    "execution.paused": False,                  # per-technique pause: set techniques.<id>.paused (kill switch stays global; exits are never blocked)
    "execution.arm_expired_plans": False,       # refuse arming a plan whose last session already closed (replays/tests set True; techniques.<id>.arm_expired_plans overrides)
    "research.chain_snapshots.enabled": True,   # nightly per-contract OI/IV/volume rows (history is NOT backfillable)
    "research.chain_snapshots.at": "16:30",     # ET
    "research.chain_snapshots.keep_days": 400,  # prune beyond this window (0 = keep forever)
    "research.chain_snapshots.skip_dead": True, # drop rows with 0 volume AND 0 OI (no signal, ~60% of the chain)
    "research.chain_snapshots.delay_s": 0.75,   # F45: pause between underlyings (CBOE 429s at 0.25)
    "research.chain_snapshots.retries": 2,      # F45: retries after a 429, 3s/6s backoff
    "research.daily_bars.enabled": True,        # tf=1d bars for the universe into the bars table
    "research.daily_bars.at": "20:05",          # ET
    "research.daily_bars.range": "1mo",         # per-night fetch window (idempotent upserts)
    # --- extended-hours 1m bars + volatility indices (2026-09-03, Team2 desk; PLAN §3c B1/B2) ---
    "research.ext_bars.enabled": True,          # bank 04:00-20:00 ET 1m bars nightly (Yahoo keeps only ~20 days; a sweep needs more)
    "research.ext_bars.at": "20:10",            # ET, after the post-market closes
    "research.ext_bars.symbols": ["SPY", "QQQ", "IWM"],  # the Team2 universe; other techniques may add theirs
    "research.ext_bars.backfill_days": 20,      # calendar days to (re)fetch each night — idempotent upserts
    "research.vix.enabled": True,               # daily ^VIX / ^VIX1D closes into the bars table (tf=1d) — the IV proxy for the 0DTE premium scorer
    "research.vix.symbols": ["^VIX", "^VIX1D", "^VIX9D"],
    "research.macro_events": [],                # MANUAL macro calendar (FOMC/CPI/NFP...): [{date, name, kind, time}] — research/macro_calendar.py (placeholder source)

    "risk.max_day_notional_per_tag": 0.0,        # $ BUY notional per tag (e.g. source:xyz) per ET day (0 = off)

    "risk.stale_quote_seconds": 10,
    "risk.daily_loss_halt_pct": 3.0,
    "risk.daily_loss_halt_scope": "portfolio",   # portfolio (halt only the losing book) | global (the old switch)
    "execution.daily_loss_halt_pct": 0.0,        # per-TECHNIQUE day loss (% of the book) that pauses its plans; techniques.<id>.* overrides; 0 = off
    "execution.premium_stop_basis": "bid",       # bid | mid — what the live premium stop measures (techniques.<id>.* overrides)
    "execution.premium_stop_min_ticks": 0,       # floor on the premium-stop distance in ticks (0 = pure %)
    "execution.fee_per_contract": 0.0,           # per-technique override of options.fee_per_contract + sim.reg_fee_per_contract (0 = use those)
    "risk.allow_short": False,
    "risk.allow_options": True,
    "risk.max_option_premium_pct": 5.0,     # of equity, per trade
    "risk.max_option_premium_notional": 1000.0,  # $ per order (qty x price x 100)
    "risk.max_option_contracts": 10,        # per order
    "risk.max_option_spread_pct": 10.0,     # MKT option orders rejected above this
    "risk.allow_0dte": True,                # the EnhancedMarket method trades 0DTE/weeklies
    "risk.duplicate_window_seconds": 10,
    "risk.require_market_hours": False,     # enforce RTH for live orders
    "risk.halt_allows_exits": True,         # kill switch stops new entries but still lets you CLOSE a position
    # --- phone safety ---------------------------------------------------------
    "mobile.exit_only": True,               # a phone may HALT / flatten / exit / approve, but not OPEN a real-account position
    "mobile.public_url": "",                # the origin phones reach the app at (Tailscale HTTPS) — deep links in Telegram
    "mobile.push_subscriptions": [],        # Web Push subscriptions (phones that opted in)
    "mobile.vapid": {},                     # generated VAPID key pair (private PEM + public b64url)
    "mobile.push_kinds": ["alert", "armed", "proposal", "halt"],   # which events push
    "mobile.push_scope": "attention",       # attention = only what needs the user or touches REAL money | all (push.push_verdict)
    # --- signals / automation ------------------------------------------------
    "signals.default_ttl_minutes": 30,
    "signals.default_sizing_pct": 5.0,      # % of equity per proposal
    "verification.max_price_deviation_pct": 3.0,
    "verification.max_spread_pct": 1.5,
    "verification.min_price": 1.0,
    "verification.require_actionable": True,
    # --- tip technique (docs/techniques/tip/PLAN.md; per-source overrides in .sources) ---
    # --- Team2 technique (2026-09-03; docs/techniques/team2/PLAN.md D1-D14) --------------------------
    "techniques.team2.canonical_provider": "",  # C6: opt in after verified Alpaca backfill
    "techniques.team2.experiment_observation": {},  # persistent sampled equity/high-water state
    "techniques.team2.enabled": True,
    "techniques.team2.default_portfolio": "",    # Team2's own Practice book (2026-09-08); empty = trading.default_portfolio
    "techniques.options_cartel.default_portfolio": "",   # Options Cartel's own Practice book (2026-09-08)
    "techniques.team2.symbols": ["SPY", "QQQ", "IWM"],   # D2: fixed universe, no scan
    "techniques.team2.mode": "alert",                # alert | proposal | auto (earned the same way EM earned it)
    "techniques.team2.plan_at": "17:00",             # ET nightly skeleton (PDH/PDL zones, targets)
    "techniques.team2.preopen_at": "09:25",          # ET completion (PMH/PML, day type, sizing bucket)
    "techniques.team2.zero_dte": {                   # D3/E6: the per-technique 0DTE policy RiskGate enforces
        "enabled": True, "last_entry_et": "15:30", "flatten_et": "15:45", "max_contracts": 40, "premium_cap": 2000.0},
    "techniques.team2.dte_policy": "0dte",           # 0dte | 1dte (sweep variant)
    "techniques.team2.target_premium": 0.60,         # V1/F5: first OTM strike whose ask <= this
    "techniques.team2.premium_floor": 0.20,
    "techniques.team2.sigma_source": "chain",        # F51: the read's IV = today's 0DTE ATM IV from the chain, locked for the session; vix1d | vix are the fallbacks
    "techniques.team2.fan_trend_min_atr": 0.60,      # E4 chop/trend threshold (EMA spread in 2m ATRs)
    "techniques.team2.pm_tol_atr": 0.25,             # D7 touch tolerance
    "techniques.team2.target_lookback_sessions": 10, # L3.1
    "techniques.team2.range_day_confirmation": True, # B3/A4
    "techniques.team2.pullback_max_touches": 2,      # D9
    "techniques.team2.pullback_max_bars": 8,         # A6
    "techniques.team2.pullback_reset_atr": 0.5,      # F62: a pullback is an event — price must leave the EMA13 band (x ATR) before the next one counts
    "techniques.team2.pullback_body_mult": 2.0,      # A6/F4 engulfing filter
    "techniques.team2.entry_at": "both",             # ema | level | both (T1 pullbacks, T2 retests + T7 bases)
    "techniques.team2.allow_ema48_entries": True,    # E5 second line of defense
    "techniques.team2.allow_ema200_flush": True,     # T8 range-day trigger: 2m close through the 200 EMA
    "techniques.team2.base_bars": 3,                 # T7 break & base
    "techniques.team2.base_tol_atr": 1.0,
    "techniques.team2.trim_cue": "premium",          # premium | new_extreme (X1 "new high/low of day")
    "techniques.team2.chase_cap_mult": 1.5,          # F14: entry limit <= target_premium x this (the premium band)
    "techniques.team2.premium_pick": "closest",      # F36: model and live pick the strike CLOSEST to the target
    "techniques.team2.quote_candidates": 8,          # F105/F108: listed OTM contracts (nearest spot first) quoted live before a verdict
    "techniques.team2.chain_cache_seconds": 900,     # 2026-09-17: listing (which contracts exist) cached per provider/symbol/expiry; prices are always re-quoted live
    "techniques.team2.chain_cache_max_age_seconds": 14400,   # after a rate-limited/transient failure a listing up to this old may serve (labelled stale-cache)
    "techniques.team2.target_identity_guard": True,  # 2026-09-17 item 1: a target that is the setup\'s own broken level is refused (both entry kinds); false = pre-09-17 behaviour
    "techniques.team2.require_fresh_quote": True,    # F108: no live NBBO -> the entry is DEFERRED, never priced off the delayed chain
    "techniques.team2.key_levels": "off",            # C2 (2026-09-13, research): off | D1 | D2 | D3 — sweeps only, gated on C6
    "techniques.team2.max_signal_age_min": 3,        # R2 (2026-09-14): a fire older than this at decision time is stale — recorded, never sent
    "techniques.team2.experiments": {"enabled": False, "books": []},   # parallel Practice experiments (2026-09-15): [{portfolioId, label, overrides: {size_full | no_trade_zone}}]; OFF until the review team's GO
    "techniques.team2.diagnostics": True,          # 2026-09-16: shadow profitability measurements (entry location, contract alternatives at 2/5/10 min + exit, attempt context); never an order filter
    "techniques.team2.selection_study": "off",       # S1 (2026-09-19): off | collect - an ORDER-FREE shadow collector (features + 10/30-minute quotes per opportunity); never a decision input
    "techniques.team2.no_trade_zone": "pm_range",    # C1 (2026-09-13, research): pm_range | conjunction — DISABLED pending the other team's approval
    "techniques.team2.pm_room_atr": 0.0,             # C1 obstacle rule, 0 = off (research)
    "techniques.team2.min_target_atr": 0.0,          # C3 minimum target room, 0 = off (research)
    "techniques.team2.warmup_sessions": 12,          # F99: valid prior sessions the EMA warm-up uses, same for live/replay/sweep
    "techniques.team2.zone_tol_atr": 0.0,            # F27: scenario needs a close beyond the zone by this x ATR (off)
    "techniques.team2.flip_body_ratio": 0.0,         # F27: body/range a scenario candle must have (off)
    "techniques.team2.premium_stop_basis": "mid",    # F30: the live premium stop measures mid vs paid (EM keeps bid)
    "techniques.team2.premium_stop_min_ticks": 3,    # F30: never a stop tighter than 3 ticks on a cheap contract
    "techniques.team2.losses_desk_wide": True,       # F29: max_losses_per_day counts the whole desk (SPY+QQQ+IWM)
    "techniques.team2.hod_target": "reentry",        # off | reentry | always (X3b running HOD/LOD as the target)
    "techniques.team2.hod_target_min_atr": 1.0,
    "techniques.team2.target_replan": "off",         # F72 variant: off | entry (re-derive a stale target at entry)
    "techniques.team2.target_replan_gap_only": True,   # F81b: structure fallback on gap days only
    "techniques.team2.preopen_target_rederive": True, # F81: re-derive a target the gap ran through from the morning's structure (pre-open/open)
    "techniques.team2.add_on_retest": True,          # X5 trim-and-add
    "techniques.team2.max_adds": 1,
    "techniques.team2.first_entry_min": "09:45",     # D6 (first 15m close)
    "techniques.team2.last_entry_min": "15:30",
    "techniques.team2.flatten_min": "15:45",         # C3
    "techniques.team2.entry_rest_max_seconds": 240,  # F131: an unfilled entry/add limit is cancelled after two 2m decisions; 0 = off
    "techniques.team2.setup_target": "inherit",      # setup-target-v1 (2026-09-21): inherit (DEFAULT = today's path, resolver never runs) | resolve. A setup's destination is resolved from ITS source at confirmation instead of inheriting the day's global target; nearest valid candidate wins, refusal is explicit. Trading-policy experiment - activation is a separate decision
    "techniques.team2.premium_stop_pct": 25.0,       # D13/P1
    "techniques.team2.trim_1_pct": 50.0,             # V2
    "techniques.team2.trim_1_frac": 0.3333,
    "techniques.team2.trim_2_pct": 100.0,
    "techniques.team2.trim_2_frac": 0.3333,
    "techniques.team2.runner_exit": "ema_close",     # X2
    "techniques.team2.target_exit": True,            # X3/V11
    "techniques.team2.size_full": 1.0,               # V6/D4 buckets
    "techniques.team2.size_small": 0.5,
    "techniques.team2.max_reentries": 2,             # A8
    "techniques.team2.max_losses_per_day": 2,        # D-3
    "techniques.team2.max_concurrent_positions": 1,  # A12
    "techniques.team2.shrink_after_win": True,       # P7/D14
    "techniques.team2.avoid_event_days": False,      # D-4 (macro calendar placeholder)
    "techniques.team2.budget_per_trade": 2000.0,     # $ premium per full-size entry (user 2026-09-04: 500 -> 2000)
    "techniques.team2.risk_pct": 6.0,                # % of equity at risk per entry: 2000 x the 25% premium stop = $500 on the $8.5k practice book
    "techniques.team2.max_risk_pct": 6.0,            # Team2's own R1 cap (resolves via rt(); the shared default is 5)
    "techniques.team2.daily_loss_halt_pct": 10.0,    # Team2 pauses its own plans on a book after losing 10% of it today (~2 full stops)
    "techniques.team2.allow_live_auto": False,
    "techniques.tip.entry": "level_touch",   # level_touch | tip_time (tip_time is EARNED per source)
    "techniques.tip.mode": "proposal",       # shadow | alert | proposal | auto (per-source override)
    "techniques.tip.daily_loss_halt_pct": 10.0,           # the tip technique pauses its plans on a book after losing 10% of it today (ladder 2026-09-07)
    "techniques.tip.risk_pct": 1.0,
    "techniques.tip.budget_per_tip": 1000.0,
    "techniques.tip.default_portfolio": "",      # the tips lane's own Practice book (2026-09-08: one book per technique); empty = trading.default_portfolio
    "techniques.tip.budget_open_max": 5000.0,
    "techniques.tip.dte_min": 10,            # option expression window — never 0DTE
    "techniques.tip.dte_max": 30,
    "techniques.tip.horizon_sessions": 15,   # tip expires unfilled after N sessions
    "techniques.tip.min_conviction": "implied",
    "techniques.tip.max_open_tips": 5,
    "techniques.tip.max_tip_age_hours": 72,  # older content is REPLAYED on history, never traded
    "techniques.tip.quote_wait_seconds": 6.0,  # wait for a cold ticker's first quote before verifying
    # multi-image intake (KFIN-07, 2026-09-14): every supported attachment is processed up to
    # these bounds; anything beyond is explicit in the coverage manifest as skipped-over-budget
    "techniques.tip.intake_max_images": 4,             # attachments stored + transcribed per message
    "techniques.tip.intake_max_image_bytes": 8 * 1024 * 1024,  # per-attachment size cap (bytes)
    "techniques.tip.intake_vision_calls_per_message": 4,  # paid vision calls per message (primary read + per-image transcriptions)
    # W1.5 (2026-10-02): the gateway's ingest returns once the signals are RECORDED; the appraisal + lane decisions
    # run as a tracked background task (off = the old synchronous ingest, the rollback). Orphaned stages (a restart
    # between record and appraisal) are resumed by the recovery sweep while younger than the max age, else abandoned.
    "techniques.tip.intake_async_appraisal": True,
    "techniques.tip.deferred_recovery_max_minutes": 30,
    "techniques.tip.deferred_recovery_min_age_seconds": 60,
    # W3.4 (2026-10-02): a gateway idle this long inside RTH (09:30-16:00 ET, trading days) pages push + Telegram +
    # desk alert, once per stall, with a recovery message (0 = off)
    "techniques.tip.intake_page_idle_minutes": 3,
    "techniques.tip.discord.watch": [],      # allowlist of DMs/channels the gateway monitors (UI-managed)
    "techniques.tip.analyst_enabled": True,  # the tips analyst (LLM + market tools, advisory)
    "techniques.tip.analyst_max_tools": 8,   # tool-call budget per tip
    "techniques.tip.recap_route": "off",      # INTRA-03: off (classify + journal only) | compact (confirmed maps/recaps get the compact context + a small tool budget)
    "techniques.tip.recap_max_tools": 2,      # INTRA-03: tool budget on the compact route
    "techniques.tip.analyst_model": "",      # empty = the extraction model
    "techniques.tip.analyst_notes_max": 12,  # shared-knowledge notes handed to each run
    "techniques.tip.review_enabled": True,   # analyst reviews non-tradable updates vs our positions
    "signals.cold_park_recheck_seconds": 60,  # 2026-09-19: a tip parked ONLY for a cold ticker re-runs the recovery path as soon as its quote is warm, waiting at most this long (0 = off: the periodic sweep only)
    "techniques.tip.review_gate": "observe",  # review-gate-v1 (2026-09-19): off | observe (journal TipReviewGate, still review) | enforce (skip a message that cannot reach a held/armed/proposed item). Unknown value = observe
    "techniques.tip.allow_live_auto": False, # auto mode may self-approve into a LIVE portfolio
    "techniques.tip.max_contracts_per_tip": 25,  # hard cap on option qty per proposal — budget sizing on lotto premium is nonsense (277 × $0.09, 2026-08-31)
    "techniques.tip.max_premium_per_tip": 750.0,  # $ option premium cap per tip (BBAI 2026-09-04: one 25x $0.51 loser ate the day; 1 contract always fits)
    "techniques.tip.entry_study_enabled": True,   # journal-only NBBO sampling at alert and +delay for every option proposal (entry-quality study, P3 2026-09-10)
    "techniques.tip.entry_study_delay_seconds": 180.0,
    "techniques.tip.analyst_max_output_tokens": 3000,
    "techniques.tip.analyst_final_reserve_s": 20.0,
    "techniques.tip.prompt_cache": False,             # E17-03: cache the stable prefix (system + schema + tools); validate hits before claiming savings
    "techniques.tip.shares_alternative": "annotate",  # ADV-07: off | annotate - show the equal-risk share size on a card whose option cannot be sized (never substituted)
    "techniques.tip.friction_flag_pct": 0,            # ADV-08: flag a card whose round-trip fees+spread >= this % of the debit (annotation; 0 = off)
    "techniques.tip.max_book_exposure_pct": 0,        # ADV-06: refuse NEW tip entries once open tip cost basis >= this % of the book's equity (0 = off)
    "techniques.tip.max_name_exposure_pct": 0,        # ADV-06: same, per underlying (options count under their root) (0 = off)
    # 2026-10-08 setup review (per-book via the binding fields onePerName / minTradeNotional / minExitNotional):
    "techniques.tip.one_position_per_name": False,    # refuse a new tip entry on a stock the book already holds or is buying
    "techniques.tip.min_trade_notional": 0,           # refuse an entry whose final size costs less than $N (0 = off)
    "techniques.tip.min_exit_order_notional": 0,      # merge ladder trims so every sell order is >= $N; tiny positions exit in one order (0 = off)
    "techniques.tip.review_source_budgets": {},       # ADV-05: {source: daily USD, "*": default}; a source over budget skips ONLY reviews the relevance gate judged irrelevant (never a message about a held/armed/proposed item). {} = off
    "techniques.tip.review_context": "full",          # ADV-04: full | notes (2026-09-23: full rulebook, only notes scoped + trimmed) | compact (rule headlines too - measured UNSAFE) for INTAKE REVIEWS only; appraisals keep the full rulebook
    "techniques.tip.extraction_model": "",           # 2026-09-23: intake extraction + attachment transcription model ("" = engine extraction_model)
    "techniques.tip.analyst_effort": "high",         # 2026-09-23: output_config.effort for analyst/digest calls (Opus 5 default = high; Opus 5.5 default = medium). "" = model default
    "techniques.tip.extraction_effort": "high",      # 2026-09-23: same for extraction/transcription. "" = model default
    "techniques.tip.batch_jobs": False,              # 2026-09-23: nightly digests + knowledge-audit judge calls go through the Message Batches API (50% list price); intake/appraise/retro stay live
    "techniques.tip.batch_timeout_s": 3600,          # a batch that has not ended by then is cancelled and the call fails as a timeout
    "techniques.tip.notes_relied_first": False,     # P8 2026-09-24: within each scope's note slots, relied-on notes before newest
    # --- live go-live on IBKR (2026-10-02, user decision: Tips only, auto like Practice, $3k)
    "techniques.tip.live_parity": False,            # IBKR live/paper books run the Practice policy (shares-first, substitution, geometry gate, mirror)
    "techniques.tip.live_shares_only": True,        # live/paper books trade SHARES only (no IBKR option / multi-leg path)
    "techniques.tip.live_capital_cap": 0.0,         # $ cap on the cost basis of open tip positions in a live/paper book (0 = off)
    # W6 (2026-10-03): the Tips method bound to several books at once - [] = the single legacy book
    # (techniques.tip.default_portfolio). Each entry: {portfolioId, role practice|live, enabled, primary, mode auto|proposal,
    # allowLiveAuto, armAtLevel, mirror, sharesOnly, budgetPerTip, maxOpenPositions, capitalCap, reserveSlots, minBudget,
    # riskPct, riskBudgetPerTip, maxPremiumPerTip}. Design: docs/techniques/tip/research/2026-10-02-tips-review/E-architecture.md
    "techniques.tip.books": [],
    "research.market_events_boot_refresh": True,
    "ops.host_memory_alert_gb": 1.5,               # W7.2: page below this much free host memory (0 = off)
    "ops.host_memory_alert_every_min": 30,    # W4.2: an empty event store fetches the official calendars at boot
    # W4.4 / W1.7 (2026-10-03): earnings by report time. session = BMO/unknown flat at the cutoff of the session before
    # the report, AMC at the cutoff of the report day; days = the old whole-day rule. A new entry whose earnings exit
    # is ALREADY due is refused (it would be bought and force-sold minutes later - ORCL 09-09/09-10).
    "techniques.tip.earnings_exit_timing": "session",
    "techniques.tip.earnings_flatten_at": "15:45",
    "techniques.tip.earnings_entry_block": True,
    "techniques.tip.watch_arms": True,
    "techniques.tip.live_unattended": True,         # user 2026-10-03: a live book with its own allowLiveAuto decides its cards
    "techniques.tip.observe_fast_lane": True,       # W3.5: journal TipFastLaneShadow at signal time (no orders)
    "techniques.tip.decline_without_card_siblings": 3,  # W3.3: a post with >= N branch signals records a skip/watch per branch instead of minting a card to decline (0 = off)              # W2.3: a watch with entry_level + underlying_stop arms at that level
    "techniques.tip.entry_band_option": 1.10,       # W3.1: option BUY limit <= this x the source's stated premium (0 = off)
    "techniques.tip.card_ttl_short_minutes": 15,    # W3.2: life of a card on a contract expiring within card_ttl_short_dte
    "techniques.tip.card_ttl_short_dte": 7,
    # --- Tips v0.9 sizing + decision-time information (2026-10-05, docs/techniques/tip/research/2026-10-04-v09/PLAN.md V5/V6)
    "techniques.tip.risk_first_sizing": True,       # V5.1: share qty = risk budget / stop distance, then the notional/cash/position/name caps (the card names the binding cap)
    "techniques.tip.max_open_risk_pct": 5.0,        # V5.1: open tip positions' remaining risk to their stops + this trade <= this % of equity, else refused (0 = off; per-book maxOpenRiskPct)
    "techniques.tip.source_kelly_mode": "observe",  # V5.2: off | observe (grade + journal what it would do) | enforce (risk = min(risk_pct, fraction x Kelly); negative shrunk edge -> watch-only)
    "techniques.tip.source_kelly_min_trades": 20,   # V5.2: graded closed trades (primary book, after costs) before a source is graded
    "techniques.tip.source_kelly_shrink_k": 20.0,   # V5.2: edge shrunk toward 0 by n / (n + k)
    "techniques.tip.source_kelly_fraction": 0.25,   # V5.2: fractional Kelly (R4: <= 1/4)
    "techniques.tip.max_per_sector": 2,             # V5.3: open tip positions per sector per book (unknown sector never blocks; 0 = off)
    "techniques.tip.entry_context": True,           # V6.1: deterministic decision-time context (ATR %, RVOL, MAs, gap, RS vs SPY, regime, short ratio) in the header + card
    "techniques.tip.entry_context_timeout_s": 4.0,  # V6.1: per-fetch bound (fetches run concurrently)
    "techniques.tip.entry_context_ttl_s": 600,      # V6.1: per-symbol cache within a session
    "techniques.tip.regime_guard": "observe",       # V6.2: off | observe (journal TipRegimeShadow) | enforce (halve momentum entries in a hostile regime)
    "techniques.tip.regime_vix_max": 25.0,          # V6.2: VIX above this = high volatility
    "techniques.tip.regime_vol_max": 25.0,          # V6.2: else SPY 126-session realised vol (% annualised) above this
    "techniques.tip.chase_filter": "observe",       # V6.3: off | observe (journal TipChaseShadow) | enforce (half size + time box 3 sessions)
    "techniques.tip.chase_threshold_pct": 2.0,      # V6.3: entry this % above the prior close = chased
    "techniques.tip.reentry_guard": "observe",      # 2026-10-12: off | observe (journal TipReentryShadow: a new idea in a name a Tips book closed at a loss inside the cooldown); no enforce mode yet
    "techniques.tip.reentry_cooldown_days": 1,      # 1 = the same ET day
    "techniques.tip.measured_record": "supply",     # 2026-10-12: off | supply - the nightly replay's rates (all sources, this source, the analyst's own take-vs-skip) ride the analyst's header (techniques/tip/record.py); gates nothing
    "techniques.tip.measured_record_at": "17:50",   # the nightly re-score (own process; weekdays)
    "techniques.tip.measured_record_since": "2026-08-28",          # the archive's first day
    "techniques.tip.measured_record_option_cost": 0.08,            # $ a share, both legs: slippage + fees
    "techniques.tip.measured_record_supply_since": "2026-10-13",   # the first session the analyst read the record: the take-vs-skip split from here on is the check that supplying it helps
    "techniques.tip.measured_record_timeout_seconds": 1200,
    "ibkr.paper_portfolio_id": "",
    "ibkr.paper_cash_currency": "USD",
    "ibkr.paper_convert_currencies": False,
    "trading.paper_mode": "follow",  # legacy follows master, explicitly on/off for independent paper
    "techniques.scout.alerts_enabled": False,
    "ibkr.portfolio_id": "",                        # the app portfolio that mirrors the connected IBKR account (balance + positions sync)
    "ibkr.sync_seconds": 60,                        # IBKR account sync cadence
    "ibkr.cash_currency": "USD",                    # the cash balance the book may spend (US stocks need USD; a CAD balance is not converted)
    "ibkr.convert_currencies": False,
    "ibkr.cash_account": True,                      # V1.7 (2026-10-05): the IBKR account is a CASH account - the good-faith guard applies
    "execution.cancel_confirm_seconds": 5.0,        # V1.6: real books wait (<= 5 s) for a cancel confirmation before a replacement sell rests
    "execution.good_faith_guard": True,             # V1.7: cash live/paper IBKR books defer non-protective sells of unsettled-funded shares (T+1)
    "techniques.tip.adopt_partial_fills": True,     # V1.4: a partially filled entry is adopted (stop + venue stop) at once; later fills grow it
    "risk.book_overrides": {},                      # {portfolioId: {"risk.<key>": value}} - per-book risk limits (live cash account)    # count non-book currencies at the FX rate (paper with CAD only; a live cash account converts in IBKR)
    # --- sharp-pencil review #3 (2026-09-27, docs/techniques/tip/research/2026-09-27-sharp-pencil-review-3.md)
    "techniques.tip.stale_after_sessions": 0,       # Q1: share positions below stale_min_r after N sessions exit on a closed bar (0 = off)
    "techniques.tip.stale_min_r": 0.5,              # Q1: the R a position must have earned by then
    "techniques.tip.max_open_positions": 0,         # Q1: book-wide cap on open tip positions per Practice book (0 = off)
    "techniques.tip.mirror_match_instrument": True, # Q2: the author's exit is mirrored only on the leg our position came from
    "techniques.tip.followup_close_disarms": False,  # Q3: the author's own grounded close disarms that source's waiting plan on the ticker
    "techniques.tip.share_target_watch": False,     # Q5: share ladder rungs judged on the live bid (exit-only quote watch)
    # --- Tips v0.9 V2/V3/V4 (2026-10-05, docs/techniques/tip/research/2026-10-04-v09/PLAN.md): horizon at entry,
    #     ATR stops sized at equal risk, exits by horizon. Positions opened before keep their stored policy.
    "techniques.tip.horizon_mode": "enforce",       # observe (label + journal TipHorizonDecided only) | enforce (exit policy by horizon on Practice-policy books)
    "techniques.tip.horizon_chase_pct": 2.0,        # short: entry >= +N% over the prior close (chased)
    "techniques.tip.horizon_gap_pct": 2.0,          # short: the session gapped >= +N% at the open
    "techniques.tip.horizon_low_atr_pct": 2.5,      # short: daily ATR14 < N% of price (low-ATR name)
    "techniques.tip.horizon_dip_pct": 2.0,          # extended: entry <= -N% under the prior close (down-day entry)
    "techniques.tip.horizon_extended_sources": "neal",  # extended: sources with a graded multi-week record (comma list)
    "techniques.tip.stop_atr_mode": "enforce",      # V3.1: enforce (daily-ATR stop floor where the gate sizes from the stop) | off (the legacy % floor)
    "techniques.tip.stop_atr_min": 2.0,             # V3.1: a declared stop narrower than N x daily ATR is re-placed at the horizon default
    "techniques.tip.horizon_short_stop_atr": 2.0,   # stop distance (x daily ATR) by horizon
    "techniques.tip.horizon_swing_stop_atr": 3.0,
    "techniques.tip.horizon_extended_stop_atr": 3.0,
    "techniques.tip.horizon_short_tp_r": 1.0,       # first ladder target (R) and the fraction sold there, by horizon
    "techniques.tip.horizon_short_tp_fraction": 0.5,
    "techniques.tip.horizon_swing_tp_r": 1.0,
    "techniques.tip.horizon_swing_tp_fraction": 0.3333,
    "techniques.tip.horizon_extended_tp_r": 1.5,
    "techniques.tip.horizon_extended_tp_fraction": 0.3333,
    "techniques.tip.horizon_runner_fraction": 0.3333,   # V4.4: at least this share rides the trail past the last target
    "techniques.tip.horizon_trail_after_r": 1.0,    # V4.2: the trail activates only after +N R (and only ratchets)
    "techniques.tip.horizon_short_trail_atr": 2.0,  # trail distance (x daily ATR at entry) by horizon
    "techniques.tip.horizon_swing_trail_atr": 3.0,
    "techniques.tip.horizon_extended_trail_atr": 3.0,
    "techniques.tip.horizon_short_sessions": 3,     # short: time stop (sessions)
    "techniques.tip.horizon_short_breakeven": False,  # short: also move the stop to entry with the 1/2 partial
    "techniques.tip.horizon_swing_sessions": 10,    # swing: time stop after N sessions ONLY while below swing_stale_min_r
    "techniques.tip.horizon_swing_stale_min_r": 0.5,
    "techniques.tip.horizon_extended_sessions": 20, # extended: time stop, waived while above the extended_ma-day MA
    "techniques.tip.horizon_extended_ma": 20,
    "techniques.tip.horizon_promote_by_session": 5, # V2.3: swing -> extended when >= promote_min_r by session N ...
    "techniques.tip.horizon_promote_min_r": 2.0,
    "techniques.tip.horizon_promote_ma": 20,        # ... and above the N-day MA (journaled ManagedPositionPolicyChanged)
    "techniques.tip.horizon_brake_r": 0.5,          # V3.2: swing/extended judge stops on the CLOSE; intrabar only N R beyond (quote brake + resting venue stop) or a gap through
    "techniques.tip.min_share_hold_sessions": 2,    # V2.4: no same-day share plans (a share time stop is never < N sessions)
    "techniques.tip.shorts_watch_only": True,       # V2.4: short tips propose/arm nothing on Tips books (journaled TipShortWatchOnly; shadow books still measure)
    "techniques.tip.rule_proposal_queue_max": 0,    # Q7: refuse new model rule proposals while N wait for review (0 = off)
    "techniques.tip.prompt_cache_rulebook_ttl": "5m",  # Q9: 5m | 1h cache TTL for the rulebook block (1h writes bill 2x input)
    "techniques.tip.gate_audit_rate": 0.0,          # Q12: share of ENFORCED gate skips reviewed DRY; a miss flips the gate to observe
    "techniques.tip.prompt_cache_source_block": False,  # P9 2026-09-24: the source's notes as a second cached block after the rulebook
    "techniques.tip.lotto_max_per_source_day": 0,    # P6 2026-09-24: at most N lotto cards per source per ET day (0 = no cap)
    "techniques.tip.open_stop_grace_s": 0,          # P3 2026-09-24: option quote stops wait this many seconds after 09:30 ET (0 = off)
    "techniques.tip.open_stop_catastrophe_pct": 60,  # ...unless the premium is already down this much
    "techniques.tip.mirror_source_exits": False,     # P2 2026-09-24: the author's own trim/close closes (trims) our mirrored Practice position deterministically
    "techniques.tip.mirror_trim_fraction": 0.5,      # fraction sold on a mirrored "trim" (the source rarely states one)
    "techniques.tip.expression_default": "as_tip",  # P1 2026-09-24: as_tip | shares - default vehicle for LONG ideas on Practice books (per-source `expression` overrides; shorts stay puts, lotto stays options)
    "techniques.tip.prompt_cache_stable_first": False,  # P-D 2026-09-23: rulebook first as its own cached block, so runs share it (conversation caching only)
    "techniques.tip.card_alerts": True,              # P-C 2026-09-23: push + Telegram line for a card still pending (needs a human) after card_alert_wait_s
    "techniques.tip.card_alert_wait_s": 20,
    "techniques.tip.shares_alternative_auto": False,  # P-E 2026-09-23: PRACTICE only - an analyst TAKE whose option cannot be sized becomes the equal-risk SHARE proposal (never live)
    "techniques.tip.review_skip_nonactionable": False,  # 2026-09-23 cost lever 1: skip the intake review when the gate found nothing on the desk AND extraction marked every signal non-actionable (journaled appliedBy=nonactionable)
    "techniques.tip.prompt_cache_scope": "prefix",   # ADV-03: prefix (system+tools) | conversation (+ header and turns so far; the bulk of a multi-turn review). Only read when prompt_cache is on
    "llm.rates": {},                                  # E17-03: {"<model>": {"in": $/Mtok, "out": $/Mtok, "cacheRead": $/Mtok, "cacheWrite": $/Mtok}}; empty = usage reported UNPRICED   # E17-02: seconds of the 120 s run kept for the final answer / one repair
    # KFIN-09 (2026-09-14) experiments - ALL inert by default
    "techniques.tip.review_capture_context": False,   # 2026-09-19: stamp the exact INTAKE REVIEW request on its run so a cheaper model can be evaluated on the same input (review_frozen.py); observation only, ~100 KB per review
    "techniques.tip.frozen_capture_context": False,   # stamp the exact context manifest (header components) on each analyst run's start step so a frozen bundle can be captured verbatim
    "techniques.tip.frozen_variants": "current,core_only",   # knowledge variants a frozen replay runs (current | core_only | no_knowledge)
    "techniques.tip.entry_cohort_enabled": False,     # record EVERY eligible open/add idea (skips, declines, blocked cards, shadows, parks, failures) with its decision-time quote
    "techniques.tip.entry_cohort_delay_minutes": 3.0, # the configured LATER sample (labeled delayed - never alert-time evidence)
    "techniques.tip.entry_cohort_premium_cap": 1.05,  # the cap variant: fill only when the ask <= cap x the source-stated premium
    "techniques.tip.verified_events": None,           # TMR-01: {coverageThrough, events:[{date,time,kind,name,url,verifiedAt,verifiedBy}]}; None = techniques/tip/events.py DEFAULT (FOMC 2026-09-16 verified 09-15); advisory label only
    "techniques.tip.hold_study_enabled": True,          # PROF-03: pre-close + next-open research snapshots of Tips positions (observation only)
    "techniques.tip.hold_snapshot_at": "",               # ET; empty = calendar-relative (close - hold_snapshot_before_close_minutes)
    "techniques.tip.hold_snapshot_before_close_minutes": 10,   # R147-01: pre-close job runs N min before the EXCHANGE close (12:50 on an early close)
    "techniques.tip.hold_next_open_at": "",              # ET; empty = the opening window's start (09:30) - first qualified quote from there
    "techniques.tip.hold_preclose_window_minutes": 15,   # HOLD142-01: pre-close observation must fall in the last N min before the close
    "techniques.tip.hold_next_open_window_minutes": 15,  # HOLD142-01: first qualified quote inside 09:30 + N min of the EXPECTED next session
    "techniques.tip.hold_next_open_attempts": 40,        # in-window retries (20 s apart, from 09:30) for that first qualified quote
    "techniques.tip.analyst_feasibility_gate": "annotate",  # PROF-01: annotate (record the expression check beside the verdict) | downgrade (an unfittable TAKE becomes WATCH; thesis verdict kept) - a reviewed method decision flips it
    "techniques.tip.geometry_refit_once": True,          # W1.2 2026-10-02: a pre-entry plan refused ONLY for size gets one automatic re-fit on refreshed evidence (same limit; journaled TipGeometryRefit)
    "techniques.tip.find_alternatives_enabled": True,    # W2.1 2026-10-02: the analyst's find_alternatives tool (cheaper strike / later expiry / debit vertical / shares that FIT the risk budget; deterministic, no model calls)
    "techniques.tip.alternatives_strikes_otm": 2,        # W2.1: how many further-OTM strikes of the stated expiry are tried
    "techniques.tip.alternatives_later_expiries": 2,     # W2.1: how many later expiries (same strike) are tried
    "techniques.tip.budget_skip_reask": True,            # W2.2: a budget/size skip of a verified priced BTO without find_alternatives (or without a reason per alternative) is re-asked ONCE in the same run
    "techniques.tip.analyst_prefetch": True,             # W2.4: quote / chain slice / bars summary / positions / earnings fetched in parallel and seeded into the appraisal header
    "techniques.tip.analyst_prefetch_timeout_s": 6.0,    # W2.4: per-fetch bound (all fetches run concurrently); a timed-out item is labelled, never invented
    "techniques.tip.entry_cohort_delay_tolerance_seconds": 60.0,  # KF83-03: a delayed sample observed later than due + tolerance is LATE (diagnostic, never the delay variant's evidence)
    "techniques.tip.entry_cohort_quote_max_age_seconds": 300.0,  # a decision-time quote older than this is 'stale' (still recorded, never upgraded)
    "techniques.tip.analyst_max_pending_rules": 6,      # D4 (2026-09-19): pending/disputed rule PROPOSALS shown per run in a separate NON-operative channel (newest first; 0 = none). They never consume the operative budget below
    "techniques.tip.analyst_max_rules": 50,             # rulebook budget per run: CORE (pinned) rules always, then newest (KB-04)
    "techniques.tip.knowledge_maintenance_at": "17:25", # ET, EVERY day incl. weekends; runs the audit on rule_audit_day or as catch-up (KB-01)
    "techniques.tip.knowledge_audit_max_groups": 12,    # scope groups per maintenance run; the rest are deferred VISIBLY, least-recently-audited first (KB-04)
    "techniques.tip.knowledge_apply_enabled": False,     # PROPOSE-ONLY by default (Codex 2026-09-13): audits validate + journal proposals and flag disputes; merges/expiries apply only when this is on
    "techniques.tip.audit_max_output_tokens": 8000,      # Q10 2026-09-27: thinking counts inside max_tokens on Opus 5.x (3000 truncated every judge call); audit reply cap; doubled once on a max_tokens stop with no JSON (the first live run returned an empty reply)  # per-turn output cap; doubled (max 8192) after a max_tokens stop (RKLB truncation, 2026-09-11)
    # KFIN-02 (2026-09-14): bounded, resumable audit judgments — a scope is judged in deterministic note-boundary chunks
    "techniques.tip.audit_chunk_notes": 40,              # notes per judge request (chunk closes at this count...)
    "techniques.tip.audit_chunk_chars": 60000,           # ...or at this many characters of note text; chunk ids = hash of (note id, revision) — progress persists on the cycle, resumes across restarts
    "techniques.tip.knowledge_audit_max_chunks": 24,     # paid judge requests per maintenance run across scopes; the rest stay pending VISIBLY (groupsChunkDeferred)
    # GEOMETRY-RISK-PLAN rev 2 (built 2026-09-14, reviewer GO; ACTIVATION is a separate reviewed decision)
    "techniques.tip.geometry_gate": "shadow",            # off | shadow (compute + journal, sizes untouched) | enforce (final stop + size against the risk budget BEFORE entry, Practice books only)
    "techniques.tip.risk_budget_per_tip": 0.0,           # $ planned loss per tip at the FINAL stop; 0 = techniques.tip.risk_pct % of the book's equity
    "techniques.tip.geometry_resize_threshold_pct": 10.0, # a stop widening >= this is 'review' severity for the record; the qty x unitLoss <= budget invariant holds regardless
    "techniques.tip.geometry_greeks_max_age_seconds": 900.0,   # G91-02: a delta older than this is NO estimate (review), never a guess
    "techniques.tip.geometry_quote_max_age_seconds": 300.0,    # G91-02: the underlying reference quote for an option plan must be this fresh
    # KB-06 execution-integrity pause (built 2026-09-14, reviewer GO; ACTIVATION is a separate reviewed decision)
    "techniques.tip.entry_pause_mode": "clock",    # clock (the 2026-09-04 nine-strike clause, DEFAULT) | integrity (execution-integrity incidents pause automated entries) | both — incidents are detected + recorded in every mode
    "techniques.tip.reserve_slots": 3,            # glide sizing (2026-09-07): budget = min(budget_per_tip, free cash / this) — always room for ~N more tips (0 = off)
    "techniques.tip.min_budget": 500.0,           # the glide's floor: a late tip still gets a minimum expression while any cash lasts
    # --- the lotto lane (0–3 DTE tips; user decision 2026-09-01) ---
    "techniques.tip.fan_in_min": 3,             # a message with >= N signals is appraised ONCE (siblings inherit the verdict)
    "techniques.tip.lotto_enabled": True,
    "techniques.tip.lotto_max_dte": 3,          # a stated contract expiring within N days is a lotto
    "techniques.tip.lotto_budget": 1500.0,      # $ per lotto tip (separate from budget_per_tip)
    "techniques.tip.lotto_flatten_et": "15:45", # expiry-day mandatory flatten (never hold through the close)
    "techniques.tip.lotto_premium_targets": "100,200",   # lotto profit-taking on the CONTRACT: +N% rungs (quote-tick judged)
    "techniques.tip.lotto_premium_fractions": "0.5,0.5", # fraction of the original size sold at each rung; rest floors at entry
    "techniques.tip.monetize_enabled": True,     # swing options: house-money take + ratchet floors on the CONTRACT (research 2026-09-04)
    "techniques.tip.monetize_take_at": 100.0,    # sell monetize_take_fraction when the premium is up N% (recoups the debit at 100/0.5)
    "techniques.tip.monetize_take_fraction": 0.5,
    "techniques.tip.monetize_floors": "50:15,100:50,200:120",  # peak-gain%:locked-floor% rungs; +100/+100 beyond; theta/IV tighten in code
    "techniques.tip.rollup_enabled": True,       # deep-ITM winner rolls to ~0.35 delta for a credit >= the debit (max 2)
    "techniques.tip.rollup_delta": 0.75,         # roll trigger: |delta| at/above this (or extrinsic <= 10% of premium)
    "techniques.tip.rollup_target_delta": 0.35,  # the strike the roll buys
    "techniques.tip.rollup_max": 2,              # rolls per position
    "techniques.tip.rollup_max_spread_pct": 10.0,  # skip illiquid legs (bid/ask spread % of mid, either leg)
    "techniques.tip.bleed_exit_enabled": True,   # exit an option bleeding bleed_exit_pct with the stock inside bleed_band_pct of entry (BBAI 09-04)
    "techniques.tip.bleed_exit_pct": 35.0,
    "techniques.tip.bleed_band_pct": 3.0,
    "techniques.tip.unattended": True,           # practice decides itself: analyst skip/watch DECLINES the card (recorded), promoted takes trade; live always waits for the human
    "techniques.tip.triage_at": "09:33",         # morning triage: re-appraise anything still pending against the live open
    "techniques.tip.auto_min_graded": 5,     # earned auto: closed tip positions a source needs before the platform-default auto self-approves
    "techniques.tip.auto_min_hit": 0.4,      # earned auto: minimum hit rate on those closed positions (explicit per-source auto bypasses both)
    "techniques.tip.retro_enabled": True,    # nightly analyst retro on closed tip positions
    "techniques.tip.retro_at": "17:10",      # ET, engine scheduler
    "techniques.tip.analyst_manage_enabled": True,  # analyst may adjust/trim OPEN tip positions (exit-only)
    "techniques.tip.mirror_max_messages": 50000,    # discord message mirror cap (oldest pruned; raised for 90d onboarding + context channels, 2026-08-30)
    "techniques.tip.note_ttl_daily_days": 14,       # daily:* digest notes expire after this (query-time)
    "techniques.tip.note_ttl_scoped_days": 90,      # ticker:*/source:* notes; citation in a live run refreshes
    "techniques.tip.digest_enabled": False,         # nightly context-channel digests (turn on once the digest-now prompt is trusted)
    "techniques.tip.dedupe_window_hours": 24,
    "techniques.tip.scorecard_min_n": 20,    # verified tips before a source can leave shadow
    "techniques.tip.stop_atr_mult": 1.0,     # ATR stop when the tip states none
    "techniques.tip.target_r": [1.5, 3.0],   # R-multiple targets when the tip states none
    "techniques.tip.instrument": "shares",   # FALLBACK vehicle for non-option tips; option-shaped
    #                                          tips arm as options via the per-tip vehicle rule
    "techniques.tip.touch_tolerance_pct": 0.002,   # level-touch band for tip triggers
    # options tips die at their contract's expiry — never wait for a level past it:
    "techniques.tip.entry_cutoff_dte": 2,    # stop trying to enter when < N calendar days to the tip's expiry
    # never-chase (ARM-GAPS C1): an armed fire pays at most the analyst's limit /
    # the tip's stated premium × (1 + this %) — above it the entry rests at the cap
    "techniques.tip.max_chase_pct": 10.0,
    # re-posted tips (ARM-GAPS D6): annotate the waiting plan; optionally extend
    # its horizon window / queue a fresh appraisal (only when a plan is live)
    "techniques.tip.seen_again_extends": False,
    "techniques.tip.seen_again_reappraise": True,
    # tip-scoped runner knobs (ARM-GAPS E1) — these win over the EM-named
    # legacy keys for TIP plans; EM keeps reading its own technique.* names
    "techniques.tip.enforce_session_windows": True,
    "techniques.tip.options_enabled": True,
    "techniques.tip.max_risk_pct": 5.0,
    # a tip entry FILL (auto mode) tells the phone via Telegram too (ARM-GAPS F5)
    "techniques.tip.telegram_fills": True,
    # the weekly rule audit (NEXT-GAPS A8): consolidate/expire the analyst's
    # rules; contradictions surface to the human, never self-resolved
    "techniques.tip.rule_audit_enabled": True,
    "techniques.tip.rule_audit_day": "Sat",   # ET weekday (Mon..Sun), runs with the nightly review
    # native multi-leg spreads (NEXT-GAPS M): SnapTrade ACCOUNT ids verified to
    # accept a legs-array order (Webull CA probes clean; Wealthsimple is 1156).
    # Empty = leg-sequencing everywhere except the simulator.
    "options.mleg_accounts": [],
    "techniques.tip.shadow_auto": True,      # the armed-book loop: auto-arm every open tip in shadow each morning
    "techniques.tip.shadow_arm_at": "09:12", # ET, on engine.scheduler (after the 09:05 reconciliation)
    "techniques.tip.trailing_after_r": 1.0,  # managed-position trail activates after +N R
    "techniques.tip.sources": {},            # {name: {entry, mode, risk_pct, budget_per_tip, ...}}
    # --- MK own-book workflow (KFIN-08, 2026-09-14; techniques/tip/ownbook.py). ALL INERT by
    # default: `off` classifies nobody. `observe` classifies + journals enrolled sources with the
    # pipeline unchanged; `shadow` routes their first-person activity to the dedicated own-book
    # shadow ledger ONLY (never Practice, never a proposal, never an armed plan). Promotion out of
    # the ledger is a HUMAN verdict on the evidence — the criteria below are reported, never acted on.
    "techniques.tip.mk_ownbook_mode": "off",             # off | observe | shadow
    "techniques.tip.mk_ownbook_sources": [],             # enrolled source names, e.g. ["MK-alpha-trades"]
    "techniques.tip.mk_ownbook_cohort": "",              # declared grading cohort stamped on every booked entry; "" = undeclared -> nothing grades
    "techniques.tip.mk_ownbook_budget": 1000.0,          # $ per booked own-book entry (share notional / option debit)
    "techniques.tip.mk_ownbook_quote_max_age_seconds": 120,  # a quote older than this at the decision is not executable evidence -> unresolved
    "techniques.tip.mk_ownbook_min_age_sessions": 5,     # a booked entry grades only after N sessions (or once closed)
    "techniques.tip.mk_ownbook_min_graded": 20,          # promotion criterion: graded entries in the declared cohort
    "techniques.tip.mk_ownbook_min_hit": 0.55,           # promotion criterion: hit rate (marked/realized above cost)
    "techniques.tip.mk_ownbook_min_avg_return_pct": 0.0, # promotion criterion: mean return % of graded entries
    "techniques.tip.mk_ownbook_max_unresolved_pct": 25.0,  # promotion criterion: at most this % of own activity may be unresolved
    # --- flow technique (docs/techniques/flow/PLAN.md; context only in v1, no orders) ---
    "techniques.flow.vol_oi_min": 1.25,      # flag: today's volume / open interest
    "techniques.flow.vol_oi_strong": 5.0,
    "techniques.flow.premium_min": 100_000.0,  # $ mid*volume*100 to flag a contract
    "techniques.flow.min_contract_volume": 500,
    "techniques.flow.min_open_interest": 100,
    "techniques.flow.dte_min": 3,        # FL2: 0-2 DTE prints are expiry-board noise, never flagged
    "techniques.flow.dte_max": 45,
    "techniques.flow.premium_unit": 1_000_000.0,  # FL2: $ of flagged premium per score point (cap 3)
    # FL4: OFF until the thresholds earn it — when True, a confirmed high-score
    # read sent to Tips carries explicit_call conviction instead of implied
    "techniques.flow.calibrated": False,
    # --- Scout (docs/techniques/scout/PLAN.md; research only - places NO orders, routes to no broker) ---
    # PREREGISTERED thresholds (PLAN 2.1/2.2): do not tune during the paper run; log variants instead.
    "techniques.scout.daily_enabled": True,           # the 07:00 ET job: EDGAR catch-up + screens + gates
    "techniques.scout.daily_at": "07:00",             # ET; EDGAR's daily index for D is published ~22:00 ET on D
    "techniques.scout.catchup_days": 7,               # daily indexes the job may back-fill when it fell behind
    "techniques.scout.edgar_user_agent": "Zargar research vhaeri@bgcengineering.ca",  # SEC fair access: name + contact
    "techniques.scout.edgar_max_rps": 5.0,            # SEC limit is 10/s; we stay at half
    "techniques.scout.s1_insider_enabled": True,      # S1 opportunistic insider cluster (OFF = screen fully skipped)
    "techniques.scout.s2_earnings_enabled": True,     # S2 earnings reaction (OFF = no 8-K reads, no screen)
    "techniques.scout.s1_window_days": 10,            # cluster span, calendar days of transaction dates
    "techniques.scout.s1_min_insiders": 2,            # distinct opportunistic officers/directors
    "techniques.scout.s1_min_value_usd": 100_000.0,   # cluster total purchase value
    "techniques.scout.s1_hold_sessions": 20,          # time stop (also the earnings-in-hold window)
    "techniques.scout.s1_track_unclassified": True,   # also record clusters that need UNCLASSIFIED insiders (own kind)
    "techniques.scout.cmp_years": 3,                  # Cohen-Malloy-Pomorski look-back years
    "techniques.scout.signal_lookback_days": 3,       # the daily job records hits whose signal time is this recent
    "techniques.scout.s2_top_pct": 10.0,              # top % of the day's events by day 0..+1 abnormal return
    "techniques.scout.s2_volume_mult": 2.0,           # day-0 volume vs its 20-day average
    "techniques.scout.s2_volume_avg_days": 20,
    "techniques.scout.s2_entry_offset_sessions": 2,   # entry on day +2
    "techniques.scout.s2_hold_sessions": 10,
    "techniques.scout.s2_benchmark": "SPY",
    "techniques.scout.gate_min_price": 5.0,
    "techniques.scout.gate_min_adv_usd": 5_000_000.0,
    "techniques.scout.gate_adv_days": 20,
    "techniques.scout.gate_max_spread_pct": 0.5,      # quoted spread at entry, % of mid (unknown until entry quotes exist)
    "techniques.scout.gate_min_market_cap_usd": 300_000_000.0,  # SEC dei shares outstanding x close (unknown if no fact)
    "techniques.scout.gate_no_earnings_in_hold": True,  # S1 only
    "techniques.scout.gate_corp_action_days": 183,    # no reverse split / symbol change (Alpaca corporate actions)
    "techniques.scout.gate_tips_mention_days": 5,     # not mentioned by a Tips source (signals table) in the prior N days
    # --- Scout P3 (PLAN 2.2-2.4, preregistered 2026-10-07): analyst lanes, research books, entries ---
    "techniques.scout.llm_budget_usd_day": 15.0,      # shared by BOTH analyst lanes; a lane stops calling once used
    "techniques.scout.claude_enabled": True,          # lane (a): Anthropic Claude (the Tips analyst's model)
    "techniques.scout.claude_model": "claude-opus-5-5",
    "techniques.scout.claude_effort": "medium",       # output_config.effort (low|medium|high|xhigh|max)
    "techniques.scout.openai_enabled": True,          # lane (b): OpenAI (needs OPENAI_API_KEY; absent = skipped per candidate)
    "techniques.scout.openai_model": "gpt-6.1-sol",
    "techniques.scout.openai_effort": "medium",       # reasoning.effort
    # USD per million tokens, for the budget (estimates from the provider's usage numbers)
    "techniques.scout.llm_rates": {
        "claude-opus-5-5": {"in": 4.0, "out": 20.0, "cacheRead": 0.2, "cacheWrite": 5.0, "note": "Anthropic list price"},
        "gpt-6.1-sol": {"in": 2.0, "out": 10.0, "note": "third-party pricing, verify"},
    },
    "techniques.scout.llm_max_tokens": 8000,          # per call (thinking included on Opus 5.5)
    "techniques.scout.llm_timeout_s": 120.0,
    "techniques.scout.prompt_cache": True,            # Claude: the stable system prompt carries cache_control
    "techniques.scout.packet_max_chars": 12000,       # 8-K text excerpt cap in the masked fact packet
    "techniques.scout.verdicts_at": "09:00",          # ET: analyst calls for today's entry candidates (before 10:00)
    "techniques.scout.books_enabled": True,           # research books take entries (sim executor only, never a broker)
    "techniques.scout.entry_start": "10:00",          # ET: first entry attempt; the spread gate is judged on the live quote
    "techniques.scout.entry_end": "11:30",            # ET: last attempt; still wider -> skipped with reason `spread`
    "techniques.scout.entry_retry_minutes": 15,
    "techniques.scout.entry_fill_wait_s": 30.0,       # a marketable limit at the ask that has not filled by then is cancelled
    "techniques.scout.position_usd": 600.0,           # per entry, every lane
    "techniques.scout.stop_atr_mult": 2.0,            # stop = fill - N x daily ATR
    "techniques.scout.atr_days": 14,
    "techniques.scout.fee_per_order": 1.0,            # USD per filled order, charged in Scout's accounting
    "techniques.scout.trade_unclassified": True,      # 2026-10-11: s1_unclassified clusters trade in their OWN s1u books (never blended into S1)
    "techniques.scout.s1_min_insider_value_usd": 10_000.0,  # 2026-10-11: an insider counts toward a cluster only with >= this bought in the window (0 = off)
    "techniques.scout.s1_max_row_value_usd": 500_000_000.0,  # 2026-10-11: a single purchase row above this is a filer typo and is dropped (0 = off)
    "techniques.scout.random_lane_enabled": True,     # the random matched baseline book
    "techniques.scout.random_max_offset_sessions": 4,  # random entry date = matched entry + U{0..N} sessions
    "techniques.scout.report_at": "16:30",            # ET: end-of-day report
    # Scout dossier (2026-10-12): an on-demand research note for one ticker. Numbers are computed by code from SEC
    # XBRL + daily bars; ONE Claude call writes the note and every point must cite a fact id. Never a signal.
    "techniques.scout.dossier_enabled": True,
    "techniques.scout.dossier_model": "claude-opus-5-5",
    "techniques.scout.dossier_effort": "high",        # output_config.effort
    "techniques.scout.dossier_max_tokens": 12000,
    "techniques.scout.dossier_timeout_s": 240.0,
    "techniques.scout.dossier_budget_usd_day": 5.0,   # its OWN daily cap, apart from the analyst lanes' budget
    "techniques.scout.dossier_release_max_chars": 14000,  # results press release excerpt given to the model
    # Scout AGENT (PLAN section 9, user decision 2026-10-14): a tool-using research agent proposes up to 3 long swing
    # trades each morning for SIMULATED research books ($10k each, 1% risk per trade); code checks every proposal
    # and sizes it; comparison lanes = GPT on the same tools, a random twin per Claude pick, the screen's top names.
    # PREREGISTERED for the sample from agent_sample_start: do not tune mid-sample (gate: agent_score.py).
    "techniques.scout.paper_selection": "mirror",           # independent = no simulator copies
    "techniques.scout.discovery_enabled": False,            # shadow-only nominations, same research allowance
    "techniques.scout.independent_research_enabled": False,   # separate shadow reviews of pending paper candidates
    "techniques.scout.independent_research_at": "08:15",     # ET, after the original screen, before entry
    "techniques.scout.independent_research_budget_usd_day": 2.0,  # total across both reviewers, opt-in
    "techniques.scout.agent_enabled": True,
    "techniques.scout.agent_at": "07:30",             # ET, before the 10:00-11:30 entry window
    "techniques.scout.agent_review_at": "16:45",      # ET, the week's last session: lessons from closed cases
    "techniques.scout.agent_claude_enabled": True,
    "techniques.scout.agent_claude_model": "claude-opus-5-5",
    "techniques.scout.agent_claude_effort": "high",
    "techniques.scout.agent_gpt_enabled": True,       # needs OPENAI_API_KEY (absent = the run is recorded as skipped)
    "techniques.scout.agent_gpt_model": "gpt-6.1-sol",
    "techniques.scout.agent_gpt_effort": "high",
    "techniques.scout.agent_budget_usd_day": 10.0,    # BOTH lanes + the weekly review; its own cap
    "techniques.scout.agent_max_turns": 16,
    "techniques.scout.agent_max_tool_calls": 24,
    "techniques.scout.agent_max_tokens": 12000,       # per model call (thinking included)
    "techniques.scout.agent_call_timeout_s": 240.0,
    "techniques.scout.agent_max_proposals": 5,        # 3 -> 5 2026-10-21 (PLAN 9.8): more cases per week
    "techniques.scout.agent_min_r1": 1.5,             # first target at least this many R
    "techniques.scout.agent_book_cash": 10_000.0,     # each agent-lane book starts with this
    "techniques.scout.agent_risk_pct": 1.0,           # % of book equity at risk per trade (qty = risk / (fill - stop))
    "techniques.scout.agent_max_position_pct": 20.0,  # one position at most this % of book equity
    "techniques.scout.agent_random_lane_enabled": True,
    "techniques.scout.agent_screen_lane_enabled": True,
    "techniques.scout.agent_screen_lane_picks": 3,
    "techniques.scout.agent_screen_lane_horizon": 10,
    "techniques.scout.agent_screen_top": 25,          # names shown to the agent from the screen
    # 2026-10-21 (PLAN 9.8): a LIMIT plan (agent picks + their random twins) is worked to this time each session, for
    # this many sessions (the entry session included); 3 of 18 agent picks filled under the 10:00-11:30 one-day rule
    # 2026-10-27 (user decision, PLAN 9.10): Scout's picks ALSO trade the one configured PAPER book (never a live
    # book) - the old "Scout never routes to IBKR" rule is lifted for paper only. Off by default; the paper book is
    # named explicitly; its own caps (open positions, notional per position, risk) bound it.
    "techniques.scout.paper_enabled": False,
    "techniques.scout.paper_portfolio_id": "",
    "techniques.scout.paper_lanes": "agent_claude,agent_screen",
    "techniques.scout.paper_risk_pct": 1.0,
    "techniques.scout.paper_max_positions": 3,
    "techniques.scout.paper_max_position_usd": 700.0,
    "techniques.scout.agent_limit_end": "15:30",
    "techniques.scout.agent_limit_sessions": 3,
    "techniques.scout.agent_universe_extra": [],      # added to the EM core universe for the screen
    "techniques.scout.agent_fetch_concurrency": 6,
    "techniques.scout.agent_release_chars": 4000,     # results release excerpt in the fundamentals tool
    "techniques.scout.agent_max_lessons": 8,
    "techniques.scout.agent_review_min_cases": 4,
    "techniques.scout.agent_sample_start": "2026-10-15",  # the graduation gate counts weeks from here
    "techniques.flow.otm_min_pct": 0.0,      # flagged footprint: 0–12% OTM
    "techniques.flow.otm_max_pct": 12.0,
    "techniques.flow.repeat_days": 3,        # same zone flagged N days in the window
    "techniques.flow.repeat_window": 5,
    "techniques.flow.os_ratio_flag": 0.5,    # options volume / stock volume (bearish flag)
    "techniques.flow.scan_top": 60,          # universe cap per nightly scan
    "techniques.flow.scan_at": "16:45",      # ET, on engine.scheduler — after chain_snapshots (16:30)
    "techniques.flow.universe_score_min": 5, # score >= this on 2 of 3 days joins the working universe (provenance "flow")
    # --- integrations ----------------------------------------------------------
    "telegram.enabled": False,
    "snaptrade.enabled": False,
    "snaptrade.sync_minutes": 15,
    "snaptrade.order_poll_seconds": 7.0,   # personal keys: 10 requests/minute/account (2 s polls would be throttled)
    "snaptrade.reconcile_seconds": 60,
    "snaptrade.allow_brackets": False,
    "snaptrade.options_brokers": ["Webull Canada"],   # verified via options impact 2026-08-21
    # --- options (chain data + ticket) ---------------------------------------
    "options.provider": "cboe",             # chain browser/greeks/OI: cboe (free, ~15-min delayed) | tradier (token)
    "options.quotes_source": "alpaca",      # tracked-contract bid/ask/last: alpaca (real-time OPRA, Algo Trader Plus) | chain (delayed row)
    "options.enrich_seconds": 2,            # contract quote refresh cadence (OPRA batch call; was 5 on the delayed chain)
    "feed.exchange_bars": True,             # correct sampled 1m bars with real exchange OHLC/volume from the 1m history
    "options.fee_per_contract": 0.99,       # Webull CA: USD per contract (+ regulatory fees)
    "sim.reg_fee_per_contract": 0.05,       # practice fills: regulatory/exchange fees per contract on top (OCC/ORF/FINRA ≈ $0.05)
    "sim.stock_commission": 0.0,            # practice fills: flat commission per share trade — Webull CA charges $0 (audited 2026-09-01)
    "quotes.yahoo_poll_seconds": 1.0,   # 1=frantic … 10=calm (see ui tick-speed select)
    "quotes.yahoo_context_seconds": 120.0,  # 2026-11-16: an Alpaca-streamed symbol is polled on Yahoo (context only) at most this often
    # --- broker fee schedule (editable estimates; verify via order impact) ----
    "fees.webull_fx_pct": 1.5,          # Webull CA: rate + 1.5% markup on CAD<->USD
    "fees.wealthsimple_fx_pct": 1.5,    # WS: ~1.5% conversion on USD trades in CAD accts
    "fees.default_fx_pct": 1.5,
    # --- UI ----------------------------------------------------------------
    "ui.theme": "light",                    # light | dark (explicit saves win)
    "ui.display_currency": "CAD",           # CAD | USD - every money TOTAL on Portfolios + the top-bar real-money chip (2026-10-05)
    "ui.accent": "#5b8cff",
    "ui.density": "comfortable",            # comfortable | compact
    "ui.default_symbol": "AAPL",
    "ui.chart.tf": "1m",
    "ui.chart.type": "candlestick",         # candlestick | ohlc | line
    "ui.chart.indicators": ["ema20", "vwap"],
    "ui.chart.show_volume": True,
    # --- signal sources registry (list of {name, emails, trust, notes}) -----
    "sources.registry": [],
    # --- LLM (technique pipeline + chat) -----------------------------------
    "llm.model": "claude-opus-5",
    "llm.effort": "high",                   # low | medium | high | xhigh | max
    "llm.thinking_display": "summarized",   # summarized | omitted (raw CoT is never returned)
    "llm.max_tokens": 16000,
    "llm.max_passes": 6,                    # vision pipeline call budget per run
    # --- technique (docs/techniques/enhanced-market/METHOD.md section 10 thresholds) ---
    "technique.enabled": True,
    "technique.long_only": False,               # False = also plan the short side (rejection at resistance / breakdown, puts)
    "technique.level_tolerance_pct": 0.15,
    "technique.min_touches": 2,
    "technique.pivot_window": 3,
    "technique.lookback_sessions": 3,
    "technique.volume_spike_mult": 1.5,
    "technique.volume_dryup_mult": 0.7,
    "technique.volume_floor_mult": 0.5,         # R3.1 — a touch/break on less than this x the time-of-day baseline never fires
    "technique.max_false_breaks": 2,            # R3.2 — failed breaks of one level per session before it is done
    "technique.decisive_body_ratio": 0.6,
    "technique.min_risk_reward": 3.0,
    "technique.rr_gate_target": "auto",         # R2 measured to: auto (where the position actually exits) | tp1 | tp2 | tp3
    "technique.stop_on_close": True,            # T4.3 — exit when a 1m bar CLOSES through the stop (wick = test); quote breach 0.25R beyond still fires
    "technique.default_risk_pct": 1.0,
    "technique.max_risk_pct": 5.0,
    "technique.wedge_min_bars": 8,
    # Structure is read on the book's 30m/1h charts (p. 114); triggers on 1m/5m.
    "technique.structure_tfs": ["1h", "30m"],
    "technique.trigger_tf": "1m",               # trigger / primary timeframe for manual runs, plans, sweeps, arming
    "technique.bounce_stop_pct": 0.5,           # T4.3a/d — % clearance below the invalidating low (plus 0.25 ATR)
    "technique.max_stop_pct": 3.0,              # T4.3a/R1 — widest chart-justified stop, % of entry
    "technique.plan.zone_merge_pct": 1.0,       # levels closer than this % are one zone, not a ladder
    "technique.enforce_session_windows": True,  # R6: outside prime windows = watch only
    "technique.options.enabled": True,
    "technique.emit_proposals": False,      # valid setups -> practice proposals
    "technique.scan.enabled": False,
    "technique.scan.symbols": ["SPY", "QQQ", "TSLA", "NVDA", "AAPL"],
    "technique.scan.interval_minutes": 30,
    "technique.scan.rth_only": True,
    "technique.scan.windows": ["prime_open", "prime_close"],   # R6.1/R6.2 (when enforced)
    "technique.max_runs_per_day": 40,
    "technique.max_concurrent_runs": 8,     # scan-now / bulk analyst-check parallelism (takes effect on restart)
    # --- technique review loop (docs/techniques/enhanced-market/REVIEW-PLAN.md) -------------
    "technique.outcome.enabled": True,        # score what price did after each run
    "technique.outcome.horizon_bars": 60,     # bars after as_of to walk forward
    "technique.outcome.entry_window_bars": 12,  # bars a bounce entry has to fill
    "technique.outcome.interval_minutes": 30, # scoring loop cadence
    # --- session plans + walk-forward (docs/techniques/enhanced-market/WALKFORWARD-PLAN.md) ----
    "technique.plan.gap_void_r": 1.0,          # Q13 (ours): gap > 1R voids the plan
    "technique.plan.respect_mult": 3.0,        # Q14 (ours): reversal >= 3x tol = level respected
    "technique.plan.entry_window_bars": 12,    # bars a bounce has to fill after the touch
    "technique.plan.with_vision": True,        # manual plans get the 4-pass read too (sweeps stay deterministic)
    # --- evening automation (technique.sheet.*) --------------------------------
    "technique.sheet.auto": "off",             # off | build (free graded sheet after close) | analyst (build + LLM-check the A's)
    "technique.sheet.build_at": "16:15",       # ET time the auto build fires (45-min window)
    "technique.sheet.symbols": [],             # universe for the auto sheet; empty = technique.walkforward.symbols
    # the book's universe: liquid, optionable US names with tight spreads and real
    # 1m volume — index ETFs, mega-caps, semis, high-beta tech, financials, energy.
    # (CBOE chains are US-only, so no .TO/.V here.)
    "technique.walkforward.symbols": list(CORE_UNIVERSE),   # the core universe (technique/universe.py): big, famous, heavily-traded, most options-liquid first
    "technique.universe.extra": [],           # your own additions — always planned/armable
    "technique.universe.exclude": [],         # never plan these, whatever layer they come from
    "technique.universe.auto_refresh": True,  # add the day's most-active US stocks (Alpaca screener / Yahoo) before the evening sheet
    "technique.universe.auto_top": 40,        # at most this many auto additions
    "technique.universe.min_price": 20.0,     # auto additions need a share price at least this high (thin, low-priced names are not the book's world)
    "technique.universe.max_spread_pct": 12.0,   # C1 (2026-09-12): a name is option-tradeable when its near-money median spread <= this
    "technique.universe.min_oi": 500,            # C1: ... and its near-money open interest averages at least this
    "technique.universe.option_liquidity": {},   # cache: {date, rows: {sym: {spread, oi, tradeable}}} - nightly job em_option_liquidity
    "technique.universe.untradeable": "shares",  # C1: arming an option-untradeable name: shares (fallback) | skip (refuse) | ignore
    "technique.arm.preopen_keep_triggers": True, # C3b (2026-09-12): a pre-open re-plan keeps the evening triggers alongside the new ones
    "technique.universe.resolved": {},        # cache: {date, symbols, provenance, counts, dropped} — read via GET /api/technique/universe

    "technique.walkforward.workers": 0,        # CPU workers for a sweep: 0 auto (cpu-1, max 8), 1 = thread only
    "technique.walkforward.concurrency": 12,   # symbols in flight at once (fetch + score)
    "technique.history.concurrency": 6,        # concurrent Yahoo requests (429 back-off is the net; >10 = throttling)
    # --- phase 2: arm plans for live triggers ---------------------------------
    "technique.arm.enabled": True,             # allow arming plans at all
    "technique.arm.use_critic": True,          # run the vision critic on a live trigger (needs key)
    "technique.arm.critic_effort": "low",      # fire-time critic thinking depth — latency is cost here
    "technique.arm.midday_trading": False,     # R6.3 EXPERIMENT: let armed triggers fire 10:30-14:45 ET
    # --- EM method ingestion (docs/techniques/enhanced-market/INGESTION-PLAN.md) - EM-ONLY.
    # The shared read-only Discord gateway forwards these channels to EM's inbox; the
    # em_ingest worker transcribes videos; extraction + board check are automatic;
    # ARMING IS HUMAN unless auto_arm is turned on. Never read by any other technique.
    "techniques.enhanced_market.discord.channels": [
        {"channelId": "1126325195301462117", "label": "em-alerts"},     # the pre-trading setups video + his alerts
        {"channelId": "1126364741779062974", "label": "watchlists"},    # morning board posts
    ],
    "techniques.enhanced_market.daily_loss_halt_pct": 10.0,   # EM pauses its plans on a book after losing 10% of it today (ladder 2026-09-07)
    "techniques.enhanced_market.ingest.enabled": True,
    "techniques.enhanced_market.ingest.auto_transcribe": True,
    "techniques.enhanced_market.ingest.auto_extract": True,
    "techniques.enhanced_market.ingest.auto_plan_board": True,   # deterministic plan runs on the board's symbols (no LLM)
    "techniques.enhanced_market.ingest.auto_arm": False,         # proposes only; a human arms
    "techniques.enhanced_market.ingest.auto_arm_min_grade": "B",   # auto-arm only plans graded this or better (A > B > C)
    "techniques.enhanced_market.ingest.board_max_symbols": 12,
    "techniques.enhanced_market.ingest.transcribe_max_attempts": 5,
    "techniques.enhanced_market.ingest.live_recheck_seconds": 60,   # a still-live broadcast is re-probed this often (no attempt spent)
    "techniques.enhanced_market.ingest.worker_lease_seconds": 900,  # Delivery B: a transcription/extraction lease; expired = another worker may take the job (fenced)
    "techniques.enhanced_market.ingest.live_max_wait_minutes": 45,  # then take whatever replay exists (partial) rather than wait forever
                                               # (fires carry window="midday" so outcomes are separable)
    "technique.arm.critic_kills_per_day": 3,   # vetoes per trigger before it stays down for the day
    "technique.scratch_r": 0.0,                # T-14: trim at +N R and move the stop to breakeven (0 = off; sweep first)
    "technique.scratch_trim": 0.5,
    "technique.scratch_only_far_tp1": False,   # C4 (2026-09-12): scratch only when TP1 >= far_tp1_r R away
    "technique.far_tp1_r": 3.0,
    "technique.gap_day_pct": 0.5,              # C3 (2026-09-12): gap-day policy - ON after sweep evo-C3-gap0.5 (+5.1R over baseline, 6 fewer fires)
    "technique.gap_day_wait_minutes": 30,
    "technique.gap_day_continuation": False,
    "technique.range_break": False,            # C5 (2026-09-12): consolidation break fires on the break close
    "technique.range_break_bars": 6,
    "technique.range_break_max_range_mult": 1.0,
    "execution.min_one_contract": False,       # DA-06 (2026-09-14): risk-sized contracts floor at 1 (old behaviour) or 0 (budget is a bound)
    "techniques.tip.min_one_contract": True,    # Tips keeps its one-contract floor (its premium-budget floor already implied it)
    "techniques.team2.min_one_contract": True,  # unchanged behaviour for the other desks - their call to flip
    "techniques.options_cartel.min_one_contract": True,
    "techniques.enhanced_market.min_one_contract": False,
    "execution.entry_quote_refresh_timeout_s": 0.0,   # entry-quote-refresh-v1 (2026-09-15): bounded provider NBBO refresh before final pricing/sizing; 0 = off
    "techniques.enhanced_market.entry_quote_refresh_timeout_s": 2.5,   # EM on: three 09-15 entries were refused on a 10.9-14.5 s quote nobody re-fetched
    "execution.target_distance_diagnostic": False,   # target-distance-v1 (2026-09-15): an EM diagnostic, absent from other desks' aggregates
    "techniques.enhanced_market.target_distance_diagnostic": True,   # EM journals TechniqueTargetDistance at fire and fill (never gates)
    "execution.shadow_p02_candidate": False,   # small-position-exit-v1 candidate observation at TP1 (P-02, 2026-09-15): off everywhere
    "techniques.enhanced_market.shadow_p02_candidate": False,   # EM opt-in, requires the observer too; activation is a separate decision
    "execution.shadow_exit_observe": False,     # shadow-exit-v1 (2026-09-15): off for every desk; EM opts in per technique below
    "techniques.enhanced_market.shadow_exit_observe": False,   # EM Practice opt-in (also gated to the technique's default book); DISABLED pending the reviewers' activation
    "execution.spread_warn_pct": 20.0,          # DA-01: the generic rejudge_contract hook's T5.4-style spread warning threshold
    "technique.arm.critic_mode": "veto",       # veto | momentum_only (bounce/reject "no" is advisory) | advisory (never blocks)
    "technique.arm.refire_cooldown_minutes": 10,  # wait after a veto before the same trigger may refire
    "technique.arm.auto_symbols": [],          # plans built + armed at the open for these symbols
    "technique.arm.mode": "proposal",          # default execution mode: alert | proposal | auto
    "technique.arm.instrument": "options",     # the book trades just-OTM weeklies / 0DTE (T5); "shares" is the alternative
    "technique.arm.contracts": 0,              # 0 = size by risk % (see risk_pct); 1 = the book's R5 one-contract rule
    "technique.arm.max_contracts": 10,         # hard cap per entry (RiskGate has its own caps too)
    "technique.arm.friday_size_mult": 0.5,     # Fridays (0DTE day for single names): scale the risk-sized contracts
    "technique.arm.preopen_at": "09:25",       # ET: judge armed plans against the pre-market print from this time
    "technique.arm.preopen_replan": True,      # when every trigger would die at the open, re-plan around the pre-market price

    "technique.arm.single_contract_exit": "tp2",  # with < 3 contracts the ladder can't split: exit all at this target
    "technique.arm.default_portfolio": "",     # account armed plans trade in (empty = trading.default_portfolio)
    "techniques.enhanced_market.entry_fallback": "shares",   # C2 (2026-09-12): an untradeable option buys shares in Practice (longs only)
    "techniques.enhanced_market.preparation_policy": "baseline",   # em-prep-policy-v1 (2026-09-18): baseline (the model's plan review selects - today's behaviour) | deterministic (rules + grade floor, ZERO model calls). Activation is a separate user decision
    "techniques.enhanced_market.prep_grade_floor": "B",           # documented grade floor for deterministic eligibility (A < B < C)
    "techniques.enhanced_market.conditional_review_fix": "report",  # conditional-review-v1: off | report (rescued triggers are LISTED, never armed) | apply. "the breakout has not happened yet" is not a veto of a conditional plan
    "techniques.enhanced_market.prep_audit_quota_pct": 0.0,       # deterministic audit sampler quota (% of candidates); 0 = zero paid calls. Evidence only, never execution authority
    "techniques.enhanced_market.source_scenarios_observe": False,  # source-scenarios-v1: build + store the append-only scenarios artifact during the board check (order-free). Default OFF
    "techniques.enhanced_market.experiment": {"enabled": False},   # em-experiment-v1 (2026-09-19): ONE dedicated sim Practice book runs the integrated bundle by BOOK-SCOPED overrides {enabled, portfolioId, label, version, startedAt, startingEquity, comparisonTs, owner, overrides:{preparation_policy, conditional_review_fix, prep_grade_floor, first_sale_rr_gate, book_snapshot_observe, source_candidates_execute, runner_protection}}; the baseline book and every other desk keep reading the technique-wide settings. Rollback = POST /api/portfolios/<id>/pause (entries stop, positions stay managed)
    "techniques.enhanced_market.source_candidates_chain_fetch": False,   # candidate-pricing-v1 (IR-05): with the candidate observer ON, allow ONE background-priority chain read + one bounded NBBO reprice per newly triggered candidate (research task only, never an entry/exit path). Default OFF = contract gates stay unknown
    "techniques.enhanced_market.source_candidates_observe": False,  # source-conditioned continuation + requalification-v1 candidate producer (order-free; nothing arms). Default OFF
    "techniques.enhanced_market.book_snapshot_observe": False,   # ED-04 book-snapshot-v1 (2026-09-18): EM-only executable-profit recorder, DEFAULT OFF; research evidence only, never read by an order/exit path; turning it on is a separate user decision
    "techniques.enhanced_market.book_snapshot_seconds": 30.0,    # ED-04 periodic cadence while the EM Practice book holds a position (event snapshots are taken regardless of the cadence)
    "techniques.enhanced_market.pick_retry_after_429_s": 0.0,     # SKHY 2026-09-18: ONE bounded option re-pick this many seconds after a provider 429 (cap 8 s), only if the underlying has not run > 0.25R; 0 = OFF (baseline)
    "options.cboe_open_quiet": True,   # 2026-09-24: background CBOE chain requests (enrichment, research) stand down 09:29-09:34 ET so live option picks get the provider at the open (four EM short entries died to 429s at 09:31 on 09-24). Entries and held-position reads are never held back
    "techniques.enhanced_market.paid_review": True,   # em-stop-rule-v1 (2026-09-22): the paid model review that prepares the BASELINE book (scripts/em-evening-batch.py). The EM stop rule (technique/em_scorecard.py) says when to set it False: EM then stays watch-only for the baseline - no paid read, no baseline arm. The rules-only experimental book is not affected
    "techniques.enhanced_market.exit_quote_capture": True,   # exit-quote-v1 (2026-09-22): journal the contract (or share) quote each EM exit was decided on, AFTER the exit order is placed. Observation only - it closes the gap that left exit-side spread cost unmeasurable; nothing on a money path reads it
    "techniques.enhanced_market.admission_alarm": True,   # admission-health-v1 (2026-09-21): shout once when the desk is ARMED AND SILENT (>=2 symbols undecided on the same evidence problem within 5 min, or >=3 attempts with no submission). ALARM ONLY - it refuses nothing, retries nothing and is never consulted by an entry. On by default because the 2026-09-21 zero-trade session went unnoticed for hours
    "techniques.enhanced_market.deferred_retry": "off",   # deferral-retry-v1 (2026-09-21): off (DEFAULT, the frozen behaviour: a first-sale deferral is TERMINAL for that trigger) | bounded (ONE idempotent re-evaluation of the SAME setup when valid evidence arrives, inside the original entry window only - never extends a window, never re-prices, never re-sizes). A separately disclosed proposal, not part of the active bundle
    "techniques.enhanced_market.first_sale_rr_gate": "off",   # first-sale-v2 (2026-09-19): off (DEFAULT: one settings read, nothing else) | observe (record via a bounded non-blocking recorder; never refuses) | enforce (FAIL CLOSED: refuses below the minimum, defers on missing/invalid evidence, rechecked at final dispatch). Any other value refuses entries with a policy error - never silently off. Activation is a separate decision
    "techniques.enhanced_market.fire_decision_mode": "deterministic",   # deterministic-entry-v1 (2026-09-15, user decision): the app's rules make the live entry decision; `legacy` = explicit rollback to the awaited critic
    "techniques.enhanced_market.fire_evidence_mode": "off",             # optional LATER model evidence over frozen decision snapshots: off | after_close (never trades)
    "techniques.enhanced_market.fire_evidence_max_calls": 40,           # after-close evidence command: paid calls per run (bound)
    "techniques.enhanced_market.fire_evidence_timeout_seconds": 60,     # after-close evidence command: per-call wall-clock bound
    "techniques.enhanced_market.critic_mode": "momentum_only",   # 2026-09-09 user decision: 25 kills net +0.5R, 5 of 9 wrong ones were at-level rejects (TRADING-RULES 1.4b / 5)
    "techniques.enhanced_market.default_portfolio": "",   # EM's own Practice book (2026-09-08); the runner resolves this before execution.*
    "technique.arm.risk_pct": 2.0,             # R1: % of equity risked per entry (practice: 2%; the book's live range is 0.5-1%)
    "technique.arm.max_qty": 100,              # hard cap on shares per entry
    "technique.arm.allow_live_auto": False,    # auto mode on live/paper accounts needs this AND per-arm ack
    "technique.arm.slippage_pct": 0.1,         # entry limit = trigger price * (1 + this %)
    "technique.arm.flatten_minutes_before_close": 5,
    "technique.arm.max_retries": 2,            # transient submit errors only (never risk rejections)
    "technique.arm.stale_seconds": 180,        # no closed bar for this long in-session = stale, no firing
    "technique.arm.max_open_trades": 1,        # positions a single armed plan may hold at once
    "technique.arm.daily_loss_limit": 0.0,     # $ realised loss that flattens + stops a plan for the day (0 = off)
    "technique.arm.daily_loss_fallback": 100.0,  # auto mode with no limit and no readable equity: use this $ (0 = refuse to arm)
    "technique.arm.critic_timeout_seconds": 25,  # fire-time critic hard timeout; a timeout fails OPEN with an alert
    "technique.arm.critic_fail_budget": 3,     # critic failures/timeouts per plan per day; the last one pauses the plan
    "feed.exchange_bar_hold_seconds": 5,       # hold a quote-sampled 1m bar this long for the exchange bar (Alpaca) to replace it
    "ops.loop_stall_seconds": 2.0,             # event-loop stall watch: log the blocking call site when the loop is silent this long (0 = off)
    "execution.standing_orders.allow_live": False,   # 2026-11-14: the USER's switch - armed standing orders may route to live/paper books
    "execution.exit_plans.quote_confirmations": 2,
    "execution.exit_plans.reprice_seconds": 6,
    "execution.exit_plans.slippage_steps_pct": [0.1, 0.25, 0.5, 1.0, 2.0],
    "execution.exit_plans.disconnect_alert_seconds": 60,
    "execution.standing_orders.poll_seconds": 5.0,
    "execution.standing_orders.fill_wait_seconds": 60.0,  # an unfilled limit is cancelled and re-priced after this
    "execution.standing_orders.max_attempts": 5,          # placements per order before it gives up
    "execution.standing_orders.slippage_pct": 0.5,        # default limit = ask x 1.005 / bid x 0.995
    "execution.standing_orders.spend_all_reserve_pct": 3.0,  # spend-all buys keep this % of cash for FX fees + drift
    "execution.standing_orders.trade_check": True,               # 2026-12-06: odds/news check of every armed BUY (info only)
    "execution.standing_orders.trade_check_days": 10,            # holding window the check simulates (trading days)
    "execution.standing_orders.trade_check_default_stop_pct": 15.0,  # stop used when the buy has none
    "ops.gc_freeze": True,                     # 2026-11-09: full GC + gc.freeze() after startup and nightly - session collections skip long-lived state (2.6 s loop stalls)
    "ops.gc_compact_at": "20:00",              # ET, every day: the nightly unfreeze -> collect -> freeze
    # W1.6 (2026-10-02): host clock vs an HTTP Date reference (HEAD) at startup + daily; journaled ClockSkew,
    # desk alert (toast + push + Telegram) above the threshold; the system time is never changed
    "ops.clock_skew_check": True,
    "ops.clock_skew_at": "08:00",              # ET, every day
    "ops.clock_skew_alert_ms": 2000,           # |skew| above this escalates (the quote-age guard is 10 s)
    "ops.clock_skew_ntp_servers": ["time.windows.com", "time.google.com", "time.cloudflare.com",
                                   "pool.ntp.org", "time.nist.gov"],   # median of a quorum; [] = HTTP only
    "ops.clock_skew_references": ["https://www.google.com", "https://www.cloudflare.com"],  # HTTP Date fallback
    "options.cboe_cooldown_seconds": 20.0,     # after a CBOE 429, BACKGROUND chain fetches (enrich, research) skip requests this long; entry/position reads are not subject to it (they retry briefly, then the normal refusals apply)
    "technique.arm.quote_exit": True,          # intra-minute safety: exit when the live quote is decisively through the stop
    "technique.arm.quote_exit_excess_r": 0.25,  # "decisively" = beyond the stop by this x planned risk
    "technique.arm.quote_exit_polls": 2,       # consecutive ~2s polls required (one bad tick is not a breach)
    "technique.arm.quote_exit_seconds": 2.0,   # watch cadence; the quote feed itself polls ~3s
    "technique.arm.premium_stop_pct": 50.0,    # options: sell when the premium bleeds this % below what was paid (0 = off)
    "technique.arm.avoid_0dte_after": "10:30", # ET: 0DTE only in the morning window; later fires take the next expiry ("" = never)
    "technique.arm.strike_within_targets": True,  # cap the just-OTM strike at the plan's TP2
    "technique.arm.entry_fallback": "off",     # options entry blocked (spread/IV/no contract): off = skip, shares = buy the stock instead
    "technique.arm.skip_wide_spread": True,    # options: skip the entry when the contract's spread is wide (T5.4)
    "technique.arm.skip_elevated_iv": False,   # options: skip the entry when IV is elevated (T5.3, IV-crush risk)
}



# --- platform settings scoping (phase 3; spec: platform plan §8.4, decisions 2026-08-27) ----
# Canonical names for every key the shared runner (`execution/planrunner.py`) reads live
# under `execution.*`; the old `technique.arm.*` names stay as DEPRECATED ALIASES —
# `get`/`set` redirect transparently and a stored legacy value is migrated once with
# `SettingChanged` journal continuity. A technique overrides a runtime key with
# `techniques.<id>.<key>` (resolved by `PlanRunner.rt()`): techniques.<id>.<key>
# -> execution.<key>. EM-policy keys are NOT platform keys and are excluded:
# `technique.arm.midday_trading` by explicit decision (EM-only, forever), plus the
# keys only EM's hooks read (pre-open, critic effort, strike caps, Friday/0DTE sizing).
_ALIAS_EXCLUDE = {
    "technique.arm.midday_trading",       # decision 2026-08-27: EM-only, never a platform key
    "technique.arm.critic_effort",        # EM's reviewer prompt policy
    "technique.arm.preopen_at",           # EM's 09:25 judgement
    "technique.arm.preopen_replan",
    "technique.arm.strike_within_targets",  # EM's T5 expression policy
    "technique.arm.avoid_0dte_after",
    "technique.arm.friday_size_mult",     # EM's T5.2 sizing policy
}
ALIASES: dict[str, str] = {
    k: "execution." + k[len("technique.arm."):]
    for k in list(DEFAULTS)
    if k.startswith("technique.arm.") and k not in _ALIAS_EXCLUDE
}
for _legacy, _canon in ALIASES.items():
    DEFAULTS.setdefault(_canon, copy.deepcopy(DEFAULTS[_legacy]))


def _technique_override_canonical(key: str) -> str | None:
    """`techniques.<id>.<suffix>` is a valid per-technique override iff
    `execution.<suffix>` is a known runtime key; returns that canonical key."""
    parts = key.split(".", 2)
    if len(parts) == 3 and parts[0] == "techniques" and parts[1]:
        canon = "execution." + parts[2]
        if canon in DEFAULTS:
            return canon
    return None


class ReadOnlySettings:
    """A NON-MUTATING projection of stored settings + DEFAULTS with the same alias / technique-override resolution as
    `SettingsService.get` (DE-03, 2026-09-15): preview and report commands read through this and can never migrate,
    commit or journal. Built from rows already fetched inside a read-only transaction."""

    def __init__(self, rows) -> None:
        merged = copy.deepcopy(DEFAULTS)
        by_key = {row.key: row for row in rows}
        for row in rows:
            if row.key in DEFAULTS or row.key.startswith("system.") or _technique_override_canonical(row.key) is not None:
                merged[row.key] = (row.value or {}).get("v")
        for legacy, canon in ALIASES.items():                       # the resolution `load()` would apply, in memory only
            if legacy in by_key and canon not in by_key:
                merged[canon] = (by_key[legacy].value or {}).get("v")
        raw_mode = merged.get("trading.mode")
        merged["trading.mode"] = MODE_ALIASES.get(raw_mode, raw_mode)
        self._cache = merged

    def get(self, key: str, default: Any = None) -> Any:
        return self._cache.get(ALIASES.get(key, key), default)

    def all(self) -> dict[str, Any]:
        return dict(self._cache)


async def read_only_settings(session) -> "ReadOnlySettings":
    """Fetch the settings rows through `session` (the caller opens it read-only) and project them without writes."""
    rows = (await session.execute(select(Setting))).scalars().all()
    return ReadOnlySettings(rows)


class SettingsService:
    def __init__(self, session_factory: async_sessionmaker, bus: Bus, journal: Journal) -> None:
        self._sf = session_factory
        self._bus = bus
        self._journal = journal
        self._cache: dict[str, Any] = copy.deepcopy(DEFAULTS)

    async def load(self) -> None:
        async with self._sf() as session:
            rows = (await session.execute(select(Setting))).scalars().all()
        merged = copy.deepcopy(DEFAULTS)
        by_key = {row.key: row for row in rows}
        for row in rows:
            if row.key in DEFAULTS or row.key.startswith("system.") \
                    or _technique_override_canonical(row.key) is not None:
                merged[row.key] = row.value.get("v")
        # one-time migration of stored legacy runtime keys to their canonical
        # execution.* names (phase 3): the canonical row wins if both exist
        migrated: list[tuple[str, str, Any]] = []
        for legacy, canon in ALIASES.items():
            if legacy in by_key and canon not in by_key:
                v = by_key[legacy].value.get("v")
                merged[canon] = v
                migrated.append((legacy, canon, v))
        if migrated and getattr(self, "readonly", False):
            migrated = []                                   # a READ-ONLY load (the Team2 receipt) never migrates or journals
        if migrated:
            async with self._sf() as session:
                for _legacy, canon, v in migrated:
                    session.add(Setting(key=canon, value={"v": v}))
                await session.commit()
            for legacy, canon, v in migrated:
                await self._journal.append(ev.SETTING_CHANGED, {
                    "key": canon, "old": DEFAULTS.get(canon), "new": v,
                    "note": f"migrated from the deprecated name {legacy} (platform plan phase 3)"})
        # one-time migration of pre-v0.3 mode values
        raw_mode = merged.get("trading.mode")
        canon = MODE_ALIASES.get(raw_mode, raw_mode)
        if canon != raw_mode and getattr(self, "readonly", False):
            merged["trading.mode"] = canon                       # normalized in memory only: a READ-ONLY load never writes or journals
        elif canon != raw_mode:
            merged["trading.mode"] = canon
            async with self._sf() as session:
                row = await session.get(Setting, "trading.mode")
                if row is not None:
                    row.value = {"v": canon}
                    await session.commit()
            await self._journal.append(ev.SETTING_CHANGED, {
                "key": "trading.mode", "old": raw_mode, "new": canon,
                "note": "migrated to the practice|live model"})
        self._cache = merged

    def get(self, key: str, default: Any = None) -> Any:
        return self._cache.get(ALIASES.get(key, key), default)

    def all(self) -> dict[str, Any]:
        out = {k: v for k, v in self._cache.items() if not k.startswith("system.")}
        # deprecated aliases mirror their canonical value so the existing UI keeps
        # showing (and editing) the truth during the migration window
        for legacy, canon in ALIASES.items():
            if canon in out:
                out[legacy] = out[canon]
        return out

    async def set(self, key: str, value: Any, *, journal: bool = True, broadcast: bool = True) -> None:
        """`broadcast=False` keeps the change off the `system` bus topic (which every
        WS client receives) — use it for secrets."""
        alias_of = None
        if key in ALIASES:
            alias_of, key = key, ALIASES[key]      # deprecated name: write the canonical key
        if key not in DEFAULTS and not key.startswith("system.") \
                and _technique_override_canonical(key) is None:
            raise KeyError(f"unknown setting: {key}")
        if key == "techniques.tip.books" and getattr(self, "books_validator", None) is not None:
            errs = self.books_validator(value)
            if errs:
                raise KeyError("techniques.tip.books: " + "; ".join(errs))
        if key == "trading.paper_mode" and value not in ("follow", "on", "off", "scout"):
            raise KeyError("trading.paper_mode must be follow, scout, on or off")
        if key == "techniques.scout.paper_selection" and value not in ("independent", "mirror"):
            raise KeyError("Choose independent or mirror paper selection")
        if key == "techniques.scout.discovery_enabled" and type(value) is not bool:
            raise KeyError("Discovery requires a boolean")
        if key == "techniques.scout.independent_research_budget_usd_day":
            if type(value) not in (float, int) or not 0 <= value <= 10:
                raise KeyError("Independent research needs a daily budget from 0 to 10 USD")
        if key == "techniques.scout.independent_research_at":
            import datetime as dt
            try:
                clock = dt.datetime.strptime(str(value), "%H:%M")
                if clock.strftime("%H:%M") != value or value >= "09:55":
                    raise ValueError
            except ValueError:
                raise KeyError("Choose an independent research time in HH:MM before 09:55 ET") from None
        if key in ("techniques.scout.alerts_enabled", "ibkr.paper_convert_currencies",
                   "techniques.scout.independent_research_enabled") and type(value) is not bool:
            raise KeyError(f"{key} requires a boolean")
        if key == "ibkr.paper_cash_currency" and value not in ("USD", "CAD"):
            raise KeyError("The paper cash currency must be USD or CAD")
        if key == "trading.mode":
            value = MODE_ALIASES.get(value, value)
            if value not in ("practice", "live"):
                raise KeyError(f"trading.mode must be practice or live, got {value!r}")
        expected = DEFAULTS.get(key)
        if expected is None:
            ov = _technique_override_canonical(key)
            if ov is not None:
                expected = DEFAULTS.get(ov)
        if expected is not None and value is not None and not key.startswith("system."):
            # light type coercion so "3" from a form works for a numeric setting
            if isinstance(expected, bool):
                value = bool(value)
            elif isinstance(expected, float) and isinstance(value, (int, str)):
                value = float(value)
            elif isinstance(expected, int) and not isinstance(expected, bool) and isinstance(value, (float, str)):
                value = int(float(value))
        async with self._sf() as session:
            row = await session.get(Setting, key)
            if row is None:
                row = Setting(key=key, value={"v": value})
                session.add(row)
            else:
                row.value = {"v": value}
            await session.commit()
        old = self._cache.get(key)
        self._cache[key] = value
        if journal and not key.startswith("system."):
            payload = {"key": key, "old": old, "new": value}
            if alias_of:
                payload["aliasOf"] = alias_of      # journal continuity: edits via the old name stay findable
            await self._journal.append(ev.SETTING_CHANGED, payload)
        if broadcast:
            self._bus.publish(topics.SYSTEM, {"kind": "setting", "key": key, "value": value})

    async def set_many(self, values: dict[str, Any]) -> None:
        for k, v in values.items():
            await self.set(k, v)

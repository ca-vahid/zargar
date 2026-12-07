"""PlanRunner — the shared runtime that turns a session plan into managed money.

Platform plan phase 2 (2026-08-27): this is `technique/arming.py`'s PlanArmer with
the EnhancedMarket opinions taken out and replaced by hooks (`rules`, `load_plan`,
`judge_fire`, `record_fire`, `emit_proposal`, `pick_contract`, `size_multiplier`,
`preopen*`, `arm_today`). Everything risky stays here and is identical for every
technique:

    armed plan ──1m bars──▶ TriggerTracker (marketstructure; the walk-forward's object)
        ▼
    fire ──▶ judge_fire (hook) ──▶ record_fire (hook) ──▶ execution mode:
        alert     : record + journal only
        proposal  : emit_proposal (hook; user approves; RiskGate on approval)
        auto      : entry order via OrderManager.place() (RiskGate inside), then the
                    position is managed on closed bars — ladder trims, stop, flatten
                    before the close — through the reduce-only exit path

Write-ahead and journaled against the plan run: arm / pause / resume / disarm,
every skipped touch and why, every order intent and result, every fill, exit,
error and retry. State is persisted (`technique_armed`) so a restart re-arms
today's and future plans; the live-persisted record beats any replay. No new
order path exists: every order goes through `OrderManager.place()` →
`RiskGate.evaluate()`, and the kill switch is honoured before any submission.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import contextlib
import datetime as dt
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select

from .. import bus as topics
from .. import events as ev
from ..domain import now_ms, Bar, new_id  # noqa: F401
from ..marketstructure.rules import DEFAULT_MARKET_RULES, MarketRules
from ..marketstructure.sessions import (
    ET,
    PRIME_WINDOWS,
    next_session_date,
    session_bounds,
    session_date,
    session_window,
)
from ..marketstructure.tracker import TriggerTracker, score_trigger
from ..marketstructure.volume import build_profile
from ..models import TechniqueArmed
from .book import EXIT_LADDER, EXIT_REPRICE_BARS
from .entry_quality import judge_entry_quote
from ..technique.source_revisions import scenario_origin
from .exits import (
    plan_exit,
    premium_stop_breach,
    quote_stop_breach,
    reduce_only_exit_intent,
    tp1_reclaim_signal,
    stale_working_exit,
)
from .listener import SessionListener

log = logging.getLogger("zargar.execution.planrunner")

MODES = ("alert", "proposal", "auto")
TRANSIENT_ERRORS = ("timeout", "connection", "temporarily", "rate limit", "503", "502", "unavailable")


@dataclass
class ArmConfig:
    portfolio_id: str
    mode: str = "proposal"           # alert | proposal | auto
    instrument: str = "options"      # options (the book: just-OTM weekly / 0DTE, T5) | shares
    contracts: int | None = 1        # options: fixed contracts (R5 one-contract rule); None = size by risk %
    max_contracts: int = 5           # options: hard cap per entry
    single_contract_exit: str = "tp2"  # options with < 3 contracts: exit everything at this target
    risk_pct: float = 0.5            # % of equity risked per trade (R1: 0.5-1 %, 5 % hard cap)
    max_qty: float = 100.0           # shares: hard cap per entry
    qty: float | None = None         # shares: fixed size instead of risk sizing
    use_critic: bool = True
    allow_live: bool = False         # explicit acknowledgement for auto mode on a live portfolio
    flatten_minutes_before_close: int = 5
    slippage_pct: float = 0.1        # shares: entry limit = trigger price * (1 + slippage)
    max_retries: int = 2
    max_open_trades: int = 1         # how many positions this plan may hold at once (R5 spirit)
    daily_loss_limit: float = 0.0    # $ realised loss that stops the plan (flatten + disarm); 0 = off
    premium_budget: float = 0.0      # options: cap contracts so premium*100*n <= this $ (tip budgets); 0 = off
    skip_wide_spread: bool = True    # options: skip the entry if T5.4 warns the contract spread is wide
    skip_elevated_iv: bool = False   # options: skip the entry if T5.3 warns IV is elevated (IV-crush risk)
    # When the options entry is blocked (wide spread / elevated IV / no
    # contract): "off" = skip the trade (old behaviour), "shares" = express the
    # same level trade in the underlying instead (SNOW 2026-08-25 lost +1.89R
    # to a 16.5% spread skip). Changeable after arming.
    entry_fallback: str = "off"
    option_tradeable: bool | None = None     # C1: the nightly liquidity screen's verdict for this symbol at arm time

    def to_dict(self) -> dict:
        return {"portfolioId": self.portfolio_id, "mode": self.mode, "instrument": self.instrument,
                "contracts": self.contracts, "maxContracts": self.max_contracts,
                "singleContractExit": self.single_contract_exit, "riskPct": self.risk_pct,
                "maxQty": self.max_qty, "qty": self.qty, "useCritic": self.use_critic,
                "allowLive": self.allow_live, "flattenMinutesBeforeClose": self.flatten_minutes_before_close,
                "slippagePct": self.slippage_pct, "maxRetries": self.max_retries,
                "maxOpenTrades": self.max_open_trades, "dailyLossLimit": self.daily_loss_limit,
                "premiumBudget": self.premium_budget,
                "skipWideSpread": self.skip_wide_spread, "skipElevatedIv": self.skip_elevated_iv,
                "entryFallback": self.entry_fallback, "optionTradeable": self.option_tradeable}

    @classmethod
    def from_dict(cls, d: dict) -> "ArmConfig":
        return cls(portfolio_id=str(d.get("portfolioId") or d.get("portfolio_id") or ""),
                   mode=str(d.get("mode") or "proposal"),
                   instrument=str(d.get("instrument") or "options"),
                   contracts=(int(d["contracts"]) if d.get("contracts") not in (None, "", 0, "0") else
                              (None if "contracts" in d else 1)),
                   max_contracts=int(d.get("maxContracts", d.get("max_contracts", 5)) or 5),
                   single_contract_exit=str(d.get("singleContractExit", d.get("single_contract_exit", "tp2")) or "tp2"),
                   risk_pct=float(d.get("riskPct", d.get("risk_pct", 0.5)) or 0.5),
                   max_qty=float(d.get("maxQty", d.get("max_qty", 100)) or 100),
                   qty=(float(d["qty"]) if d.get("qty") else None),
                   use_critic=bool(d.get("useCritic", d.get("use_critic", True))),
                   allow_live=bool(d.get("allowLive", d.get("allow_live", False))),
                   flatten_minutes_before_close=int(d.get("flattenMinutesBeforeClose", d.get("flatten_minutes_before_close", 5)) or 5),
                   slippage_pct=float(d.get("slippagePct", d.get("slippage_pct", 0.1)) or 0.1),
                   max_retries=int(d.get("maxRetries", d.get("max_retries", 2)) or 2),
                   max_open_trades=int(d.get("maxOpenTrades", d.get("max_open_trades", 1)) or 1),
                   daily_loss_limit=float(d.get("dailyLossLimit", d.get("daily_loss_limit", 0.0)) or 0.0),
                   premium_budget=float(d.get("premiumBudget", d.get("premium_budget", 0.0)) or 0.0),
                   skip_wide_spread=bool(d.get("skipWideSpread", d.get("skip_wide_spread", True))),
                   skip_elevated_iv=bool(d.get("skipElevatedIv", d.get("skip_elevated_iv", False))),
                   entry_fallback=str(d.get("entryFallback", d.get("entry_fallback", "off")) or "off"),
                   option_tradeable=d.get("optionTradeable"))


def _book_snap_family(kind) -> str:
    """ED-04 snapshot reason family for an exit kind: target | stop | flatten | protection."""
    k = str(kind or "")
    return "target" if k.startswith("tp") else "stop" if k == "stop" else "flatten" if k in ("flatten", "disarm") else "protection"


@dataclass
class Trade:
    """One fired trigger's execution lifecycle (auto mode), or the record of
    what alert/proposal mode did."""
    trigger_id: str
    kind: str
    fired_ts: int
    window: str
    entry: float
    stop: float
    targets: list[float]
    status: str = "fired"       # fired | critic_killed | alert | proposal | submitting | working | open |
    #                             closed | cancelled | failed | skipped
    reason: str = ""
    setup_id: str | None = None
    proposal_id: str | None = None
    entry_order_id: str | None = None
    limit_price: float | None = None
    qty: float = 0.0
    filled_qty: float = 0.0
    avg_fill: float | None = None
    remaining: float = 0.0
    trims_done: int = 0
    exit_order_ids: list[str] = field(default_factory=list)
    exits: list[dict] = field(default_factory=list)     # {kind: tp1|tp2|tp3|stop|flatten|disarm, qty, orderId, price?}
    realized_pnl: float = 0.0
    last_price: float | None = None
    errors: list[str] = field(default_factory=list)
    retries: int = 0
    critic_advisory: bool = False   # the critic said no and critic_mode let the entry proceed anyway
    scratched: bool = False         # T-14: the scratch rule fired (stop moved to breakeven)
    critic_disposition: str | None = None   # FIX-05: allowed | advisory | vetoed | timeout-allowed | error-allowed | failure-budget-paused
    opened_ts: int | None = None
    closed_ts: int | None = None
    fire_bar_index: int | None = None
    critic: dict | None = None
    instrument: str = "shares"           # shares | options
    contract: dict | None = None         # options: the picked contract (OCC symbol, strike, expiry, bid/ask, ...)
    contract_attempted: bool = False     # the chain was consulted for this trade (pick before the critic, A8)
    order_symbol: str | None = None      # what was actually bought (OCC symbol for options)
    multiplier: float = 1.0              # 100 for options
    single_exit: str = "tp2"             # options with < 3 contracts: exit everything at this target
    direction: str = "long"              # long (call) | short (put) — the underlying idea's side
    # P-06 `tp1-reclaim-runner-exit-v1` (re-review 2026-09-17): the causal reclaim signal, set ONCE on the closed bar
    # whose close is back through the saved TP1 after a confirmed TP1 fill; persisted so the quote watch keeps seeking
    # the first covered contract quote across a restart. Research only - never an exit.
    reclaim_signal: dict | None = None
    # a durable-position handoff has claimed this trade's fill (ARM-GAPS B5):
    # the session exit machinery must not touch it while the adopt is in flight
    handoff_pending: bool = False
    # technique-owned annotations (Team2 2026-09-04): an X5 add rides the same contract as its base
    # trade; live_pct is the contract's fee-adjusted premium % from its own fresh bid; target_kind
    # says whether `targets[0]` is the planned level or the running high/low of day
    is_add: bool = False
    # F (2026-09-14): the venue's answer to the entry never arrived — the order may be live. The exposure stays
    # reserved (status `submitting`) until order/execution evidence reconciles it; never treated as a zero fill.
    submit_uncertain: bool = False
    quote_refresh: dict | None = None        # entry-quote-refresh-v1 diagnostic for the intent journal (2026-09-15)
    decision: dict | None = None             # deterministic-entry-v1 (2026-09-15): the app-owned live decision (slim record)
    decision_disposition: str | None = None  # allowed | refused | deferred | legacy | policy_error
    timing: dict = field(default_factory=dict)   # boundary timestamps (ms): bar, received, decided, quoteReady, admission, submit
    signal_bar: dict | None = None           # the completed bar the tracker fired on (frozen for the decision snapshot)
    # F (2026-09-14): the venue's answer to the entry never arrived — the order may be live. The exposure stays
    # reserved (status `submitting`) until order/execution evidence reconciles it; never treated as a zero fill.
    submit_uncertain: bool = False
    live_pct: float | None = None
    target_kind: str = "plan"

    @property
    def open(self) -> bool:
        return self.status in ("working", "open")

    @property
    def sec_type(self) -> str:
        """What the shared exit planner reads to pick LMT-at-bid vs MKT."""
        return "OPT" if self.instrument == "options" else "STK"

    @property
    def pending_exit_qty(self) -> float:
        """Shares/contracts already committed to a working (un-resolved) exit —
        never send another exit for these (avoids overselling)."""
        total = 0.0
        for e in self.exits:
            st = e.get("status")
            if st in ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED", "ERROR", "FILLED"):
                continue
            total += float(e.get("qty") or 0) - float(e.get("filledQty") or 0)
        return max(0.0, total)

    def to_dict(self) -> dict:
        risk = max(self.entry - self.stop, 1e-9)
        if self.instrument == "options":
            # unrealised in $ from the contract's own quote is not tracked here; show premium at risk
            unreal = 0.0
        else:
            unreal = ((self.last_price - (self.avg_fill or self.entry)) * self.remaining
                      if self.last_price is not None and self.remaining > 0 and self.avg_fill else 0.0)
        return {"triggerId": self.trigger_id, "kind": self.kind, "direction": self.direction,
                "firedTs": self.fired_ts, "window": self.window,
                "instrument": self.instrument, "contract": self.contract, "orderSymbol": self.order_symbol,
                "multiplier": self.multiplier,
                "entry": self.entry, "stop": self.stop, "targets": self.targets, "status": self.status,
                "reason": self.reason, "setupId": self.setup_id, "proposalId": self.proposal_id,
                "entryOrderId": self.entry_order_id, "limitPrice": self.limit_price, "qty": self.qty,
                "filledQty": self.filled_qty, "avgFill": self.avg_fill, "remaining": self.remaining,
                "trimsDone": self.trims_done, "exits": list(self.exits), "realizedPnl": round(self.realized_pnl, 2),
                "isAdd": bool(self.is_add), "submitUncertain": bool(self.submit_uncertain), "entryKind": getattr(self, "_entry_kind", None), "livePct": self.live_pct, "targetKind": self.target_kind,
                "unrealizedPnl": round(unreal, 2),
                "realizedR": (round(self.realized_pnl / (risk * self.filled_qty), 3)
                              if self.filled_qty and self.instrument != "options" else None),
                "premiumPaid": (round((self.avg_fill or 0) * self.filled_qty * self.multiplier, 2)
                                if self.instrument == "options" and self.filled_qty else None),
                "lastPrice": self.last_price, "errors": list(self.errors),
                "retries": self.retries, "openedTs": self.opened_ts, "closedTs": self.closed_ts,
                "critic": self.critic, "criticAdvisory": self.critic_advisory, "scratched": self.scratched,
                "criticDisposition": self.critic_disposition, "reclaimSignal": self.reclaim_signal,
                "decision": self.decision, "decisionDisposition": self.decision_disposition, "timing": dict(self.timing)}


@dataclass
class ArmedPlan:
    run_id: str
    symbol: str
    plan: dict
    plan_for: str
    config: ArmConfig
    trackers: dict[str, TriggerTracker]
    armed_at: float
    status: str = "armed"               # armed | paused | expired | disarmed
    bar_index: int = 0
    last_bar_ts: int | None = None
    trades: dict[str, Trade] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    stale: bool = False
    stale_noted: bool = False
    setup_ids: dict[str, str] = field(default_factory=dict)
    critic_kills: dict[str, int] = field(default_factory=dict)   # per-trigger veto count (re-arm cap)
    critic_failures: int = 0            # critic errors/timeouts today (fail-open budget, A8)
    fire_tasks: dict = field(default_factory=dict)   # in-flight fire -> critic -> order chains, by trigger
    gap_seed: str = ""                  # late arm: where the opening bars came from (A1)
    preopen_done: bool = False          # the 09:25 pre-open check ran for this plan today (Q5)
    refire_at: dict[str, int] = field(default_factory=dict)      # per-trigger cooldown after a veto (ms)
    # prior-session 1m bars from the run's snapshot: the fire-time FACTS need a
    # volume baseline (live engine bars are today-only -> baselineSessions=0,
    # PM 2026-08-26 fired with volume the critic could not verify either way)
    baseline_bars: list = field(default_factory=list)
    stop_reason: str = ""               # why the plan stopped firing (loss halt, etc.)
    scorecard: dict | None = None       # execution review vs the walk-forward replay (after close)
    replay_ts: int | None = None        # while seeding historical bars: stamp events with the BAR's time
    technique: str = "generic"          # registry id of the technique that armed it
    # multi-day plans (ARM-GAPS A): a plan whose horizon spans sessions STAYS
    # ARMED at the close and rolls in place — plan_for advances, trackers
    # rebuild, sessions_used counts. Single-session plans (all of EM) keep
    # horizon_sessions=1 and expire exactly as before.
    horizon_sessions: int = 1           # total sessions the plan may watch
    sessions_used: int = 0              # completed (or missed-while-down) sessions
    expires_session: str = ""           # last session date the plan may still fire ("" = plan_for)
    risk_warning: str = ""              # arm-time cap preflight (ARM-GAPS E3) — shown on the card

    def _attention_reasons(self, portfolio: dict | None = None) -> list[str]:
        """Human sentences for anything that needs a person: a failed exit with the
        position still open, an entry that half-filled then errored, stale data
        while holding. Empty list = all clear. A RESEARCH (shadow) book's entry
        that produced nothing is a missed record, not a person's problem — it
        stays in the plan log, never in the top-bar nag (2026-09-02)."""
        research = bool(portfolio and portfolio.get("kind") == "shadow")
        probs: list[str] = []
        for t in self.trades.values():
            last_exit = t.exits[-1] if t.exits else None
            if t.remaining > 0 and last_exit and last_exit.get("status") in ("ERROR", "REJECTED", "REJECTED_RISK"):
                probs.append(f"{t.trigger_id}: exit {last_exit.get('kind')} failed — {t.remaining:g} still held")
            if t.status == "failed" and t.filled_qty > 0 and t.remaining > 0:
                probs.append(f"{t.trigger_id}: entry errored after a partial fill — {t.remaining:g} held unmanaged")
            if t.status == "failed" and t.filled_qty <= 0 and not research:
                probs.append(f"{t.trigger_id}: fire produced nothing — {t.reason or 'failed'}")
        if self.stale and any(t.remaining > 0 for t in self.trades.values()):
            probs.append("bar data is stale while a position is open")
        if self.config.mode == "auto" and float(self.config.daily_loss_limit or 0) <= 0 \
                and self.status in ("armed", "paused"):
            probs.append("auto mode with NO loss halt — set dailyLossLimit (the account's equity could not be read)")
        return probs

    def to_dict(self, *, portfolio: dict | None = None, quote=None, now_ms: int | None = None) -> dict:
        now_ms = now_ms or int(time.time() * 1000)
        last = float(quote.last) if quote is not None and quote.last > 0 else None
        prime_now = session_window(now_ms)
        trig = []
        grades: list[str] = []
        for tid, tr in self.trackers.items():
            a = tr.trigger.get("assessment") or {}
            if a.get("grade"):
                grades.append(str(a["grade"]))
            d = {"id": tid, "label": tr.trigger.get("label") or None,   # None → the UI words it (kind @ price), never the raw id
                 "kind": tr.kind, "status": tr.status, "entry": tr.entry, "stop": tr.stop,
                 "targets": [t["price"] for t in tr.trigger.get("targets") or []],
                 "riskReward": tr.trigger.get("riskReward"), "firedTs": tr.fired_ts, "firedWindow": tr.fired_window,
                 "observedMidday": len(tr.observed_midday), "skipped": tr.skipped[-3:],
                 "gapUnchecked": tr.gap_unchecked, "failedBreaks": tr.failed_breaks,
                 "grade": a.get("grade"), "gradeScore": a.get("score"),
                 "conditions": tr.trigger.get("conditions"), "setupId": self.setup_ids.get(tid),
                 # the day view annotates the level before the session exists: which side
                 # the trade is on, and how well-worn the level is (touches / age)
                 "direction": getattr(tr, "direction", None) or tr.trigger.get("direction") or "long",
                 "levelTouches": (tr.trigger.get("level") or {}).get("touches"),
                 "levelAge": (tr.trigger.get("level") or {}).get("ageSessions")}
            if last:
                d["distancePct"] = round((tr.entry - last) / last * 100, 3)
                d["distance"] = round(tr.entry - last, 4)
            # "can it fire right now" — the trigger's OWN windows (a tip fires in
            # any RTH window; EM's prime clock is EM's rule — ARM-GAPS E1), or
            # the window gate being off
            trig_windows = getattr(tr.thresholds, "windows", None) or PRIME_WINDOWS
            d["windowOpenNow"] = (prime_now in trig_windows) or not tr.enforce_windows
            trig.append(d)
        open_trades = [t for t in self.trades.values() if t.open]
        return {
            "runId": self.run_id, "technique": self.technique, "symbol": self.symbol, "planFor": self.plan_for,
            "horizonSessions": self.horizon_sessions, "sessionsUsed": self.sessions_used,
            "expiresSession": self.expires_session or self.plan_for,
            "sessionDay": min(self.sessions_used + 1, max(1, self.horizon_sessions)),
            "riskWarning": self.risk_warning or None,
            "status": self.status,
            # best deterministic grade among the watched triggers — kept visible so
            # grade-vs-outcome calibration (TRADING-RULES 1.2) stays in front of us
            "grade": (min(grades) if grades else None),
            "stopReason": self.stop_reason, "scorecard": self.scorecard,
            "config": self.config.to_dict(),
            "portfolio": ({k: portfolio.get(k) for k in ("id", "name", "kind", "venue", "baseCurrency")} if portfolio else
                          {"id": self.config.portfolio_id}),
            "armedAt": dt.datetime.fromtimestamp(self.armed_at, dt.timezone.utc).isoformat(),
            "barsSeen": self.bar_index, "lastBarTs": self.last_bar_ts,
            "barAgeSeconds": (round((now_ms - self.last_bar_ts) / 1000) if self.last_bar_ts else None),
            "stale": self.stale, "sessionWindowNow": prime_now, "lastPrice": last,
            "quoteAgeSeconds": (round((now_ms - quote.ts) / 1000) if quote is not None else None),
            "triggers": trig,
            "trades": [t.to_dict() for t in self.trades.values()],
            "openPositions": len(open_trades),
            "realizedPnl": round(sum(t.realized_pnl for t in self.trades.values()), 2),
            "needsAttention": bool(self._attention_reasons(portfolio)),
            "attentionReasons": self._attention_reasons(portfolio),
            "fired": [t.to_dict() for t in self.trades.values()],   # back-compat for the rail
            "events": self.events[-200:],   # a full session of touches/skips fits in the day panel
            "summary": self._summary(prime_now, last),
        }

    def _summary(self, window_now: str, last: float | None) -> str:
        if self.status == "paused":
            return "paused — watching, not firing"
        if self.status in ("expired", "disarmed"):
            return self.status
        if self.stale:
            return "STALE DATA — not firing until bars resume"
        def _label(tid: str) -> str:
            # the plan's own label, else the PRICE names the level — run-internal
            # trigger ids look like noise on screen (user 2026-08-30)
            tr = self.trackers.get(tid)
            lbl = tr.trigger.get("label") if tr is not None else None
            return lbl or (f"the {tr.entry:.2f} level" if tr is not None else tid)

        opens = [t for t in self.trades.values() if t.open]
        if opens:
            t = opens[0]
            return f"in trade {_label(t.trigger_id)}: {t.remaining:g} left, stop {t.stop:.2f}, next target " \
                   f"{t.targets[t.trims_done]:.2f}" if t.trims_done < len(t.targets) else f"in trade {_label(t.trigger_id)}: runner {t.remaining:g}"
        waiting = [tid for tid, tr in self.trackers.items() if tr.status in ("waiting", "observed")]
        if not waiting:
            return "nothing left to watch"
        nearest = None
        if last:
            nearest = min(((abs(self.trackers[t].entry - last) / last * 100, t) for t in waiting), default=None)
        # honest label: judged against the PLAN'S OWN windows (a tip can fire
        # mid-day; EM's prime clock is EM's rule) — and with the gate off
        # a "midday" summary must not claim watching-only either
        gate_off = any(not self.trackers[t].enforce_windows for t in waiting)
        plan_windows = next((getattr(self.trackers[t].thresholds, "windows", None)
                             for t in waiting), None) or PRIME_WINDOWS
        w = ("window open — can fire" if window_now in plan_windows
             else f"{window_now}: can fire (window gate off)" if gate_off
             else f"{window_now}: watching only")
        return (f"watching {len(waiting)} trigger(s) · nearest {_label(nearest[1])} {nearest[0]:.2f}% away · {w}"
                if nearest else f"watching {len(waiting)} trigger(s) · {w}")



def _et_day_start_ms(now_ms: int) -> int:
    """Epoch ms of midnight America/New_York for the given instant."""
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    d = dt.datetime.fromtimestamp(now_ms / 1000, tz=et)
    start = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp() * 1000)



@dataclass
class FireJudgement:
    """What the technique's judge said about a fire."""
    verdict: str = "setup"            # "setup" = go; anything else = killed (trigger re-armed, capped)
    confidence: float = 1.0
    critic: dict | None = None        # {kill, summary, violations, ...} when a critic ran
    contract: dict | None = None      # the technique's analysis contract (what a proposal is built from)
    trace: list = field(default_factory=list)
    stop: bool = False                # the fire must stop here (e.g. the critic budget is exhausted)
    extra: Any = None                 # technique-private payload (EM: the TechniqueAnalysis)


class PlanRunner(SessionListener):
    """Generic session-plan runner on the shared execution listener: the live loops
    (1m bars, order updates, heartbeat, quote watch) and the order-id index come
    from `SessionListener`; the technique supplies its opinions through the hooks
    at the bottom of this class; exits are the shared reduce-only path."""

    def __init__(self, engine, *, name: str = "plan-runner") -> None:
        super().__init__(engine, name=name)
        self._armed: dict[str, ArmedPlan] = {}
        # F40 (2026-09-04): a plan disarmed with a flatten in flight stays here until every exit
        # order has settled, so the fill still reaches its Trade record and the persisted row
        # (QQQ 14:17: FILLED 18 @ 0.5599 in the book, "open, remaining 18" in the plan forever)
        self._closing: dict[str, ArmedPlan] = {}
        self._persist_seen: dict[str, tuple[str, float]] = {}   # run_id -> (fingerprint, monotonic) of the last write
        # R3 (audit 2026-09-04): the per-technique day-loss halt summed only ARMED plans — a plan that
        # disarmed on its own loss halt stopped counting. Retired plans park their net P&L here per
        # (ET day, portfolio); a technique may seed it from persisted rows at boot.
        self._retired_pnl: dict[tuple[str, str], float] = {}
        # (run_id, trigger_id[, "~prem"]) -> consecutive quote polls seen in breach
        self._quote_breaches: dict[tuple[str, str], int] = {}
        # FIX-11 policy (2026-09-14): `quote_exit_polls` counts DISTINCT quote observations - the same
        # cached print polled twice is one observation, so a stale feed cannot confirm a stop by itself
        self._quote_seen: dict[tuple[str, str], int] = {}
        # (run_id, trigger_id) -> (last retry ts, attempts) for the failed-exit watchdog
        self._exit_retries: dict[tuple[str, str], tuple[float, int]] = {}
        self._auto_done: set[tuple[str, str]] = set()
        # per-hook observability (EM team #6): "which hook, how often, how slow"
        # is a query, not a hunt — surfaced on the armed summary as `hookStats`
        self._hook_stats: dict[str, dict] = {}
        # conditional entries (ARM-PLAN P4): trailing closes per run for the
        # EMA/holds guards, and once-per-session dormant journaling
        self._guard_closes: dict[str, list[float]] = {}
        self._guard_noted: set[tuple[str, str, str]] = set()


    # ---------------------------------------------------------------- runtime settings
    _RT_MISSING = object()

    def rt(self, key: str, default=None):
        """Runtime setting with per-technique override (phase 3, spec §8.4):
        `techniques.<TECHNIQUE_ID>.<key>` beats `execution.<key>` (the platform
        default; the old `technique.arm.<key>` names are deprecated aliases the
        settings service migrates and redirects)."""
        s = self.engine.settings
        v = s.get(f"techniques.{self.TECHNIQUE_ID}.{key}", self._RT_MISSING)
        if v is not self._RT_MISSING and v is not None:
            return v
        return s.get(f"execution.{key}", default)

    # ---------------------------------------------------------------- listener hooks
    async def on_minute_bar(self, symbol, bar) -> None:
        for ap in [a for a in self._armed.values() if a.symbol == symbol and a.status in ("armed", "paused")]:
            await self._on_bar(ap, bar, journal=True)

    async def on_order(self, order: dict) -> None:
        await self.on_order_update(order)

    # ------------------------------------------------------------- quote stop watch
    def quote_watch_seconds(self) -> float:
        try:
            return max(0.05, float(self.rt("quote_exit_seconds", 2.0)))
        except (TypeError, ValueError):
            return 2.0

    def _full_exit_rung(self, ap: ArmedPlan, tr: Trade, qty: float | None) -> tuple[int | None, str]:
        """The rung the PRODUCTION policy (`exits.plan_exit`) acts on next, decided like production: a small
        position is judged on the ORIGINAL filled quantity (fewer than three option contracts exit fully at
        `single_contract_exit`), everything else follows the ladder from `trims_done`. `qty` is the original
        filled quantity when known (None at fire = the intended/unknown quantity, judged as a ladder position).
        Returns (index, label); index None when the trade has no such target."""
        single = str(ap.config.single_contract_exit or "tp2")
        original = float(qty) if qty is not None else None
        if tr.instrument == "options" and original is not None and original < 3:
            idx = {"tp1": 0, "tp2": 1, "tp3": 2}.get(single, 1)
            idx = max(idx, int(tr.trims_done or 0))
            label = f"{single}-full"
        else:
            idx = int(tr.trims_done or 0)
            label = f"tp{idx + 1}-ladder"
        if not tr.targets or idx >= len(tr.targets):
            return None, label
        return idx, label

    def _production_exit_qty(self, ap: ArmedPlan, tr: Trade, idx: int, label: str) -> float:
        """The quantity production would send at that rung: the whole remainder for a small option position or the
        last rung; otherwise round(original filled × ladder share), capped by the UNCOMMITTED remainder."""
        uncommitted = max(0.0, float(tr.remaining) - float(tr.pending_exit_qty))
        if label.endswith("-full"):
            return uncommitted                              # a small option position exits in full at its rung
        # the ladder arithmetic of `exits.plan_exit` (MF-01): share of the ORIGINAL quantity, capped by what remains;
        # the last rung takes the remainder only when the runner would be fractional - production keeps a runner
        share = EXIT_LADDER[idx] if idx < len(EXIT_LADDER) else 1.0
        qty = float(int(round(float(tr.filled_qty or 0) * share)))
        qty = min(qty, float(tr.remaining))
        if idx == len(tr.targets or []) - 1 and float(tr.remaining) - qty < 1:
            qty = float(tr.remaining)
        return max(0.0, min(qty, uncommitted))

    def _target_distance(self, ap: ArmedPlan, tr: Trade, *, stage: str, qty: float | None) -> dict:
        """Diagnostic only (target-distance-v1). Units kept apart: the plan's INTENDED underlying entry/stop
        geometry (the only underlying entry the runner has - an observed underlying fill is not captured), the
        option premium of the fill when the vehicle is an option, the NEXT trim rung and the FULL-EXIT rung of the
        production policy for the quantity. Never gates, resizes or retargets."""
        risk = abs(float(tr.entry) - float(tr.stop)) if tr.entry is not None and tr.stop is not None else 0.0
        next_idx, next_label = self._full_exit_rung(ap, tr, qty)
        small = tr.instrument == "options" and qty is not None and float(qty) < 3
        full_idx = (next_idx if small else (len(tr.targets) - 1 if tr.targets else None))
        # a ladder position is never fully out at its last target (MF-01): 30/40/15 leaves a runner that only the
        # stop or the session flatten closes - `fullExitPolicy` says so; the label is the rung, not a liquidation
        full_label = next_label if small else (f"tp{full_idx + 1}-runner" if full_idx is not None else "none")
        full_policy = ("single_contract_exit: the whole position leaves at this rung" if small else
                       "ladder: the last rung trims its share; the runner remains until the stop or the session flatten")

        def dist(i):
            if i is None or risk <= 0 or not tr.targets or i >= len(tr.targets):
                return None
            return round(abs(float(tr.targets[i]) - float(tr.entry)) / risk, 3)
        return {"version": "target-distance-v1", "stage": stage,
                "underlyingIntended": {"entry": tr.entry, "stop": tr.stop, "risk": round(risk, 6), "basis": tr.kind},
                "underlyingObservedEntry": None,                   # not captured by the runner - never inferred
                "optionPremiumFill": (tr.avg_fill if (stage == "fill" and tr.instrument == "options") else None),
                "nextRung": next_label, "nextRungIndex": next_idx, "nextRungDistanceR": dist(next_idx),
                "fullExitRung": full_label, "fullExitRungIndex": full_idx, "distanceR": dist(full_idx),
                "fullExitPolicy": full_policy,
                "vehicle": tr.instrument, "quantity": qty, "quantityKnown": qty is not None,
                "session": ap.plan_for,
                "policy": {"singleContractExit": ap.config.single_contract_exit, "ladder": list(EXIT_LADDER)},
                "planBuiltFrom": (ap.plan or {}).get("builtFromSession")}

    def _target_distance_enabled(self) -> bool:
        """target-distance-v1 is an EM diagnostic: `techniques.enhanced_market.target_distance_diagnostic` is True,
        `execution.target_distance_diagnostic` False, so other desks' aggregates carry no EM research record
        (Tips desk request, 2026-09-15). Code default True keeps a bare test rig observable."""
        return bool(self.rt("target_distance_diagnostic", True))

    def _book_snap(self, reason: str, ap: "ArmedPlan | None" = None, tr: "Trade | None" = None, kind: str | None = None) -> None:
        """ED-04: hand one book observation to the technique's observer, if it has one (base = none, so other desks run
        nothing). Synchronous, never awaited, never raises - a protective path calls this and moves on."""
        obs = self.__dict__.get("_book_observer")
        if obs is None:
            return
        try:
            obs.snap(reason, {"kind": kind, "runId": getattr(ap, "run_id", None), "symbol": getattr(ap, "symbol", None),
                              "trigger": getattr(tr, "trigger_id", None)} if (ap is not None or kind) else None)
        except Exception:                                  # noqa: BLE001 - research must never break the runner
            log.exception("book snapshot failed")

    def live_premium_basis(self, tr: Trade, *, now_ms: int | None = None) -> tuple[float | None, dict]:
        """The price the CONFIGURED premium stop measures on this contract right now, with the evidence
        that says where it came from. One implementation, so every monetary premium decision reads the
        same quote under the same validity rule (F129, 2026-09-21).

        `None` means there is no usable quote: a delayed or stale row never drives money (R4, audit
        2026-09-04 - a 15-minute-old chain print could market-sell a live position). A FRESH real-time
        quote with NO bid is 0.0, not a gap: nobody is paying anything, which is the worst bleed there is.
        F30: the basis is per technique - EM keeps the real bid, Team2 measures the mid so a one-cent
        spread on a $0.34 contract is not an eighth of the stop budget."""
        basis = str(self.rt("premium_stop_basis", "bid") or "bid")
        rec: dict = {"symbol": tr.order_symbol, "basis": basis}
        if tr.instrument != "options" or not tr.order_symbol:
            rec["usable"] = False
            rec["why"] = "not an option position"
            return None, rec
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        oq = self.engine.quotes.get(tr.order_symbol)
        max_age = int(self.rt("stale_seconds", 180))
        fresh = oq is not None and (now_ms - int(oq.ts)) <= max_age * 1000 and not getattr(oq, "delayed", False)
        if oq is None:
            rec.update({"usable": False, "why": "no quote for the contract"})
            return None, rec
        src_ts = int(getattr(oq, "source_ts", 0) or oq.ts or 0)
        rec.update({"bid": oq.bid, "ask": oq.ask, "source": str(getattr(oq, "source", "") or ""),
                    "sourceTs": src_ts, "receivedTs": int(oq.ts),
                    "ageS": round((now_ms - src_ts) / 1000.0, 2) if src_ts else None,
                    "delayed": bool(getattr(oq, "delayed", False)), "maxAgeS": max_age})
        if not fresh:
            rec.update({"usable": False,
                        "why": "the contract's quote is delayed" if getattr(oq, "delayed", False)
                               else f"the contract's quote is older than {max_age}s"})
            return None, rec
        obid = float(oq.bid) if (oq.bid and oq.bid > 0) else 0.0
        oask = float(oq.ask) if (oq.ask and oq.ask > 0) else None
        price = ((obid + oask) / 2.0) if (basis == "mid" and obid and oask) else obid
        rec.update({"usable": True, "price": price})
        return price, rec

    def _shadow_enabled(self, ap: ArmedPlan) -> bool:
        """shadow-exit-v1 is an EM Practice opt-in: the technique's own knob (default off) AND the technique's default
        (Practice) book only - other desks and other books produce no experiment records."""
        # code default True so a bare test rig observes; the SETTINGS defaults are False for every desk
        # (`execution.shadow_exit_observe`) and False for EM (`techniques.enhanced_market.shadow_exit_observe`) until
        # the reviewers activate it - production resolves the settings, never this default
        if not bool(self.rt("shadow_exit_observe", True)):
            return False
        book = str(self.rt("default_portfolio", "") or "")
        if (not book) or str(ap.config.portfolio_id) == book:    # configured desks: their default (Practice) book...
            return True
        with contextlib.suppress(Exception):                     # ...plus the books the technique explicitly names (base = none)
            return str(ap.config.portfolio_id) in {str(x) for x in (self.extra_observation_books() or [])}
        return False

    def _shadow_capture(self, ap: ArmedPlan, open_trades: list, q, now_ms: int, excess: float) -> list[dict]:
        """shadow-exit-v1 CAPTURE (pure, no I/O, no awaits): for each open trade, if THIS fresh underlying observation
        is at or beyond the next production rung, build one immutable observation record with the same-contract
        NBBO as it is NOW. Raw observation capture only: coverage needs valid provenance, timestamps, a finite
        uncrossed book and a KNOWN displayed size; unknown depth is unresolved. Stop precedence = the production
        underlying quote-stop AND premium-stop predicates on the same observation."""
        out = []
        if q is None:
            return out
        src_ts = int(getattr(q, "source_ts", 0) or q.ts or 0)
        delayed = bool(getattr(q, "delayed", False)) or str(getattr(q, "source", "") or "") == "chain"
        age_s = (now_ms - src_ts) / 1000.0 if src_ts else None
        obs = float(q.last) if q.last and q.last > 0 else (float(q.mid) if getattr(q, "mid", 0) and q.mid > 0 else None)
        if obs is None or delayed or age_s is None or age_s < 0 or age_s > 10.0:
            return out
        seen = self.__dict__.setdefault("_shadow_seen", set())
        prem_pct = float(self.rt("premium_stop_pct", 50.0) or 0)
        basis = str(self.rt("premium_stop_basis", "bid") or "bid")
        for tr in open_trades:
            idx, label = self._full_exit_rung(ap, tr, tr.filled_qty)
            if idx is None:
                continue
            rungs = [(idx, label, self._production_exit_qty(ap, tr, idx, label))]
            # P-02 candidate (small-position-exit-v1, frozen 2026-09-15): a <=2-contract option position whose first
            # PRODUCTION sale is >= 2R away also gets ONE observation at the plan's TP1 - the candidate's first sale
            # (one contract of two, the whole position of one). Order-free; same evidence rules; own key.
            if (bool(self.rt("shadow_p02_candidate", False)) and tr.instrument == "options" and tr.filled_qty
                    and float(tr.filled_qty) <= 2 and idx != 0 and tr.targets and tr.entry is not None and tr.stop is not None):
                risk = abs(float(tr.entry) - float(tr.stop))
                first_sale_r = (abs(float(tr.targets[idx]) - float(tr.entry)) / risk) if risk > 0 else None
                if first_sale_r is not None and first_sale_r >= 2.0:
                    rungs.append((0, "tp1-candidate", (1.0 if float(tr.filled_qty) >= 2 else float(tr.filled_qty))))
            for idx, label, proposed in rungs:
                self._shadow_capture_rung(ap, tr, q, now_ms, excess, obs, src_ts, age_s, seen, prem_pct, basis, idx, label, proposed, out)
            # P-06: a persisted reclaim signal keeps seeking its first COVERED contract quote on every fresh observation
            sig = getattr(tr, "reclaim_signal", None)
            if sig and tr.targets:
                self._shadow_capture_rung(ap, tr, q, now_ms, excess, obs, src_ts, age_s, seen, prem_pct, basis,
                                          0, "tp1-reclaim", float(tr.remaining), out, hit_override=True)
                for p in out:
                    if p.get("rung") == "tp1-reclaim" and "signal" not in p:
                        p["signal"] = dict(sig)
        return out

    def _shadow_capture_rung(self, ap, tr, q, now_ms, excess, obs, src_ts, age_s, seen, prem_pct, basis, idx, label, proposed, out,
                             hit_override: bool | None = None):
        """One rung of `_shadow_capture` (pure). `label` `tp1-candidate` carries the P-02 candidate's own key;
        `tp1-reclaim` (P-06, ED-02) is captured on a closed-bar signal and passes `hit_override`."""
        if True:
            target = float(tr.targets[idx])
            hit = (obs <= target) if tr.direction == "short" else (obs >= target)
            if hit_override is not None:
                hit = hit_override
            if not hit:
                return
            candidate = label in ("tp1-candidate", "tp1-reclaim")     # first-COVERED semantics: raw samples never consume eligibility
            key = (ap.run_id, tr.trigger_id, tr.entry_order_id or tr.opened_ts, "shadow-exit-v1",
                   label if candidate else idx)
            pending = self.__dict__.setdefault("_shadow_pending", set())
            if not candidate:
                if key in seen or key in pending:
                    return                                      # acknowledged, or captured and awaiting its write
                pending.add(key)
            elif key in seen or key in pending:
                return                                          # the candidate's first COVERED observation is recorded
            contract = None
            is_opt = tr.instrument == "options" and bool(tr.order_symbol)
            oq = self.engine.quotes.get(tr.order_symbol) if is_opt else q
            if oq is not None:
                # 2026-09-21: this block used to read `Quote.source` raw and fall back to the RECEIPT time when the
                # venue time was missing. For an equity that meant two silent untruths: `source` is "" by contract on
                # every equity quote, so every share observation EM ever recorded was discarded as having no
                # provenance; and `sourceTs` then carried a receipt stamp, so `ageS` measured how long ago WE saw the
                # quote, not how old the venue said it was. Both recorders now answer those two questions the same
                # way - options from `source_ts`, equities from `quote_ts`/`last_ts` - and a missing venue time stays
                # missing rather than borrowing the host clock.
                # equities: the venue fields first (`quote_ts`, then the print's `last_ts`), and `source_ts` only if a
                # producer did set it - never `oq.ts`, which is OUR receipt and tells you nothing about the venue.
                o_src = int((getattr(oq, "source_ts", 0) if is_opt
                             else (getattr(oq, "quote_ts", 0) or getattr(oq, "last_ts", 0) or getattr(oq, "source_ts", 0))) or 0)
                raw_src = str(getattr(oq, "source", "") or "")
                src, basis = raw_src, ("quote" if raw_src else None)
                if not raw_src and not is_opt and o_src > 0:
                    from ..technique.research_recorder import feed_identity
                    fid = feed_identity(self.engine)
                    if fid:
                        # a PROCESS label, not a venue: `sourceBasis` keeps that visible to every later reader
                        src, basis = fid, "engine_feed"
                contract = {"symbol": (tr.order_symbol if is_opt else ap.symbol),
                            "bid": oq.bid, "ask": oq.ask, "bidSize": getattr(oq, "bid_size", None), "askSize": getattr(oq, "ask_size", None),
                            "source": src, "sourceBasis": basis, "rawSource": (raw_src or None),
                            "sourceTs": o_src, "receivedTs": oq.ts,
                            "ageS": (round((now_ms - o_src) / 1000.0, 2) if o_src else None),
                            "delayed": bool(getattr(oq, "delayed", False)) or raw_src == "chain"}
            stop_reason = quote_stop_breach(tr, obs, excess_r=excess, direction=tr.direction)
            prem_reason = None
            if tr.instrument == "options" and contract and prem_pct > 0 and not contract["delayed"]:
                cb = float(contract.get("bid") or 0); ca = float(contract.get("ask") or 0)
                pprice = ((cb + ca) / 2.0) if (basis == "mid" and cb > 0 and ca > 0) else cb
                with contextlib.suppress(Exception):
                    prem_reason = premium_stop_breach(tr, pprice, stop_pct=prem_pct, basis=basis)
            if stop_reason or prem_reason:
                disposition = "stop_first"
            elif tr.pending_exit_qty > 1e-9:
                disposition = "pending_exit"
            else:
                disposition = "observed"
            # evidence validity (FM-03): provenance + timestamp + finite uncrossed positive book + KNOWN size
            valid = False; why = None
            if contract is None:
                why = "no contract quote"
            elif contract["delayed"]:
                why = "delayed chain row"
            elif not contract["source"] and not contract["sourceTs"]:
                why = "no source provenance and no venue timestamp"
            elif not contract["source"]:
                why = "no source provenance"
            elif not contract["sourceTs"]:
                why = "no venue timestamp"
            elif contract["ageS"] is None or contract["ageS"] < 0 or contract["ageS"] > 10.0:
                why = "contract quote stale or future-dated"
            else:
                try:
                    cb = float(contract["bid"] or 0); ca = float(contract["ask"] or 0)
                    finite = all(x == x and abs(x) != float("inf") for x in (cb, ca))
                    if not finite or cb <= 0 or ca <= 0 or ca < cb:
                        why = "book not a finite uncrossed two-sided quote"
                    else:
                        valid = True
                except (TypeError, ValueError):
                    why = "unparseable quote"
            size = contract.get("bidSize") if contract else None
            size_known = isinstance(size, (int, float)) and size == size and size > 0
            scorable = valid and size_known and disposition == "observed"
            covered = min(proposed, float(size)) if scorable else 0.0
            if valid and not size_known and why is None:
                why = "displayed size unknown"
            if disposition != "observed" and why is None:
                why = disposition
            if candidate:
                # PF-01 (2026-09-15) / P-06 re-review (2026-09-17): the frozen policies take the FIRST COVERED opportunity - an
                # unscorable sample (stale, absent, thin, pending exit, stop first) is recorded once as raw evidence under its
                # own key and leaves the candidate eligible for a later covered observation. P-06 needs the WHOLE remainder
                # covered (the candidate sells all of it), so positive coverage below `proposed` is raw too and the covered key
                # stays open for a later full-depth quote; P-02 keeps its own quantity semantics (its reducer applies k).
                partial = label == "tp1-reclaim" and covered + 1e-9 < float(proposed)
                if not scorable or partial:
                    key = key[:4] + (label + "-raw",)
                    if key in seen or key in pending:
                        return
                pending.add(key)
            out.append({"runId": ap.run_id, "symbol": ap.symbol, "trigger": tr.trigger_id, "tradeInstance": key[2],
                        "rung": label, "rungIndex": idx, "target": target, "version": "shadow-exit-v1", "disposition": disposition,
                        "underlying": {"price": obs, "source": str(getattr(q, "source", "") or ""), "sourceTs": src_ts, "receivedTs": q.ts, "ageS": round(age_s, 2)},
                        "contract": contract,
                        "quantities": {"original": tr.filled_qty, "remaining": tr.remaining, "pendingExit": tr.pending_exit_qty,
                                       "proposedExit": proposed},
                        "stopReason": stop_reason, "premiumStopReason": prem_reason, "vehicle": tr.instrument,
                        "modeled": {"scorable": scorable, "coveredQty": covered, "unresolvedQty": max(0.0, proposed - covered),
                                    "bid": (float(contract["bid"]) if scorable else None), "why": why,
                                    "conventions": {"latencyS": 2.0, "slippageTicks": 1,
                                                    "note": "metadata for the reducer - no fill is simulated here; a contemporaneous bid is a modeled liquidation opportunity, not a fill"}},
                        "capture": "raw-observation-only", "observedAt": now_ms, "_key": key})

    async def _shadow_record(self, ap: ArmedPlan, payloads: list[dict]) -> None:
        """Durable append of captured observations; a trade/rung is marked seen ONLY after its write succeeded
        (FM-04: a failed write stays retryable on the next observation, with that observation's own timing)."""
        seen = self.__dict__.setdefault("_shadow_seen", set())
        pending = self.__dict__.setdefault("_shadow_pending", set())
        for p in payloads:
            key = p.pop("_key", None)
            if key is not None and key in seen:
                pending.discard(key)
                continue                                        # a queued duplicate: the first write already succeeded
            try:
                await self.engine.journal.append(ev.TECHNIQUE_EXIT_SHADOW, {**p, "idempotencyKey": list(map(str, key)) if key else None},
                                                 aggregate_type="technique_run", aggregate_id=ap.run_id,
                                                 portfolio_id=ap.config.portfolio_id)
            except Exception:
                if key is not None:
                    pending.discard(key)                        # failed: the rung is capturable again (retryable)
                raise
            if key is not None:
                seen.add(key)
                pending.discard(key)

    def _shadow_enqueue(self, ap: ArmedPlan, payloads: list[dict]) -> None:
        """Hand captured observations to the bounded background recorder (FM-01): the quote watch never awaits
        research I/O ahead of protective decisions. A full queue drops the record VISIBLY (counted + logged)."""
        if not payloads:
            return
        q = self.__dict__.get("_shadow_queue")
        if q is None:
            q = self._shadow_queue = asyncio.Queue(maxsize=256)
        for p in payloads:
            try:
                q.put_nowait((ap, p))
            except asyncio.QueueFull:
                self._shadow_dropped = int(self.__dict__.get("_shadow_dropped", 0)) + 1
                self._log(ap, "shadow_dropped", f"{p.get('trigger')}: shadow observation dropped - recorder saturated "
                          f"({self._shadow_dropped} dropped so far)", trigger=p.get("trigger"))
        task = self.__dict__.get("_shadow_task")
        if task is None or task.done():
            self._shadow_task = asyncio.get_running_loop().create_task(self._shadow_recorder(), name="shadow-exit-recorder")

    async def _shadow_recorder(self) -> None:
        """Drains the bounded queue; each record is retried up to three times with its ORIGINAL timing, then dropped
        visibly - never re-timed, never blocking the quote watch."""
        q = self._shadow_queue
        while True:
            ap, p = await q.get()
            try:
                for attempt in range(3):
                    try:
                        await self._shadow_record(ap, [dict(p)])
                        break
                    except Exception as exc:               # noqa: BLE001 - research write; retried, then counted
                        if attempt == 2:
                            self._shadow_dropped = int(self.__dict__.get("_shadow_dropped", 0)) + 1
                            self._log(ap, "shadow_dropped", f"{p.get('trigger')}: shadow observation not recorded after 3 attempts "
                                      f"({type(exc).__name__}; {self._shadow_dropped} dropped so far)", trigger=p.get("trigger"))
                        else:
                            await asyncio.sleep(0.5)
            finally:
                q.task_done()

    async def _shadow_target_pass(self, ap: ArmedPlan, open_trades: list, q, now_ms: int, excess: float) -> None:
        """Capture + durable record, awaited (direct callers / tests). The production quote watch uses
        `_shadow_capture` + `_shadow_enqueue` instead so protection is never behind research I/O."""
        await self._shadow_record(ap, self._shadow_capture(ap, open_trades, q, now_ms, excess))

    async def on_quote_watch(self) -> None:
        """Between bar closes, exit an open trade whose *underlying* quote is
        decisively through the stop (`execution.exits.quote_stop_breach`) for
        `execution.quote_exit_polls` consecutive polls (one bad tick is not a
        breach). Safety only: this path can only sell what is already open —
        reduce-only, same `_exit` machinery, journaled with its own reason."""
        s = self.engine.settings
        if not bool(self.rt("quote_exit", True)):
            return
        try:
            excess = float(self.rt("quote_exit_excess_r", 0.25))
            need = max(1, int(self.rt("quote_exit_polls", 2)))
        except (TypeError, ValueError):
            excess, need = 0.25, 2
        max_age = int(self.rt("stale_seconds", 180))
        now_ms = int(time.time() * 1000)
        self._book_snap("periodic")                        # ED-04: cadence-limited inside the observer; no await
        for ap in list(self._armed.values()):
            if ap.status not in ("armed", "paused"):
                continue
            open_trades = [t for t in ap.trades.values() if t.status == "open" and t.remaining > 0]
            if not open_trades:
                continue
            q = self.engine.quotes.get(ap.symbol)
            last = float(q.last) if q is not None and q.last and q.last > 0 else None
            fresh = q is not None and (now_ms - q.ts) <= max_age * 1000
            prem_pct = float(self.rt("premium_stop_pct", 50.0) or 0)
            # shadow-exit-v1 (order-free, STRATEGY-PROPOSAL 2026-09-14 §2a; FM-01): a pure CAPTURE of this observation,
            # handed to a bounded background recorder - no awaited research I/O ahead of the protective checks below
            if self._shadow_enabled(ap):
                try:
                    self._shadow_enqueue(ap, self._shadow_capture(ap, open_trades, q, now_ms, excess))
                except Exception:                          # noqa: BLE001 - research must never break the watch
                    log.exception("shadow capture failed")
            for tr in open_trades:
                # 1) failed-exit watchdog: a position whose exit errored must never
                #    sit un-managed — retry at market every 30s (5 tries), alert once
                last_exit = tr.exits[-1] if tr.exits else None
                if (last_exit and last_exit.get("status") in ("ERROR", "REJECTED", "REJECTED_RISK")
                        and tr.pending_exit_qty <= 1e-9):
                    rkey = (ap.run_id, tr.trigger_id)
                    ts0, attempts = self._exit_retries.get(rkey, (0.0, 0))
                    if attempts < 5 and time.time() - ts0 >= 30.0:
                        self._exit_retries[rkey] = (time.time(), attempts + 1)
                        if attempts == 0:
                            await self._alert(ap, f"{tr.trigger_id}: exit {last_exit.get('kind')} failed "
                                              f"({last_exit.get('error') or last_exit.get('status')}) — "
                                              f"watchdog retrying at market", stage="exit_watchdog")
                        self._log(ap, "exit_retry", f"{tr.trigger_id}: watchdog retry {attempts + 1}/5",
                                  trigger=tr.trigger_id)
                        await self._exit(ap, tr, "stop", tr.remaining, journal=True, force_market=True,
                                         reason=f"watchdog retry {attempts + 1} after failed exit")
                        continue
                    if attempts >= 5 and time.time() - ts0 < 31.0:
                        await self._alert(ap, f"{tr.trigger_id}: exit still failing after 5 retries — "
                                          f"position needs manual attention (Sell now / broker app)",
                                          stage="exit_watchdog")
                        self._exit_retries[rkey] = (time.time() + 1e9, attempts)   # alert once
                        continue
                # 2) premium stop (options): the contract's own price bled too far
                if tr.instrument == "options" and prem_pct > 0 and tr.order_symbol:
                    oq = self.engine.quotes.get(tr.order_symbol)
                    # the quote-validity rule and the F30 basis live in `live_premium_basis` — this watch and
                    # every other monetary premium decision read the SAME price from the SAME rule (F129)
                    pprice, pquote = self.live_premium_basis(tr, now_ms=now_ms)
                    nkey = (ap.run_id, tr.trigger_id + "~noq")
                    if pprice is None:
                        miss = self._quote_breaches.get(nkey, 0) + 1
                        self._quote_breaches[nkey] = miss
                        if miss == 30:       # ~1 minute of consecutive misses at 2s
                            await self._alert(ap, f"{tr.trigger_id}: no live quote for the option "
                                              f"{tr.order_symbol} for ~1 min while holding — the premium stop "
                                              f"is blind; underlying stops still work", level="warning",
                                              stage="option_quote_gap")
                    else:
                        self._quote_breaches.pop(nkey, None)
                    basis = str(pquote.get("basis") or "bid")
                    preason = premium_stop_breach(tr, pprice, stop_pct=prem_pct, basis=basis,
                                                  min_ticks=int(self.rt("premium_stop_min_ticks", 0) or 0))
                    pkey = (ap.run_id, tr.trigger_id + "~prem")
                    if preason is None:
                        self._quote_breaches.pop(pkey, None)
                        self._quote_seen.pop(pkey, None)
                    # `oq is None` cannot be reached today (no quote means no basis price, so `preason`
                    # is None above) — it is kept so a future basis that tolerates a missing quote cannot
                    # walk into an AttributeError on the confirmation counter
                    elif oq is None or self._quote_seen.get(pkey, 0) >= int(getattr(oq, "source_ts", 0) or oq.ts):
                        pass         # DA-05: same or OLDER observation than the last count - not forward confirmation
                    else:
                        self._quote_seen[pkey] = int(getattr(oq, "source_ts", 0) or oq.ts)
                        pn = self._quote_breaches.get(pkey, 0) + 1
                        self._quote_breaches[pkey] = pn
                        if pn >= need:
                            self._quote_breaches.pop(pkey, None)
                            self._log(ap, "premium_stop", f"{tr.trigger_id}: {preason}", trigger=tr.trigger_id)
                            await self._alert(ap, f"{tr.trigger_id}: {preason} — selling at market",
                                              level="warning", stage="premium_stop")
                            await self._exit(ap, tr, "stop", tr.remaining, journal=True, force_market=True,
                                             reason=preason, authority=self.premium_stop_authority_record(
                                                 tr, pprice, pquote, stop_pct=prem_pct, source="live_quote_watch",
                                                 confirmed=True, why=preason))
                            continue
                # 2b) the plan TARGET on the underlying's fresh print — a technique hook (Team2 F50); exit-only,
                #     reduce-only limit at the contract's fresh bid, never an entry
                if last is not None and fresh and tr.pending_exit_qty <= 1e-9:
                    treason = None
                    with contextlib.suppress(Exception):
                        treason = self.target_breach(tr, last)
                    if treason:
                        self._log(ap, "target_hit", f"{tr.trigger_id}: {treason}", trigger=tr.trigger_id, last=last)
                        await self._exit(ap, tr, "tp3", tr.remaining, journal=True, force_market=False, reason=treason,
                                         authority={"authority": self.AUTHORITY["live_target"], "decidedBy": "live_target",
                                                    "underlyingLast": last, "why": treason})
                        continue
                # 3) underlying decisively through the stop
                key = (ap.run_id, tr.trigger_id)
                reason = quote_stop_breach(tr, last, excess_r=excess, direction=tr.direction) if (last is not None and fresh) else None
                if reason is None:
                    self._quote_breaches.pop(key, None)
                    continue
                n = self._quote_breaches.get(key, 0) + 1
                self._quote_breaches[key] = n
                if n < need:
                    continue
                self._quote_breaches.pop(key, None)
                self._log(ap, "quote_stop", f"{tr.trigger_id}: {reason} (poll {n}/{need})", trigger=tr.trigger_id)
                await self._exit(ap, tr, "stop", tr.remaining, journal=True, force_market=True,
                                 reason=f"intra-minute quote breach: {reason}",
                                 authority={"authority": self.AUTHORITY["quote_stop_watch"], "decidedBy": "quote_stop_watch",
                                            "underlyingLast": last, "polls": n, "why": reason})

    async def restore(self) -> int:
        """Re-arm persisted plans after a restart (armed/paused only). A plan for
        today OR a coming session is re-armed — arming Sunday evening for Monday
        must survive a restart; only plans whose session has passed expire."""
        today = session_date(int(time.time() * 1000))
        # the stale-bar judgement gets a fresh clock from boot: a restored plan's
        # last bar is minutes old by the time the feed resumes, and 31 plans
        # journaled "stale bars" 95 s after a 13:00 restart on 2026-09-02
        self._restored_ms = int(time.time() * 1000)
        async with self.engine.sf() as session:
            # each runner restores ONLY its own technique's rows — with two
            # runners live, an unfiltered restore would re-arm the other
            # technique's plans through the wrong hooks (found building tip)
            rows = (await session.execute(select(TechniqueArmed).where(
                TechniqueArmed.status.in_(("armed", "paused")),
                TechniqueArmed.technique == self.TECHNIQUE_ID))).scalars().all()
        n = 0
        now_ms = int(time.time() * 1000)
        # the session a boot-rolled PAST plan should target: today while today's
        # session can still trade, else the next session (a weekend/evening
        # restart must not strand a plan on a non-session date). Plans for today
        # or a future session restore unchanged.
        _td = dt.date.fromisoformat(today)
        target = today if (_td.weekday() < 5 and now_ms < session_bounds(today)[1]) \
            else next_session_date(now_ms)
        for row in rows:
            state = dict(row.state or {})
            # the COLUMN is authoritative (both are written by _persist; the
            # column is also what tests/ops hand-edit) — the state's copy only
            # backfills rows persisted before rolls existed
            plan_for = str(row.plan_for or state.get("planFor") or "")
            expires = str(state.get("expiresSession") or "") or plan_for
            if plan_for < today:
                if expires >= target:
                    # multi-day plan whose horizon is still live: BOOT-ROLL it
                    # forward (ARM-GAPS A4) — sessions missed while the app was
                    # down count against the horizon; trackers rebuild fresh
                    # (arm() seeds today's bars incl. the opening-bar fetch),
                    # only consumed rungs carry over
                    missed = _weekday_sessions_between(plan_for, target)
                    state["planFor"] = target
                    state["sessionsUsed"] = int(state.get("sessionsUsed") or 0) + missed
                    state["trackers"] = {tid: t for tid, t in (state.get("trackers") or {}).items()
                                         if t.get("status") == "fired"}
                    try:
                        await self.arm(row.run_id, ArmConfig.from_dict(row.config or {}), restored=True,
                                       paused=(row.status == "paused"), prior_state=state)
                        n += 1
                        ap = self._armed.get(row.run_id)
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ROLLED, {
                            "runId": row.run_id, "symbol": row.symbol, "from": plan_for, "to": target,
                            "bootRoll": True, "missedSessions": missed,
                            "sessionsUsed": (ap.sessions_used if ap else None),
                            "horizonSessions": (ap.horizon_sessions if ap else None)},
                            aggregate_type="technique_run", aggregate_id=row.run_id)
                    except Exception as exc:
                        log.warning("boot-roll re-arm %s failed: %s", row.run_id, exc)
                    continue
                # horizon passed while the app was down: expire SCORED — with a
                # stop reason and the journal trail, never a silent status write
                async with self.engine.sf() as session:
                    r2 = await session.get(TechniqueArmed, row.run_id)
                    if r2 is not None:
                        r2.status = "expired"
                        st2 = dict(r2.state or {})
                        st2["stopReason"] = "horizon passed while the app was down"
                        r2.state = st2
                        await session.commit()
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_DISARMED, {
                    "runId": row.run_id, "symbol": row.symbol,
                    "reason": "expired on restore — the plan's last session passed while the app was down",
                    "planFor": plan_for, "expiresSession": expires},
                    aggregate_type="technique_run", aggregate_id=row.run_id)
                with contextlib.suppress(Exception):
                    await self.on_plan_expired_offline(row)
                continue
            try:
                await self.arm(row.run_id, ArmConfig.from_dict(row.config or {}), restored=True,
                               paused=(row.status == "paused"), prior_state=row.state or {})
                n += 1
            except Exception as exc:
                log.warning("re-arm %s failed: %s", row.run_id, exc)
        return n

    # ---------------------------------------------------------------- queries
    @property
    def armer(self):
        # duck-type for the per-technique service registry (`engine.techniques`):
        # scoped routes call `svc.armer.*`, and a runner IS its own armer
        return self

    def armed(self, *, slim: bool = False) -> list[dict]:
        out = [self._snapshot(a) for a in self._armed.values()]
        if slim:
            # phones: the list without the per-plan event log / back-compat copies
            for d in out:
                d["events"] = []
                d["fired"] = []
        return out

    # what a phone's "Now" screen needs, in reading order: is anything wrong ->
    # am I in a trade -> what happened today -> what is still waiting -> P&L
    TIMELINE_KINDS = frozenset({
        "armed", "adopted", "fired", "entry_submit", "entry_working", "entry_rejected", "fire_error",
        "critic_killed", "critic_error", "position_open", "position_closed", "exit_submit", "exit_fill",
        "exit_failed", "exit_retry", "manual_exit", "loss_halt", "paused", "resumed", "disarmed",
        "skipped", "premium_stop", "quote_stop", "proposal", "contract_skipped", "kill_cap",
        "cooldown_skip", "halt_skip", "max_open_skip", "stale", "preopen_check", "entry_fallback",
        "technique_loss_halt", "skip_loss_budget", "entry_capped", "skip_loss_cap_desk", "clock_flatten",
        "entry_cancelled", "fire_cancelled", "rearmed_after_kill", "option_pick_failed",
    })

    def summary(self) -> dict:
        now_ms = int(time.time() * 1000)
        day_start = _et_day_start_ms(now_ms)
        window_now = session_window(now_ms)
        # "can anything fire now" judged against THIS technique's own windows
        # (a tip fires any RTH window; EM's prime clock is EM's — ARM-GAPS E1)
        my_windows = getattr(self.rules(), "windows", None) or PRIME_WINDOWS
        attention: list[dict] = []
        in_trade: list[dict] = []
        watching: list[dict] = []
        timeline: list[dict] = []
        stopped: list[dict] = []
        realized = 0.0
        unrealized = 0.0
        loss_limit = 0.0
        counts = {"armed": 0, "paused": 0, "inTrade": 0, "attention": 0, "watching": 0}
        for ap in self._armed.values():
            port = self.engine.positions.portfolio(ap.config.portfolio_id) or {}
            q = self.engine.quotes.get(ap.symbol)
            last = float(q.last) if q is not None and q.last and q.last > 0 else None
            base = {
                "runId": ap.run_id, "symbol": ap.symbol, "status": ap.status,
                "grade": ap.to_dict(portfolio=port, quote=q, now_ms=now_ms).get("grade"),
                "mode": ap.config.mode, "instrument": ap.config.instrument,
                "workspace": port.get("kind"), "account": port.get("name"),
                "stale": ap.stale, "lastPrice": last,
                "technique": ap.technique,
                "sessionDay": min(ap.sessions_used + 1, max(1, ap.horizon_sessions)),
                "horizonSessions": ap.horizon_sessions,
            }
            if ap.status == "armed":
                counts["armed"] += 1
            elif ap.status == "paused":
                counts["paused"] += 1
            realized += sum(t.realized_pnl for t in ap.trades.values())
            loss_limit += float(ap.config.daily_loss_limit or 0)
            reasons = ap._attention_reasons(port)
            if reasons:
                attention.append({**base, "reasons": reasons,
                                  "hasPosition": any(t.remaining > 0 for t in ap.trades.values())})
            for t in ap.trades.values():
                if not t.open:
                    continue
                unreal = self._trade_unrealized(ap, t)
                unrealized += unreal
                risk = max((t.avg_fill or t.entry) - t.stop, 1e-9) * max(t.remaining, 1e-9) * t.multiplier
                nxt = t.targets[t.trims_done] if t.trims_done < len(t.targets) else None
                in_trade.append({
                    **base, "triggerId": t.trigger_id, "kind": t.kind, "direction": t.direction,
                    "remaining": t.remaining, "filledQty": t.filled_qty, "entry": t.avg_fill or t.entry,
                    "stop": t.stop, "nextTarget": nxt, "targets": list(t.targets), "trimsDone": t.trims_done,
                    "unrealizedPnl": round(unreal, 2),
                    "unrealizedR": (round(unreal / risk, 2) if risk > 0 else None),
                    "firedTs": t.fired_ts, "window": t.window, "orderSymbol": t.order_symbol,
                    "contract": ({k: (t.contract or {}).get(k) for k in ("symbol", "strike", "expiry", "right", "bid", "ask")}
                                 if t.contract else None),
                    "multiplier": t.multiplier,
                    "tradeStatus": t.status, "realizedPnl": round(t.realized_pnl, 2),
                })
            if ap.status in ("armed", "paused"):
                waiting = [(tid, tr) for tid, tr in ap.trackers.items() if tr.status in ("waiting", "observed")]
                if waiting:
                    nearest = None
                    if last:
                        nearest = min(waiting, key=lambda x: abs(x[1].entry - last))
                    else:
                        nearest = waiting[0]
                    tid, tr = nearest
                    watching.append({
                        **base, "triggers": len(waiting),
                        # what would be bought: fixed contracts/qty, else risk-%% sizing
                        "size": {"contracts": ap.config.contracts, "riskPct": ap.config.risk_pct,
                                 "qty": ap.config.qty},
                        "nearest": {"id": tid, "label": tr.trigger.get("label") or None,
                                    "kind": tr.kind, "entry": tr.entry, "stop": tr.stop,
                                    "direction": tr.direction,
                                    "targets": [tg["price"] for tg in (tr.trigger.get("targets") or [])],
                                    "distancePct": (round((tr.entry - last) / last * 100, 3) if last else None)},
                        "window": window_now, "windowOpenNow": window_now in my_windows,
                        "summary": ap._summary(window_now, last),
                    })
            if ap.stop_reason:
                stopped.append({**base, "reason": ap.stop_reason, "at": None})
            for e in ap.events:
                if e.get("event") in self.TIMELINE_KINDS and int(e.get("ts") or 0) >= day_start:
                    timeline.append({"ts": e.get("ts"), "runId": ap.run_id, "symbol": ap.symbol,
                                     "kind": e.get("event"), "text": e.get("text") or "",
                                     "pnl": e.get("pnl") or e.get("realizedPnl")})
        timeline.sort(key=lambda x: -(x["ts"] or 0))
        counts["inTrade"] = len(in_trade)
        counts["attention"] = len(attention)
        counts["watching"] = len(watching)
        rank = {"attn": 0, "trade": 1}
        watching.sort(key=lambda w: (w["stale"], abs(w["nearest"]["distancePct"] or 999)))
        _ = rank
        used = (-(realized + unrealized) / loss_limit * 100) if loss_limit > 0 else None
        return {
            "asOf": now_ms, "window": window_now, "windowOpenNow": window_now in my_windows,
            "haltEngaged": bool(self.engine.halt.engaged),
            "bookHalts": {pid: b.get("reason") for pid, b in getattr(self.engine.halt, "books", {}).items()},
            "techniqueLossHaltPct": float(self.rt("daily_loss_halt_pct", 0.0) or 0.0),
            "workspace": str(self.engine.settings.get("trading.mode", "practice")),
            "counts": counts,
            "attention": attention, "inTrade": in_trade, "timeline": timeline[:100],
            "watching": watching, "stoppedToday": stopped,
            "hookStats": self.hook_stats(),
            "pnl": {"realized": round(realized, 2), "unrealized": round(unrealized, 2),
                    "lossLimit": round(loss_limit, 2),
                    "lossLimitUsedPct": (round(max(0.0, used), 1) if used is not None else None)},
        }

    def get(self, run_id: str) -> ArmedPlan | None:
        return self._armed.get(run_id)

    def detail(self, run_id: str) -> dict | None:
        ap = self._armed.get(run_id)
        return self._snapshot(ap) if ap else None

    def _snapshot(self, ap: ArmedPlan) -> dict:
        d = ap.to_dict(portfolio=self.engine.positions.portfolio(ap.config.portfolio_id),
                       quote=self.engine.quotes.get(ap.symbol))
        # so the card can stop claiming "critic on" for a technique with no
        # reviewer (ARM-GAPS F1) — useCritic is then inert by construction
        d["reviewerAvailable"] = bool(self.reviewer_available())
        # deterministic-entry-v1 (2026-09-15): the EFFECTIVE live decision policy, resolved from the technique's
        # authoritative setting - a stored legacy `useCritic=true` never means "critic on" under deterministic mode
        d.update(self.fire_policy_view(ap))
        return d

    # ---------------------------------------------------------------- config validation
    def validate_config(self, cfg: ArmConfig, *, explicit_portfolio: bool = True) -> dict:
        s = self.engine.settings
        if cfg.mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        if cfg.entry_fallback not in ("off", "shares"):
            raise ValueError("entryFallback must be 'off' or 'shares'")
        pid = cfg.portfolio_id or str(self.rt("default_portfolio", "")) or str(s.get("trading.default_portfolio", ""))
        portfolio = self.engine.positions.portfolio(pid) if pid else None
        sims = [p for p in self.engine.positions.portfolios() if p["kind"] == "sim"]
        # Workspace safety: a DEFAULTED account must match the trading mode — in
        # practice, an implicit arm never lands on a live/paper account (the user
        # bulk-armed 10 plans in the Practice workspace and got Webull). An
        # explicitly chosen live account is still honoured.
        if (portfolio is not None and not explicit_portfolio
                and portfolio["kind"] in ("live", "paper")
                and str(s.get("trading.mode", "practice")) != "live"):
            portfolio = sims[0] if sims else None
        if portfolio is None:
            if cfg.mode == "alert" and sims:
                portfolio = sims[0]
            else:
                raise ValueError("portfolio (account) is required — pick the account this plan trades in")
        cfg.portfolio_id = portfolio["id"]
        if cfg.mode == "auto" and portfolio["kind"] in ("live", "paper"):
            if not bool(self.rt("allow_live_auto", False)):
                raise ValueError("auto execution on a live/paper account is disabled "
                                 "(execution.allow_live_auto)")
            if not cfg.allow_live:
                raise ValueError("auto execution on a live/paper account needs the explicit acknowledgement (allowLive)")
            if str(s.get("trading.mode", "practice")) != "live":
                raise ValueError("trading.mode is 'practice' — live accounts are blocked; switch to live first")
        max_risk = float(self.rt("max_risk_pct", s.get("technique.max_risk_pct", 5.0)))
        if cfg.risk_pct <= 0 or cfg.risk_pct > max_risk:
            raise ValueError(f"riskPct must be in (0, {max_risk:g}] (R1)")
        if cfg.max_qty <= 0:
            raise ValueError("maxQty must be > 0")
        if cfg.instrument not in ("options", "shares"):
            raise ValueError("instrument must be 'options' or 'shares'")
        if cfg.instrument == "options":
            if cfg.contracts is not None and cfg.contracts < 1:
                raise ValueError("contracts must be >= 1 (or empty to size by risk %)")
            if cfg.max_contracts < 1:
                raise ValueError("maxContracts must be >= 1")
            if cfg.mode in ("auto", "proposal") and not bool(
                    self.rt("options_enabled", s.get("technique.options.enabled", True))):
                raise ValueError("options are disabled for this technique "
                                 "(options_enabled) — switch the instrument to shares")
            ok, why = self.options_capability(portfolio)
            if cfg.mode == "auto" and not ok:
                raise ValueError(f"this account cannot trade options here: {why}")
        return portfolio

    def options_capability(self, portfolio: dict) -> tuple[bool, str]:
        """Can option orders be routed for this account?"""
        kind, venue = portfolio.get("kind"), portfolio.get("venue")
        if kind in ("sim", "shadow"):
            return True, "simulated fills from the delayed chain"
        if venue == "snaptrade":
            opts = getattr(self.engine, "options", None)
            if opts is None:
                return False, "options service not attached"
            return opts.allows_options(portfolio["id"])
        if venue == "ibkr":
            ib = getattr(self.engine, "ibkr", None)
            return (bool(ib is not None and getattr(ib, "connected", False)),
                    "IBKR gateway connected" if (ib is not None and getattr(ib, "connected", False)) else "IBKR gateway not connected")
        return False, "unknown venue"

    # ---------------------------------------------------------------- arm / disarm
    async def arm(self, run_id: str, config: ArmConfig | dict | None = None, *, restored: bool = False,
                  paused: bool = False, prior_state: dict | None = None, authorize=None) -> dict:
        """`authorize` (optional, awaitable, WF-02 2026-09-14): a caller-owned check awaited immediately before
        the FIRST arm mutation, after every earlier await - a lease or source that was lost during the awaited
        preparation refuses the arm here (the callable raises), so no plan is registered or persisted."""
        if not bool(self.rt("enabled", True)):
            raise RuntimeError("execution.enabled is off (the runner is disabled)")
        if bool(self.rt("paused", False)):
            raise RuntimeError(f"technique {self.TECHNIQUE_ID!r} is paused "
                               f"(techniques.{self.TECHNIQUE_ID}.paused) — resume it before arming new plans")
        if run_id in self._armed:
            return self._snapshot(self._armed[run_id])
        run = await self.load_plan(run_id)          # hook: the technique's run record (result.plan)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        plan = (run.get("result") or {}).get("plan")
        if run.get("mode") != "plan" or not plan:
            raise ValueError("only plan runs (mode=plan) can be armed")
        origin = scenario_origin(run)
        if origin:
            # Delivery B order-free boundary (2026-09-14): a source-informed scenario candidate is a research
            # record - it never arms, from any path (API, restore, retry, auto-arm), independent of settings,
            # until an activation decision adds an explicit allow-list. Journaled, then refused.
            await self.engine.journal.append(ev.TECHNIQUE_ARM_REFUSED, {
                "runId": run_id, "symbol": str(run.get("symbol") or ""), "origin": origin,
                "reason": "order-free scenario candidate (Delivery B): no activation decision",
                "restored": bool(restored)}, aggregate_type="technique_run", aggregate_id=run_id)
            raise ValueError(f"run {run_id[:8]} is an order-free scenario candidate ({origin}) - it cannot be armed")
        s = self.engine.settings
        cfg = config if isinstance(config, ArmConfig) else ArmConfig.from_dict({
            "portfolioId": str(self.rt("default_portfolio", "")) or str(s.get("trading.default_portfolio", "")),
            "mode": str(self.rt("mode", "proposal")), "riskPct": self.rt("risk_pct", 0.5),
            "maxQty": self.rt("max_qty", 100), "useCritic": self.rt("use_critic", True),
            "flattenMinutesBeforeClose": self.rt("flatten_minutes_before_close", 5),
            "slippagePct": self.rt("slippage_pct", 0.1), "maxRetries": self.rt("max_retries", 2),
            "instrument": self.rt("instrument", "options"), "contracts": self.rt("contracts", 1),
            "maxContracts": self.rt("max_contracts", 5),
            "singleContractExit": self.rt("single_contract_exit", "tp2"),
            "maxOpenTrades": self.rt("max_open_trades", 1),
            "dailyLossLimit": self.rt("daily_loss_limit", 0.0),
            "skipWideSpread": self.rt("skip_wide_spread", True),
            "skipElevatedIv": self.rt("skip_elevated_iv", False),
            "entryFallback": self.rt("entry_fallback", "off"),
            **(config or {})})
        explicit_pid = (bool(config.portfolio_id) if isinstance(config, ArmConfig)
                        else bool((config or {}).get("portfolioId") or (config or {}).get("portfolio_id")))
        portfolio = self.validate_config(cfg, explicit_portfolio=explicit_pid)
        refusal = None if restored else self.arm_guard(run, cfg, portfolio)   # hook: a technique's book-scoped boundary (base = none); NEW arms only
        if refusal:
            await self.engine.journal.append(ev.TECHNIQUE_ARM_REFUSED, {
                "runId": run_id, "symbol": str(run.get("symbol") or ""), "origin": str(((run.get("config") or {}).get("origin")) or ""),
                "reason": str(refusal)[:300], "restored": bool(restored)}, aggregate_type="technique_run", aggregate_id=run_id)
            raise ValueError(f"run {run_id[:8]}: {refusal}")
        symbol = run["symbol"]
        # tip-scoped override first (ARM-GAPS E1); the legacy EM name stays the
        # fallback so existing EM configs keep working unchanged
        enforce = bool(self.rt("enforce_session_windows",
                               s.get("technique.enforce_session_windows", True)))
        t = self.rules()                               # hook: the technique's MarketRules
        profile = None
        baseline_bars: list = []
        with contextlib.suppress(Exception):
            baseline_bars = list(await self.load_baseline_bars(run_id, str(plan.get("triggerTf") or "1m")) or [])
            if baseline_bars:
                profile = build_profile(baseline_bars)
        ref_px = float(plan.get("referencePrice") or plan.get("lastClose") or 0) or None
        trackers = {tg["id"]: TriggerTracker(tg, t, profile, enforce, True, ref_px)
                    for tg in plan.get("triggers") or [] if tg.get("valid")}
        ap = ArmedPlan(run_id=run_id, symbol=symbol, plan=plan, plan_for=plan.get("planFor") or "",
                       config=cfg, trackers=trackers, armed_at=time.time(), technique=self.TECHNIQUE_ID,
                       status="paused" if paused else "armed", baseline_bars=baseline_bars)
        # multi-day horizon (ARM-GAPS A1): the technique says how many sessions
        # this plan may watch and the last session it may still fire in
        try:
            h, exp = await self._hook("plan_horizon", self.plan_horizon(run, plan))
            ap.horizon_sessions = max(1, int(h or 1))
            ap.expires_session = str(exp or "") or ap.plan_for
        except Exception:
            log.exception("plan_horizon hook failed — treating as single-session")
            ap.horizon_sessions, ap.expires_session = 1, ap.plan_for
        if restored and prior_state:
            # a rolled plan's CURRENT session lives in the state, not the plan
            # doc — but a roll only ever moves FORWARD (never let a stale state
            # rewind a plan below the day it was built for)
            ap.sessions_used = int(prior_state.get("sessionsUsed") or 0)
            if prior_state.get("planFor") and str(prior_state["planFor"]) > ap.plan_for:
                ap.plan_for = str(prior_state["planFor"])
            if prior_state.get("expiresSession"):
                ap.expires_session = str(prior_state["expiresSession"])
            if prior_state.get("riskWarning"):
                ap.risk_warning = str(prior_state["riskWarning"])
            with contextlib.suppress(Exception):
                self.restore_extras(ap, prior_state)         # hook: before the first resumed read (Team2 R1/R3)
        if not restored and not bool(self.rt("arm_expired_plans", False)):
            # a plan whose LAST session has already closed can never fire: refuse it
            # here instead of arming-then-expiring it (22 stale runs from a finished
            # analyst batch were armed after the close on 2026-09-01 — 44 journal
            # events and a "Live 26" page for plans that were dead on arrival). Same
            # session arithmetic as restore(); the test-pinnable clock decides "now"
            # so replay rigs can pin the day, or set execution.arm_expired_plans.
            from ..clock import now_ms as _clock_now
            _now = _clock_now()
            _today = session_date(_now)
            _target = _today if (dt.date.fromisoformat(_today).weekday() < 5
                                 and _now < session_bounds(_today)[1]) else next_session_date(_now)
            _last = ap.expires_session or ap.plan_for
            if _last and _last < _target:
                self._armed.pop(run_id, None)
                raise ValueError(f"this plan was built for {ap.plan_for} and its last session "
                                 f"({_last}) is over — build a fresh plan for {_target} and arm that")
        if authorize is not None:
            await authorize()                        # raises -> nothing registered, nothing persisted
        self._armed[run_id] = ap
        with contextlib.suppress(Exception):
            await self.engine.ensure_symbol(symbol)
        seeded = 0
        try:
            todays = [b for b in self.engine.bars.bars(symbol, "1m", limit=2000, include_forming=False)
                      if session_date(b.ts) == ap.plan_for]
            born = None
            with contextlib.suppress(Exception):
                born = self.seed_from_ts(ap)                # hook: a plan BORN intraday never replays bars from before its birth
            if born:
                todays = [b for b in todays if int(b.ts) >= int(born)]
            else:
                todays = await self._complete_opening_bars(ap, todays)
            for b in todays:
                # Events from replayed history carry the bar's time, not "now" —
                # a 13:03 restart must not relabel the 09:41 refusals.
                ap.replay_ts = b.ts
                await self._on_bar(ap, b, journal=False)
                seeded += 1
        except Exception:
            log.exception("seeding armed plan failed")
        finally:
            ap.replay_ts = None
        if restored:
            # The seed replay above re-ran today's (corrected) bars, which can
            # CONTRADICT what actually happened live — e.g. GOLD 2026-08-25:
            # live gap-voided b2 at 09:31, but the replay's clean history fired
            # it at 09:44 as a phantom "alert" trade. The live-persisted record
            # is authoritative: apply it over any replay conclusion, and drop
            # trades the replay minted that the live plan never had.
            ap.critic_kills = {str(k): int(v) for k, v in ((prior_state or {}).get("criticKills") or {}).items()}
            ap.critic_failures = int((prior_state or {}).get("criticFailures") or 0)
            ap.refire_at = {str(k): int(v) for k, v in ((prior_state or {}).get("refireAt") or {}).items()}
            prior_trackers = (prior_state or {}).get("trackers") or {}
            for ptid, pst in prior_trackers.items():
                trk = trackers.get(ptid)
                if trk is None or not pst.get("status"):
                    continue
                if trk.status != pst["status"]:
                    self._log(ap, "replay_divergence",
                              f"{ptid}: live record was '{pst['status']}' but the replay said '{trk.status}' — "
                              "keeping the live record", trigger=ptid)
                trk.status = pst["status"]
                trk.fired_ts = pst.get("firedTs")
                trk.fired_window = pst.get("firedWindow")
                # gap_unchecked is the REPLAY's own verdict (did it see the 09:30 bar?) —
                # never inherit an older restart's value, which may itself be the artifact
                trk.failed_breaks = max(trk.failed_breaks, int(pst.get("failedBreaks") or 0))
                if pst["status"] not in ("fired",):
                    trk.fill_price = None
            if prior_state is not None:
                live_tids = {t.get("triggerId") for t in (prior_state.get("trades") or [])}
                for ptid in [k for k, t in list(ap.trades.items())
                             if k not in live_tids and t.status == "alert"]:
                    ap.trades.pop(ptid, None)
                    self._log(ap, "phantom_dropped",
                              f"{ptid}: replay-minted alert trade removed (live plan never fired it)", trigger=ptid)
            with contextlib.suppress(Exception):
                await self._restore_trades(ap, state=prior_state)
        await self._persist(ap)
        try:
            await self._ensure_loss_halt(ap, cfg, restored=restored)
        except ValueError:
            self._armed.pop(run_id, None)
            ap.status = "disarmed"
            await self._persist(ap)
            raise
        await self._persist(ap)
        self._log(ap, "armed" if not restored else "restored", f"{cfg.mode} mode on {portfolio['name']} ({portfolio['kind']})",
                  seededBars=seeded)
        if restored:
            # a restart re-attaching a plan is not an arm: 2026-09-04 logged 1,597
            # "armed" events from Team2 deploy restarts and the day counts read as
            # 1,669 arms. Journal it under its own type, without the config blob.
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_RESTORED, {
                "runId": run_id, "symbol": symbol, "planFor": ap.plan_for, "triggers": list(trackers),
                "seededBars": seeded,
                "portfolio": {k: portfolio.get(k) for k in ("id", "name", "kind", "venue")}},
                aggregate_type="technique_run", aggregate_id=run_id, portfolio_id=cfg.portfolio_id)
        else:
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_ARMED, {
                "runId": run_id, "symbol": symbol, "planFor": ap.plan_for, "triggers": list(trackers),
                "seededBars": seeded, "enforceWindows": enforce, "config": cfg.to_dict(),
                "portfolio": {k: portfolio.get(k) for k in ("id", "name", "kind", "venue")}, "restored": False},
                aggregate_type="technique_run", aggregate_id=run_id, portfolio_id=cfg.portfolio_id)
        self.start()
        self._publish(ap, "armed")
        return self._snapshot(ap)

    async def _complete_opening_bars(self, ap: ArmedPlan, todays: list[Bar]) -> list[Bar]:
        """A1 — a plan armed (or restored) AFTER the open must replay the session
        from its 09:30 bar: the open-gap rules are judged on the opening bar only,
        and the in-memory aggregator knows nothing from before the process started
        (2026-08-26: a 09:50 reboot "gap-voided" 22 triggers against the 09:50
        print). Fetch the missing opening bars from history (Alpaca-first) and
        merge them in front; the live buffer wins on overlap. If history has
        nothing, the trackers run with `gap_unchecked` rather than guess."""
        from ..brokers.sim import SimQuoteFeed
        open_ms, close_ms = session_bounds(ap.plan_for)
        now_ms = int(time.time() * 1000)
        if now_ms <= open_ms + 60_000 or ap.plan_for != session_date(now_ms):
            return todays
        # "have the open" means the 09:30 bar itself is present — a buffer that
        # starts with pre-market bars and jumps to 09:50 (the process ran in
        # pre-market, rebooted, came back) does NOT have it
        if any(open_ms <= b.ts <= open_ms + 60_000 for b in todays):
            return todays
        if isinstance(self.engine.feed, SimQuoteFeed):
            return todays
        hist: list[Bar] = []
        try:
            from ..marketstructure.history import fetch_session
            tf = str(ap.plan.get("triggerTf") or "1m")
            hist = [b for b in await fetch_session(ap.symbol, tf, ap.plan_for)
                    if open_ms <= b.ts < min(now_ms, close_ms)]
        except Exception as exc:
            log.warning("opening bars for %s could not be fetched: %s", ap.symbol, exc)
        if not hist:
            ap.gap_seed = "unavailable"
            self._log(ap, "opening_bars_missing",
                      "armed after the open and history has no opening bars — the overnight gap rules "
                      "cannot be judged (triggers run with gap_unchecked)")
            return todays
        have = {b.ts: b for b in hist}
        have.update({b.ts: b for b in todays})            # the live buffer wins on overlap
        merged = [have[k] for k in sorted(have)]
        added = len(merged) - len(todays)
        ap.gap_seed = f"history:{added}"
        self._log(ap, "opening_bars_seeded",
                  f"armed after the open — {added} opening bar(s) from history replayed first so the gap "
                  f"rules see the 09:30 bar", added=added)
        return merged

    async def _ensure_loss_halt(self, ap: ArmedPlan, cfg: ArmConfig, *, restored: bool = False) -> None:
        """A2 — auto mode always carries a loss halt. Derived from equity (2 x the
        per-trade risk); when equity cannot be read, the fixed fallback is used and
        it is said LOUDLY — 36/37 plans armed for 2026-08-26 had none because a log
        line was the only witness. Fallback 0 = refuse to arm rather than arm
        unprotected (a restored plan is kept, with a critical alert)."""
        if cfg.mode != "auto" or float(cfg.daily_loss_limit or 0) > 0:
            return
        eq = 0.0
        for attempt in range(2):
            with contextlib.suppress(Exception):
                eq = float(await self.engine.positions.equity(cfg.portfolio_id))
            if eq > 0:
                break
            await asyncio.sleep(0.5)
        if eq > 0:
            cfg.daily_loss_limit = round(eq * cfg.risk_pct / 100 * 2, 2)
            self._log(ap, "loss_halt_default",
                      f"auto mode with no loss halt set — defaulted to ${cfg.daily_loss_limit:,.0f} "
                      f"(2 \u00d7 the per-trade risk of {cfg.risk_pct}% on ${eq:,.0f})")
            return
        fallback = float(self.rt("daily_loss_fallback", 100.0) or 0)
        if fallback <= 0:
            if restored:
                await self._alert(ap, "auto mode with NO loss halt: the account's equity could not be read and "
                                  "execution.daily_loss_fallback is 0 — trading unprotected; set dailyLossLimit",
                                  level="critical", stage="loss_halt")
                return
            raise ValueError("auto mode needs a loss halt: the account's equity could not be read and "
                             "execution.daily_loss_fallback is 0 — set dailyLossLimit explicitly")
        cfg.daily_loss_limit = fallback
        await self._alert(ap, f"the account's equity could not be read — loss halt set to the fixed fallback "
                          f"${fallback:,.0f} (execution.daily_loss_fallback), not 2 x the per-trade risk",
                          level="warning", stage="loss_halt")

    async def wait_fires(self, run_id: str | None = None) -> None:
        """Await in-flight fire -> critic -> order chains (tests, manual replays, disarm)."""
        aps = [self._armed[run_id]] if run_id and run_id in self._armed else list(self._armed.values())
        tasks = [t for ap in aps for t in list(ap.fire_tasks.values())]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def set_mode(self, run_id: str, mode: str | None = None, *, allow_live: bool = False,
                       entry_fallback: str | None = None, premium_budget: float | None = None,
                       risk_pct: float | None = None) -> dict:
        """Change an armed plan's execution mode, entry fallback and/or sizing (premium budget,
        risk %) in place. Runs the same gates as arming: auto on a live/paper account still needs
        allow_live_auto + trading.mode=live + the explicit acknowledgement. Sizing changes apply
        to the NEXT entry only — open trades keep their fills."""
        ap = self._armed.get(run_id)
        if ap is None:
            raise KeyError("not armed")
        mode = mode or ap.config.mode
        sizing_same = ((premium_budget is None or float(premium_budget) == ap.config.premium_budget)
                       and (risk_pct is None or float(risk_pct) == ap.config.risk_pct))
        if mode == ap.config.mode and (entry_fallback is None or entry_fallback == ap.config.entry_fallback) and sizing_same:
            return self._snapshot(ap)
        old = ap.config.mode
        old_budget, old_risk = ap.config.premium_budget, ap.config.risk_pct
        cfg = ArmConfig.from_dict({**ap.config.to_dict(), "mode": mode,
                                   "entryFallback": (entry_fallback if entry_fallback is not None
                                                     else ap.config.entry_fallback),
                                   "allowLive": allow_live or ap.config.allow_live,
                                   "premiumBudget": (float(premium_budget) if premium_budget is not None
                                                     else ap.config.premium_budget),
                                   "riskPct": float(risk_pct) if risk_pct is not None else ap.config.risk_pct})
        self.validate_config(cfg)                      # gates (mode, live-auto, options capability)
        if ((risk_pct is not None and cfg.risk_pct != old_risk) or (premium_budget is not None and cfg.premium_budget != old_budget)) and cfg.mode == "auto":
            # the plan's dollar loss halt was derived from the OLD risk % at arm time (2 x the per-trade
            # risk); a bigger size with the old limit halts the plan after one stop (QQQ 2026-09-04 14:17:
            # $341 limit under a $2,000 budget) — derive it again from equity at the new risk %
            cfg.daily_loss_limit = 0.0
        await self._ensure_loss_halt(ap, cfg)
        ap.config = cfg
        changes = []
        if cfg.mode != old:
            changes.append(f"execution mode {old} -> {cfg.mode}")
        if entry_fallback is not None:
            changes.append(f"entry fallback -> {cfg.entry_fallback}")
        if premium_budget is not None and cfg.premium_budget != old_budget:
            changes.append(f"premium budget ${old_budget:,.0f} -> ${cfg.premium_budget:,.0f}")
        if risk_pct is not None and cfg.risk_pct != old_risk:
            changes.append(f"risk {old_risk:g}% -> {cfg.risk_pct:g}% of equity"
                           + (f", loss halt re-derived: ${cfg.daily_loss_limit:,.0f}" if cfg.mode == "auto" else ""))
        self._log(ap, "mode_changed", "; ".join(changes) or f"execution mode {old} -> {cfg.mode}")
        await self._persist(ap)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_MODE_CHANGED,
                                         {"runId": run_id, "symbol": ap.symbol, "from": old, "to": cfg.mode},
                                         aggregate_type="technique_run", aggregate_id=run_id,
                                         portfolio_id=cfg.portfolio_id)
        self._publish(ap, "mode_changed")
        return self._snapshot(ap)

    async def pause(self, run_id: str) -> dict:
        ap = self._armed.get(run_id)
        if ap is None:
            raise KeyError("not armed")
        if ap.status == "armed":
            ap.status = "paused"
            self._log(ap, "paused", "no new fires; open positions keep being managed")
            await self._persist(ap)
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_PAUSED, {"runId": run_id, "symbol": ap.symbol},
                                             aggregate_type="technique_run", aggregate_id=run_id)
            self._publish(ap, "paused")
        return self._snapshot(ap)

    async def resume(self, run_id: str) -> dict:
        ap = self._armed.get(run_id)
        if ap is None:
            raise KeyError("not armed")
        if ap.status == "paused":
            ap.status = "armed"
            self._log(ap, "resumed", "firing enabled again")
            await self._persist(ap)
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_RESUMED, {"runId": run_id, "symbol": ap.symbol},
                                             aggregate_type="technique_run", aggregate_id=run_id)
            self._publish(ap, "resumed")
        return self._snapshot(ap)

    async def disarm(self, run_id: str, *, reason: str = "manual", flatten: bool = False) -> bool:
        ap = self._armed.get(run_id)
        if ap is None:
            return False
        # an in-flight fire chain must not race the disarm: mark the plan first
        # (the chain refuses to send once the plan is no longer armed), then let
        # it finish — never cancel mid-order (the write-ahead intent would dangle)
        ap.status = "disarmed"
        await self.wait_fires(run_id)
        # cancel working entries; optionally flatten open positions
        for tr in ap.trades.values():
            if tr.status == "working" and tr.entry_order_id:
                with contextlib.suppress(Exception):
                    await self.engine.orders.cancel(tr.entry_order_id)
                tr.status = "cancelled"
                tr.reason = f"disarmed ({reason})"
                self._log(ap, "entry_cancelled", f"{tr.trigger_id}: working entry cancelled on disarm")
            elif tr.status == "open" and flatten and tr.remaining > 0:
                # cancel any working exit first so the flatten and a stale limit
                # can't both fill (overselling), then sell the rest at market
                for e in tr.exits:
                    if e.get("orderId") and e.get("status") not in ("FILLED", "REJECTED", "REJECTED_RISK",
                                                                     "CANCELLED", "EXPIRED", "ERROR"):
                        with contextlib.suppress(Exception):
                            await self.engine.orders.cancel(e["orderId"])
                        e["status"] = "CANCELLED"
                await self._exit(ap, tr, "disarm", tr.remaining, journal=True, force_market=True)
        ap.status = "disarmed"
        self._armed.pop(run_id, None)
        rk = (dt.datetime.now(ET).strftime("%Y-%m-%d"), ap.config.portfolio_id)
        self._retired_pnl[rk] = self._retired_pnl.get(rk, 0.0) + self._net_realized(ap)
        if any(t.pending_exit_qty > 1e-9 for t in ap.trades.values()):
            self._closing[run_id] = ap                     # F40: keep listening for the flatten's fill
        await self._persist(ap)
        self._log(ap, "disarmed", reason)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_DISARMED, {
            "runId": run_id, "symbol": ap.symbol, "reason": reason, "flatten": flatten,
            "fired": len(ap.trades), "openLeft": sum(1 for t in ap.trades.values() if t.open),
            "statuses": {tid: tr.status for tid, tr in ap.trackers.items()}},
            aggregate_type="technique_run", aggregate_id=run_id, portfolio_id=ap.config.portfolio_id)
        self.engine.bus.publish(topics.TECHNIQUE, {"kind": "disarmed", "runId": run_id, "reason": reason,
                                                   "armed": self._snapshot(ap)})
        return True

    def _preflight_policy(self) -> dict:
        """deterministic-entry-v1: the effective live decision policy the Arm dialog shows before arming."""
        try:
            mode = str(self.fire_review_policy(None) or "legacy")
            return {"effectiveFireDecisionMode": mode, "decisionVersion": ("deterministic-entry-v1" if mode == "deterministic" else None),
                    "fireEvidenceMode": str(self.fire_evidence_mode(None) or "off")}
        except Exception:
            return {"effectiveFireDecisionMode": "legacy", "decisionVersion": None, "fireEvidenceMode": "off"}

    async def preflight(self, run_id: str, config: ArmConfig | dict | None = None) -> dict:
        """Dry-run the best trigger's entry so the Arm dialog can say — before you
        arm — whether the order would actually pass the risk gate on this account,
        and what it would buy. Costs nothing (no order is placed, no option chain
        is fetched: options are estimated from the trigger price)."""
        run = await self.load_plan(run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found")
        plan = (run.get("result") or {}).get("plan") or {}
        s = self.engine.settings
        cfg = config if isinstance(config, ArmConfig) else ArmConfig.from_dict({
            "portfolioId": str(self.rt("default_portfolio", "")) or str(s.get("trading.default_portfolio", "")),
            "mode": str(self.rt("mode", "proposal")),
            "instrument": self.rt("instrument", "options"), **(config or {})})
        # config validation (account, live gate, options capability)
        gate_ok, gate_msg = True, ""
        try:
            portfolio = self.validate_config(
                cfg, explicit_portfolio=bool((config or {}).get("portfolioId") or (config or {}).get("portfolio_id")))
        except ValueError as exc:
            return {"ok": False, "blocked": str(exc), "checks": [], "size": None, **self._preflight_policy()}
        symbol = run["symbol"]
        valids = [t for t in (plan.get("triggers") or []) if t.get("valid")]
        best = min(valids, key=lambda t: -(t.get("confidence") or 0)) if valids else None
        if best is None:
            return {"ok": True, "note": "no tradeable trigger in this plan — nothing would fire", "checks": [], "size": None, **self._preflight_policy()}
        entry = float(best["entry"]["price"])
        stop = float(best["stop"]["price"])
        equity = await self.engine.positions.equity(cfg.portfolio_id)
        from ..orders import OrderIntent
        if cfg.instrument == "shares":
            per_share = max(entry - stop, 0.01)
            qty = float(min(int(max(0, equity * cfg.risk_pct / 100 / per_share)), cfg.max_qty)) if not cfg.qty \
                else float(min(cfg.qty, cfg.max_qty))
            if qty < 1:
                return {"ok": False, "blocked": "position sizes to 0 shares at this risk % / equity", "checks": [],
                        "size": {"shares": 0}}
            intent = OrderIntent(portfolio_id=cfg.portfolio_id, symbol=symbol, sec_type="STK", side="BUY",
                                 qty=qty, order_type="LMT", limit_price=round(entry, 2), dry_run=True, source="technique", technique_id=self.TECHNIQUE_ID)
            try:
                res = await self.engine.orders.place(intent)
            except Exception as exc:
                return {"ok": False, "blocked": f"{type(exc).__name__}: {exc}", "checks": [], "size": {"shares": qty}}
            checks = (res.get("risk") or {}).get("checks") or []
            ok = res.get("status") != "REJECTED_RISK"
            return {"ok": ok, "instrument": "shares", "size": {"shares": qty, "entry": entry, "notional": round(qty * entry, 2)},
                    "checks": checks, "account": {"name": portfolio.get("name"), "kind": portfolio.get("kind")},
                    "trigger": best.get("id"), "note": ""}
        # options: estimate (the exact OCC contract is chosen at fire time)
        checks = []
        opt_ok, opt_why = self.options_capability(portfolio)
        checks.append({"name": "options_supported", "passed": opt_ok, "detail": "" if opt_ok else opt_why})
        enabled = bool(self.rt("options_enabled", s.get("technique.options.enabled", True)))
        checks.append({"name": "options_enabled", "passed": enabled,
                       "detail": "" if enabled else "options are disabled for this technique"})
        n = int(cfg.contracts or 1)
        est_premium = round(max(0.02, entry * 0.02), 2)          # rough: ~2% of spot as a weekly ATM premium
        est_notional = round(est_premium * 100 * n, 2)
        cap = float(s.get("risk.max_option_premium_notional", 1000.0))
        checks.append({"name": "premium_cap_estimate", "passed": est_notional <= cap,
                       "detail": f"≈${est_notional:,.0f} vs per-order cap ${cap:,.0f}" if est_notional > cap else ""})
        pct_cap = float(s.get("risk.max_option_premium_pct", 5.0))
        pct_ok = equity <= 0 or est_notional <= equity * pct_cap / 100
        checks.append({"name": "premium_pct_estimate", "passed": pct_ok,
                       "detail": f"≈${est_notional:,.0f} exceeds {pct_cap:.0f}% of ${equity:,.0f}" if not pct_ok else ""})
        ok = all(c["passed"] for c in checks)
        return {"ok": ok, "instrument": "options",
                "size": {"contracts": n, "estPremium": est_premium, "estNotional": est_notional},
                "checks": checks, "account": {"name": portfolio.get("name"), "kind": portfolio.get("kind")},
                "trigger": best.get("id"),
                "note": "Estimate only — the exact contract (just-OTM call, this Friday/0DTE) and its real premium are chosen when the trigger fires."}

    async def _apply_entry_fill(self, ap: ArmedPlan, tr: Trade, tid: str, o: dict) -> None:
        """Book the entry's cumulative fill from a venue report (fill, partial, or the fill a terminal report carries):
        never regresses a larger local figure, opens the position once, persists and publishes."""
        new_filled = float(o.get("filledQty") or 0)
        if new_filled <= tr.filled_qty:
            return
        tr.filled_qty = new_filled
        if o.get("avgFillPrice") is not None:
            tr.avg_fill = o.get("avgFillPrice")
        tr.remaining = tr.filled_qty - sum(float(x.get("filledQty") or 0) for x in tr.exits)
        if tr.status != "open":
            tr.status = "open"
            tr.opened_ts = int(time.time() * 1000)
            self._log(ap, "position_open", f"{tid}: filled {tr.filled_qty:g} @ {tr.avg_fill}",
                      trigger=tid, qty=tr.filled_qty, avgFill=tr.avg_fill)
            self._book_snap("fill", ap, tr, "entry")            # ED-04: the book after the entry fill (sync, never awaited)
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_POSITION_OPENED, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "orderId": o["id"],
                "qty": tr.filled_qty, "avgFill": tr.avg_fill, "stop": tr.stop, "targets": tr.targets},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
            if self._target_distance_enabled():
              with contextlib.suppress(Exception):        # diagnostic only (target-distance-v1)
                await self.engine.journal.append(ev.TECHNIQUE_TARGET_DISTANCE, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "fillBasis": tr.avg_fill,
                    **self._target_distance(ap, tr, stage="fill", qty=tr.filled_qty)},
                    aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        await self._persist(ap)
        self._publish(ap, "position_open")

    async def _resolve_uncertain(self, ap: ArmedPlan, tr: Trade, status: str, filled: float, *, source: str) -> None:
        """F: clear `submit_uncertain` on authoritative evidence only (a venue order report, or the persisted order
        row at restore) and persist the resolved state. Cumulative fill evidence is preserved by the caller's
        ordinary bookkeeping, so a cancel after a partial fill never looks like a zero fill."""
        tr.submit_uncertain = False
        self._log(ap, "entry_reconciled", f"{tr.trigger_id}: the venue answered ({status}, filled {filled:g}) — the submission "
                  f"is no longer uncertain ({source})", trigger=tr.trigger_id, status=status, filledQty=filled, source=source,
                  orderId=tr.entry_order_id)
        with contextlib.suppress(Exception):
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_ORDER_RESULT, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": tr.trigger_id, "stage": "entry_reconciled",
                "orderId": tr.entry_order_id, "status": status, "filledQty": filled, "source": source},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)

    async def _reconcile_uncertain_from_row(self, ap: ArmedPlan, tr: Trade) -> None:
        """F: after a restart an uncertain entry is judged against the persisted ORDER row (the write-ahead record the
        venue's reports update) — a terminal or filled row is authoritative and goes through the same order-update
        path as a live report; a row still in flight, or no row, keeps the uncertainty (never cleared on absence)."""
        sf = getattr(self.engine, "sf", None)
        if sf is None or not tr.entry_order_id:
            return
        try:
            from ..models import Order
            async with sf() as session:
                row = await session.get(Order, tr.entry_order_id)
        except Exception:  # noqa: BLE001 - missing evidence keeps the uncertainty
            log.debug("uncertain entry %s: order row unavailable", tr.trigger_id, exc_info=True)
            return
        if row is None:
            return
        status = str(getattr(row, "status", "") or "")
        if status not in ("FILLED", "PARTIALLY_FILLED", "REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
            return
        await self.on_order_update({"id": tr.entry_order_id, "status": status, "filledQty": float(getattr(row, "filled_qty", 0) or 0),
                                    "avgFillPrice": getattr(row, "avg_fill_price", None),
                                    "rejectReason": getattr(row, "reject_reason", None) or status})

    async def _restore_trades(self, ap: ArmedPlan, state: dict | None = None) -> None:
        """After a restart, rebuild the Trade objects and the order-id index from
        the persisted projection so an open position keeps being managed and its
        fills still find their trade (instead of being orphaned).

        `state` must be the row state captured BEFORE seeding: the seed replay
        persists as it goes, so re-reading the row here can resurrect phantom
        trades the replay itself just minted (GOLD 2026-08-25)."""
        if state is None:
            async with self.engine.sf() as session:
                row = await session.get(TechniqueArmed, ap.run_id)
            state = (row.state if row else None) or {}
        rebuilt = 0
        for td in state.get("trades") or []:
            tid = td.get("triggerId")
            if not tid:
                continue
            tr = Trade(
                trigger_id=tid, kind=td.get("kind") or "", direction=td.get("direction") or "long",
                fired_ts=int(td.get("firedTs") or 0),
                window=td.get("window") or "", entry=float(td.get("entry") or 0), stop=float(td.get("stop") or 0),
                targets=[float(x) for x in (td.get("targets") or [])], status=td.get("status") or "open",
                reason=td.get("reason") or "", setup_id=td.get("setupId"), proposal_id=td.get("proposalId"),
                is_add=bool(td.get("isAdd", False)), target_kind=str(td.get("targetKind") or "plan"),
                entry_order_id=td.get("entryOrderId"), limit_price=td.get("limitPrice"),
                qty=float(td.get("qty") or 0), filled_qty=float(td.get("filledQty") or 0),
                avg_fill=td.get("avgFill"), remaining=float(td.get("remaining") or 0),
                trims_done=int(td.get("trimsDone") or 0), exits=list(td.get("exits") or []),
                exit_order_ids=[e.get("orderId") for e in (td.get("exits") or []) if e.get("orderId")],
                realized_pnl=float(td.get("realizedPnl") or 0), instrument=td.get("instrument") or "shares",
                contract=td.get("contract"), order_symbol=td.get("orderSymbol"),
                multiplier=float(td.get("multiplier") or 1.0), opened_ts=td.get("openedTs"),
                closed_ts=td.get("closedTs"), fire_bar_index=None, reclaim_signal=td.get("reclaimSignal"),
                # FIX-05 (2026-09-14): review evidence survives a restart - the critic's opinion, whether the
                # entry went ahead against it, and the failure history (INTC/HOOD restored with false flags)
                critic=td.get("critic"), critic_advisory=bool(td.get("criticAdvisory", False)),
                errors=list(td.get("errors") or []), retries=int(td.get("retries") or 0))
            tr.single_exit = ap.config.single_contract_exit
            tr.scratched = bool(td.get("scratched", False))
            tr.critic_disposition = td.get("criticDisposition")
            tr.decision = td.get("decision")
            tr.decision_disposition = td.get("decisionDisposition")
            tr.timing = dict(td.get("timing") or {})
            tr.submit_uncertain = bool(td.get("submitUncertain", False))
            if td.get("entryKind"):
                tr._entry_kind = str(td["entryKind"])
            ap.trades[tid] = tr
            # re-index working entry/exit orders so their updates route back here
            if tr.entry_order_id and tr.status in ("working", "submitting", "open"):
                self.register_order(tr.entry_order_id, (ap.run_id, tid))
                # the contract's quote stream died with the old process: re-watch it
                # (Yahoo poll + OptionsService.track) or a working option entry can
                # never fill and an open one can never be marked (NOW 2026-09-02)
                if tr.order_symbol:
                    with contextlib.suppress(Exception):
                        asyncio.create_task(self.engine.ensure_symbol(tr.order_symbol),
                                            name=f"rewatch-{tr.order_symbol}")
            for oid in tr.exit_order_ids:
                self.register_order(oid, (ap.run_id, tid))
            if tid in ap.trackers and tr.status not in ("cancelled", "failed", "skipped"):
                ap.trackers[tid].status = "fired"     # already acted on; don't re-fire live
            if getattr(tr, "submit_uncertain", False):
                with contextlib.suppress(Exception):
                    await self._reconcile_uncertain_from_row(ap, tr)      # F: the persisted order row is the evidence
            rebuilt += 1
        if rebuilt:
            self._log(ap, "restored_trades", f"re-attached {rebuilt} trade(s) after restart", trades=rebuilt)

    def _score_execution(self, ap: ArmedPlan) -> dict | None:
        """After the close, compare what the armer actually did to what the
        deterministic walk-forward replay of the same session says *should* have
        happened — the same check the Validation tab runs, now applied to a live
        run. Answers: did we fire when the model would have? did our fill/exit
        line up? This is the record you review the plan by."""
        try:
            bars = [b for b in self.engine.bars.bars(ap.symbol, "1m", limit=2000, include_forming=False)
                    if session_date(b.ts) == ap.plan_for]
        except Exception:
            bars = []
        if not bars and ap.trackers:
            # bars fed straight to the trackers (tests / replays don't go through the aggregator)
            fed = getattr(next(iter(ap.trackers.values())), "_bars", None) or []
            bars = [b for b in fed if session_date(b.ts) == ap.plan_for]
        if not bars:
            return None
        rows = []
        theo_fires = actual_fires = matched = 0
        theo_sum_r = 0.0
        for tid, tracker in ap.trackers.items():
            theo = score_trigger(tracker, bars)
            sim = theo.get("sim") or {}
            tr = ap.trades.get(tid)
            theo_fired = theo.get("status") == "fired"
            actual_fired = bool(tr and tr.status in ("open", "closed") or (tr and tr.filled_qty > 0))
            if theo_fired:
                theo_fires += 1
                theo_sum_r += float(sim.get("rMultiple") or 0)
            if actual_fired:
                actual_fires += 1
            if theo_fired and actual_fired:
                matched += 1
            notes = []
            if theo_fired and not actual_fired:
                notes.append("model would have fired here but the live plan did not (check volume/critic/gates)")
            if actual_fired and not theo_fired:
                notes.append("the live plan fired but the deterministic replay would not have")
            entry_slip = None
            if tr and tr.avg_fill and theo.get("fillPrice") and tr.instrument != "options":
                entry_slip = round(float(tr.avg_fill) - float(theo["fillPrice"]), 4)
            rows.append({
                "trigger": tid, "kind": tracker.kind,
                "theoretical": {"status": theo.get("status"), "firedTs": theo.get("firedTs"),
                                "fill": theo.get("fillPrice"), "outcome": sim.get("outcome"),
                                "rMultiple": sim.get("rMultiple"), "mfeR": sim.get("mfeR"), "maeR": sim.get("maeR")},
                "actual": (None if tr is None else {
                    "status": tr.status, "firedTs": tr.fired_ts, "instrument": tr.instrument,
                    "avgFill": tr.avg_fill, "premiumPaid": (round((tr.avg_fill or 0) * tr.filled_qty * tr.multiplier, 2)
                                                            if tr.instrument == "options" and tr.filled_qty else None),
                    "realizedPnl": round(tr.realized_pnl, 2), "exits": [e.get("kind") for e in tr.exits],
                    "reason": tr.reason}),
                "match": theo_fired == actual_fired, "entrySlippage": entry_slip, "notes": notes,
            })
        return {
            "planFor": ap.plan_for, "symbol": ap.symbol,
            "theoreticalFires": theo_fires, "actualFires": actual_fires, "matched": matched,
            "theoreticalSumR": round(theo_sum_r, 3),
            "realizedPnl": round(sum(t.realized_pnl for t in ap.trades.values()), 2),
            "rows": rows,
        }

    def _trade_unrealized(self, ap: ArmedPlan, t: Trade) -> float:
        """One trade marked at the option's bid / the underlying's last; 0 when
        there is no quote (never guessed)."""
        if t.remaining <= 0 or not t.avg_fill:
            return 0.0
        if t.instrument == "options" and t.order_symbol:
            q = self.engine.quotes.get(t.order_symbol)
            max_age = int(self.rt("stale_seconds", 180))
            fresh = (q is not None and (int(time.time() * 1000) - int(q.ts)) <= max_age * 1000
                     and not getattr(q, "delayed", False))
            px = float(q.bid) if (fresh and q.bid and q.bid > 0) else None      # R4: no stale marks in the halts
        else:
            q = self.engine.quotes.get(ap.symbol)
            px = float(q.last) if q is not None and q.last and q.last > 0 else None
        if px is None:
            return 0.0
        return (px - float(t.avg_fill)) * t.remaining * t.multiplier

    def _unrealized(self, ap: ArmedPlan) -> float:
        """Marked at the option's bid / the underlying's last — what a sell-now
        would roughly realize. 0 when no quote is available (never guessed)."""
        return sum(self._trade_unrealized(ap, t) for t in ap.trades.values())

    def _fees_paid(self, tr: Trade) -> float:
        """F32: commissions + regulatory fees the book actually paid on this trade (options: per
        contract, entry + every exit fill). The loss halts count them — QQQ 2026-09-04 paid $99.84 on
        two round trips while the halt read the gross −$354."""
        if tr.instrument != "options" or tr.filled_qty <= 0:
            return 0.0
        s = self.engine.settings
        per = float(self.rt("fee_per_contract", 0.0) or 0.0) or (
            float(s.get("options.fee_per_contract", 0.0) or 0.0) + float(s.get("sim.reg_fee_per_contract", 0.0) or 0.0))
        exited = sum(float(x.get("filledQty") or 0.0) for x in tr.exits)
        return per * (float(tr.filled_qty) + exited)

    def _net_realized(self, ap: ArmedPlan) -> float:
        return sum(t.realized_pnl - self._fees_paid(t) for t in ap.trades.values())

    async def _maybe_technique_loss_halt(self, ap: ArmedPlan) -> bool:
        """Per-TECHNIQUE, per-book day loss (`techniques.<id>.daily_loss_halt_pct` → `execution.…`,
        0 = off): once this technique's realised loss plus its open positions marked at the bid, across
        every plan it has armed on the book, crosses the % of the book's equity, every one of those plans
        is PAUSED (no new fires; exits keep being managed) for the day. Sits between the per-plan loss
        halt and the book-wide breaker (2026-09-04, PLATFORM-RULES)."""
        pct = float(self.rt("daily_loss_halt_pct", 0.0) or 0)
        if pct <= 0 or ap.status != "armed":
            return False
        pid = ap.config.portfolio_id
        mine = [o for o in self._armed.values() if o.config.portfolio_id == pid]
        total = 0.0
        for o in mine:
            total += self._net_realized(o) + min(0.0, self._unrealized(o))
        total += self._retired_pnl.get((dt.datetime.now(ET).strftime("%Y-%m-%d"), pid), 0.0)   # R3
        if total >= 0:
            return False
        eq = 0.0
        with contextlib.suppress(Exception):
            eq = float(await self.engine.positions.equity(pid))
        if eq <= 0 or total > -(eq * pct / 100.0):
            return False
        reason = (f"{self.TECHNIQUE_ID} loss halt: {total:,.2f} on this book today crossed -{pct:g}% of "
                  f"${eq:,.0f} equity — no new entries today (techniques.{self.TECHNIQUE_ID}.daily_loss_halt_pct)")
        for o in mine:
            if o.status == "armed":
                o.stop_reason = reason
                self._log(o, "technique_loss_halt", reason)
                await self.pause(o.run_id)
        await self._alert(ap, reason, stage="loss_halt")
        with contextlib.suppress(Exception):
            await self.engine.journal.append(ev.TECHNIQUE_LOSS_HALT, {
                "technique": self.TECHNIQUE_ID, "portfolioId": pid, "lossToday": round(total, 2), "equity": round(eq, 2),
                "pct": pct, "plans": [o.run_id for o in mine]}, portfolio_id=pid)
        return True

    async def _maybe_loss_halt(self, ap: ArmedPlan) -> bool:
        """The plan's "certain loss halt": once the day's loss — realised PLUS the
        open positions marked at the bid (theta bleed counts) — crosses the dollar
        limit, flatten everything and stop the plan. Returns True if it fired."""
        if await self._maybe_technique_loss_halt(ap):
            return True
        limit = float(ap.config.daily_loss_limit or 0)
        if limit <= 0 or ap.status not in ("armed", "paused"):
            return False
        realized = self._net_realized(ap)       # F32: net of commissions
        unreal = self._unrealized(ap)
        total = realized + min(0.0, unreal)     # open gains do not license bigger losses
        if total > -limit:
            return False
        ap.stop_reason = (f"loss halt: realised {realized:.2f} + open {unreal:.2f} marked at bid "
                          f"crossed -{limit:.2f}")
        self._log(ap, "loss_halt", ap.stop_reason)
        await self._alert(ap, ap.stop_reason, stage="loss_halt")
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
            "runId": ap.run_id, "symbol": ap.symbol, "stage": "loss_halt", "error": ap.stop_reason,
            "realizedPnl": round(realized, 2), "limit": limit},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        await self.disarm(ap.run_id, reason="loss halt", flatten=True)
        return True

    async def _alert(self, ap: ArmedPlan, text: str, *, level: str = "critical", stage: str = "alert") -> None:
        """One call = every channel: the plan's live log, the append-only journal,
        a WS toast for the UI (crosses workspaces), and Telegram when configured.
        Alerting must never break trading — every channel is best-effort."""
        self._log(ap, "alert", text)
        with contextlib.suppress(Exception):
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                "runId": ap.run_id, "symbol": ap.symbol, "stage": stage, "error": text, "level": level},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        with contextlib.suppress(Exception):
            self.engine.bus.publish(topics.TECHNIQUE, {"kind": "alert", "level": level, "text": f"{ap.symbol}: {text}",
                                                       "runId": ap.run_id, "symbol": ap.symbol,
                                                       "portfolioId": ap.config.portfolio_id})
        tg = getattr(self.engine, "telegram", None)
        if tg is not None:
            with contextlib.suppress(Exception):
                from ..approvals.telegram import open_keyboard
                from ..push import public_url
                await tg.send(f"\u26a0 {ap.symbol} armed plan: {text}",
                              open_keyboard(public_url(self.engine.settings), f"/armed/{ap.run_id}"))

    async def flatten_trade(self, run_id: str, trigger_id: str | None = None) -> dict | None:
        """Recourse button: sell what a trade (or every open trade of the plan)
        still holds, at market, right now. Reduce-only — nothing else changes."""
        ap = self._armed.get(run_id)
        if ap is None:
            return None
        targets = [t for t in ap.trades.values()
                   if t.remaining > 0 and (trigger_id is None or t.trigger_id == trigger_id)]
        for tr in targets:
            self._log(ap, "manual_exit", f"{tr.trigger_id}: sell-now pressed — selling {tr.remaining:g} at market",
                      trigger=tr.trigger_id)
            await self._exit(ap, tr, "stop", tr.remaining, journal=True, force_market=True,
                             reason="manual sell-now from the Armed dashboard")
        await self._persist(ap)
        self._publish(ap, "manual_exit")
        return self._snapshot(ap)

    async def stop_all(self, *, flatten: bool = False, reason: str = "stop all") -> int:
        n = 0
        for rid in list(self._armed):
            if await self.disarm(rid, reason=reason, flatten=flatten):
                n += 1
        return n

    async def adopt_order(self, run_id: str, *, key: str, underlying: dict, order: dict,
                          instrument: str = "shares", order_symbol: str | None = None,
                          multiplier: float = 1.0) -> bool:
        """Take over a position opened elsewhere (an approved technique proposal)
        and manage its exits — stop, ladder, flatten — like an auto trade. Returns
        False if the plan is no longer armed (then the user manages it by hand)."""
        ap = self._armed.get(run_id)
        if ap is None:
            return False
        targets = [float(t.get("price") if isinstance(t, dict) else t) for t in (underlying.get("targets") or [])][:3]
        tr = Trade(trigger_id=key, kind="proposal", fired_ts=int(time.time() * 1000),
                   window=session_window(int(time.time() * 1000)), entry=float(underlying.get("entry") or 0),
                   stop=float(underlying.get("stop") or 0), targets=targets, instrument=instrument,
                   order_symbol=order_symbol or (order.get("symbol") if instrument == "options" else ap.symbol),
                   multiplier=multiplier, status="working", entry_order_id=order.get("id"),
                   qty=float(order.get("qty") or 0), limit_price=order.get("limitPrice"))
        tr.single_exit = ap.config.single_contract_exit
        ap.trades[key] = tr
        if order.get("id"):
            self.register_order(order["id"], (run_id, key))
        self._log(ap, "adopted", f"{key}: managing an approved proposal ({instrument}) order {str(order.get('id'))[:8]}",
                  trigger=key)
        if order.get("status") in ("FILLED", "PARTIALLY_FILLED"):
            await self.on_order_update(order)
        await self._persist(ap)
        self._publish(ap, "adopted")
        return True

    # ---------------------------------------------------------------- persistence / audit
    async def _persist(self, ap: ArmedPlan, *, bar_tick: bool = False) -> None:
        """Write the plan's durable state. `bar_tick` (only the ordinary end-of-bar call) may SKIP the write when
        nothing but the bar counters changed since the last write and the last write is younger than
        `persist_floor_seconds` (2026-10-05: one full JSON write per armed plan per minute was ~9% of a saturated event
        loop - 12-48 s freezes). Every other caller - fire, adopt, fills, disarm/close/roll, closing_settled - always
        writes, and a bar that changes anything else (trackers, trades and their marks, events, P&L, refire, stop
        reason, scorecard, status, config) writes on that bar, as before."""
        if ap.run_id in self._closing and not any(t.pending_exit_qty > 1e-9 for t in ap.trades.values()):
            self._closing.pop(ap.run_id, None)             # F40: the flatten settled — this is the final record
            self._log(ap, "closing_settled", "every exit of the disarmed plan has settled; record final")
        try:
            state = {"trackers": {tid: {"status": tr.status, "firedTs": tr.fired_ts, "firedWindow": tr.fired_window,
                                        "skipped": tr.skipped[-5:], "observedMidday": len(tr.observed_midday),
                                        "gapUnchecked": tr.gap_unchecked, "failedBreaks": tr.failed_breaks}
                                  for tid, tr in ap.trackers.items()},
                     "trades": [t.to_dict() for t in ap.trades.values()],
                     "events": ap.events[-200:], "barsSeen": ap.bar_index, "lastBarTs": ap.last_bar_ts,
                     "realizedPnl": round(sum(t.realized_pnl for t in ap.trades.values()), 2),
                     "criticKills": ap.critic_kills, "refireAt": ap.refire_at,
                     "criticFailures": ap.critic_failures, "gapSeed": ap.gap_seed,
                     "stopReason": ap.stop_reason, "scorecard": ap.scorecard,
                     # multi-day roll bookkeeping (ARM-GAPS A): the CURRENT
                     # session and horizon survive a restart via the state
                     "planFor": ap.plan_for, "horizonSessions": ap.horizon_sessions,
                     "sessionsUsed": ap.sessions_used, "expiresSession": ap.expires_session,
                     "riskWarning": ap.risk_warning}
            with contextlib.suppress(Exception):
                # hook (2026-09-14): a technique's own durable state rides the ORDINARY persist — Team2's
                # execution overlay (refused fires) and decision watermark; an occasional plan stamp is not a write path
                state.update(dict(self.state_extras(ap) or {}))
            fingerprint = self._persist_fingerprint(ap, state)
            if bar_tick:
                seen = self._persist_seen.get(ap.run_id)
                try:
                    floor = float(self.rt("persist_floor_seconds", 300) or 0)
                except (TypeError, ValueError):
                    floor = 300.0
                if (floor > 0 and seen is not None and seen[0] == fingerprint
                        and time.monotonic() - seen[1] < floor):
                    return
            async with self.engine.sf() as session:
                row = await session.get(TechniqueArmed, ap.run_id)
                if row is None:
                    row = TechniqueArmed(run_id=ap.run_id, symbol=ap.symbol, plan_for=ap.plan_for,
                                         portfolio_id=ap.config.portfolio_id, mode=ap.config.mode,
                                         config=ap.config.to_dict(), status=ap.status, state=state,
                                         technique=self.TECHNIQUE_ID)
                    session.add(row)
                else:
                    row.status = ap.status
                    row.config = ap.config.to_dict()
                    row.portfolio_id = ap.config.portfolio_id
                    row.mode = ap.config.mode
                    row.plan_for = ap.plan_for          # rolls advance the session (ARM-GAPS A2)
                    row.state = state
                    row.updated_at = dt.datetime.now(dt.timezone.utc)
                await session.commit()
                self._persist_seen[ap.run_id] = (fingerprint, time.monotonic())
        except Exception:
            log.exception("persisting armed plan failed")

    _PERSIST_VOLATILE = ("barsSeen", "lastBarTs")

    def _persist_fingerprint(self, ap: ArmedPlan, state: dict) -> str:
        """Everything the write would carry EXCEPT the per-bar counters (EM review 2026-10-05: compare all of it,
        not a hand-picked list)."""
        body = {k: v for k, v in state.items() if k not in self._PERSIST_VOLATILE}
        try:
            cfg = ap.config.to_dict()
        except Exception:  # noqa: BLE001 - an unserializable config just never matches
            cfg = id(ap)
        return json.dumps([body, ap.status, cfg, ap.plan_for], sort_keys=True, default=str)

    def _log(self, ap: ArmedPlan, what: str, text: str, **detail) -> dict:
        rec = {"ts": ap.replay_ts or int(time.time() * 1000), "event": what, "text": text, **detail}
        ap.events.append(rec)
        if len(ap.events) > 400:
            del ap.events[:-400]
        try:
            self.note_decision(ap, rec)          # hook: the technique's durable decision ledger (Team2 2026-09-16)
        except Exception:  # noqa: BLE001 - a ledger fault must never break the log
            log.debug("note_decision failed", exc_info=True)
        return rec

    async def audit(self, run_id: str, *, limit: int = 200) -> list[dict]:
        """Journal events for this plan run (arm/fire/orders/exits/errors), newest last."""
        from ..models import Event
        async with self.engine.sf() as session:
            rows = (await session.execute(select(Event).where(Event.aggregate_id == run_id)
                                          .order_by(Event.id.desc()).limit(limit))).scalars().all()
        out = [{"id": e.id, "ts": e.ts.isoformat() if e.ts else None, "type": e.type, "payload": e.payload}
               for e in rows]
        # orders raised by this plan carry their own aggregate; pull them in too
        oids = [oid for oid, (rid, _) in self._order_index.items() if rid == run_id]
        if oids:
            async with self.engine.sf() as session:
                orows = (await session.execute(select(Event).where(Event.aggregate_id.in_(oids))
                                               .order_by(Event.id.desc()).limit(limit))).scalars().all()
            out += [{"id": e.id, "ts": e.ts.isoformat() if e.ts else None, "type": e.type, "payload": e.payload,
                     "orderId": e.aggregate_id} for e in orows]
        out.sort(key=lambda x: x["id"])
        return out

    # ---------------------------------------------------------------- order updates
    async def on_order_update(self, o: dict) -> None:
        key = self.owner_of(o.get("id"))
        if not key:
            return
        run_id, tid = key
        ap = self._armed.get(run_id) or self._closing.get(run_id)    # F40: a closing plan still listens
        if ap is None:
            return
        tr = ap.trades.get(tid)
        if tr is None:
            return
        status = o.get("status")
        if o["id"] == tr.entry_order_id:
            if getattr(tr, "submit_uncertain", False) and status in ("FILLED", "PARTIALLY_FILLED", "REJECTED", "REJECTED_RISK",
                                                                    "CANCELLED", "EXPIRED"):
                # F (2026-09-14): the venue answered — the submission is no longer uncertain, whatever the answer.
                # A confirmed zero-fill becomes an ordinary failed/cancelled entry (the technique may exempt it);
                # a fill or partial fill is managed as usual and never exempted. A local timeout, a cancel REQUEST
                # or a missing row never reaches this branch: only a venue-sourced order report does.
                await self._resolve_uncertain(ap, tr, str(status), float(o.get("filledQty") or 0), source="order_update")
            if status in ("FILLED", "PARTIALLY_FILLED"):
                await self._apply_entry_fill(ap, tr, tid, o)
            elif status in ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
                # F (2026-09-14, terminal cumulative fill): a terminal report carries the venue's CUMULATIVE filled
                # quantity — book it FIRST, for ANY entry trade (one already opened by an earlier partial included:
                # a cancel reporting two contracts after one was booked adds the second), because the intermediate
                # fill callback may have been missed (a restart, a dropped delivery). Then classify: only an entry
                # that was still submitting/working needs a terminal verdict, and only a report with nothing filled
                # is a confirmed zero-fill.
                if float(o.get("filledQty") or 0) > tr.filled_qty:
                    await self._apply_entry_fill(ap, tr, tid, o)
                if tr.status in ("submitting", "working"):
                    if tr.filled_qty > 0:
                        tr.status = "open"           # partial then cancel: manage what we have
                    else:
                        tr.status = "cancelled" if status in ("CANCELLED", "EXPIRED") else "failed"
                        tr.reason = o.get("rejectReason") or status
                        self._log(ap, "entry_" + status.lower(), f"{tid}: entry {status} {tr.reason}", trigger=tid)
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "stage": "entry", "status": status,
                            "reason": tr.reason, "orderId": o["id"]},
                            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
                    await self._persist(ap)
                    self._publish(ap, "entry_" + status.lower())
        elif o["id"] in tr.exit_order_ids:
            x = next((e for e in tr.exits if e.get("orderId") == o["id"]), None)
            if x is None:
                return
            if status in ("FILLED", "PARTIALLY_FILLED"):
                fq = float(o.get("filledQty") or 0)
                prev = float(x.get("filledQty") or 0)
                if fq > prev:
                    x["filledQty"] = fq
                    x["price"] = o.get("avgFillPrice")
                    if tr.avg_fill and x.get("price") is not None:
                        tr.realized_pnl += (float(x["price"]) - float(tr.avg_fill)) * (fq - prev) * tr.multiplier
                    tr.remaining = max(0.0, tr.filled_qty - sum(float(e.get("filledQty") or 0) for e in tr.exits))
                    self._log(ap, "exit_fill", f"{tid}: {x['kind']} filled {fq:g} @ {x.get('price')}, {tr.remaining:g} left",
                              trigger=tid, kind=x["kind"], qty=fq, price=x.get("price"))
                    self._book_snap("fill", ap, tr, x.get("kind"))     # ED-04: after the fill was applied
                    if tr.remaining <= 1e-9 and tr.status != "closed":
                        tr.status = "closed"
                        tr.closed_ts = int(time.time() * 1000)
                        for k in [k for k in self._quote_breaches if k[0] == ap.run_id and k[1].startswith(tid)]:
                            self._quote_breaches.pop(k, None)
                        self._exit_retries.pop((ap.run_id, tid), None)
                        self._log(ap, "position_closed", f"{tid}: closed, realized {tr.realized_pnl:+.2f}",
                                  trigger=tid, realizedPnl=round(tr.realized_pnl, 2))
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_POSITION_CLOSED, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "realizedPnl": round(tr.realized_pnl, 2),
                            "exits": tr.exits, "avgFill": tr.avg_fill, "qty": tr.filled_qty},
                            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
                    await self._persist(ap)
                    self._publish(ap, "exit_fill")
            elif status in ("REJECTED", "REJECTED_RISK", "CANCELLED", "EXPIRED"):
                x["status"] = status
                x["error"] = o.get("rejectReason")
                tr.errors.append(f"exit {x['kind']} {status}: {o.get('rejectReason') or ''}")
                self._log(ap, "exit_failed", f"{tid}: exit {x['kind']} {status} {o.get('rejectReason') or ''}", trigger=tid)
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "stage": f"exit:{x['kind']}",
                    "status": status, "reason": o.get("rejectReason"), "orderId": o["id"]},
                    aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
                await self._persist(ap)
                self._publish(ap, "exit_failed")

    async def on_bar(self, run_id: str, bar: Bar) -> dict | None:
        """Feed one closed bar by hand (tests / replays)."""
        ap = self._armed.get(run_id)
        if ap is None:
            return None
        await self._on_bar(ap, bar, journal=True)
        await self.wait_fires(run_id)
        return self._snapshot(ap)

    async def _on_bar(self, ap: ArmedPlan, bar: Bar, *, journal: bool) -> None:
        if session_date(bar.ts) != ap.plan_for:
            return
        if ap.last_bar_ts is not None and bar.ts <= ap.last_bar_ts:
            return
        ap.last_bar_ts = bar.ts
        ap.stale = False
        idx = ap.bar_index
        ap.bar_index += 1
        _, close_ms = session_bounds(ap.plan_for)
        halted = bool(self.engine.trading_halted(ap.config.portfolio_id))    # global switch OR this book's halt
        # 1) manage open positions first (exits never wait on anything)
        for tr in ap.trades.values():
            if tr.status == "open" and tr.remaining > 0:
                tr.last_price = bar.close
                await self._manage(ap, tr, bar, close_ms, journal=journal)
            elif tr.status == "working" and tr.entry_order_id:
                # entry not filled within the entry window -> cancel (T4.1: do not chase).
                # A trade re-attached after a restart has no bar index; fall back to
                # wall-clock minutes since the fire (NOW 2026-09-02: an entry sat
                # `working` for 75 minutes because the index-only check went silent
                # after the 10:04 restart, blocking the plan's other trigger all day).
                window_bars = self.rules().plan_entry_window_bars
                elapsed = (idx - tr.fire_bar_index) if tr.fire_bar_index is not None \
                    else ((bar.ts - tr.fired_ts) // 60_000 if tr.fired_ts else 0)
                if elapsed > window_bars:
                    with contextlib.suppress(Exception):
                        await self.engine.orders.cancel(tr.entry_order_id)
                    tr.status = "cancelled"
                    tr.reason = "entry window elapsed without a fill (T4.1: not chased)"
                    self._log(ap, "entry_cancelled", f"{tr.trigger_id}: {tr.reason}", trigger=tr.trigger_id)
                    if journal:
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tr.trigger_id,
                            "event": "entry_window_elapsed", "reason": tr.reason},
                            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        # 1b) loss halt: if this plan's realised loss has crossed its limit, flatten
        #     what's open and stop it for the day (the user's "certain loss halt")
        if journal and await self._maybe_loss_halt(ap):
            return
        # 2) triggers — never evaluated on pre/after-market bars (R6.5: after-hours
        #    volume is misleading signal; exits above and expiry below still run)
        in_session = session_window(bar.ts) != "extended"
        open_or_working = sum(1 for t in ap.trades.values() if t.status in ("fired", "submitting", "working", "open"))
        # R6.3 experiment (technique.arm.midday_trading): fires allowed outside the
        # prime windows — LIVE ARMER ONLY. Sweeps/backtests/plans build their own
        # trackers and never read this, so the deterministic record stays R6-true
        # and the execution scorecard's live-vs-replay diff becomes the experiment's
        # own counterfactual. The in_session gate above still blocks pre/after-market.
        want_enforce = self.entry_windows_enforced()      # hook (EM: R6 windows unless the mid-day experiment is on)
        # guard bookkeeping (ARM-PLAN P4): trailing closes for EMA/holds guards,
        # live-only state (a restart just re-warms the window)
        closes = self._guard_closes.setdefault(ap.run_id, [])
        closes.append(float(bar.close))
        del closes[:-120]
        for tid, tr in (ap.trackers.items() if in_session else ()):
            if tr.enforce_windows != want_enforce:
                tr.enforce_windows = want_enforce
            if tr.status in tr.TERMINAL:
                continue
            trig_dict = next((t for t in (ap.plan.get("triggers") or [])
                              if t.get("id") == tid), {})
            guards = trig_dict.get("guards") or []
            if guards:
                from ..marketstructure.guards import evaluate_guards
                ok, reasons = evaluate_guards(
                    guards, direction=str(trig_dict.get("direction") or "long"),
                    bar=bar, closes=closes, quote_of=self.engine.quotes.get)
                if not ok:
                    # dormant: the trigger never sees this bar; journal once/session
                    key = (ap.run_id, tid, session_date(bar.ts))
                    if key not in self._guard_noted:
                        self._guard_noted.add(key)
                        self._log(ap, "guarded", f"{tid}: dormant — {'; '.join(reasons)}",
                                  trigger=tid)
                        if journal:
                            await self.engine.journal.append(
                                ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED,
                                {"runId": ap.run_id, "symbol": ap.symbol, "trigger": tid,
                                 "event": "guarded", "ts": bar.ts,
                                 "reason": "; ".join(reasons)},
                                aggregate_type="technique_run", aggregate_id=ap.run_id)
                    continue
            before = tr.status
            n_obs, n_skip = len(tr.observed_midday), len(tr.skipped)
            if trig_dict.get("kind") == "timed":
                # timed entry (ARM-PLAN P4): no level to track — the guards
                # (time_at et al.) opening IS the signal; enter at this close
                # `entry` is a read-only property over the trigger dict the
                # tracker holds — write the price there (same dict object as
                # `trig_dict`) and the property follows.
                tr.trigger.setdefault("entry", {})["price"] = float(bar.close)
                tr.fired_index, tr.fired_ts, tr.fill_price = idx, bar.ts, float(bar.close)
                st = tr.status = "fired"
            else:
                st = tr.on_bar(bar, idx)
            changed = st != before or len(tr.observed_midday) != n_obs or len(tr.skipped) != n_skip
            if changed and st != "fired":
                what = st if st != before else ("observed_midday" if len(tr.observed_midday) != n_obs else "skipped")
                reason = (tr.skipped[-1]["reason"] if what == "skipped" and tr.skipped else what)
                self._log(ap, what, f"{tid}: {reason}", trigger=tid, window=session_window(bar.ts), close=bar.close)
                if journal:
                    await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                        "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "event": what, "ts": bar.ts,
                        "window": session_window(bar.ts), "close": bar.close, "reason": reason},
                        aggregate_type="technique_run", aggregate_id=ap.run_id)
                    self._publish(ap, what)
                # a multi-day plan gapped past/through its level: loud, not silent
                # (ARM-GAPS A6) — the trigger revives at the roll for a retest
                if journal and st != before and self._multi_day(ap) \
                        and st in ("gapped_past", "gapped_through", "gap_void"):
                    await self._alert(ap, f"{tid}: {ap.symbol} opened {st.replace('_', ' ')} the "
                                      f"{tr.entry:.2f} level — not chasing; the plan stays armed and "
                                      f"watches for a retest (rolls to the next session at the close)",
                                      level="warning", stage="gap_roll")
            if st == "fired" and before != "fired":
                if ap.status == "paused":
                    tr.status = "observed"           # keep watching; a paused plan never fires
                    tr.fired_index = tr.fired_ts = tr.fired_window = tr.fill_price = None
                    self._log(ap, "paused_skip", f"{tid}: conditions met but the plan is paused", trigger=tid)
                    if journal:
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "event": "paused", "ts": bar.ts},
                            aggregate_type="technique_run", aggregate_id=ap.run_id)
                    continue
                if halted:
                    tr.status = "observed"
                    tr.fired_index = tr.fired_ts = tr.fired_window = tr.fill_price = None
                    self._log(ap, "halt_skip", f"{tid}: conditions met but trading is halted — {self.engine.trading_halted(ap.config.portfolio_id)}", trigger=tid)
                    if journal:
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "event": "halt", "ts": bar.ts},
                            aggregate_type="technique_run", aggregate_id=ap.run_id)
                    continue
                if ap.refire_at.get(tid) and bar.ts < ap.refire_at[tid]:
                    # cooling down after a critic veto: the SAME squeeze re-firing
                    # every bar burned all three critic calls in 3 minutes (PM
                    # 2026-08-26) — a later, distinct touch is the point of re-arming
                    tr.status = "observed"
                    tr.fired_index = tr.fired_ts = tr.fired_window = tr.fill_price = None
                    left = max(1, round((ap.refire_at[tid] - bar.ts) / 60_000))
                    self._log(ap, "cooldown_skip",
                              f"{tid}: conditions met but cooling down after a veto — {left}m left", trigger=tid)
                    continue
                if ap.config.mode == "auto" and open_or_working >= max(1, ap.config.max_open_trades):
                    tr.status = "observed"
                    tr.fired_index = tr.fired_ts = tr.fired_window = tr.fill_price = None
                    self._log(ap, "max_open_skip",
                              f"{tid}: fired but already holding {open_or_working} (max {ap.config.max_open_trades})", trigger=tid)
                    if journal:
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "event": "max_open_trades",
                            "open": open_or_working, "max": ap.config.max_open_trades, "ts": bar.ts},
                            aggregate_type="technique_run", aggregate_id=ap.run_id)
                    continue
                if journal:
                    self._spawn_fire(ap, tid, tr, bar, idx)      # off the bar loop (A8): exits never wait
                else:
                    await self._fire(ap, tid, tr, bar, idx, journal=False)
                if ap.trades.get(tid) and ap.trades[tid].status in ("fired", "working", "open", "submitting"):
                    open_or_working += 1
        # 3) end of session
        if bar.ts >= close_ms - 60_000:
            await self._end_session(ap, journal=journal, reason="session closed")
        elif journal:
            await self._persist(ap, bar_tick=True)


    async def _end_session(self, ap: ArmedPlan, *, journal: bool, reason: str = "session closed") -> None:
        """Session close for a plan: a multi-day plan with sessions left ROLLS in
        place (stays armed — ARM-GAPS A2); otherwise expire, write the execution
        scorecard, finish the trackers and disarm — one implementation for the
        bar-driven close AND the clock-driven close (the 15:59 bar may simply
        never arrive: on 2026-08-26 a feed outage meant the scorecards never
        wrote). Idempotent."""
        if ap.status in ("expired", "disarmed") and ap.run_id not in self._armed:
            return
        if self._should_roll(ap):
            if journal:
                await self._roll_session(ap)
            # seed replay (journal=False): leave the plan armed — the live close
            # already rolled it, or the 16:05 heartbeat clock will
            return
        ap.status = "expired"
        if journal and ap.scorecard is None:
            ap.scorecard = self._score_execution(ap)     # score BEFORE finish() (it mutates trackers)
            if ap.scorecard:
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_SCORED, {
                    "runId": ap.run_id, "symbol": ap.symbol, **ap.scorecard},
                    aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        for tr in ap.trackers.values():
            tr.finish()
        if journal:
            await self.disarm(ap.run_id, reason=reason)
            # the plan expired at the close with no roll left: the technique may
            # expire its upstream record (the tip's signal — "the level never
            # came"). Base hook is a no-op; a rolled plan never reaches here.
            with contextlib.suppress(Exception):
                await self._hook("on_plan_horizon_expired", self.on_plan_horizon_expired(ap))

    async def roll_stale(self) -> list[dict]:
        """Watchdog sweep (POST-SOAK Phase 1.2): a restart inside the close
        window can miss BOTH the bar-driven close and the 16:05 clock; boot-roll
        only helps at boot. Close/roll any plan still on a past session — each
        `_end_session` either rolls one session forward (horizon left) or
        expires + scores, exactly as the close would have. Loops because a
        weekend gap can need more than one roll to reach today."""
        today = dt.datetime.now(ET).strftime("%Y-%m-%d")
        out: list[dict] = []
        for ap in list(self._armed.values()):
            if ap.status not in ("armed", "paused") or ap.plan_for >= today:
                continue
            stale_from = ap.plan_for
            self._log(ap, "roll_watchdog",
                      f"plan still on {stale_from} — the close missed it; closing/rolling now")
            for _ in range(8):
                if ap.status not in ("armed", "paused") or ap.plan_for >= today:
                    break
                await self._end_session(ap, journal=True,
                                        reason="close missed — watchdog roll")
            rolled = ap.status in ("armed", "paused") and ap.plan_for >= today
            out.append({"runId": ap.run_id, "symbol": ap.symbol, "technique": self.TECHNIQUE_ID,
                        "from": stale_from, "rolled": rolled,
                        "planFor": ap.plan_for, "status": ap.status})
            if rolled:
                await self._alert(ap, f"the close missed this plan (stuck on {stale_from}) — "
                                      "the morning watchdog rolled it", level="warning",
                                  stage="roll_watchdog")
        return out

    # ---------------------------------------------------------------- multi-day roll
    # Tracker statuses that get a fresh chance next session. Terminal-for-good:
    # `invalidated` (price closed through the stop before entry — the thesis is
    # broken) and a consumed fire (the rung was played). Gap verdicts and
    # exhaustion are judgements about ONE session's open/price action.
    _REVIVABLE = frozenset({"waiting", "observed", "gap_void", "gapped_past",
                            "gapped_through", "exhausted"})

    def _multi_day(self, ap: ArmedPlan) -> bool:
        return (ap.expires_session or ap.plan_for) > ap.plan_for

    def _next_session_after(self, plan_for: str) -> str:
        return next_session_date(session_bounds(plan_for)[1] + 60_000)

    def _trigger_revivable(self, ap: ArmedPlan, tid: str, tr: TriggerTracker) -> bool:
        if tr.status in self._REVIVABLE:
            return True
        if tr.status == "fired":
            trade = ap.trades.get(tid)
            # fired but never filled (entry window elapsed / rejected / failed dry):
            # the level gets a fresh chance; a fill (or a handed-off trade, which
            # was popped from ap.trades) consumed the rung
            return trade is not None and trade.filled_qty <= 0 \
                and trade.status in ("cancelled", "failed", "alert", "proposal")
        return False

    def _should_roll(self, ap: ArmedPlan) -> bool:
        if not self._multi_day(ap) or ap.status not in ("armed", "paused"):
            return False
        nxt = self._next_session_after(ap.plan_for)
        if nxt > (ap.expires_session or ap.plan_for):
            return False
        return any(self._trigger_revivable(ap, tid, tr) for tid, tr in ap.trackers.items())

    async def _roll_session(self, ap: ArmedPlan) -> None:
        """Advance a multi-day plan to its next session IN PLACE (ARM-GAPS A2):
        cancel resting entries, flatten anything session-scoped still open,
        rebuild the trackers fresh (next open gets a real 09:30 judgement via
        the live bars / `_complete_opening_bars` on a restore), count the
        session, keep the run id and the audit trail."""
        old = ap.plan_for
        nxt = self._next_session_after(old)
        consumed: dict[str, str] = {}
        for tid, tr in ap.trackers.items():
            if not self._trigger_revivable(ap, tid, tr):
                consumed[tid] = tr.status if tr.status in tr.TERMINAL or tr.status == "fired" \
                    else "exhausted"
        for tr_ in ap.trades.values():
            if tr_.status == "working" and tr_.entry_order_id:
                with contextlib.suppress(Exception):
                    await self.engine.orders.cancel(tr_.entry_order_id)
                tr_.status = "cancelled"
                tr_.reason = "session ended unfilled — the level gets a fresh chance next session"
                self._log(ap, "entry_cancelled", f"{tr_.trigger_id}: {tr_.reason}", trigger=tr_.trigger_id)
            elif tr_.status == "open" and tr_.remaining > 0:
                # still session-scoped at the close (no handoff claimed it):
                # session-scoped stays session-scoped — never held overnight
                await self._exit(ap, tr_, "flatten", tr_.remaining, journal=True, force_market=True,
                                 reason="session-scoped position at the roll — flattened, not held overnight")
        ap.sessions_used += 1
        ap.plan_for = nxt
        ap.bar_index = 0
        ap.last_bar_ts = None
        ap.stale = ap.stale_noted = False
        ap.preopen_done = False
        ap.gap_seed = ""
        ap.critic_failures = 0
        ap.critic_kills = {}
        ap.refire_at = {}
        self._guard_closes.pop(ap.run_id, None)
        # per-technique resolution, same as the arm path (tip-scoped knob beats
        # the EM-named legacy key) — a rolled tip plan must not wake up with
        # EM's window policy (test_tip_scoped_settings_beat_em_legacy)
        enforce = bool(self.rt("enforce_session_windows",
                               self.engine.settings.get("technique.enforce_session_windows", True)))
        rules = self.rules()
        profile = None
        with contextlib.suppress(Exception):
            if ap.baseline_bars:
                profile = build_profile(ap.baseline_bars)
        q = self.engine.quotes.get(ap.symbol)
        ref_px = (float(q.last) if q is not None and q.last and q.last > 0 else None) \
            or float(ap.plan.get("referencePrice") or ap.plan.get("lastClose") or 0) or None
        ap.trackers = {tg["id"]: TriggerTracker(tg, rules, profile, enforce, True, ref_px)
                       for tg in ap.plan.get("triggers") or [] if tg.get("valid")}
        for tid, st in consumed.items():
            if tid in ap.trackers:
                ap.trackers[tid].status = st
        self._log(ap, "rolled",
                  f"session {old} closed — rolled to {nxt} "
                  f"(day {ap.sessions_used + 1} of {ap.horizon_sessions}, "
                  f"last session {ap.expires_session or nxt})")
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ROLLED, {
            "runId": ap.run_id, "symbol": ap.symbol, "from": old, "to": nxt,
            "sessionsUsed": ap.sessions_used, "horizonSessions": ap.horizon_sessions,
            "expiresSession": ap.expires_session,
            "consumed": consumed,
            "realizedPnl": round(sum(t.realized_pnl for t in ap.trades.values()), 2)},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        await self._persist(ap)
        self._publish(ap, "rolled")

    # ---------------------------------------------------------------- fire -> execute
    @staticmethod
    def _trigger_tf_ms(ap: "ArmedPlan") -> int:
        """The plan's trigger timeframe in ms (DE-05: the signal bar's close comes from its real timeframe)."""
        tf = str((ap.plan or {}).get("triggerTf") or "1m").strip().lower()
        try:
            if tf.endswith("m"):
                return max(1, int(tf[:-1])) * 60_000
            if tf.endswith("h"):
                return max(1, int(tf[:-1])) * 3_600_000
        except ValueError:
            pass
        return 60_000

    def _mint_trade(self, ap: ArmedPlan, tid: str, tr: TriggerTracker, bar: Bar, idx: int) -> Trade:
        window = session_window(bar.ts)
        cfg = ap.config
        trade = Trade(trigger_id=tid, kind=tr.kind, direction=tr.direction, fired_ts=bar.ts, window=window,
                      entry=float(tr.fill_price or tr.entry),
                      stop=tr.stop, targets=[float(t["price"]) for t in tr.trigger.get("targets") or []][:3],
                      fire_bar_index=idx, last_price=bar.close, instrument=cfg.instrument,
                      multiplier=100.0 if cfg.instrument == "options" else 1.0)
        trade.signal_bar = {"ts": int(bar.ts), "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close,
                            "volume": bar.volume, "source": getattr(bar, "source", None)}
        trade.timing = {"barTs": int(bar.ts), "barCloseTs": int(bar.ts) + self._trigger_tf_ms(ap), "receivedTs": now_ms()}
        ap.trades[tid] = trade
        self._log(ap, "fired", f"{tid} {tr.kind} fired at {trade.entry:.2f} ({window})", trigger=tid, window=window)
        return trade

    def _spawn_fire(self, ap: ArmedPlan, tid: str, tr: TriggerTracker, bar: Bar, idx: int) -> None:
        """A8 — the fire -> critic -> contract -> order chain runs OFF the serial bar
        loop: a slow model must never delay another plan's stop. The trade is
        minted synchronously (so the plan's open-position count sees it at once);
        the chain re-checks the plan is still armed before anything is sent."""
        trade = self._mint_trade(ap, tid, tr, bar, idx)
        task = asyncio.create_task(self._fire_rest(ap, tid, tr, bar, idx, trade, journal=True),
                                   name=f"fire-{ap.symbol}-{tid}")
        ap.fire_tasks[tid] = task

        def _done(t: asyncio.Task, *, tid=tid, ap=ap, trade=trade) -> None:
            ap.fire_tasks.pop(tid, None)
            if t.cancelled():
                if trade.status == "fired":
                    trade.status, trade.reason = "cancelled", "fire chain cancelled before the order was sent"
                return
            exc = t.exception()
            if exc is not None:
                log.error("fire chain failed for %s %s: %s", ap.symbol, tid, exc)
                if trade.status in ("fired", "submitting"):
                    trade.status, trade.reason = "failed", f"fire failed: {exc}"
                    trade.errors.append(str(exc))
                self._log(ap, "fire_error", f"{tid}: {exc}", trigger=tid)
        task.add_done_callback(_done)

    async def _fire(self, ap: ArmedPlan, tid: str, tr: TriggerTracker, bar: Bar, idx: int, *, journal: bool) -> None:
        trade = self._mint_trade(ap, tid, tr, bar, idx)
        await self._fire_rest(ap, tid, tr, bar, idx, trade, journal=journal)

    async def _critic_failed(self, ap: ArmedPlan, tid: str, trade: Trade, msg: str) -> bool:
        """A8 — a critic error/timeout FAILS OPEN (a model outage must not silently
        stop data collection) but never silently: a loud alert each time, and a
        per-day budget — the failure that exhausts it sends nothing and pauses the
        plan. Returns True when this fire must stop here."""
        s = self.engine.settings
        ap.critic_failures += 1
        budget = max(1, int(self.rt("critic_fail_budget", 3) or 3))
        self._log(ap, "critic_error", f"{tid}: critic failed ({msg}) — {ap.critic_failures}/{budget} today", trigger=tid)
        if ap.critic_failures >= budget:
            trade.status = "critic_unavailable"
            trade.reason = f"critic failed {ap.critic_failures}x today ({msg}) — plan paused, nothing sent"
            await self._alert(ap, f"{tid}: {trade.reason} (execution.critic_fail_budget)",
                              level="critical", stage="critic")
            with contextlib.suppress(Exception):
                await self.pause(ap.run_id)
            return True
        await self._alert(ap, f"{tid}: critic failed ({msg}) — continuing WITHOUT the critic "
                          f"({ap.critic_failures}/{budget} failures today)", level="warning", stage="critic")
        return False

    async def _fire_rest(self, ap: ArmedPlan, tid: str, tr: TriggerTracker, bar: Bar, idx: int, trade: Trade,
                         *, journal: bool) -> None:
        window, cfg = trade.window, ap.config
        # R1 (2026-09-09): a restart is pending — no NEW money-mode entry starts its chain (contract pick,
        # review, order); exits and alert-only reads are untouched. Self-expiring on the engine side.
        if journal and cfg.mode in ("proposal", "auto") and int(getattr(self.engine, "quiesce_until_ms", 0) or 0) > now_ms():
            trade.status = "skipped"
            trade.reason = "restart quiesce: no new entries while a restart is pending"
            self._log(ap, "quiesced_skip", f"{tid}: {trade.reason}", trigger=tid)
            return
        # A8 — pick the contract BEFORE the judge, so it judges the vehicle
        # (spread / IV / delta / DTE) and not just the chart; the order path reuses it
        if journal and cfg.instrument == "options" and cfg.mode in ("proposal", "auto"):
            with contextlib.suppress(Exception):
                await self._hook("pick_contract", self.pick_contract(ap, trade))
        # the technique's deterministic read of the fire (hook, no I/O), then its
        # optional reviewer (hook) — the RUNNER owns the timeout, the fail-open
        # budget, pause-on-exhaust, the veto cooldown, the kill cap and re-arming
        j = await self._hook("analyze_fire", self.analyze_fire(ap, tid, tr, trade))
        critic_ran = False
        critic_failure: str | None = None       # FIX-05: 'timeout' | 'error' when the reviewer did not answer
        # deterministic-entry-v1 (2026-09-15): ONE execution decision owner. The technique resolves its authoritative
        # policy per fire attempt (never per stored arm): `deterministic` = the app's rules decide, no model, no chart,
        # no model semaphore, no timeout wait on this path; `legacy` = the reviewer branch below, unchanged. Anything
        # else refuses the entry with an explicit policy error - never a silent fallback to a model.
        _policy_hook = getattr(self, "fire_review_policy", None)          # a runner without the hook (reviewer rigs) is legacy, as the base hook says
        policy = str((_policy_hook(ap) if _policy_hook else None) or "legacy")
        trade.timing["policy"] = policy
        if policy not in ("deterministic", "legacy"):
            trade.status, trade.decision_disposition = "refused", "policy_error"
            trade.reason = f"fire decision policy '{policy}' is not deterministic|legacy - entry refused (no model fallback)"
            self._log(ap, "policy_error", f"{tid}: {trade.reason}", trigger=tid)
            if journal:
                with contextlib.suppress(Exception):
                    await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                        "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "stage": "policy", "error": trade.reason,
                        "fireDecisionMode": policy}, aggregate_type="technique_run", aggregate_id=ap.run_id)
                await self._persist(ap)
            self._publish(ap, "refused")
            return
        if policy == "deterministic":
            attempt_id = uuid.uuid4().hex
            t0 = time.perf_counter()
            decision = await self._hook("fire_decision", self.fire_decision(ap, tid, tr, trade, attempt_id=attempt_id))
            decide_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            trade.timing["decidedTs"] = now_ms(); trade.timing["decisionMs"] = decide_ms
            if not isinstance(decision, dict) or decision.get("verdict") not in ("allow", "refuse", "defer"):
                trade.status, trade.decision_disposition = "refused", "policy_error"
                trade.reason = "deterministic decision unavailable for this technique - entry refused (no model fallback)"
                self._log(ap, "policy_error", f"{tid}: {trade.reason}", trigger=tid)
                if journal:
                    await self._persist(ap)
                self._publish(ap, "refused")
                return
            trade.decision = {k: decision.get(k) for k in ("decisionId", "fireAttemptId", "decisionMode", "decisionVersion", "ruleVersion",
                                                             "thresholdsHash", "verdict", "reasonCodes", "confirmationVariant", "inputHash")}
            trade.critic = None                               # no model opinion exists on this path
            trade.critic_disposition = "deterministic"
            j.critic = None; j.verdict = "setup" if decision["verdict"] == "allow" else "refused"
            if journal:
                frozen_bars = None
                try:
                    frozen_bars = self.fire_evidence_capture(ap, tid, tr, trade)      # raw bars only; never renders, never a model
                except Exception:
                    frozen_bars = None
                from ..technique.entry_decision import frozen_bars_hash as _fbh
                bars_hash = _fbh(frozen_bars)
                with contextlib.suppress(Exception):
                    await self.engine.journal.append(ev.TECHNIQUE_ENTRY_DECISION, {
                        "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "kind": tr.kind, "direction": tr.direction,
                        "window": window, "mode": cfg.mode, "portfolioId": cfg.portfolio_id, "fireDecisionMode": policy,
                        "fireEvidenceMode": str(self.fire_evidence_mode(ap) or "off"), "decisionMs": decide_ms,
                        "timing": dict(trade.timing), "legacyUseCritic": bool(cfg.use_critic),
                        "signalBarClose": trade.timing.get("barCloseTs"), "frozenBars": frozen_bars, "frozenBarsHash": bars_hash,
                        "frozenBarsCount": (len(frozen_bars) if frozen_bars else 0),
                        **decision}, aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
            if decision["verdict"] != "allow":
                # a deterministic refusal/deferral is ITS OWN disposition: never `critic_killed`, never downgraded by an
                # advisory critic policy, never a kill counter, cooldown or re-arm, never a pause
                trade.status = "refused"
                trade.decision_disposition = "refused" if decision["verdict"] == "refuse" else "deferred"
                trade.reason = (f"deterministic {decision['verdict']}: " + ", ".join(decision.get("reasonCodes") or []))[:300]
                self._log(ap, "deterministic_refused", f"{tid}: {trade.reason}", trigger=tid)
                if journal:
                    try:
                        await self._hook("record_fire", self.record_fire(ap, tid, tr, trade, j))
                    except Exception:
                        log.exception("recording refused fire failed")
                    await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_FIRED, {
                        "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "kind": tr.kind, "window": window,
                        "middayExperiment": window == "midday", "fill": tr.fill_price, "entry": tr.entry, "stop": tr.stop,
                        "targets": trade.targets, "verdictAfterCritic": "refused", "confidence": 0.0, "critic": None,
                        "criticMode": "n/a", "criticDisposition": "deterministic", "criticFailure": None, "decision": trade.decision,
                        "decisionDisposition": trade.decision_disposition, "fireDecisionMode": policy, "timing": dict(trade.timing),
                        "setupId": trade.setup_id, "mode": cfg.mode, "portfolioId": cfg.portfolio_id, "trace": j.trace,
                        "targetDistance": None}, aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
                    await self._persist(ap)
                self._publish(ap, "refused")
                return
            trade.decision_disposition = "allowed"
        elif journal and cfg.use_critic and self.reviewer_available():
            critic_ran = True
            timeout = float(self.rt("critic_timeout_seconds", 25) or 0)
            try:
                coro = self.review_fire(ap, tid, tr, trade, j)
                verdict, confidence, critic = await self._hook(
                    "review_fire", asyncio.wait_for(coro, timeout) if timeout > 0 else coro)
                j.verdict, j.confidence, j.critic = verdict, float(confidence), critic
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                msg = (f"timed out after {timeout:.0f}s" if isinstance(exc, asyncio.TimeoutError) else str(exc))
                critic_failure = "timeout" if isinstance(exc, asyncio.TimeoutError) else "error"
                log.warning("fire review failed: %s", msg)
                j.trace.append({"stage": "critic", "step": "error", "reason": msg})
                if await self._critic_failed(ap, tid, trade, msg):
                    trade.critic_disposition = "failure-budget-paused"    # DA-08: terminal, persisted, journaled
                    with contextlib.suppress(Exception):
                        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "stage": "critic",
                            "error": trade.reason, "criticFailure": critic_failure,
                            "criticDisposition": trade.critic_disposition, "criticFailures": ap.critic_failures},
                            aggregate_type="technique_run", aggregate_id=ap.run_id)
                    await self._persist(ap)
                    self._publish(ap, "critic_unavailable")
                    return
        critic = j.critic
        if policy == "legacy":
            trade.critic = critic and {k: critic.get(k) for k in ("kill", "summary", "violations")}
        # FIX-05: the model's OPINION, the effective policy and the FINAL DISPOSITION are three different
        # facts; journal all three so a negative opinion that was allowed through is never counted as a veto
        critic_mode = str(self.rt("critic_mode", "veto") or "veto").lower() if policy == "legacy" else "n/a"
        advisory = policy == "legacy" and j.verdict != "setup" and (
            critic_mode == "advisory" or (critic_mode == "momentum_only" and tr.kind in ("bounce", "reject")))
        if policy == "deterministic":
            pass                                              # disposition set above: "deterministic"
        elif critic_failure:
            trade.critic_disposition = f"{critic_failure}-allowed"
        elif not critic_ran:
            trade.critic_disposition = "not-run"
        elif j.verdict == "setup":
            trade.critic_disposition = "allowed"
        elif advisory:
            trade.critic_disposition = "advisory"
        else:
            trade.critic_disposition = "vetoed"
        # the technique's own record of the fire (EM: the setup row), always, so the run shows what fired
        if journal:
            try:
                await self._hook("record_fire", self.record_fire(ap, tid, tr, trade, j))
            except Exception:
                log.exception("recording fired setup failed")
        if journal:
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_FIRED, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": tid, "kind": tr.kind, "window": window,
                "middayExperiment": window == "midday",
                "fill": tr.fill_price, "entry": tr.entry, "stop": tr.stop, "targets": trade.targets,
                "verdictAfterCritic": j.verdict, "confidence": round(float(j.confidence), 3), "critic": trade.critic,
                "criticMode": critic_mode, "criticDisposition": trade.critic_disposition, "criticFailure": critic_failure,
                "decision": trade.decision, "decisionDisposition": trade.decision_disposition, "fireDecisionMode": policy,
                "timing": dict(trade.timing),
                "setupId": trade.setup_id, "mode": cfg.mode, "portfolioId": cfg.portfolio_id, "trace": j.trace,
                "targetDistance": (self._target_distance(ap, trade, stage="fire", qty=None)
                                   if self._target_distance_enabled() else None)},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
        # 2026-09-09 user decision (TRADING-RULES 1.4b, 25 kills net +0.5R): the critic's veto is a knob.
        #   veto           every "no" kills the fire (the behaviour until day 10)
        #   momentum_only  a "no" on an at-level bounce/reject is ADVISORY (recorded, the entry proceeds);
        #                  breakouts/breakdowns/wedge breaks are still vetoed
        #   advisory       never blocks; every verdict is recorded on the trade
        if advisory:
            trade.critic_advisory = True
            self._log(ap, "critic_advisory",
                      f"{tid}: critic said no - advisory for a {tr.kind} under critic_mode={critic_mode}, "
                      f"proceeding: {(critic or {}).get('summary') or 'no summary'}", trigger=tid)
        elif j.verdict != "setup" and policy == "legacy":
            trade.status = "critic_killed"
            trade.reason = (critic or {}).get("summary") or "critic killed"
            self._log(ap, "critic_killed", f"{tid}: {trade.reason}", trigger=tid)
            # A veto is an opinion about THIS moment, not the level: like the
            # paused/halt skips, the trigger goes back to watching so a later,
            # distinct touch can fire again (fresh critic, fresh data) — capped
            # so a stubborn disagreement doesn't burn critic calls all day.
            s = self.engine.settings
            cap = max(1, int(self.rt("critic_kills_per_day", 3)))
            cool = max(0, int(self.rt("refire_cooldown_minutes", 10)))
            ap.critic_kills[tid] = ap.critic_kills.get(tid, 0) + 1
            if ap.critic_kills[tid] < cap:
                tr.status = "observed"
                tr.fired_index = tr.fired_ts = tr.fired_window = tr.fill_price = None
                if cool:
                    ap.refire_at[tid] = int(time.time() * 1000) + cool * 60_000
                self._log(ap, "rearmed_after_kill",
                          f"{tid}: back to watching — a later touch can refire after a {cool}m cooldown "
                          f"(veto {ap.critic_kills[tid]}/{cap})", trigger=tid)
            else:
                self._log(ap, "kill_cap", f"{tid}: vetoed {ap.critic_kills[tid]} times — staying down for the day",
                          trigger=tid)
            await self._persist(ap)
            self._publish(ap, "critic_killed")
            return
        # the chain ran off the bar loop: the plan may have been disarmed meanwhile
        if journal and (self._armed.get(ap.run_id) is not ap or ap.status != "armed"):
            trade.status = "cancelled"
            trade.reason = f"plan {ap.status} before the order was sent"
            self._log(ap, "fire_cancelled", f"{tid}: {trade.reason}", trigger=tid)
            await self._persist(ap)
            self._publish(ap, "fired")
            return
        # R2 (2026-09-14): ONE gate at the new-order boundary for every money path — initial entries, adds riding
        # a cached contract, retries — judged on the wall clock after the awaited quote/review work above
        if journal and cfg.mode in ("proposal", "auto"):
            gate = await self._entry_gated(ap, trade, "pre_order")
            if gate:
                await self._refuse_entry(ap, trade, gate, stage="pre_order")
                return
        # execution mode
        if cfg.mode == "alert" or not journal:
            trade.status = "alert"
            trade.reason = "alert mode: setup recorded, nothing sent"
        elif cfg.mode == "proposal":
            pid = None
            try:
                contract = None
                if cfg.instrument == "options":
                    contract = trade.contract if trade.contract_attempted else await self._hook("pick_contract", self.pick_contract(ap, trade))
                    if contract is None:
                        trade.status = "failed"
                        trade.reason = "no option contract available (see errors)"
                if trade.status != "failed":
                    pid = await self._hook("emit_proposal", self.emit_proposal(
                        ap, trade, j, contract,
                        contracts=(await self._size_contracts(ap, trade, contract) if contract else None)))
            except Exception as exc:
                log.exception("proposal emission failed")
                trade.errors.append(f"proposal: {exc}")
            trade.proposal_id = pid
            if trade.status != "failed":
                trade.status = "proposal" if pid else "failed"
                trade.reason = ("proposal created — approve it in Signals" if pid else "no proposal could be created")
            self._log(ap, "proposal" if pid else "proposal_failed", f"{tid}: {trade.reason}", trigger=tid, proposalId=pid)
            if not pid:
                # a proposal-mode fire that produced NOTHING is a failure a person
                # must see (ARM-GAPS A5/F4) — the plan waited days for this touch
                await self._alert(ap, f"{tid}: the trigger fired but {trade.reason}"
                                  + (f" ({'; '.join(trade.errors[-2:])})" if trade.errors else ""),
                                  stage="proposal")
        else:
            await self._enter(ap, trade, tr, journal=journal)
        await self._persist(ap)
        self._publish(ap, "fired")
        if journal:
            with contextlib.suppress(Exception):
                await self.after_fire(ap, tid, tr, trade, j, bar)   # hook (EM: chat thread note)

    def _trigger_fraction(self, ap: ArmedPlan, trade: Trade) -> float:
        """This trigger's share of the plan's total size (scale-in plans,
        ARM-PLAN P3). Single-trigger plans (all of EM) carry no sizeFraction
        and size exactly as before."""
        for t in (ap.plan.get("triggers") or []):
            if t.get("id") == trade.trigger_id:
                f = t.get("sizeFraction")
                if f:
                    return max(0.05, min(1.0, float(f)))
                break
        return 1.0

    async def _size(self, ap: ArmedPlan, trade: Trade) -> float:
        cfg = ap.config
        if cfg.qty:
            return float(min(cfg.qty, cfg.max_qty))
        equity = await self.engine.positions.equity(cfg.portfolio_id)
        per_share = max(trade.entry - trade.stop, 0.01)
        qty = int(max(0, equity * cfg.risk_pct / 100 / per_share))
        return float(min(qty, cfg.max_qty))

    @staticmethod
    def _contract_is_0dte(contract: dict) -> bool:
        """Does the SELECTED contract expire today? The OCC symbol is the identity the RiskGate judges (`occ.dte()`,
        the same `date.today()` basis); the pick's `expiry` field is the fallback. Unknown = not 0DTE (no clamp)."""
        from ..options import occ
        o = occ.parse(str(contract.get("symbol") or "")) if contract.get("symbol") else None
        if o is not None:
            return o.dte() == 0
        exp = contract.get("expiry")
        if exp:
            try:
                return dt.date.fromisoformat(str(exp)[:10]) == dt.date.today()
            except ValueError:
                return False
        return False

    async def _size_contracts(self, ap: ArmedPlan, trade: Trade, contract: dict) -> int:
        """R1 on the instrument we actually trade. Fixed `contracts` wins (R5 one-
        contract rule while learning); otherwise size by risk: the dollars at risk
        per contract are what the premium stop can lose (`premium_stop_pct` of the
        premium, or the whole premium when that stop is off), contracts = equity x
        risk% / that. Fridays are scaled by `technique.arm.friday_size_mult`, 0DTE
        by a further half (T5.2 "reduced size"), then capped by `max_contracts`."""
        cfg = ap.config
        s = self.engine.settings
        if cfg.contracts:
            return int(max(1, min(cfg.contracts, cfg.max_contracts)))
        premium = float(contract.get("ask") or contract.get("mid") or 0) * 100.0
        if premium <= 0:
            return 1
        prem_stop = float(self.rt("premium_stop_pct", 50.0) or 0)
        risk_per = premium * (prem_stop / 100.0 if 0 < prem_stop < 100 else 1.0)
        equity = await self.engine.positions.equity(cfg.portfolio_id)
        raw = equity * cfg.risk_pct / 100 / max(risk_per, 1e-9)
        mult, why = self.size_multiplier(contract)        # hook (EM: Friday x0.5, 0DTE x0.5)
        n = int(raw * mult)
        if cfg.premium_budget > 0:
            # per-plan dollar budget (tip technique): never spend more premium than
            # the budget allows. Floors at 1 — a single contract slightly over
            # budget is accepted (the RiskGate premium caps still backstop) and
            # warned, rather than silently skipping the tip.
            afford = int(cfg.premium_budget // max(premium, 1e-9))
            if afford < 1:
                why.append(f"premium ${premium:,.0f} exceeds the ${cfg.premium_budget:,.0f} budget — 1 contract anyway")
            n = min(n, max(1, afford))
            why.append(f"budget ${cfg.premium_budget:,.0f}")
        # FIX-03 policy (2026-09-14, reviewer packet): the risk budget is a BOUND. When one contract's
        # premium stop already exceeds the budget the answer is 0 (the caller skips with a reason), not
        # a silent floor of 1. The old floor was deliberate (learning-mode sizing); it is now the
        # explicit knob `execution.min_one_contract` (default off). A fixed `contracts` count and the
        # tip technique's premium-budget floor above are separate, unchanged semantics.
        floor = 1 if bool(self.rt("min_one_contract", False)) else 0
        cap = int(cfg.max_contracts)
        # F127 (2026-09-15): a technique's 0DTE policy (`techniques.<id>.zero_dte.max_contracts`) is enforced by the
        # RiskGate as a REFUSAL, while this sizer only knew `max_contracts` (risk.max_option_contracts, 50): Team2's
        # IWM 284P at $0.33 was sized to 50 and refused against the policy's 40 — every contract cheaper than the
        # budget/40 boundary was unfillable. The policy cap is a bound on the size, applied here before the order.
        # The clamp is scoped to the SELECTED contract's actual expiry — the OCC identity on the RiskGate's own date
        # basis (`occ.dte()` == 0), never a policy default — so a longer-dated contract keeps its existing cap
        # (reviewer regression, 2026-09-15).
        pol = s.get(f"techniques.{self.TECHNIQUE_ID}.zero_dte", None)
        if isinstance(pol, dict) and bool(pol.get("enabled", False)) and self._contract_is_0dte(contract):
            try:
                pol_cap = int(pol.get("max_contracts") or 0)
            except (TypeError, ValueError):
                pol_cap = 0
            if pol_cap > 0 and pol_cap < cap:
                cap = pol_cap
                why.append(f"0DTE policy cap {pol_cap}")
        n = int(max(floor, min(n, cap)))
        self._log(ap, "sized",
                  f"{trade.trigger_id}: {n} contract(s) — ${equity * cfg.risk_pct / 100:,.0f} at risk "
                  f"({cfg.risk_pct:g}% of ${equity:,.0f}) / ${risk_per:,.0f} per contract"
                  + (f" ({prem_stop:g}% premium stop on ${premium:,.0f})" if 0 < prem_stop < 100 else "")
                  + (", " + ", ".join(why) if why else "") + f", cap {cap}",
                  trigger=trade.trigger_id, contracts=n)
        return n

    async def _admit_option_entry(self, ap: ArmedPlan, trade: Trade, contract: dict, *, qty: int | None) -> str | None:
        """The option entry gates, as ONE function so they run identically on the pick and on the final
        price/quantity (DA-01): T5.3/T5.4 warnings (per-arm skips), the premium caps and the remaining
        daily loss budget (F33). Returns the blocking reason or None. `qty=None` = estimate the quantity."""
        cfg = ap.config
        warnings = [str(w) for w in (contract.get("warnings") or [])]
        if cfg.skip_wide_spread and any("T5.4 wide spread" in w for w in warnings):
            return next(w for w in warnings if "T5.4 wide spread" in w)
        if cfg.skip_elevated_iv and any("T5.3 elevated IV" in w for w in warnings):
            return next(w for w in warnings if "T5.3 elevated IV" in w)
        s = self.engine.settings
        n = int(qty) if qty is not None else await self._size_contracts(ap, trade, contract)
        est = float(contract.get("ask") or contract.get("mid") or 0.0) * 100.0 * max(1, n)
        cap = float(s.get("risk.max_option_premium_notional", 0.0) or 0.0)
        pct_cap = float(s.get("risk.max_option_premium_pct", 0.0) or 0.0)
        eq = float(await self.engine.positions.equity(cfg.portfolio_id) or 0.0)
        limit = float(cfg.daily_loss_limit or 0.0)
        if limit > 0 and est > 0:
            used = -(self._net_realized(ap) + min(0.0, self._unrealized(ap)))
            left = limit - max(0.0, used)
            prem_stop = float(self.rt("premium_stop_pct", 50.0) or 0)
            at_risk = est * (prem_stop / 100.0 if 0 < prem_stop < 100 else 1.0)
            if at_risk > left:
                blocked = (f"loss budget: this entry risks ~${at_risk:,.0f} at its premium stop but only "
                           f"${left:,.0f} of the ${limit:,.0f} daily loss limit is left (F33)")
                self._log(ap, "skip_loss_budget", f"{trade.trigger_id}: {blocked}", trigger=trade.trigger_id,
                          atRisk=round(at_risk, 2), left=round(left, 2), limit=limit)
                return blocked
        if est > 0 and pct_cap and eq <= 0:
            return (f"cannot judge the premium cap: the account's equity reads ${eq:,.0f} "
                    f"(risk.max_option_premium_pct needs a positive equity)")
        if est > 0 and cap and est > cap:
            return f"premium ~${est:,.0f} exceeds the ${cap:,.0f} per-order cap (risk.max_option_premium_notional)"
        if est > 0 and pct_cap and eq > 0 and est > eq * pct_cap / 100.0:
            return (f"premium ~${est:,.0f} is over {pct_cap:g}% of the account's ${eq:,.0f} equity "
                    f"(risk.max_option_premium_pct)")
        return None

    def _cap_reference(self, ap: ArmedPlan, limit: float) -> float:
        """The price a new share position is capped at: the higher of the order's limit and the live quote MID, because the
        RiskGate values the resulting position at the mid (2026-09-24, HOOD: 40 shares sized at the 120.60 limit were 50.2%
        of equity at the mid against the 50% cap)."""
        with contextlib.suppress(Exception):
            q = self.engine.quotes.get(ap.symbol)
            bid, ask = float(getattr(q, "bid", 0) or 0), float(getattr(q, "ask", 0) or 0)
            if bid > 0 and ask >= bid:
                return max(float(limit), (bid + ask) / 2)
        return float(limit)

    async def _shares_position_cap(self, ap: ArmedPlan, limit: float) -> tuple[int | None, str]:
        """The largest share quantity the RiskGate's per-position and gross caps admit at `limit` (2026-09-15):
        `risk.max_position_notional`, `risk.max_position_pct` of equity and the room left under
        `risk.max_gross_exposure_pct`. The gate stays the authority - this only stops a risk-%-sized share
        position from being SENT several times larger than the book allows (WDC/INTU/AMAT 09-15: 89-100 shares
        of a $330-420 name on a $10k Practice book, every one refused). None = no cap could be computed."""
        try:
            s = self.engine.settings
            equity = float(await self.engine.positions.equity(ap.config.portfolio_id) or 0.0)
            caps = [float(s.get("risk.max_position_notional", 1000.0))]
            basis = ["risk.max_position_notional"]
            book = self.engine.positions.portfolio(ap.config.portfolio_id) or {}
            if equity > 0 and book.get("kind") != "shadow":   # the gate exempts research books from the equity caps
                caps.append(equity * float(s.get("risk.max_position_pct", 10.0)) / 100.0); basis.append("risk.max_position_pct")
                gross = float(await self.engine.positions.gross_exposure(ap.config.portfolio_id) or 0.0)
                caps.append(max(0.0, equity * float(s.get("risk.max_gross_exposure_pct", 100.0)) / 100.0 - gross)); basis.append("risk.max_gross_exposure_pct")
            k = min(range(len(caps)), key=lambda i: caps[i])
            return int(caps[k] // max(float(limit), 0.01)), f"${caps[k]:,.0f} ({basis[k]})"
        except Exception as e:                            # never block an entry on a diagnostic failure
            self._log(ap, "sized", f"position cap not computed ({e}) - the risk gate decides")
            return None, ""

    async def _refresh_entry_quote(self, ap: ArmedPlan, trade: Trade, contract: dict) -> dict:
        """One BOUNDED provider refresh of the contract's NBBO (2026-09-15), after the analysis and immediately
        before final pricing/sizing. Knob `entry_quote_refresh_timeout_s` (per technique via rt(); 0 = off; EM 2.5 s).
        It never relaxes anything: a timed-out, failed, delayed or still-stale refresh leaves the contract as it was
        and the existing checks (never-chase cap, admission, R2 re-judgement, the final entry guard and the
        RiskGate's `risk.stale_quote_seconds`) refuse exactly as before. Protective exits do not pass here.
        Returns a diagnostic carried on the order intent (`quoteRefresh`) so admissions and outcomes can be tracked."""
        timeout = float(self.rt("entry_quote_refresh_timeout_s", 0.0) or 0.0)
        sym = str((contract or {}).get("symbol") or "")
        out = {"version": "entry-quote-refresh-v1", "attempted": False, "ok": False, "timeoutS": timeout,
               "bidBefore": (contract or {}).get("bid"), "askBefore": (contract or {}).get("ask")}
        if timeout <= 0 or not sym:
            out["why"] = "off" if timeout <= 0 else "no contract symbol"
            return out
        quotes = self.engine.quotes
        age = getattr(quotes, "source_age_seconds", None)
        out["attempted"] = True
        out["ageBeforeS"] = (round(age(sym), 2) if age else None)
        if out["ageBeforeS"] is not None and out["ageBeforeS"] == float("inf"):
            out["ageBeforeS"] = None
        t0 = time.monotonic()
        try:
            q = await asyncio.wait_for(self.engine.options.refresh_now(sym), timeout=timeout)
        except asyncio.TimeoutError:
            out["why"] = f"provider refresh timed out after {timeout:g}s - the stale quote stays and the checks decide"
            out["elapsedMs"] = int((time.monotonic() - t0) * 1000)
            self._log(ap, "quote_refresh", f"{trade.trigger_id}: {out['why']}", trigger=trade.trigger_id)
            return out
        except Exception as exc:
            out["why"] = f"provider refresh failed ({type(exc).__name__}) - the stale quote stays and the checks decide"
            out["elapsedMs"] = int((time.monotonic() - t0) * 1000)
            self._log(ap, "quote_refresh", f"{trade.trigger_id}: {out['why']}", trigger=trade.trigger_id)
            return out
        out["elapsedMs"] = int((time.monotonic() - t0) * 1000)
        after = age(sym) if age else None
        out["ageAfterS"] = (round(after, 2) if after is not None and after != float("inf") else None)
        out["bidAfter"] = getattr(q, "bid", None); out["askAfter"] = getattr(q, "ask", None)
        max_age = float(self.engine.settings.get("risk.stale_quote_seconds", 10) or 10)
        if q is None or out["ageAfterS"] is None or float(after) > max_age:
            out["why"] = "quote still stale or unavailable after the refresh - the checks decide"
        elif (bool(getattr(q, "delayed", False)) or str(getattr(q, "source", "") or "") == "chain") and self._live_option_quotes_expected():
            out["why"] = "refresh served a delayed row while a real-time source is expected - the checks decide"
        elif not (float(q.bid or 0) > 0 and float(q.ask or 0) > 0 and float(q.ask) >= float(q.bid)):
            out["why"] = "refreshed book is not two-sided/uncrossed - the checks decide"
        else:
            out["ok"] = True
        self._log(ap, "quote_refresh", f"{trade.trigger_id}: refreshed {sym} in {out['elapsedMs']} ms, age {out['ageBeforeS']} -> {out['ageAfterS']} s, "
                  f"bid/ask {out['bidBefore']}/{out['askBefore']} -> {out['bidAfter']}/{out['askAfter']}{'' if out['ok'] else ' - ' + str(out.get('why'))}",
                  trigger=trade.trigger_id)
        return out

    async def _entry_blocked(self, ap: ArmedPlan, trade: Trade, contract: dict | None, blocked: str | None) -> str | None:
        """What happens when the option entry is refused: the shares fallback (returns "shares"), a failed
        fire (no contract at all) or a journaled skip. Returns None when nothing may be sent."""
        cfg = ap.config
        why = blocked or (trade.errors[-1] if trade.errors else "no contract available")
        if cfg.entry_fallback == "shares" and trade.direction != "short":
            # Express the same level trade in the underlying instead of skipping - the edge is the
            # level, the option is only the vehicle (per-arm choice). Never for a short (puts only).
            trade.instrument = "shares"
            trade.multiplier = 1.0          # FIX-01: ONE final instrument decision (HPQ 09-14: -$7.19 booked x100)
            trade.contract = None
            trade.order_symbol = None
            self._log(ap, "entry_fallback", f"{trade.trigger_id}: options unavailable ({why}) - taking shares instead",
                      trigger=trade.trigger_id)
            return "shares"
        if contract is None:
            trade.status = "failed"
            trade.reason = "no option contract available - nothing sent"
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "stage": "entry",
                "error": trade.errors[-1] if trade.errors else "no contract"},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
            fb = ("the shares fallback never applies to a short (puts only)" if trade.direction == "short"
                  else "the shares fallback is off")
            await self._alert(ap, f"{trade.trigger_id}: the trigger fired but no option contract was available ({why}) "
                              f"and {fb} - nothing was sent", stage="entry")
            return None
        trade.status = "skipped"
        trade.reason = f"contract skipped ({blocked})"
        self._log(ap, "contract_skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
            "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "contract_quality",
            "reason": trade.reason}, aggregate_type="technique_run", aggregate_id=ap.run_id)
        return None

    async def _enter(self, ap: ArmedPlan, trade: Trade, tr: TriggerTracker, *, journal: bool) -> None:
        """Auto mode: place the entry order (write-ahead: intent journaled first;
        OrderManager journals the risk verdict and routing). Options: buy the
        just-OTM contract at the ask (the book buys the ask on a break, p. 31);
        shares: limit at the trigger price + slippage."""
        from ..orders import OrderIntent
        cfg = ap.config
        use_options = cfg.instrument == "options"
        if trade.direction == "short" and not use_options:
            # the short side is expressed with puts only — no share shorting (margin,
            # locate, R1 on a borrowed position: none of that is in the book's method)
            trade.status = "skipped"
            trade.reason = "short setups trade puts only — this plan is armed for shares"
            self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
            # journal the decision like every other trigger skip (2026-09-15: a
            # fired TSLA reject on a shares-armed shadow plan left no record)
            with contextlib.suppress(Exception):
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "skipped",
                    "reason": trade.reason, "instrument": cfg.instrument, "direction": trade.direction},
                    aggregate_type="technique_run", aggregate_id=ap.run_id)
            return
        contract = None
        if use_options:
            contract = trade.contract if trade.contract_attempted else await self._hook("pick_contract", self.pick_contract(ap, trade))
            # first admission on the pick's own numbers (decides fallback vs option early)
            blocked = await self._admit_option_entry(ap, trade, contract, qty=None) if contract is not None else None
            if contract is None or blocked:
                if await self._entry_blocked(ap, trade, contract, blocked) != "shares":
                    return
                use_options = False
        frac = self._trigger_fraction(ap, trade)      # scale-in plans (ARM-PLAN P3)
        if use_options:
            # the pick's ask is already a beat old (the critic pass sits between
            # the fire and the order): re-price on the live NBBO so the limit is
            # the market's ask NOW. PLTR 2026-09-03: a limit of 2.14 from the
            # 09:33 pick met a 09:34 mid of 1.97 and the risk gate's price collar
            # refused it - a silent missed entry. The never-chase cap below still
            # guards the other direction (an ask that ran away).
            # FIX-03 (2026-09-14): re-price BEFORE sizing - the quantity is computed on the price the
            # order will pay, never on the pick's stale ask (a doubled ask used to double the risk).
            refresh = None
            if getattr(self.engine, "options", None) is not None:
                # 2026-09-15: `reprice()` returns the CACHED quote for an already-served contract. Three EM entries
                # were refused by the RiskGate's freshness check on quotes 10.9-14.5 s old (the fire-to-intent
                # processing took 18-23 s and nobody re-fetched the quote in between). One bounded PROVIDER
                # refresh here, then every existing check runs again on the refreshed price and quantity.
                refresh = await self._refresh_entry_quote(ap, trade, contract)
                with contextlib.suppress(Exception):
                    await self.engine.options.reprice(contract)
                with contextlib.suppress(Exception):
                    await self._hook("rejudge_contract", self.rejudge_contract(ap, trade, contract))
            trade.quote_refresh = refresh
            trade.timing["quoteReadyTs"] = now_ms()
            qty = float(await self._size_contracts(ap, trade, contract))
            if frac < 1.0:
                qty = float(max(1, int(qty * frac))) if qty >= 1 else qty
            if qty < 1:
                trade.status = "skipped"
                trade.reason = (f"one contract at {float(contract.get('ask') or contract.get('mid') or 0):.2f} risks more than "
                                f"the {cfg.risk_pct:g}% trade budget at its premium stop - not sent (FIX-03: budget is a bound)")
                self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "size_zero",
                    "reason": trade.reason}, aggregate_type="technique_run", aggregate_id=ap.run_id)
                return
            # DA-01 (2026-09-14 re-review): FINAL admission on the price and quantity that will be sent -
            # the refreshed spread/IV warnings, the premium caps and the REMAINING daily loss budget are
            # judged again here, after every price/quantity change, immediately before dispatch
            blocked = await self._admit_option_entry(ap, trade, contract, qty=int(qty))
            if blocked:
                if await self._entry_blocked(ap, trade, contract, blocked) != "shares":
                    return
                use_options = False
        if use_options:
            limit = round(float(contract.get("ask") or contract.get("mid") or 0), 2)
            if limit <= 0:
                trade.status = "failed"
                trade.reason = "contract has no ask price"
                return
            cap = None
            with contextlib.suppress(Exception):
                cap = await self._hook("entry_limit_cap", self.entry_limit_cap(ap, trade, contract))
            if cap and limit > float(cap):
                # never chase (ARM-GAPS C1): rest at the trader's price - T4.1
                # cancels an unfilled entry, and a multi-day plan rolls the level
                self._log(ap, "entry_capped",
                          f"{trade.trigger_id}: ask {limit:.2f} is above the never-chase cap "
                          f"{float(cap):.2f} - resting the entry at the cap", trigger=trade.trigger_id)
                limit = round(float(cap), 2)
            order_symbol, sec_type = contract["symbol"], "OPT"
            trade.instrument, trade.multiplier = "options", 100.0
        else:
            qty = await self._size(ap, trade)
            if frac < 1.0:
                qty = float(max(1, int(qty * frac))) if qty >= 1 else qty
            if cfg.premium_budget > 0 and trade.entry > 0:
                # the plan's dollar budget survives the shares fallback
                # (ARM-GAPS B4): a tip whose option was unbuyable must not become
                # a risk-%-sized share position several times its budget
                afford = int(cfg.premium_budget // max(trade.entry, 0.01))
                if afford < 1:
                    trade.status = "skipped"
                    trade.reason = (f"the ${cfg.premium_budget:,.0f} plan budget cannot buy one share "
                                    f"at {trade.entry:.2f} — not sent")
                    self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
                    return
                if qty > afford:
                    self._log(ap, "sized",
                              f"{trade.trigger_id}: shares capped {qty:g} -> {afford} by the "
                              f"${cfg.premium_budget:,.0f} plan budget", trigger=trade.trigger_id)
                    qty = float(afford)
            limit = round(trade.entry * (1 + cfg.slippage_pct / 100), 2)
            # 2026-10-05 (Tips v0.9 V1.1): the technique may size the share entry through its BOOK's own sizing (the
            # Tips bound-book budget / capital cap / slots / risk %). Base hook = unchanged qty (EM/Team2 untouched).
            try:
                sized_qty, size_why = await self._hook("size_entry_shares",
                                                       self.size_entry_shares(ap, trade, float(qty), float(limit)))
            except Exception as exc:  # noqa: BLE001 - a broken sizer refuses (fail closed on a money path)
                log.exception("size_entry_shares hook failed")
                sized_qty, size_why = 0.0, f"book sizing failed: {type(exc).__name__}: {exc}"
            if size_why and (sized_qty is None or float(sized_qty) < 1):
                trade.status = "skipped"
                trade.reason = size_why
                self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "book_sizing",
                    "reason": trade.reason}, aggregate_type="technique_run", aggregate_id=ap.run_id)
                return
            if sized_qty is not None and float(sized_qty) < qty:
                self._log(ap, "sized", f"{trade.trigger_id}: shares {qty:g} -> {float(sized_qty):g} by the book's "
                          f"sizing{(' (' + size_why + ')') if size_why else ''}", trigger=trade.trigger_id)
                qty = float(sized_qty)
            # 2026-09-24 (HOOD 09:31): the RiskGate values a new position at the quote MID, the sizer at the limit - after a
            # fast bar the mid was above the limit and 40 shares came out at 50.2% of equity against the 50% cap. Size
            # against the higher of the two so the gate's own arithmetic admits what is sent.
            afford, basis = await self._shares_position_cap(ap, self._cap_reference(ap, limit))
            if afford is not None and qty > afford:
                # size DOWN to what the book's own caps admit instead of sending a refusal (2026-09-15)
                if afford < 1:
                    trade.status = "skipped"
                    trade.reason = f"one share at {limit:.2f} exceeds the position cap {basis} - not sent"
                    self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
                    await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                        "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "size_zero",
                        "reason": trade.reason}, aggregate_type="technique_run", aggregate_id=ap.run_id)
                    return
                self._log(ap, "sized", f"{trade.trigger_id}: shares capped {qty:g} -> {afford} by the position cap {basis}",
                          trigger=trade.trigger_id)
                qty = float(afford)
            if qty < 1:
                trade.status = "skipped"
                trade.reason = "size rounds to 0 shares at this risk % — not sent"
                self._log(ap, "skipped", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
                return
            order_symbol, sec_type = ap.symbol, "STK"
            trade.order_symbol = ap.symbol
            trade.instrument, trade.multiplier = "shares", 1.0
        trade.qty = qty
        trade.limit_price = limit
        trade.timing["admissionTs"] = now_ms()
        # first-sale-v1 (2026-09-18): the technique's first-sale record at the FINAL quantity/price. Base hook = off
        # (other desks unchanged). `observe` journals the record; only `enforce` may refuse - never an exit path.
        fs_why = await self._first_sale_check(ap, trade, qty, limit)
        if fs_why:
            await self._refuse_entry(ap, trade, fs_why, stage="first_sale", detail=trade.timing.get("firstSale"))   # the durable refusal record
            return
        # R2: re-judged after sizing/pricing, immediately before the intent is written
        gate = await self._entry_gated(ap, trade, "order")
        if gate:
            await self._refuse_entry(ap, trade, gate, stage="order")
            return
        trade.status = "submitting"
        intent = OrderIntent(portfolio_id=cfg.portfolio_id, symbol=order_symbol, sec_type=sec_type, side="BUY",
                             qty=qty, order_type="LMT", limit_price=limit, tif="DAY", source="technique", technique_id=self.TECHNIQUE_ID)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ORDER_INTENT, {
            "runId": ap.run_id, "symbol": ap.symbol, "orderSymbol": order_symbol, "secType": sec_type,
            "trigger": trade.trigger_id, "side": "BUY", "qty": qty, "limitPrice": limit, "entry": trade.entry,
            "stop": trade.stop, "targets": trade.targets, "portfolioId": cfg.portfolio_id, "riskPct": cfg.risk_pct,
            "contract": trade.contract, "quoteRefresh": getattr(trade, "quote_refresh", None),
            "decision": trade.decision, "fireDecisionMode": trade.timing.get("policy"),
            "timing": {**dict(trade.timing), "submitTs": now_ms()}},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
        trade.timing["submitTs"] = now_ms()
        self._log(ap, "entry_submit", f"{trade.trigger_id}: BUY {qty:g} {'contract(s) ' + (trade.contract or {}).get('display', order_symbol) if sec_type == 'OPT' else 'sh'} LMT {limit:.2f}",
                  trigger=trade.trigger_id)
        guard = self._entry_guard(ap, trade, trade.contract if sec_type == "OPT" else None, qty, limit)
        result = await self._place_with_retry(ap, trade, intent, stage="entry", before_submit=guard)
        if result is None:
            return
        trade.entry_order_id = result.get("id")
        if trade.entry_order_id:
            self.register_order(trade.entry_order_id, (ap.run_id, trade.trigger_id))
        status = result.get("status")
        if status in ("REJECTED_RISK", "REJECTED"):
            rr = str(result.get("rejectReason") or "")
            if "entry gate:" in rr:
                # E: the technique's time predicate refused inside OrderManager (after its last await) — recorded
                # as a skipped opportunity with its decision time, never as a strategy refusal
                await self._refuse_entry(ap, trade, rr.split("entry gate:", 1)[1].strip(), stage="submit")
                return
            trade.status = "failed"
            trade.reason = result.get("rejectReason") or status
            trade.errors.append(trade.reason)
            # PLTR 2026-09-03 09:34: the pick priced the put at 2.14, seconds
            # later the live mid was 1.97 and the collar refused — the market
            # had moved TOWARD the buyer. One retry at the live ask, only when
            # that ask is BELOW the refused limit (cheaper is never a chase;
            # dearer is, and stays refused). Never loops: one retry per fire.
            collar = "from mid" in trade.reason or "from last" in trade.reason  # price_collar's two detail shapes
            if collar and not getattr(trade, "_collar_retried", False):
                trade._collar_retried = True
                q = self.engine.quotes.get(order_symbol)
                new_limit = round(float(q.ask), 2) if q is not None and q.ask and q.ask > 0 else None
                if new_limit and new_limit < limit and not await self._entry_gated(ap, trade, "retry"):
                    self._log(ap, "entry_reprice",
                              f"{trade.trigger_id}: collar refused {limit:.2f} but the market came to us "
                              f"— retrying once at the live ask {new_limit:.2f}", trigger=trade.trigger_id)
                    trade.status = "submitting"
                    trade.limit_price = new_limit
                    intent2 = OrderIntent(
                        portfolio_id=cfg.portfolio_id, symbol=order_symbol, sec_type=sec_type,
                        side="BUY", qty=qty, order_type="LMT", limit_price=new_limit, tif="DAY",
                        source="technique", technique_id=self.TECHNIQUE_ID)
                    guard2 = self._entry_guard(ap, trade, trade.contract if sec_type == "OPT" else None, qty, new_limit)
                    result2 = await self._place_with_retry(ap, trade, intent2, stage="entry", before_submit=guard2)
                    if result2 is not None:
                        trade.entry_order_id = result2.get("id") or trade.entry_order_id
                        if result2.get("id"):
                            self.register_order(result2["id"], (ap.run_id, trade.trigger_id))
                        status2 = result2.get("status")
                        if status2 in ("FILLED", "PARTIALLY_FILLED"):
                            await self.on_order_update(result2)
                            return
                        if status2 not in ("REJECTED_RISK", "REJECTED"):
                            trade.status = "working"
                            self._log(ap, "entry_working",
                                      f"{trade.trigger_id}: order {trade.entry_order_id[:8]} {status2} "
                                      f"(collar reprice)", trigger=trade.trigger_id, orderId=trade.entry_order_id)
                            return
                        trade.status = "failed"
                        trade.reason = result2.get("rejectReason") or status2
                        trade.errors.append(trade.reason)
            self._log(ap, "entry_rejected", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id)
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "stage": "entry",
                "status": status, "reason": trade.reason, "orderId": trade.entry_order_id},
                aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
        elif status in ("FILLED", "PARTIALLY_FILLED"):
            await self.on_order_update(result)
        else:
            trade.status = "working"
            self._log(ap, "entry_working", f"{trade.trigger_id}: order {trade.entry_order_id[:8]} {status}",
                      trigger=trade.trigger_id, orderId=trade.entry_order_id)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ORDER_RESULT, {
            "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "stage": "entry",
            "orderId": trade.entry_order_id, "status": status, "reason": result.get("rejectReason")},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)

    def _entry_guard(self, ap: ArmedPlan, trade: Trade, contract: dict | None, qty: float, limit: float):
        """FA-01 (2026-09-14): the SYNCHRONOUS final entry predicate OrderManager runs after its last await
        and immediately before `executor.submit` (`place(..., before_submit=)`). It re-judges, over the
        runner's current owned state, what `_admit_option_entry` judged earlier: the remaining daily loss
        budget (another trade in the plan may have closed while the entry awaited persistence) and the
        cached contract quality evidence. It never resizes: a changed quantity or price needs a fresh
        submission. Returns None or raises; reduce-only exits never pass through it."""
        cfg = ap.config

        def guard() -> None:
            # first-sale-v2 (IR-01): the admission is RE-DECIDED here - after every await and retry, on the final quantity
            # and limit and the current validated evidence. Base hook = None; entry-only (exits never reach this guard).
            fs = self.first_sale_final(ap, trade, qty, limit)
            if fs:
                raise RuntimeError(f"entry gate: {fs}")
            if contract is not None:
                # FC-01 (closure review 2026-09-14): the CURRENT cached NBBO for the order symbol, judged by the
                # technique's pure policy - never the captured warning list alone (a new OPRA print can widen
                # the book while the order awaits persistence; the ask, size and budget are unchanged)
                sym = str(contract.get("symbol") or trade.order_symbol or "")
                why = self.judge_entry_quote(ap, trade, contract, self.engine.quotes.get(sym) if sym else None)
                if why:
                    raise RuntimeError(f"final entry guard: {why}")
            limit_d = float(cfg.daily_loss_limit or 0.0)
            # the day-budget predicate is the one F33 already enforces for OPTION entries; a share entry has
            # never been budget-gated before the fill (its loss halt judges the open position), and the
            # guard does not widen policy - it only makes the existing option check final
            if limit_d > 0 and trade.instrument == "options":
                used = -(self._net_realized(ap) + min(0.0, self._unrealized(ap)))
                left = limit_d - max(0.0, used)
                prem_stop = float(self.rt("premium_stop_pct", 50.0) or 0)
                at_risk = float(qty) * float(limit) * float(trade.multiplier or 100.0) * (prem_stop / 100.0 if 0 < prem_stop < 100 else 1.0)
                if at_risk > left + 1e-9:
                    raise RuntimeError(f"final entry guard: this entry risks ~${at_risk:,.0f} but only ${left:,.0f} "
                                       f"of the ${limit_d:,.0f} daily loss limit is left (F33)")
        return guard

    async def _place_with_retry(self, ap: ArmedPlan, trade: Trade, intent, *, stage: str, before_submit=None) -> dict | None:
        """Submit through OrderManager; retry only transient transport errors
        (never a risk rejection), journaling every attempt.

        E (2026-09-14): every transport RETRY of a new entry is a new submission — it is judged on the wall clock
        again (`entry_gate`, stage `retry`) before it is sent, and the technique's synchronous time predicate
        (`entry_guard_predicate`) is composed into the `before_submit` guard OrderManager runs after its last
        await, so the cutoff cannot be crossed inside the manager either. Exits and cancels never pass here.
        F: an exception past the venue hand-off (`SubmitUncertain`, or a timeout at the terminal attempt) is an
        UNKNOWN outcome — the trade stays `submitting` with its exposure reserved and is never retried as a fresh
        order; only a confirmed zero-fill is a failure."""
        from ..orders import SubmitUncertain
        cfg = ap.config
        with contextlib.suppress(Exception):                # hook: experiment / policy identity on the ORDER row (base = none)
            extra = [str(x)[:60] for x in (self.order_tags(ap) or [])]
            if extra:
                intent.tags = [*list(getattr(intent, "tags", None) or []), *[x for x in extra if x not in (intent.tags or [])]]
        attempt = 0
        money_entry = stage == "entry" and cfg.mode in ("proposal", "auto")

        def composed() -> None:
            if money_entry:
                why = self.entry_guard_predicate(ap, trade)
                if why:
                    raise RuntimeError(f"entry gate: {why}")
            if before_submit is not None:
                before_submit()

        while True:
            if attempt and money_entry:
                why = await self._entry_gated(ap, trade, "retry")
                if why:
                    await self._refuse_entry(ap, trade, why, stage="retry")
                    return None
            try:
                return await self.engine.orders.place(intent, before_submit=composed)
            except Exception as exc:
                msg = f"{type(exc).__name__}: {exc}"
                uncertain = isinstance(exc, (SubmitUncertain, TimeoutError, asyncio.TimeoutError))
                transient = (not isinstance(exc, SubmitUncertain)) and any(k in msg.lower() for k in TRANSIENT_ERRORS)
                trade.errors.append(f"{stage}: {msg}")
                attempt += 1
                trade.retries = attempt
                retrying = transient and attempt <= cfg.max_retries
                self._log(ap, f"{stage}_error", f"{trade.trigger_id}: {msg}" + (" — retrying" if retrying else ""),
                          trigger=trade.trigger_id, attempt=attempt, uncertain=uncertain and not retrying)
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                    "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "stage": stage,
                    "error": msg, "attempt": attempt, "retrying": retrying, "uncertain": uncertain and not retrying,
                    "orderId": getattr(exc, "order_id", None)},
                    aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
                if retrying:
                    await asyncio.sleep(min(2.0 * attempt, 5.0))
                    continue
                if stage == "entry":
                    if uncertain:
                        trade.status = "submitting"
                        trade.submit_uncertain = True
                        trade.reason = f"submission outcome unknown — exposure reserved until the venue's records reconcile it: {msg}"
                        oid = getattr(exc, "order_id", None)
                        if oid:
                            trade.entry_order_id = str(oid)
                            self.register_order(trade.entry_order_id, (ap.run_id, trade.trigger_id))
                        self._log(ap, "entry_uncertain", f"{trade.trigger_id}: {trade.reason}", trigger=trade.trigger_id, orderId=oid)
                        with contextlib.suppress(Exception):
                            await self._alert(ap, f"{trade.trigger_id}: {trade.reason}", stage="entry")
                    else:
                        trade.status = "failed"
                        trade.reason = msg
                await self._persist(ap)
                self._publish(ap, f"{stage}_error")
                return None

    async def _manage(self, ap: ArmedPlan, tr: Trade, bar: Bar, close_ms: int, *, journal: bool) -> None:
        """Exits on closed bars, via the shared reduce-only exit path
        (`execution.exits`): stop first, then the 30/40/15 ladder, then a flatten
        before the close — one exit per bar. A working exit that has not filled
        within a couple of bars (a stale bid in a falling market) is cancelled and
        re-sent at market so a stop can never sit un-filled while the trade bleeds."""
        if not journal:
            return
        if tr.handoff_pending:
            # the durable manager is claiming this fill (ARM-GAPS B5): no session
            # exit may race the adopt — the handoff either pops the trade or
            # clears the flag on failure, and the flatten resumes next bar
            return
        tr.single_exit = ap.config.single_contract_exit
        # 1) re-price a stuck working exit before deciding anything new
        idx = ap.bar_index - 1
        stale = stale_working_exit(tr, idx, reprice_bars=EXIT_REPRICE_BARS)
        if stale is not None:
            with contextlib.suppress(Exception):
                await self.engine.orders.cancel(stale["orderId"])
            stale["status"] = "CANCELLED"
            self._log(ap, "exit_reprice", f"{tr.trigger_id}: {stale['kind']} not filled in {EXIT_REPRICE_BARS} bars — re-sending at market",
                      trigger=tr.trigger_id, kind=stale["kind"])
            await self._exit(ap, tr, stale["kind"], float(stale.get("qty") or tr.remaining), journal=True, force_market=True)
            return
        decision = plan_exit(tr, bar, close_ms=close_ms,
                             flatten_minutes=ap.config.flatten_minutes_before_close,
                             ladder=EXIT_LADDER, single_exit=ap.config.single_contract_exit,
                             stop_on="close" if self.rules().stop_on_close else "low",
                             direction=tr.direction,
                             scratch_r=float(getattr(self.rules(), "scratch_r", 0.0) or 0.0),
                             scratch_trim=float(getattr(self.rules(), "scratch_trim", 0.5)),
                             scratch_only_far_tp1=bool(getattr(self.rules(), "scratch_only_far_tp1", False)),
                             far_tp1_r=float(getattr(self.rules(), "far_tp1_r", 3.0)))
        self._shadow_enqueue(ap, self._reclaim_signal(ap, tr, bar))      # P-06 signal + first sample; never awaited here
        if decision is None and await self._runner_protect(ap, tr, bar):
            return
        if decision is None:
            # a single-contract position may need to advance its trim counter without an order -
            # but NEVER while an exit is working/unresolved (DA-02, 2026-09-14): a pending or later
            # cancelled order must not consume a target the position has not actually executed
            if tr.pending_exit_qty > 1e-9:
                return
            hit = ((bar.low <= tr.targets[tr.trims_done]) if tr.direction == "short"
                   else (bar.high >= tr.targets[tr.trims_done])) if tr.trims_done < len(tr.targets) else False
            if hit and tr.instrument == "options" and tr.filled_qty < 3:
                tr.trims_done += 1
            return
        if decision.kind == "scratch":
            old_stop = tr.stop
            tr.scratched = True
            tr.stop = float(tr.entry)
            self._log(ap, "scratch", f"{tr.trigger_id}: {decision.reason} (stop {old_stop:.4f} -> {tr.stop:.4f})",
                      trigger=tr.trigger_id)
            if decision.qty >= 1:
                await self._exit(ap, tr, "scratch", decision.qty, journal=True, reason=decision.reason)
            await self._persist(ap)
            return
        tr.trims_done = decision.new_trims_done
        if decision.qty >= 1:
            await self._exit(ap, tr, decision.kind, decision.qty, journal=True, reason=decision.reason)

    async def _runner_protect(self, ap: ArmedPlan, tr: Trade, bar: Bar) -> bool:
        """P-06 `tp1-reclaim-runner-exit-v1` as an EXECUTED exit, only where the technique's hook says so for THIS plan's book
        (base = off; EM = its experimental Practice book). Frozen rule: after a CONFIRMED TP1 fill, the first completed bar
        that closes back through the saved TP1 exits the WHOLE remainder. Precedence: it is reached only when the production
        decision for this bar is None - a stop, a flatten, a scratch or a target exit always goes first - and never while an
        exit is working (pending quantity is never sold twice). Reduce-only through the normal exit path and RiskGate."""
        try:
            if self.runner_protection_policy(ap) != "execute":
                return False
            if tr.status != "open" or tr.remaining <= 0 or tr.pending_exit_qty > 1e-9:
                return False
            if not any(x.get("kind") == "tp1" and float(x.get("filledQty") or 0) > 0 for x in tr.exits):
                return False
            if any(x.get("kind") == "runner_protect" for x in tr.exits):
                return False                                  # once per trade; a failed exit is the watchdog's to retry
            tp1 = float(tr.targets[0]) if tr.targets else None
            if not tp1_reclaim_signal(tr.direction, tp1, bar.close):
                return False
        except Exception:                                     # noqa: BLE001 - a policy fault never blocks the production path
            log.exception("runner protection check failed")
            return False
        qty = float(int(tr.remaining - tr.pending_exit_qty))
        if qty < 1:
            return False
        # no extra trade field: the persisted `exits` list (kind `runner_protect`) IS the once-per-trade record and survives a restart
        await self._exit(ap, tr, "runner_protect", qty, journal=True,
                         reason=f"P-06 tp1-reclaim-runner-exit-v1: bar closed {bar.close:.4f} back through TP1 {tp1:.4f} after a confirmed TP1 fill")
        await self._persist(ap)
        return True

    def _reclaim_signal(self, ap: ArmedPlan, tr: Trade, bar: Bar) -> list[dict]:
        """P-06 (re-review 2026-09-17): on the first completed bar whose close is back through the saved TP1 after a
        CONFIRMED TP1 fill, persist the causal SIGNAL on the trade (once; survives a restart) and take the first sample
        of the remaining quantity's contract NBBO. The quote watch (`_shadow_capture`) then keeps seeking the first
        fresh, adequately covered quote on later observations; an unscorable sample is raw evidence only. Pending exit
        / stop precedence: a signal is never set while an exit is working, and every observation carries the shadow
        disposition. Pure capture; the caller enqueues. Research only - no exit is placed from it."""
        try:
            if getattr(tr, "reclaim_signal", None):
                return []                                            # already signalled: the quote watch owns the seeking
            if not self._shadow_enabled(ap) or tr.status != "open" or tr.remaining <= 0 or tr.pending_exit_qty > 1e-9:
                return []
            if not any(x.get("kind") == "tp1" and float(x.get("filledQty") or 0) > 0 for x in tr.exits):
                return []
            tp1 = float(tr.targets[0]) if tr.targets else None
            if not tp1_reclaim_signal(tr.direction, tp1, bar.close):
                return []
            now_ms = int(getattr(self, "_now_ms", lambda: int(time.time() * 1000))())     # wall clock; tests pin it
            tr.reclaim_signal = {"barTs": int(bar.ts), "signalTs": int(bar.ts) + 60000, "close": float(bar.close), "tp1": tp1,
                                 "remaining": float(tr.remaining), "setAt": now_ms, "rule": "tp1-reclaim-runner-exit-v1"}
            self._log(ap, "reclaim_signal", f"{tr.trigger_id}: P-06 signal - bar {bar.ts} closed {bar.close:.4f} back through TP1 {tp1:.4f} "
                      f"(remaining {tr.remaining:g}); seeking the first covered contract quote (research only)", trigger=tr.trigger_id)
            q = self.engine.quotes.get(ap.symbol)
            seen = self.__dict__.setdefault("_shadow_seen", set())
            prem_pct = float(self.rt("premium_stop_pct", 50.0) or 0)
            basis = str(self.rt("premium_stop_basis", "bid") or "bid")
            out: list[dict] = []
            self._shadow_capture_rung(ap, tr, q, now_ms, 0.0, float(bar.close), int(bar.ts) + 60000, 0.0, seen, prem_pct, basis,
                                      0, "tp1-reclaim", float(tr.remaining), out, hit_override=True)
            for p in out:
                p["signal"] = dict(tr.reclaim_signal)
            return out
        except Exception:      # research capture must never disturb the exit path
            return []

    # F129: the five authorities an exit can actually have. `decidedBy` stays granular (which code
    # path); `authority` is the category a reader groups on, and is the handoff's own vocabulary.
    AUTHORITY = {
        "model_only_observation": "model-only observation",   # the model said sell; nothing was sold
        "held_contract": "live premium stop",                 # the held contract's own fill and quote
        "live_quote_watch": "live premium stop",              # the 2 s protective watch, same convention
        "model_structural": "structural stop",                # the S1 candle stop, read off the underlying
        "present_time_structural": "structural stop",         # the same rule applied on the current close
        "model_tp3": "target",
        "model_flatten": "clock exit",
        "clock_flatten": "clock exit",
        "live_target": "target",                              # F130: the plan target on the underlying's fresh print
        "quote_stop_watch": "structural stop",                # F130: the underlying decisively through the stop, intra-minute
    }

    def premium_stop_authority_record(self, tr: Trade, price: float | None, quote: dict, *, stop_pct: float,
                                      source: str, confirmed: bool, why: str = "",
                                      model: dict | None = None) -> dict:
        """F129: what a monetary premium decision was actually decided on — the fill the desk paid, the
        live quote and its source timestamp, the return that follows from the two, and the configured
        threshold. A pricing model's own numbers ride along under `model`, as a diagnostic, never as
        the basis. Convention: the same raw fill-to-quote comparison `premium_stop_breach` applies."""
        paid = float(getattr(tr, "avg_fill", 0) or 0)
        pct = round((float(price) - paid) / paid * 100.0, 1) if (paid > 0 and price is not None) else None
        rec = {"authority": self.AUTHORITY.get(source, source), "decidedBy": source,
               "confirmed": bool(confirmed), "thresholdPct": float(stop_pct),
               "fillBasis": paid or None, "quote": quote, "livePrice": price, "returnPct": pct,
               "convention": f"{quote.get('basis') or 'bid'} vs fill, fees excluded (premium_stop_breach)"}
        if why:
            rec["why"] = why
        if model is not None:
            rec["model"] = model                 # diagnostics only - explicitly separate from the authority
        return rec

    async def _exit(self, ap: ArmedPlan, tr: Trade, kind: str, qty: float, *, journal: bool,
                    force_market: bool = False, reason: str = "", authority: dict | None = None) -> None:
        qty = float(int(qty))
        if qty < 1 or tr.remaining <= 0:
            return
        # never commit more than what is still un-exited (avoid overselling)
        available = tr.remaining - tr.pending_exit_qty
        qty = min(qty, available)
        if qty < 1:
            return
        cfg = ap.config
        snap_kind = _book_snap_family(kind)
        self._book_snap(f"pre_{snap_kind}", ap, tr, kind)  # ED-04: pure capture + put_nowait BEFORE the exit; never awaited
        bid = None
        if tr.instrument == "options" and tr.order_symbol:
            q = self.engine.quotes.get(tr.order_symbol)
            bid = float(q.bid) if q is not None and q.bid > 0 else None
        symbol = tr.order_symbol if tr.instrument == "options" and tr.order_symbol else ap.symbol
        intent = reduce_only_exit_intent(portfolio_id=cfg.portfolio_id, symbol=symbol, sec_type=tr.sec_type,
                                         qty=qty, bid=bid, force_market=force_market, source="technique", technique_id=self.TECHNIQUE_ID)
        rec = {"kind": kind, "qty": qty, "orderId": None, "status": None, "filledQty": 0.0, "price": None,
               "ts": int(time.time() * 1000), "barIndex": ap.bar_index - 1}
        tr.exits.append(rec)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_EXIT, {
            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tr.trigger_id, "kind": kind, "qty": qty,
            "remainingBefore": tr.remaining, "stop": tr.stop, "targets": tr.targets, "reduceOnly": True,
            "orderType": intent.order_type, "reason": reason,
            **({"authority": authority} if authority else {})},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
        self._log(ap, "exit_submit", f"{tr.trigger_id}: {kind} SELL {qty:g} {intent.order_type} (reduce-only)",
                  trigger=tr.trigger_id, kind=kind)
        result = await self._place_with_retry(ap, tr, intent, stage=f"exit:{kind}")
        self._book_snap(f"post_{snap_kind}", ap, tr, kind)  # ED-04: after the exit was sent (the pending quantity is now reserved)
        if result is None:
            rec["status"] = "ERROR"
            return
        rec["orderId"] = result.get("id")
        rec["status"] = result.get("status")
        if rec["orderId"]:
            tr.exit_order_ids.append(rec["orderId"])
            self.register_order(rec["orderId"], (ap.run_id, tr.trigger_id))
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_ORDER_RESULT, {
            "runId": ap.run_id, "symbol": ap.symbol, "trigger": tr.trigger_id, "stage": f"exit:{kind}",
            "orderId": rec["orderId"], "entryOrderId": tr.entry_order_id,       # durable exit -> trade-instance link (R2-01)
            "status": rec["status"], "reason": result.get("rejectReason")},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=cfg.portfolio_id)
        if rec["status"] in ("REJECTED", "REJECTED_RISK"):
            rec["error"] = result.get("rejectReason")
            tr.errors.append(f"exit {kind}: {rec['error']}")
            self._log(ap, "exit_failed", f"{tr.trigger_id}: {kind} rejected — {rec['error']}", trigger=tr.trigger_id)
            await self._alert(ap, f"{tr.trigger_id}: exit {kind} REJECTED — {rec['error']} "
                              f"(position still open; watchdog will retry)", stage="exit_failed")
        elif rec["status"] in ("FILLED", "PARTIALLY_FILLED"):
            await self.on_order_update(result)
        await self._persist(ap)
        self._publish(ap, "exit_submit")

    # ---------------------------------------------------------------- housekeeping
    def _publish(self, ap: ArmedPlan, what: str) -> None:
        self.engine.bus.publish(topics.TECHNIQUE, {"kind": "armed", "event": what, "armed": self._snapshot(ap)})


    async def _run_preopen(self, ap: ArmedPlan) -> None:
        """The pre-open judgement, orchestrated (and journaled) by the runner: the
        technique's `preopen_check` hook says keep | replan(reference); a replan asks
        `build_replacement_plan` for a fresh run and this method swaps the plans.
        Hooks stay judgement-only — every journal entry and alert happens here, so
        the event shapes are the same for every technique."""
        q = self.engine.quotes.get(ap.symbol)
        now_ms = int(time.time() * 1000)
        last = float(q.last) if q is not None and q.last and q.last > 0 else 0.0
        fresh = q is not None and (now_ms - q.ts) <= 15 * 60_000
        if last <= 0 or not fresh:
            self._log(ap, "preopen_check", "no fresh pre-market print — nothing to judge before the open")
            return
        v = await self._hook("preopen_check", self.preopen_check(ap, last))
        if not v:
            return
        rows, prev, pct = v.get("rows") or [], float(v.get("reference") or 0), float(v.get("gapPct") or 0)
        summary = ", ".join(f"{r['trigger']} {r['verdict']}" for r in rows) or "no live triggers"
        self._log(ap, "preopen_check",
                  f"pre-market {last:.2f} vs {prev:.2f} ({pct:+.2f}%): {summary}", rows=rows, premarket=last)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_PREOPEN, {
            "runId": ap.run_id, "symbol": ap.symbol, "planFor": ap.plan_for, "premarket": last,
            "reference": prev, "gapPct": round(pct, 3), "triggers": rows, "replan": bool(v.get("replan"))},
            aggregate_type="technique_run", aggregate_id=ap.run_id, portfolio_id=ap.config.portfolio_id)
        if not v.get("replan"):
            return
        # every trigger would die at the open: ask the technique for a plan around the actual price
        try:
            run = await self._hook("build_replacement_plan", self.build_replacement_plan(ap, reference_price=last))
        except Exception as exc:
            await self._alert(ap, f"pre-open re-plan failed ({exc}) — keeping the evening plan", level="warning",
                              stage="preopen")
            return
        new_plan = ((run or {}).get("result") or {}).get("plan") or {}
        n_valid = int(new_plan.get("validTriggers") or 0)
        if not run or run.get("status") != "done" or n_valid <= 0:
            self._log(ap, "preopen_replan_empty",
                      f"re-plan at {last:.2f} found no tradeable level — keeping the evening plan "
                      f"(its triggers will void at the open)", runId=(run or {}).get("id"))
            return
        cfg = ap.config
        old_id = ap.run_id
        await self.disarm(old_id, reason=f"pre-open re-plan: pre-market {last:.2f} ({pct:+.2f}%) killed every trigger")
        try:
            await self.arm(run["id"], ArmConfig.from_dict(cfg.to_dict()))
        except Exception as exc:
            await self._alert(ap, f"pre-open re-plan built {run.get('id', '?')[:8]} but arming it failed: {exc}",
                              level="critical", stage="preopen")
            return
        new_ap = self._armed.get(run["id"])
        if new_ap is not None:
            new_ap.preopen_done = True
            # C3b (2026-09-12): the evening triggers ride along. IBIT 09-11: the re-plan on a +0.68%
            # print discarded a reject that paid +4.8R. The carried trackers keep their own gap
            # judgement at 09:30 (a level the open really gaps through still voids).
            if bool(self.rt("preopen_keep_triggers", True)):
                carried = 0
                for tid, tr in list(ap.trackers.items()):
                    if tr.status not in ("waiting", "observed") or not tr.trigger.get("valid", True):
                        continue
                    nid = f"e_{tid}"
                    if nid in new_ap.trackers:
                        continue
                    tr.trigger = dict(tr.trigger)
                    tr.trigger["id"] = nid
                    tr.trigger["carriedFrom"] = old_id
                    tr.status = "waiting"
                    new_ap.trackers[nid] = tr
                    with contextlib.suppress(Exception):
                        new_ap.plan.setdefault("triggers", []).append(tr.trigger)
                    carried += 1
                if carried:
                    self._log(new_ap, "preopen_carried",
                              f"{carried} evening trigger(s) kept alongside the re-plan (C3b); "
                              f"the open judges each on its own", parentRunId=old_id)
            self._log(new_ap, "preopen_replanned",
                      f"replaces {old_id[:8]}: {n_valid} trigger(s) around the pre-market price {last:.2f}",
                      parentRunId=old_id)
        await self.engine.journal.append(ev.TECHNIQUE_PLAN_REPLANNED, {
            "runId": run["id"], "parentRunId": old_id, "symbol": ap.symbol, "planFor": ap.plan_for,
            "premarket": last, "reference": prev, "gapPct": round(pct, 3), "validTriggers": n_valid},
            aggregate_type="technique_run", aggregate_id=run["id"], portfolio_id=cfg.portfolio_id)
        self.engine.bus.publish(topics.TECHNIQUE, {
            "kind": "alert", "level": "info",
            "text": f"{ap.symbol}: pre-open re-plan — {n_valid} trigger(s) around {last:.2f} ({pct:+.2f}% vs close)",
            "runId": run["id"], "symbol": ap.symbol})

    async def on_heartbeat(self) -> None:
        """Auto-arm configured symbols at the open; mark stale plans; publish a
        heartbeat snapshot every minute so the dashboard's numbers stay live.
        Runs on the shared SessionListener heartbeat (every 60 s)."""
        s = self.engine.settings
        stale_s = int(self.rt("stale_seconds", 180))
        now = dt.datetime.now(ET)
        now_ms = int(time.time() * 1000)
        in_session = now.weekday() < 5 and (9 * 60 + 30) <= now.hour * 60 + now.minute < 16 * 60
        if now.weekday() < 5 and self.preopen_due(now):     # hook (EM: 09:25 pre-market judgement / re-plan)
            for ap in list(self._armed.values()):
                if ap.plan_for == now.strftime("%Y-%m-%d") and ap.status == "armed" and not ap.preopen_done:
                    ap.preopen_done = True
                    try:
                        await self._run_preopen(ap)
                    except Exception:
                        log.exception("pre-open check failed for %s", ap.symbol)
        # Daily hook-stats roll-up (EM team #6): after the close, journal per-hook
        # latency/error counters so "which hook, how often, how slow" is a query
        if (now.weekday() < 5 and now.hour * 60 + now.minute >= 16 * 60 + 5
                and self._hook_stats and getattr(self, "_hook_stats_day", "") != now.strftime("%Y-%m-%d")):
            self._hook_stats_day = now.strftime("%Y-%m-%d")
            with contextlib.suppress(Exception):
                await self.engine.journal.append(ev.TECHNIQUE_HOOK_STATS, {
                    "technique": self.TECHNIQUE_ID, "date": self._hook_stats_day, "hooks": self.hook_stats()})
            self._hook_stats.clear()
        # Clock-driven close (2026-08-27, EM team): expiry and the scorecard must not
        # depend on the 15:59 bar arriving — a feed outage at the close would
        # otherwise leave plans armed and unscored (08-26). 16:05 ET, by the clock.
        if now.weekday() < 5 and now.hour * 60 + now.minute >= 16 * 60 + 5:
            today_str = now.strftime("%Y-%m-%d")
            for ap in list(self._armed.values()):
                if ap.plan_for == today_str and ap.status in ("armed", "paused"):
                    self._log(ap, "session_closed_clock",
                              "16:05 ET and the closing bar never arrived — closing by the clock")
                    try:
                        await self._end_session(ap, journal=True,
                                                reason="session closed (clock — no closing bar seen)")
                    except Exception:
                        log.exception("clock-driven close failed for %s", ap.symbol)
        boot_ms = int(getattr(self, "_restored_ms", 0) or 0)
        for ap in list(self._armed.values()):
            # stale only when neither the last bar NOR the boot is recent
            if in_session and ap.plan_for == now.strftime("%Y-%m-%d") and ap.last_bar_ts \
                    and now_ms - max(ap.last_bar_ts, boot_ms) > stale_s * 1000 and not ap.stale:
                ap.stale = True
                self._log(ap, "stale", f"no closed bar for {stale_s}s — triggers idle until bars resume; "
                                       "exits keep working on quotes")
                if any(t.remaining > 0 for t in ap.trades.values()):
                    await self._alert(ap, f"data went stale while holding a position — exits keep working "
                                      f"on quotes, but watch it (no closed bar for {stale_s}s)",
                                      level="warning", stage="stale_data")
                await self.engine.journal.append(ev.TECHNIQUE_PLAN_ERROR, {
                    "runId": ap.run_id, "symbol": ap.symbol, "stage": "data", "error": "stale bars",
                    "lastBarTs": ap.last_bar_ts}, aggregate_type="technique_run", aggregate_id=ap.run_id)
            if ap.status in ("armed", "paused"):
                self._publish(ap, "heartbeat")
        syms = [] if bool(self.rt("paused", False)) else [str(x).upper() for x in self.rt("auto_symbols", [])]
        if syms and bool(self.rt("enabled", True)):
            today = now.strftime("%Y-%m-%d")
            if now.weekday() < 5 and (9 * 60 + 20) <= now.hour * 60 + now.minute < 16 * 60:
                for sym in syms:
                    if (sym, today) in self._auto_done or any(a.symbol == sym and a.plan_for == today
                                                              for a in self._armed.values()):
                        continue
                    self._auto_done.add((sym, today))
                    try:
                        await self.arm_today(sym)
                    except Exception as exc:
                        log.warning("auto-arm %s failed: %s", sym, exc)



    async def _hook(self, name: str, coro):
        """Await a technique hook with per-hook latency / error accounting."""
        st = self._hook_stats.setdefault(name, {"calls": 0, "errors": 0, "totalMs": 0.0, "maxMs": 0.0})
        st["calls"] += 1
        t0 = time.perf_counter()
        try:
            return await coro
        except BaseException:
            st["errors"] += 1
            raise
        finally:
            ms = (time.perf_counter() - t0) * 1000.0
            st["totalMs"] = round(st["totalMs"] + ms, 1)
            st["maxMs"] = round(max(st["maxMs"], ms), 1)

    def hook_stats(self) -> dict:
        return {k: dict(v) for k, v in self._hook_stats.items()}

    # ================================================================ technique hooks
    # A technique subclass overrides these; every default is the "no opinion" path.
    TECHNIQUE_ID = "generic"          # registry id stamped on plans and order intents

    def rules(self) -> MarketRules:
        """The MarketRules the trackers and exits read (EM: rulebook thresholds from settings)."""
        return DEFAULT_MARKET_RULES

    async def load_plan(self, run_id: str) -> dict | None:
        """The run record to arm: a dict with `symbol`, `mode == "plan"` and `result.plan`
        (levels + triggers as data)."""
        raise NotImplementedError("this runner has no plan source")

    async def load_baseline_bars(self, run_id: str, tf: str) -> list:
        """Prior-session bars for the trigger timeframe (the volume baseline); [] = none."""
        return []

    def entry_windows_enforced(self) -> bool:
        """Whether the trackers enforce their `rules().windows` for entries right now.
        Resolved per technique (`techniques.<id>.enforce_session_windows` beats the
        EM-named legacy key); EM's armer overrides this hook with its R6.3 logic."""
        return bool(self.rt("enforce_session_windows",
                            self.engine.settings.get("technique.enforce_session_windows", True)))

    async def analyze_fire(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade") -> "FireJudgement":
        """The technique's deterministic read of the fire — no I/O, no model.
        Default: the trigger fired, so it is a setup."""
        return FireJudgement()

    def reviewer_available(self) -> bool:
        """Does this technique have a fire-time reviewer (EM: the vision critic) right now?"""
        return False

    # ---- deterministic-entry-v1 (2026-09-15): the execution-review policy is a hook. Generic default = the
    # existing legacy reviewer path (Tips / Team2 / Cartel unchanged); a technique overrides it from its OWN setting.
    def fire_review_policy(self, ap: "ArmedPlan") -> str:
        """`deterministic` (the technique's `fire_decision` hook decides, no model on the entry path) or `legacy`
        (the awaited reviewer branch). Resolved once per fire attempt - never per stored arm, so restored arms obey
        the current authoritative policy. Any other value refuses the entry with a policy error."""
        return "legacy"

    def fire_evidence_mode(self, ap: "ArmedPlan") -> str:
        """Optional LATER model evidence over frozen decision snapshots: `off` | `after_close`. Evidence only."""
        return "off"

    async def fire_decision(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade", *, attempt_id: str) -> dict | None:
        """The technique's app-owned decision for a deterministic fire attempt: a versioned dict with at least
        `verdict` (allow | refuse | defer), `decisionId`, `decisionVersion`, `reasonCodes`, `inputHash`. Pure inside
        (no I/O, no model, no clock). None = the technique has no deterministic contract (the runner refuses)."""
        return None

    def fire_evidence_capture(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade") -> list[dict] | None:
        """Hook (DE-05): raw source bars frozen at decision time for the optional later evidence. Default: none."""
        return None

    def fire_policy_view(self, ap: "ArmedPlan") -> dict:
        """What the API/UI show: the EFFECTIVE policy for this plan's next fire attempt."""
        mode = str(self.fire_review_policy(ap) or "legacy")
        return {"effectiveFireDecisionMode": mode,
                "decisionVersion": ("deterministic-entry-v1" if mode == "deterministic" else None),
                "fireEvidenceMode": str(self.fire_evidence_mode(ap) or "off"),
                "legacyUseCritic": bool(ap.config.use_critic),
                "criticEffective": bool(mode == "legacy" and ap.config.use_critic and self.reviewer_available())}

    def judge_entry_quote(self, ap: "ArmedPlan", trade: "Trade", contract: dict, quote) -> str | None:
        """FC-01: the SYNCHRONOUS final quality verdict on the CURRENT cached quote for the order symbol,
        run inside `before_submit`. Pure - no I/O, no awaits, no mutation of the intent. Generic policy =
        two-sided fresh book + spread within `execution.spread_warn_pct`; a technique overrides this with
        its own book rules (EM: T5.4's 10%). Returns the refusal reason or None."""
        return judge_entry_quote(contract, quote,
                                 max_spread_pct=float(self.rt("spread_warn_pct", 20.0) or 20.0),
                                 max_age_s=self._entry_quote_max_age(), refuse_wide=bool(ap.config.skip_wide_spread),
                                 now_ms=now_ms(), require_current=self._live_option_quotes_expected())

    def _entry_quote_max_age(self) -> float:
        """FC-02: the ENTRY freshness policy is RiskGate's `risk.stale_quote_seconds` (10 s), never an exit-mark age."""
        s = self.engine.settings
        try:
            return float(s.get("risk.stale_quote_seconds", 10) or 0)
        except (TypeError, ValueError, AttributeError):
            return 10.0

    def _live_option_quotes_expected(self) -> bool:
        """Is a real-time option source configured (then a delayed chain row is never entry evidence)?"""
        fn = getattr(getattr(self.engine, "risk", None), "live_option_quotes_expected", None)
        try:
            return bool(fn()) if callable(fn) else False
        except Exception:
            return False

    async def rejudge_contract(self, ap: "ArmedPlan", trade: "Trade", contract: dict) -> None:
        """After the pre-order re-price: re-judge the contract's quality warnings on the FRESH quote
        (DA-01). Generic policy = spread only (`execution.spread_warn_pct`, 20%); a technique overrides
        this hook with its own book rules (EM: T5.4 spread + T5.3 IV). Must not journal or raise."""
        bid, ask = float(contract.get("bid") or 0), float(contract.get("ask") or 0)
        if bid > 0 and ask > 0:
            mid = (bid + ask) / 2.0
            sp = (ask - bid) / mid * 100.0 if mid > 0 else None
            if sp is not None:
                contract["spreadPct"] = round(sp, 2)
                warns = [w for w in (contract.get("warnings") or []) if "T5.4 wide spread" not in str(w)]
                if sp > float(self.rt("spread_warn_pct", 20.0) or 20.0):
                    warns.append(f"T5.4 wide spread {sp:.1f}% on the NBBO (bid {bid:g} / ask {ask:g})")
                contract["warnings"] = warns
                contract["spreadJudgedOn"] = contract.get("priced") or "quote"

    async def review_fire(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade",
                          judgement: "FireJudgement") -> tuple[str, float, dict | None]:
        """The reviewer: returns (verdict, confidence, critic dict|None). May raise or
        take too long — the runner owns the timeout, the fail-open budget and the
        veto machinery; this hook must not journal."""
        return judgement.verdict, judgement.confidence, None

    async def record_fire(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade",
                          judgement: "FireJudgement") -> None:
        """Persist the technique's own record of the fire (EM: the setup row -> trade.setup_id)."""
        return None

    async def emit_proposal(self, ap: "ArmedPlan", trade: "Trade", judgement: "FireJudgement",
                            contract: dict | None, *, contracts: int | None) -> str | None:
        """Proposal mode: create the proposal the user approves; return its id (None = could not)."""
        return None

    def note_decision(self, ap: "ArmedPlan", rec: dict) -> None:
        """Hook: every `_log` record, as written (2026-09-16). A technique that reports a decision funnel keeps its
        OWN durable ledger here (stable candidate identity, revisions as versions) - the 400-row display buffer is
        never the source of a close report. Default: nothing."""
        return None

    def state_extras(self, ap: "ArmedPlan") -> dict:
        """Hook: technique-owned keys merged into the persisted armed state on EVERY `_persist` (Team2's execution
        overlay + decision watermark, 2026-09-14). Return {} to add nothing."""
        return {}

    def restore_extras(self, ap: "ArmedPlan", state: dict) -> None:
        """Hook: the counterpart of `state_extras`, called while re-arming a restored plan BEFORE the seed replay
        runs the technique's first read."""
        return None

    async def entry_gate(self, ap: "ArmedPlan", trade: "Trade", stage: str) -> str | None:
        """Hook: the reason a NEW order must not be sent now (None = go). Called at `pre_order` (after the contract
        pick and the review), `order` (after sizing, right before the intent) and `retry` (the collar re-price).
        Exits and cancels never pass through it."""
        return None

    def entry_guard_predicate(self, ap: "ArmedPlan", trade: "Trade") -> str | None:
        """Hook: the SYNCHRONOUS form of `entry_gate`, composed into OrderManager's `before_submit` guard so it
        runs after the manager's last await and immediately before the venue hand-off. Pure — no I/O."""
        return None

    def entry_guard_predicate(self, ap: "ArmedPlan", trade: "Trade") -> str | None:
        """Hook: the SYNCHRONOUS form of `entry_gate`, composed into OrderManager's `before_submit` guard so it
        runs after the manager's last await and immediately before the venue hand-off. Pure — no I/O."""
        return None

    async def _entry_gated(self, ap: "ArmedPlan", trade: "Trade", stage: str) -> str | None:
        try:
            why = await self._hook("entry_gate", self.entry_gate(ap, trade, stage))
        except Exception as exc:  # noqa: BLE001 - a broken gate refuses (fail closed on a money path)
            log.exception("entry_gate hook failed")
            why = f"entry gate failed: {exc}"
        if why:
            self._log(ap, "entry_gate_refused", f"{trade.trigger_id}: {why}", trigger=trade.trigger_id, stage=stage)
        return why or None

    async def _refuse_entry(self, ap: "ArmedPlan", trade: "Trade", why: str, *, stage: str, detail: dict | None = None) -> None:
        trade.status = "skipped"
        trade.reason = why
        with contextlib.suppress(Exception):
            await self.engine.journal.append(ev.TECHNIQUE_PLAN_TRIGGER_SKIPPED, {
                "runId": ap.run_id, "symbol": ap.symbol, "trigger": trade.trigger_id, "event": "entry_gate_refused",
                "stage": stage, "why": why, "ts": trade.fired_ts, "sourceTs": trade.fired_ts,
                "decisionTs": int(time.time() * 1000), **({"detail": detail} if detail else {})},
                aggregate_type="technique_run", aggregate_id=ap.run_id)
        await self._persist(ap)
        self._publish(ap, "fired")

    def first_sale_policy(self, ap: "ArmedPlan") -> str:
        """Hook: off | observe | enforce | invalid. Base = off, so a desk that does not opt in runs no first-sale code."""
        return "off"

    async def first_sale_prepare(self, ap: "ArmedPlan") -> None:
        """Hook: bounded preparation of frozen policy inputs (never on an exit path)."""
        return None

    def first_sale_record(self, ap: "ArmedPlan", trade: "Trade", qty: float, limit: float | None, mode: str, stage: str = "order") -> dict | None:
        """Hook: the technique's pure first-sale record for the final quantity/price (no I/O, no awaits)."""
        return None

    def first_sale_decide(self, rec: dict | None, mode: str, error: str | None = None) -> dict:
        """Hook: the admission disposition {allow, disposition, reason}. Base = allow."""
        return {"allow": True, "disposition": "off", "reason": None}

    def first_sale_publish(self, ap: "ArmedPlan", rec: dict) -> None:
        """Hook: NON-BLOCKING research persistence of the record (never awaited here)."""
        return None

    def _first_sale_eval(self, ap: "ArmedPlan", trade: "Trade", qty: float, limit: float | None, mode: str, stage: str) -> tuple[dict | None, dict]:
        """Synchronous: build + decide. FAIL CLOSED: under enforce / invalid a hook error is a deferral, never a pass."""
        rec, err = None, None
        try:
            rec = self.first_sale_record(ap, trade, qty, limit, mode, stage)
            if not isinstance(rec, dict):
                rec, err = None, "no record"
        except Exception as exc:                          # noqa: BLE001
            rec, err = None, f"{type(exc).__name__}: {exc}"[:160]
            log.warning("first-sale record failed for %s %s: %s", ap.symbol, trade.trigger_id, err)
        try:
            d = self.first_sale_decide(rec, mode, err)
            if not isinstance(d, dict) or "allow" not in d:
                raise TypeError("decision hook returned no disposition")
        except Exception as exc:                          # noqa: BLE001
            closed = mode in ("enforce", "invalid")
            d = {"allow": not closed, "disposition": ("deferred_error" if closed else "observed_error"),
                 "reason": (f"first-sale gate: decision failed ({type(exc).__name__}) - entry deferred, nothing sent" if closed else None)}
        return rec, d

    async def _first_sale_check(self, ap: "ArmedPlan", trade: "Trade", qty: float, limit: float | None) -> str | None:
        """Entry-only, after sizing and before the intent. off = one settings read and nothing else. observe = the record
        is built and handed to a bounded recorder; the entry never waits for research persistence and is never refused.
        enforce = FAIL CLOSED (a failed gate refuses; missing evidence, unknown geometry or an error defers). Exits never
        pass through here. The authoritative recheck at final dispatch is `first_sale_final` inside `_entry_guard`."""
        try:
            mode = str(self.first_sale_policy(ap) or "off")
        except Exception as exc:                          # noqa: BLE001 - only an opted-in technique overrides the hook
            log.warning("first-sale policy unreadable for %s: %s", ap.symbol, exc)
            return "first-sale gate: the policy could not be read - entry deferred, nothing sent"
        if mode == "off":
            return None
        if mode in ("observe", "enforce"):
            with contextlib.suppress(Exception):
                await self.first_sale_prepare(ap)         # bounded inside the hook; failure = unresolved pin (enforce defers)
        rec, d = self._first_sale_eval(ap, trade, qty, limit, mode, "order")
        g = (rec or {}).get("gate") or {}
        trade.timing["firstSale"] = {"mode": mode, "disposition": d.get("disposition"), "verdict": g.get("verdict"), "rung": g.get("rung"),
                                     "rAdmission": g.get("rAdmission"), "admissionEntry": g.get("admissionEntry"), "reason": d.get("reason")}
        if rec is not None:
            rec["disposition"] = d.get("disposition")
            with contextlib.suppress(Exception):
                self.first_sale_publish(ap, rec)          # put_nowait on a bounded recorder - never awaited
        return None if d.get("allow") else str(d.get("reason") or "first-sale gate: entry refused")

    def first_sale_final(self, ap: "ArmedPlan", trade: "Trade", qty: float, limit: float | None) -> str | None:
        """SYNCHRONOUS recheck inside the final entry guard (after every await and retry, immediately before the venue
        submit): the decision is recomputed from the FINAL quantity / limit and the CURRENT validated evidence, so a
        decision taken before a wait can never authorise a changed price. Authoritative only under enforce / invalid."""
        try:
            mode = str(self.first_sale_policy(ap) or "off")
        except Exception:                                 # noqa: BLE001
            return "first-sale gate: the policy could not be read at dispatch"
        if mode not in ("enforce", "invalid"):
            return None
        rec, d = self._first_sale_eval(ap, trade, qty, limit, mode, "dispatch")
        g = (rec or {}).get("gate") or {}
        trade.timing["firstSaleDispatch"] = {"disposition": d.get("disposition"), "rAdmission": g.get("rAdmission"), "admissionEntry": g.get("admissionEntry")}
        if rec is not None and not d.get("allow"):
            rec["disposition"] = d.get("disposition")
            with contextlib.suppress(Exception):
                self.first_sale_publish(ap, rec)
        return None if d.get("allow") else str(d.get("reason") or "first-sale gate: refused at dispatch")

    async def after_fire(self, ap: "ArmedPlan", tid: str, tr: TriggerTracker, trade: "Trade",
                         judgement: "FireJudgement", bar: Bar) -> None:
        """Best-effort notification after the fire chain settled (EM: chat thread note)."""
        return None

    async def pick_contract(self, ap: "ArmedPlan", trade: "Trade") -> dict | None:
        """Expression policy for options: choose the contract (fills trade.contract /
        order_symbol). Default: no contract -> shares fallback or skip."""
        trade.contract_attempted = True
        return None

    def size_multiplier(self, contract: dict) -> tuple[float, list[str]]:
        """Policy multipliers on the risk-based contract count, with reasons."""
        return 1.0, []

    def target_breach(self, tr: "Trade", last: float) -> str | None:
        """Hook: the reason the plan target counts as hit on this fresh underlying print, or None. The
        base runner manages targets on closed bars (`_manage`); a technique whose read judges the target
        intrabar (Team2 F50) overrides this so the book sells on the print. Exit-only by construction."""
        return None

    def order_tags(self, ap: "ArmedPlan") -> list:
        """Hook: tags stamped on every order of this plan (entry, exit, retry) - e.g. an experiment identity. Base: none."""
        return []

    def arm_guard(self, run: dict, cfg: "ArmConfig", portfolio: dict) -> str | None:
        """Hook: a reason to REFUSE this arm (journaled), or None. Base: none. A technique uses it for a book-scoped
        boundary - e.g. an experimental plan may arm only in its experimental book."""
        return None

    def seed_from_ts(self, ap: "ArmedPlan") -> int | None:
        """Hook: the first bar START time an intraday-born plan may see. Base: None = the whole session from 09:30."""
        return None

    def extra_observation_books(self) -> list:
        """Hook: books besides the default one where this technique's order-free shadow observations run. Base: none."""
        return []

    def runner_protection_policy(self, ap: "ArmedPlan") -> str:
        """Hook: `execute` makes the frozen P-06 runner protection a real reduce-only exit for THIS plan. Base: `off`."""
        return "off"

    async def size_entry_shares(self, ap: "ArmedPlan", trade: "Trade", qty: float,
                                limit: float) -> tuple[float, str | None]:
        """Hook (2026-10-05): the share quantity a FIRED entry may send, given the runner's own sizing (`qty`) and the
        BUY limit. Return (qty, None) to keep it, (smaller, note) to shrink it, or (0, reason) to refuse the entry on
        the record. Default: unchanged (EM / Team2 / Cartel keep their sizing)."""
        return qty, None

    async def entry_limit_cap(self, ap: "ArmedPlan", trade: "Trade", contract: dict) -> float | None:
        """The most an auto entry may pay for the contract (ARM-GAPS C1) —
        None = uncapped. The tip runner caps at the analyst's limit / the tip's
        stated premium × (1 + max_chase_pct)."""
        return None

    def preopen_due(self, now: dt.datetime) -> bool:
        """Is it time for the technique's pre-open judgement (EM: 09:25 ET)?"""
        return False

    async def preopen_check(self, ap: "ArmedPlan", premarket: float) -> dict | None:
        """Judge the plan against the pre-market print. Returns
        {"rows": [...], "reference": prev_close, "gapPct": float, "replan": bool}
        or None when there is nothing to judge. Judgement only — the runner logs,
        journals and orchestrates any replacement."""
        return None

    async def build_replacement_plan(self, ap: "ArmedPlan", *, reference_price: float) -> dict | None:
        """Build a fresh plan run around the actual price (returns the run record,
        or None). Called only when `preopen_check` said replan."""
        return None

    async def arm_today(self, symbol: str, config: dict | None = None, *, with_vision: bool | None = None) -> dict:
        """Build and arm today's plan for a symbol on demand (auto-arm at the open)."""
        raise RuntimeError("this runner does not build plans on demand")

    async def plan_horizon(self, run: dict, plan: dict) -> tuple[int, str | None]:
        """How many sessions this plan may watch, and the LAST session date it may
        still fire in (ARM-GAPS A1). Default: single-session (all of EM)."""
        return 1, None

    async def on_plan_horizon_expired(self, ap: "ArmedPlan") -> None:
        """A multi-day plan expired with its horizon spent and the level never
        filled — the technique may expire its own upstream record (the tip's
        signal). Called after the scored expire."""
        return None

    async def on_plan_expired_offline(self, row) -> None:
        """restore() expired a persisted plan whose horizon passed while the app
        was down (row = the TechniqueArmed row). Same purpose as
        `on_plan_horizon_expired`, for a plan that never re-armed."""
        return None


def _weekday_sessions_between(a: str, b: str) -> int:
    """Weekday sessions in [a, b): how many sessions a plan armed for `a` has
    completed or missed by the time `b` is the current session."""
    try:
        d = dt.date.fromisoformat(a)
        end = dt.date.fromisoformat(b)
    except ValueError:
        return 0
    n = 0
    while d < end:
        if d.weekday() < 5:
            n += 1
        d += dt.timedelta(days=1)
    return n

"""Event journal: the append-only audit trail and source of truth.

Every decision the system makes lands here (order intents, risk verdicts,
fills, halts, approvals, config changes). Quotes are NOT journaled — they're
transient market state, not decisions.
"""
from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker

from . import bus as topics
from .bus import Bus
from .models import Event


# --- event type constants ------------------------------------------------
ORDER_INTENT_CREATED = "OrderIntentCreated"
RISK_CHECK_PASSED = "RiskCheckPassed"
RISK_CHECK_FAILED = "RiskCheckFailed"
ORDER_SUBMITTED = "OrderSubmitted"
ORDER_ACCEPTED = "OrderAccepted"
ORDER_FILL = "OrderFill"
ORDER_FILLED = "OrderFilled"
ORDER_CANCELLED = "OrderCancelled"
ORDER_CANCEL_UNCONFIRMED = "OrderCancelUnconfirmed"
ORDER_BRACKET_SKIPPED = "OrderBracketSkipped"   # a managed position owns the entry: no bracket children (2026-09-15)
ORDER_REJECTED = "OrderRejected"
ORDER_EXPIRED = "OrderExpired"
ORDER_DRY_RUN = "OrderDryRun"
SHADOW_SELL_REFUSED = "ShadowSellRefused"       # W1.8 2026-10-02: a shadow book's sell with no held lot (never a phantom short)
POSITION_UPDATED = "PositionUpdated"
KILL_SWITCH_ENGAGED = "KillSwitchEngaged"
KILL_SWITCH_RELEASED = "KillSwitchReleased"
BOOK_HALT_ENGAGED = "BookHaltEngaged"          # per-portfolio daily-loss halt (2026-09-04)
BOOK_HALT_RELEASED = "BookHaltReleased"
BOOK_PAUSED = "BookPaused"                     # explicit per-book pause (experiment breach action, 2026-09-15): no day roll, no auto-release
BOOK_PAUSE_RELEASED = "BookPauseReleased"
TECHNIQUE_LOSS_HALT = "TechniqueLossHalt"      # one technique paused on one book for the day
OPS_QUIESCE = "OpsQuiesce"                    # 2026-09-09: new entries suspended (or released) around a restart
OPS_RESTART_CHECK = "OpsRestartCheck"          # 2026-09-09: a restart path asked whether it is safe to restart, and the answer
TECHNIQUE_PLAN_READ = "TechniquePlanRead"      # F28: a structural read event (scenario, PM break, late touch) — not a skip
DAILY_LOSS_HALT = "DailyLossHalt"
DAILY_DRIFT_WARNING = "DailyDriftWarning"
SETTING_CHANGED = "SettingChanged"
CONTENT_RECEIVED = "ContentReceived"
SIGNAL_EXTRACTED = "SignalExtracted"
SIGNAL_VERIFIED = "SignalVerified"
SIGNAL_VERIFICATION_FAILED = "SignalVerificationFailed"
SIGNAL_PARKED = "SignalParked"            # only price-position checks failed; tip watches the level
SIGNAL_REPLAYED = "SignalReplayed"        # content too old to trade — replayed on history instead
SIGNAL_ANALYZED = "SignalAnalyzed"        # the tips analyst's advisory opinion (verdict + expression)
SIGNAL_SEEN_AGAIN = "SignalSeenAgain"     # duplicate tip attached to the original
TIP_NOTE_ADDED = "TipNoteAdded"           # shared tips knowledge: analyst or user saved a note
TIP_EXPERIMENT_BATCH = "TipExperimentBatch"  # out-of-band historical batch: manifest (started/finished)
PORTFOLIO_REMOVED = "PortfolioRemoved"    # a shadow research book was deleted (demo/test cleanup)
TIP_NOTE_EDITED = "TipNoteEdited"         # the user refined a knowledge note in place
TIP_FILL_VS_QUOTE = "TipFillVsQuote"                 # TMR-02: one realised fill vs the quote the decision saw (diagnostic)
TIP_POSITION_ADOPTED = "TipPositionAdopted"        # filled tip proposal → managed position (analyst exit plan)
TIP_POSITION_NOT_ADOPTED = "TipPositionNotAdopted" # ...or why it wasn't (unfilled, invalid plan, no manager)
TIP_EXIT_PLAN_UPDATED = "TipExitPlanUpdated"       # analyst rewrote an open position's exit campaign (exit-only)
TIP_GEOMETRY_REPAIRED = "TipGeometryRepaired"      # adoption gate fixed a handed plan's levels (wrong side / penny TP / stop in noise)
TIP_AUTO_PAUSED = "TipAutoPaused"
TIP_MESSAGE_REVISED = "TipMessageRevised"          # a source EDITED an already-seen message (mirror updated; never auto re-extracted)                  # session kill-switch: an adoption stopped out within minutes — autos wait for a person
TIP_RECAP_CLASSIFIED = "TipRecapClassified"      # INTRA-03: the cheap message-shape read before the paid appraisal (route on the record)
TIP_LANE_DECIDED = "TipLaneDecided"                # which lane a take went down (now-proposal vs at-level arm) + preflight warnings
TIP_ATTACHMENTS_PROCESSED = "TipAttachmentsProcessed"  # multi-image intake coverage manifest: per-attachment status (KFIN-07)
TIP_ATTACHMENT_CONFLICT = "TipAttachmentConflict"      # contradictory evidence across caption/attachments — recorded, never blended
TIP_SPREAD_LEG_FAILED = "TipSpreadLegFailed"       # spread short leg died AND the long rollback failed — naked long, needs a person
TIP_LANE_GRADED = "TipLaneGraded"                  # now-vs-at_level counterfactual, graded once the tip resolved
TIP_RULE_AUDITED = "TipRuleAudited"                # weekly rule audit: merges/expiries applied, contradictions flagged
TIP_KNOWLEDGE_MAINTENANCE = "TipKnowledgeMaintenance"
TIP_EXECUTION_INCIDENT = "TipExecutionIncident"    # KB-06: incident opened / evidence / release_refused / resolved / cancelled_resting_entry
TIP_FAST_STOP_DIAGNOSTIC = "TipFastStopDiagnostic" # KB-06: a fast stop classified from structured exit kinds + execution times (valid | evidence_missing | invalid)   # KB-01: the weekly knowledge job ran / skipped / partial / failed (own schedule)
SIGNAL_EXPIRED_UNFILLED = "SignalExpiredUnfilled"   # level never came before the tip's horizon/expiry
SIGNAL_DISMISSED = "SignalDismissed"                # user deleted the tip (soft: status=dismissed, plan disarmed, proposal expired)
FLOW_SCAN_COMPLETED = "FlowScanCompleted" # nightly flow scan wrote snapshots + reads
FLOW_CONTEXT_SERVED = "FlowContextServed" # a flow read's context line was delivered to a consumer (tip/em)
SCOUT_CANDIDATE_FOUND = "ScoutCandidateFound"  # Scout (research only): a screen hit with its evidence
SCOUT_GATE_RESULT = "ScoutGateResult"          # Scout: every gate's pass/fail/unknown for one candidate (re-checks too)
SCOUT_DAILY_RUN = "ScoutDailyRun"              # Scout: the daily job's summary (ingest + screens + counts)
SCOUT_VERDICT = "ScoutVerdict"                 # Scout P3: one analyst lane's keep/drop (+ grounded claims, tokens, cost)
SCOUT_BUDGET_STOP = "ScoutBudgetStop"          # Scout P3: a lane stopped calling - the day's LLM budget is used
SCOUT_ENTRY_ATTEMPT = "ScoutEntryAttempt"      # Scout P3: one 10:00-11:30 ET entry attempt (spread judged on the live quote)
SCOUT_ENTRY = "ScoutEntry"                     # Scout P3: a research-book entry entered / skipped / unfilled / closed
DESK_QUESTION = "DeskQuestion"               # 2026-11-18: a question for the user asked / answered / cancelled (stage in payload)
STANDING_ORDER = "StandingOrder"             # 2026-11-14: a user standing order drafted / armed / placed / filled / failed / expired (stage in payload)
SCOUT_DAILY_REPORT = "ScoutDailyReport"        # Scout P3: the end-of-day summary
SCOUT_DOSSIER = "ScoutDossier"                 # Scout: an on-demand research note was written (lean, cost; never a signal)
SCOUT_AGENT_RUN = "ScoutAgentRun"              # Scout agent: one pre-market research run (lane, tool calls, cost, picks)
SCOUT_AGENT_PROPOSAL = "ScoutAgentProposal"    # Scout agent: one proposal accepted or refused by the code checks
SCOUT_AGENT_LESSON = "ScoutAgentLesson"        # Scout agent: a weekly-review lesson proposed / activated / retired
PROPOSAL_CREATED = "ProposalCreated"
PROPOSAL_APPROVED = "ProposalApproved"
PROPOSAL_REJECTED = "ProposalRejected"
PROPOSAL_EXPIRED = "ProposalExpired"
PROPOSAL_RETRIED = "ProposalRetried"   # bounded quote-refresh recovery (1A, 2026-09-10)
PROPOSAL_REVALIDATED = "ProposalRevalidated"   # readiness refresh / a refused or changed manual approval (2026-09-15) - never an order
PROPOSAL_OVERRIDDEN = "ProposalOverridden"     # a labeled human override of named, overridable checks (reason + exposure on the record)
BROKER_CONNECTED = "BrokerConnected"
BROKER_DISCONNECTED = "BrokerDisconnected"
BROKER_SYNC = "BrokerSync"
BROKER_SYNC_MISMATCH = "BrokerSyncMismatch"
POSITION_RECONCILED = "PositionReconciled"
# a broker level-set moved the day anchor (cash in/out, holdings that appeared
# or vanished at the sync) - replayed after a restart so "today" survives it
DAY_ANCHOR_SHIFTED = "DayAnchorShifted"
BROKER_ORDER_LINKED = "BrokerOrderLinked"
BROKER_SUBMIT_UNKNOWN = "BrokerSubmitUnknown"
BROKERAGE_ACCOUNT_LINKED = "BrokerageAccountLinked"
BROKER_CAPABILITY_CHECKED = "BrokerCapabilityChecked"
OPTION_EXPIRED = "OptionExpired"
TECHNIQUE_RUN_STARTED = "TechniqueRunStarted"
TECHNIQUE_RUN_COMPLETED = "TechniqueRunCompleted"
TECHNIQUE_RUN_FAILED = "TechniqueRunFailed"
TECHNIQUE_SETUP_EMITTED = "TechniqueSetupEmitted"
TECHNIQUE_GROUNDING_FAILED = "TechniqueGroundingFailed"
TECHNIQUE_SCAN = "TechniqueScan"
TECHNIQUE_OUTCOME_SCORED = "TechniqueOutcomeScored"
TECHNIQUE_REVIEW_ADDED = "TechniqueReviewAdded"
TECHNIQUE_RUN_REPLAYED = "TechniqueRunReplayed"
TECHNIQUE_SWEEP_STARTED = "TechniqueSweepStarted"
TECHNIQUE_SWEEP_COMPLETED = "TechniqueSweepCompleted"
TECHNIQUE_PLAN_ARMED = "TechniquePlanArmed"
TECHNIQUE_PLAN_RESTORED = "TechniquePlanRestored"    # a restart re-attached an armed plan (not a new arm; 2026-09-04: 1,597 restore re-journals read as arms)
TECHNIQUE_PLAN_DISARMED = "TechniquePlanDisarmed"
TECHNIQUE_PLAN_TRIGGER_FIRED = "TechniquePlanTriggerFired"
TECHNIQUE_PLAN_TRIGGER_SKIPPED = "TechniquePlanTriggerSkipped"
TECHNIQUE_PLAN_PAUSED = "TechniquePlanPaused"
TECHNIQUE_PLAN_RESUMED = "TechniquePlanResumed"
TECHNIQUE_PLAN_MODE_CHANGED = "TechniquePlanModeChanged"
TECHNIQUE_PLAN_ORDER_INTENT = "TechniquePlanOrderIntent"
TECHNIQUE_PLAN_ORDER_RESULT = "TechniquePlanOrderResult"
TECHNIQUE_PLAN_POSITION_OPENED = "TechniquePlanPositionOpened"
TECHNIQUE_PLAN_EXIT = "TechniquePlanExit"
TECHNIQUE_PLAN_POSITION_CLOSED = "TechniquePlanPositionClosed"
TECHNIQUE_PLAN_ERROR = "TechniquePlanError"
TECHNIQUE_ARM_REFUSED = "TechniqueArmRefused"
TECHNIQUE_SOURCE_REVISED = "TechniqueSourceRevised"
TECHNIQUE_ENTRY_DECISION = "TechniqueEntryDecision"      # deterministic-entry-v1 (2026-09-15): the app-owned live entry decision, frozen
TECHNIQUE_ENTRY_EVIDENCE = "TechniqueEntryEvidence"      # optional LATER model opinion over the frozen decision snapshot - evidence only
TECHNIQUE_EXIT_SHADOW = "TechniqueExitShadow"            # order-free exit observation (shadow-exit-v1): a target rung seen on a fresh quote
TECHNIQUE_PREPARED = "TechniquePrepared"   # em-deterministic-prep-v1 (2026-09-23): one deterministic preparation of the BASELINE EM book (zero model calls)
TECHNIQUE_EXPERIMENT_PREPARED = "TechniqueExperimentPrepared"   # em-experiment-v1 (2026-09-19): one deterministic preparation of the experimental Practice book
TECHNIQUE_EXIT_QUOTE = "TechniqueExitQuote"   # exit-quote-v1 (2026-09-22): the quote an EM exit was DECIDED on, journalled after the exit order is placed so it can never delay it
TECHNIQUE_ADMISSION_ALARM = "TechniqueAdmissionAlarm"   # admission-health-v1 (2026-09-21): the desk is armed and silent - an ALARM about systemic evidence rejection, never a gate
TECHNIQUE_FIRST_SALE = "TechniqueFirstSale"    # first-sale-v1 (2026-09-18): geometry/economics at the FINAL quantity; refuses only under `enforce`
TECHNIQUE_TARGET_DISTANCE = "TechniqueTargetDistance"    # diagnostic only: distance in R to the quantity-dependent full-exit rung      # Delivery B: an accepted source edit/delete/restore (never touches positions)          # Delivery B: an order-free scenario candidate asked to arm
TECHNIQUE_PLAN_SCORED = "TechniquePlanScored"          # execution scorecard vs the walk-forward replay
TECHNIQUE_PLAN_PREFLIGHT = "TechniquePlanPreflight"    # dry-run risk check at arm time
TECHNIQUE_PLAN_CONTRACT = "TechniquePlanContract"      # Team2 F108: candidate -> live quotes -> verdict (picked | deferred | refused), with every contract examined
TECHNIQUE_PLAN_DIAGNOSTIC = "TechniquePlanDiagnostic"  # Team2 2026-09-16: SHADOW measurements (entry location, attempt context, contract candidates + follow-up quotes) - never a decision
OPTIONS_CARTEL_PREFLIGHT = "TechniqueCartelPreflight"
OPTIONS_CARTEL_LOSS_HALT = "TechniqueCartelLossHalt"
OPTIONS_CARTEL_MARKS_RECOVERED = "TechniqueCartelRiskMarksRecovered"
OPTIONS_CARTEL_CONTRACT_SELECTION = "TechniqueCartelContractSelection"
OPTIONS_CARTEL_STATE_CHANGED = "TechniqueCartelStateChanged"
MANAGED_POSITION_HISTORY_RECOVERED = "ManagedPositionHistoryRecovered"
MANAGED_EXIT_CANCEL_REQUESTED = "ManagedPositionExitCancellationRequested"
TECHNIQUE_PLAN_PREOPEN = "TechniquePlanPreopen"        # 09:25 pre-market judgement of the plan's triggers
TECHNIQUE_PLAN_REPLANNED = "TechniquePlanReplanned"
TECHNIQUE_PLAN_ROLLED = "TechniquePlanRolled"          # multi-day plan rolled to the next session (stays armed)
TECHNIQUE_HOOK_STATS = "TechniqueHookStats"        # daily roll-up of per-hook latency/errors (EM team #6)    # a plan re-anchored to the pre-market price replaced another
CHAT_THREAD_CREATED = "ChatThreadCreated"
CHAT_TOOL_CALLED = "ChatToolCalled"


def statement_income_key(payload: dict) -> str | None:
    """Scope by portfolio at the caller. A statement export digest is provenance, not identity."""
    if payload.get("source") != "ibkr_statement":
        return None
    if payload.get("incomeKey"):
        return str(payload["incomeKey"])
    if not payload.get("statementSha256") or not payload.get("symbol") or not payload.get("effectiveDate"):
        return None
    try:
        amount = Decimal(str(payload["cashDelta"]))
        day = dt.date.fromisoformat(payload["effectiveDate"]).isoformat()
    except (KeyError, ValueError, InvalidOperation, TypeError):
        return None
    if not amount.is_finite() or not amount:
        return None
    # The historical import was a USD distribution. Distinct identical payments
    # on one day must supply their own immutable broker transaction keys.
    currency = str(payload.get("currency") or "USD").strip().upper()
    symbol = str(payload["symbol"]).strip().upper()
    return f"distribution|{day}|{symbol}|{currency}|{amount.normalize():f}"


class Journal:
    def __init__(self, session_factory: async_sessionmaker, bus: Bus) -> None:
        self._sf = session_factory
        self._bus = bus

    async def append(
        self,
        type_: str,
        payload: dict[str, Any] | None = None,
        *,
        aggregate_type: str | None = None,
        aggregate_id: str | None = None,
        portfolio_id: str | None = None,
    ) -> dict:
        payload = payload or {}
        if type_.startswith(("Technique", "ManagedPosition")):
            try:
                from .research.events_contract import check
                check(type_, payload)
            except Exception:   # the contract layer must never block a journal write
                pass
        async with self._sf() as session:
            evt = self.stage(session, type_, payload, aggregate_type=aggregate_type,
                             aggregate_id=aggregate_id, portfolio_id=portfolio_id)
            await session.commit()
        return self.publish(evt)

    @staticmethod
    def stage(session, type_, payload, *, aggregate_type, aggregate_id, portfolio_id):
        """Add to the caller's unit of work. Publish only after the commit succeeds."""
        if type_ == "PortfolioAdjusted":
            key = statement_income_key(payload)
            if key:
                payload = {**payload, "incomeKey": key}
        evt = Event(type=type_, payload=payload, aggregate_type=aggregate_type,
                    aggregate_id=aggregate_id, portfolio_id=portfolio_id, ts=dt.datetime.now(dt.timezone.utc))
        session.add(evt)
        return evt

    def publish(self, evt: Event) -> dict:
        record = {"id": evt.id, "ts": evt.ts.isoformat(), "type": evt.type,
                  "aggregateType": evt.aggregate_type, "aggregateId": evt.aggregate_id,
                  "portfolioId": evt.portfolio_id, "payload": evt.payload}
        self._bus.publish(topics.EVENTS, record)
        return record


AUTH_SIGN_IN = "AuthSignIn"

# EOD-01 (2026-09-14): the Discord pipe's liveness is journaled, not inferred from API health
TIP_INTAKE_STALLED = "TipIntakeStalled"
SIGNAL_COLD_PARK_RECHECK = "SignalColdParkRecheck"
TIP_INTAKE_REPLAYED = "TipIntakeReplayed"          # S21-07 (2026-09-21): a bounded manual replay of a failed raw message   # 2026-09-19: a cold-quote park re-verified as soon as the quote warmed (same recovery path)
TIP_REVIEW_GATE = "TipReviewGate"      # review-gate-v1 (2026-09-19): may this message reach a held/armed/proposed item? observe | enforce
TIP_INTAKE_RECOVERED = "TipIntakeRecovered"

# KFIN-08 (2026-09-14): an enrolled own-book source's first-person activity was classified
# (own_open / own_exit / recap / hypothetical / third_party) with its resolution — booked in
# the own-book shadow ledger, unresolved (evidence missing), or context (never opens)
TIP_OWNBOOK_CLASSIFIED = "TipOwnBookClassified"

# KFIN-09 (2026-09-14): frozen knowledge comparison + entry-variant cohort (evidence only)
TIP_FROZEN_BUNDLE = "TipFrozenBundle"          # an immutable case bundle was captured (id = content hash)
TIP_FROZEN_REPLAY = "TipFrozenReplay"          # one isolated replay under one knowledge variant
TIP_ENTRY_COHORT = "TipEntryCohort"            # one eligible idea recorded at its decision (all dispositions)

# W1.5 (2026-10-02 Tips review): the appraisal runs after the ingest returns (gateway head-of-line fix)
TIP_APPRAISAL_DEFERRED = "TipAppraisalDeferred"            # a message's post-record stage scheduled (signals recorded)
TIP_APPRAISAL_DEFERRED_DONE = "TipAppraisalDeferredDone"    # ...and completed (done/failed counts, seconds)
TIP_DEFERRED_STAGE_RECOVERED = "TipDeferredStageRecovered"  # the recovery sweep resumed (or abandoned) an orphaned stage
# W1.6: host clock vs an HTTP Date reference (startup + 08:00 ET); the system time is never changed
CLOCK_SKEW = "ClockSkew"
# W3.4: an RTH intake stall escalated through push + Telegram + desk alert (once per stall) and its recovery
TIP_INTAKE_PAGED = "TipIntakePaged"
TRADE_CHECK = "TradeCheck"                       # 2026-12-06: odds/news check of a buy - information only, never a gate

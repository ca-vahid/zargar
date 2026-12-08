# Zargar — agent notes

Read [AGENTS.md](AGENTS.md) first for shared Claude/Codex worktree ownership,
database isolation, and runtime port rules. Those collaboration rules apply
to the generic commands below. Setup and handoff: [docs/COLLABORATION.md](docs/COLLABORATION.md).

Personal trading app: Python asyncio engine + FastAPI (port 8420),
React/Vite SPA, Postgres in Docker (the only dockerized piece — do not
dockerize the app). Single user. Venues: SnapTrade (Wealthsimple + Webull CA,
live today) and IBKR (native, once the account activates). Read
`docs/ARCHITECTURE.md` before non-trivial changes; `docs/ROADMAP.md` holds
the plan.

## Commands

```bash
docker compose up -d                                   # Postgres (required for tests & runtime)
cd backend && .venv/bin/python -m pytest               # backend tests (real Postgres, no mocks-only DB)
cd backend && .venv/bin/python -m zargar.main          # run engine+API (+UI if ZARGAR_FRONTEND_DIST set)
cd frontend && npm run build                           # typecheck + production build (the frontend gate)
cd frontend && npm run dev                             # hot-reload UI on :5173, proxies :8420
./scripts/start.sh | scripts\start.ps1                 # one-process app for the user
scripts\restart.ps1 [-Expect 0.7.15]                    # THE deploy script for every desk: stop -> start -> WAIT for /api/health (2026-09-08; never walk away from a dark app)
scripts\stop.ps1                                        # stop server + helper windows (user runs it from the ELEVATED terminal that owns the process; afterwards Claude may `scripts\start.ps1 -Detach` from its own non-elevated shell and owns the new process)
cd backend && .venv/bin/python -m zargar.tools.ibkr_check   # read-only IBKR connectivity test
cd backend && .venv/bin/python -m zargar.tools.snaptrade_check          # SnapTrade status/accounts
cd backend && .venv/bin/python -m zargar.tools.snaptrade_check --upgrade # re-auth a connection to trade
cd backend && .venv/bin/python -m zargar.tools.snaptrade_options_check   # read-only: which accounts can trade options
cd backend && .venv/bin/python -m pytest tests/test_technique_*.py       # technique pipeline (no LLM calls)
cd backend && .venv/bin/python -m pytest tests/test_signals_tip.py tests/test_tip_runner.py  # Tip technique (no LLM)
cd backend && .venv/bin/python -m pytest tests/test_flow_scan.py tests/test_flow_api.py      # Flow technique (no chain fetches)
cd backend && .venv/bin/python -m pytest tests/test_position_*.py tests/test_platform_*.py  # platform + durable positions (chaos suite)
cd backend && .venv/bin/python -m pytest tests/test_options_*.py tests/test_snaptrade_options.py  # options (stubbed CBOE/SnapTrade)
cd backend && .venv/bin/python -m zargar.tools.technique_review list --unreviewed   # review loop CLI (dump/score/review/diff/replay)
cd backend && .venv/bin/python -m zargar.tools.technique_review sweep --start 2026-07-01 --end 2026-08-20   # walk-forward sweep (deterministic)
scripts\em-ingest.ps1 [-Once]                             # EM method ingestion worker (video -> transcript; own venv backend/.venv-ingest)
cd backend && .venv/bin/python -m zargar.tools.technique_review sweep --start A --end B --set min_risk_reward=2.0   # VARIANT sweep (threshold overlay); sweep-compare a b
```

Options trading: research + build plan + status in `docs/OPTIONS-PLAN.md`.
Code: `backend/zargar/options/` (occ symbology, chain providers, OptionsService),
`api/routes_options.py`, UI `frontend/src/pages/OptionsPage.tsx` +
`components/OptionChain.tsx` / `OptionTicket.tsx`. Internal option symbol =
**unpadded OCC** (`F260828C00014500`); `occ.to_snaptrade()` pads at the venue.

Technique pipeline (EnhancedMarket method): **start at `docs/techniques/enhanced-market/README.md`** (doc map, state of play, known gaps); spec in `docs/techniques/enhanced-market/METHOD.md`,
build plan + lessons in `docs/techniques/enhanced-market/PIPELINE-PLAN.md`, code in
`backend/zargar/technique/`, UI in `frontend/src/pages/TechniquePage.tsx`.
Review loop (trace, provenance, outcomes, reviews, replay, bundle):
`docs/techniques/enhanced-market/REVIEW-PLAN.md`; the `/technique-review` skill
(`.claude/skills/technique-review/`) audits one run end-to-end and plans the fix.
Session plans + walk-forward + live arming: `docs/techniques/enhanced-market/WALKFORWARD-PLAN.md`
**EM method ingestion (built 2026-09-01, EM-ONLY):** `docs/techniques/enhanced-market/INGESTION-PLAN.md` -
the shared read-only Discord gateway forwards `techniques.enhanced_market.discord.channels` to
`technique/ingest.py` (`technique_method_notes`); `tools/em_ingest.py` transcribes videos; extraction +
deterministic board check feed the Validation tab's Author's board card. Never routes through Tip's
intake/mirror; `ingest.auto_arm` is ON since 2026-09-04 (board-built plans that pass our gates + grade >= B are armed on Practice; rules/thresholds stay human). Method evolution loop + variant sweeps:
`docs/techniques/enhanced-market/EVOLUTION-PLAN.md`.
(`technique/plans.py`, `walkforward.py`, `arming.py`; UI Validation tab).
**Multi-technique platform (BUILT through phase 5, 2026-08-27):** `docs/TECHNIQUE-PLATFORM-PLAN.md`;
**start any new technique at `docs/BUILDING-A-TECHNIQUE.md`**. The registry
(`zargar/techniques/base.py`, `GET /api/techniques`) lists five techniques (as of 2026-09-13): `enhanced_market`
("EM Options"), `tip` ("Tips"), `team2` ("Team2"), `flow` ("Flow") and `options_cartel` ("Options Cartel") — the nav renders it; never hard-code a
technique name into the UI. Rules for new code: pure bar analysis (levels, touches, distance %,
volume, candles, structure, the `TriggerTracker` state machine, `simulate_plan`) lives in
`zargar/marketstructure/` — parameterised by a `MarketRules` value, never by reading a technique's
rulebook; money handling (arm/fire/enter/manage/exit/alerts, durable positions) belongs to
`zargar/execution/`; a technique owns only its plan construction, prompts/schemas, grading,
policies (expression, exits, critic) and its own `docs/techniques/<id>/TRADING-RULES.md`. Settings:
runtime keys resolve `techniques.<id>.<key>` → `execution.<key>` (read via `PlanRunner.rt()`);
method-specific knobs are plain `techniques.<id>.*` keys in `settings_service.DEFAULTS` (EM's
legacy `technique.*` prefix is grandfathered — don't copy it).
**Tip technique (BUILT 2026-08-27, incl. options expression):** start at
**`docs/techniques/tip/README.md`** (doc map, state of play, what changed, KNOWN GAPS / what could be
wrong — keep it current), then `PLAN.md` + `BUILD-PLAN.md`. Never user-token Discord automation (self-bots — ToS ban risk) and never
alert-room auto-execution; reading the OS notifications Discord delivered to the user IS allowed
(`zargar/tools/discord_watch.py`, POC 2026-08-28) — boundary table + intake phases in
`docs/techniques/tip/INTAKE-PLAN.md`. The **Tips Analyst** (`techniques/tip/analyst.py` + `lifecycle.py`; charter =
`docs/techniques/tip/ANALYST.md`) is an INDEPENDENT trader persona — EM's method book never
applies to it ("our book" in its tools = the desk's own positions, not the EM PDF). It
appraises each tradable tip onto `extraction.analyst` **with its own exit plan** (scale-out
targets/fractions, stop or premium-stop guard, hold cap); every run persists a **TipAnalystRun**
(kinds appraise/intake/retro, full play-by-play, streamed live on the `tip_analyst` topic — UI
Tips > Analyst, deep link `/inbox/analyst/<id>`), reads/writes **shared knowledge notes**
(`tip_notes`, save_note tool, Knowledge panel) and maintains **its own trading rules** (scope
`rule`, injected into every run; retros update them; a new `rule` note auto-supersedes a live rule
sharing its `RULE (<family>` prefix, 2026-09-04). Filled tip proposals are adopted into
`engine.position_manager` with the analyst's policy (`lifecycle.adopt_when_filled`) through the
**adoption-geometry gate** (2026-09-04, `check_exit_geometry`: wrong-side/penny targets dropped,
invalid stops re-placed at structure — journaled `TipGeometryRepaired`; the 2026-09-04 "<5-min
stop-out pauses tip autos for the session" clock brake (`TipAutoPaused`) was RETIRED 2026-09-14 by the
execution-integrity pause below; sim feed skips the bars fetch). Option sizing is capped
per tip (`techniques.tip.max_premium_per_tip` $750), the budget GLIDES with the book
(2026-09-07: min(`budget_per_tip`, free cash / `reserve_slots`), floor `min_budget`; empty book
refuses on the record `TipLaneDecided lane=refused`; per-source `max_open_tips`/`budget_open_max`
are enforced in `_tip_budget` — before that they were dead knobs), and earned-auto trust judges closed positions
PLUS the immediate shadow book's aged marks (2026-09-04 user decision — armed-only trust never
graduates momentum sources). Closed tip
positions get a nightly **retro** (`tip_retro`, `techniques.tip.retro_*`).
**Tips evidence + reliability line (2026-09-09→13, Codex-reviewed; details in
docs/techniques/tip/reviews/):** the Discord gateway is a durable write-ahead LEDGER
(accept→lease→ACK, revision-keyed, contiguous cursors, per-destination EM ack — a hard
kill loses nothing); intake dedupe is an atomic advisory-locked CLAIM (fresh=inFlight
non-ack, stale=resumed); the grounding corpus is caption + one block PER ATTACHMENT (`--- attachment n of N
(id …) ---`, KFIN-07 2026-09-14: every supported image up to `techniques.tip.intake_max_images` /
`intake_max_image_bytes` / `intake_vision_calls_per_message` is transcribed — the primary image rides the
extraction read, the rest get one `Extractor.transcribe` call each — every quote is attributed to the caption
or ONE attachment id (`grounding.quoteSources`/`evidenceBlocks`), the coverage manifest `meta.attachments`
keeps absent/unreadable/failed/skipped-over-budget explicit (`TipAttachmentsProcessed`), contradictory
documents are RECORDED as `TipAttachmentConflict` and fail verification (`attachments_consistent`) — never
blended; an unprocessed image is never evidence); premium exits
need fresh marks with provenance on the record AND tick stops need two DISTINCT fresh
observations (`execution.premium_mark_max_age_seconds`,
`execution.premium_stop_confirm_window_seconds`); a pure quote-age REJECTED_RISK on an
AUTO sim-book tip proposal gets ONE durable retry (`freshRetry`, `ProposalRetried`);
unfilled retros disqualify signals with fills in ANY lane; `TipEntryStudy` journals
proposal-time+delayed NBBO (diagnostics only — no entry-rule change without a
cost-aware validated cohort). Meet Kevin: MK-alpha-trades tips-mode, own-book
MIRRORING OFF until the shadow-first build with predefined promotion criteria.
**Knowledge safeguards (2026-09-13, v0.7.63):** every note writer goes through `normalize_scope`
(empty entity / unknown prefix REFUSED, no text slicing); every mutation snapshots an
immutable `tip_note_revisions` row (as_of reads resolve the revision in force; an
unversioned legacy row is EXCLUDED from as_of and counted unavailable — never backdated;
a delete is a tombstone); audits act ONLY via `apply_knowledge_batch` (row-locked,
revision-checked against what the judge READ, conflict-locked incl. persisted disputes,
receipt row `tip_knowledge_batches` written in the SAME transaction = the idempotency
key, journal after) and the desk runs **PROPOSE-ONLY** (`techniques.tip.knowledge_apply_enabled`
False: merges/expiries are recorded as proposals — Knowledge tab "Audit proposals" — and
only contradiction flags land); the weekly audit runs from its own
`tip_knowledge_maintenance` job (daily, weekends included, journaled status) as ONE
persisted CYCLE (`tip_knowledge_cycles`, v0.7.65): pending scopes only, untouched
first, failed scopes back off and are set aside after 3 attempts (receipt rows
`status=failed`), the rulebook is judged once per cycle, and only a completed cycle
(`done`) advances catch-up — never chain paid weekly work inside a weekday-only job.
A DISPUTED (`needs_human`) row is never superseded by ANY writer — the shared
`supersede_tip_notes` refuses it and family dedupe stages the newcomer as disputed;
a delete is a tombstone (`deleted_at`, replacement link kept, snapshot minted). Pinning
a rule makes it CORE (always supplied); ⚑ dispute flags a note through the journaled
path; supply is stamped BEFORE the first provider call, reliance after. Truncated
notes are restored ONLY via `zargar.tools.tip_note_restore` (manifest + `--confirm
<hash>`, revision transition). The reviewed consolidation batches were APPLIED 2026-09-14
(`tools/tip_consolidation.py` → `POST /api/tip/knowledge/consolidate`, manifest hash +
`--confirm`; 19 restorations, canonical geometry family rule, incident-based kill-switch
rule, 14 `evidence:adoption-geometry` records that are never injected) — record in
`reviews/2026-09-13-pr91-pr93-response.md` "Rollout completion". **Geometry rev 2 + KB-06 are
LIVE in Practice since 2026-09-14 (v0.7.67, PR #95):** `techniques.tip.geometry_gate=enforce`
(`techniques/tip/geometry.py`; PRACTICE books only — `_geometry_scope`; the stop is finalized
and the size derived from it against `risk_pct`/`risk_budget_per_tip` BEFORE the order, recomputed
at submission, review-gated when evidence is missing; post-fill widening is trim-first with a
durable attempt) and `techniques.tip.entry_pause_mode=integrity` (`techniques/tip/integrity.py`;
a persisted `TipExecutionIncident` pauses EVERY automated tip entry — auto-approval, the
`approve(via=auto)` head AND final submission, the stale-quote retry, every armed
submission/retry — never exits; released only on evidence bound to the incident or a labeled
override; a valid fast loss is a `TipFastStopDiagnostic`, the loss limits are independent).
Rollback = `PATCH /api/settings` back to `shadow`/`clock` (journaled; incidents and stops stay).
**EOD review 2026-09-14 (v0.7.73, `reviews/2026-09-14-eod-response.md`):** intake LIVENESS is
journaled (`gateway_status.json`, idle watchdog, `GET /api/tip/intake/liveness`, `TipIntakeStalled`);
a model-written `rule` under propose-only is a PROPOSAL (born `needs_human`, rendered PENDING REVIEW);
Practice OPTION fills need an eligible session (`sim_option_sessions`; tests off); incidents count
only typed `reviewClass=evidence` failures; research books can be quarantined.
**Tips 2026-09-15/16 (0.7.83 → 0.7.97; details `docs/techniques/tip/README.md` + `reviews/2026-09-14-kfin-response.md`,
`reviews/2026-09-16-tmr-plan-record.md`):** approval cards = OPINION + EXECUTION READINESS (`approvals/readiness.py`;
revalidate is zero orders; Approve is bound by a fingerprint incl. incident identity; overrides labeled + journaled;
the claimed plan is frozen as `context.approvedPlan`). **ONE exit authority**: adoption cancels the entry order's
bracket children (`PositionManager._release_bracket_children`) and the venue GTC stop follows the held quantity +
survives restarts (`venueStopQty`). Analyst: risk budget FIRST (`check_feasibility` before a take), `preview_payoff`
(integer ladder, `oneLot`/`singleLot`, EXPIRATION break-even apart from before-expiry exits, horizon with the hold
cap apart from the expiry), execution cost (`techniques/tip/execcost.py`, `TipFillVsQuote`), verified event context
(`techniques/tip/events.py`; the shared `research.macro_events` is empty and no desk enforces event days) -
all advisory; `analyst_feasibility_gate=annotate`. Research (observation only, register in
`research/EXPERIMENT-REGISTER.md`): entry-timing cohort ON, frozen capture ON (variants incl. `recap_candidate`),
hold study `holdstudy-v2` (calendar-relative jobs, actual sample time, one observation per
position/session/leg/arm), MK own-book `observe`, `scenarios.py` prototype wired to nothing;
`techniques.tip.recap_route=off`. Ops lessons: a watchdog/engine-only restart does not restore the Discord
gateway or EM ingestion helper windows and a second start can leave two listeners; the watchdog launches the
running checkout AS IT STANDS, so every merge into `C:/Cursor/zargar` must be followed by
`python -c "import zargar.api.app"` + `check-release` (a dropped runtime-only helper caused a health-500 restart
loop on 2026-09-16); `backend/zargar/__init__.py` conflicts on every release bump - keep the runtime side's
`build_sha` helper and take main's version string.
Tip **proposals trade the tip's vehicle** (`approvals/proposals.py::create_from_signal`):
the analyst's "take" contract, else the book's expression, BUY-to-open only — a short tip
with no usable put proposes nothing; sized by `budget_per_tip`; context carries
`vehicle`/`explain`/`analystRunId`. `mode: auto` sources self-approve (analyst "take" or
analyst off; live portfolios also need `techniques.tip.allow_live_auto`). **Tips → arm
enrichment plan (5 phases, checkboxes): `docs/techniques/tip/ARM-PLAN.md`** — analyst-chosen
now-vs-at-level, one exit authority, zones/scale-ins, conditions, spreads; **gap-closure plan
(clusters A–F, BUILT 2026-08-29): `docs/techniques/tip/ARM-GAPS-PLAN.md`** — MULTI-DAY
STAY-ARMED plans (a plan whose horizon spans sessions ROLLS at each close — `plan_horizon`
hook, `_roll_session`, boot-roll on restore; EM stays single-session), partial-fill adoption,
verified spread rollback, never-chase caps, action-aware follow-ups (a "close" never opens;
expires proposals, flags waiting plans; analyst `disarm_plan`), re-arm replaces, nightly lane
grading + unfilled retros, tip-scoped knobs (`techniques.tip.enforce_session_windows` etc.
beat the EM-named legacy keys for tips), Settings "Tips technique" panel + per-source policy
editor. **`docs/NEXT-GAPS-PLAN.md` is BUILT (2026-08-29)** — A8 weekly rule audit, native mleg
spreads (`OrderManager.place_spread` + `evaluate_spread`, opt-in via `options.mleg_accounts`),
flow calibration (`tools/flow_calibrate.py`; re-sweep at ≥5 day-pairs), HMAC webhook auth,
the soak report (`tools/soak_report.py`) and `docs/PRE-LIVE-PROFILE.md`; what remains are
OPERATIONAL gates (practice soak calendar, Alpaca-paper pass, first live tip, real-device
mobile) — Telegram intake stays deprioritized, don't build it unasked. Its §0 records the
AMBITIOUS practice limits set 2026-08-29 (raised risk caps + all Discord sources
botsOnly=false) — re-tighten before real money (PRE-LIVE-PROFILE), never treat the practice
values as the safe baseline.
**Post-soak plan (2026-08-31; phases 1–5 BUILT 2026-09-01):** `docs/POST-SOAK-PLAN.md`
(queue + first-soak findings) + `docs/POST-SOAK-BUILD-PLAN.md` (checkboxes + findings) —
morning desk surface (`zargar/desk.py`: 08:25 report/push, 09:00 roll watchdog, nightly
soak), EARNED auto per source (`auto_min_graded`/`auto_min_hit`; explicit per-source auto
bypasses), shadow-book de-noise (Blotter hide/dim/show, no research toasts, one row per
source, `ResearchBadge`), intake recovery sweep (cold parks re-verify; promoted cards decide themselves under
unattended practice — take approves, skip/watch declines, NO verdict waits fail-closed,
live always human (2026-09-08); error content retries once), pinned test clock (`zargar/clock.py`,
ZARGAR_TEST_NOW), batch-1 F-fixes harness-enforced. Phase 6 (real-device/Alpaca/first
live tip) = manual calendar gates with run-books in the build plan.
**Team split: EM evolution + other-technique enhancement = ANOTHER TEAM; this desk works
tips + technique-agnostic platform only** — keep shared-engine diffs small, per-technique
resolved (`rt()`), PLATFORM-RULES-logged; check `git log` for their merges each session.
**Knowledge system + historical experiments (BUILT 2026-08-30):** `docs/techniques/tip/KNOWLEDGE-PLAN.md`
(research + decided options) + `KNOWLEDGE-BUILD-PLAN.md` (phases, findings). Tip notes have per-scope
TTLs (`daily:*` 14d, `ticker:`/`source:` 90d — citation in a live run refreshes; `rule`/`general`
audit-gated; expiry is QUERY-TIME, no sweep; 📌 pin clears it) and the weekly audit also judges
ticker/source/general groups (`run_knowledge_audit`). Discord watch entries carry `mode: tips|context`:
context channels (trading-floor) mirror + digest but NEVER auto-intake; `onboardDays` backfill cap is
90 (mirror cap 50k). Digests: `techniques/tip/digest.py` — one `daily:<date>` note per channel-day +
≤5 promoted nuggets (ticker:/source: only), digest-now button, nightly gated by
`techniques.tip.digest_enabled`. Historical experiments: `tools/tip_experiment.py` (+
`techniques/tip/experiment.py`, API `/api/tip/experiment/*`): signals tagged `extraction.experiment`
are FORCED onto the replayed path — zero orders/books/proposals/dedupe/scorecards (PLATFORM-RULES
invariants 12–13, guard tests in `tests/test_platform_separation.py`) — appraised in historical mode
and graded by a rubric batch-review run. UI: Tips → **Knowledge** tab (`/inbox/knowledge`).
Intake stays in `zargar/signals/` (extraction v2 with Discord shorthand + screenshot transcription,
dedupe→`seen_count`, verification where price-position failures **park** the signal, an implied
non-actionable call demotes to **shadow** — books + scorecard, never a proposal — and content whose
own `stated_at` is > `techniques.tip.max_tip_age_hours` old is **replayed** on history via
`techniques/tip/replay.py` instead of traded); the technique is `zargar/techniques/tip/` (plan.py builds level-touch plans, horizon.py
bounds waiting by the tip's contract expiry − `techniques.tip.entry_cutoff_dte`, express.py picks
the stated contract verbatim, runner.py = `TipRunner(PlanRunner)`). **Dual shadow books per source**
(`Portfolio.book`): "immediate" buys at tip time, "armed" waits for the level (morning
`tip_shadow_arm` scheduler job) — never blended; the scorecard compares them and the trust bar is
judged on the ARMED book. Filled tip entries hand off to `engine.position_manager` (2b) and the
session runner forgets them. UI: `pages/InboxPage.tsx` = the **Tips** page (Tips · New tip · Analyst · Inbox tabs,
+ a set-apart ⚙ Sources config tab; bare `/inbox` = the Tips list).
**Flow technique (BUILT 2026-08-27, context-only — places no orders):** `docs/techniques/flow/PLAN.md`
+ `UI-PLAN.md`. Nightly scan (16:45 ET, engine scheduler) reads `option_chain_snapshots` (research
feed is the single writer; scoring-only live fallback) → `flow_reads` verdicts (Vol/OI flags,
overnight OI confirmation, repeat streaks). Context lines are journaled per delivery
(`FlowContextServed`) into tip verification and EM analyze (`config.flowContext` — a note, never a
rule); symbols scoring ≥ `techniques.flow.universe_score_min` on 2 of 3 days join the universe as
provenance "flow". UI: `pages/FlowPage.tsx` (Reads desk · Symbol Story drill-in · Brief tab).
Thresholds got their FIRST calibration 2026-08-29 (`tools/flow_calibrate.py`, flow PLAN §7:
dte_min=3, premium_min 250k, vol_oi_min 2.0, premium-weighted score) — PRELIMINARY on one
day-pair; re-run the sweep at ≥5 day-pairs before flipping `techniques.flow.calibrated`
(which upgrades confirmed high-score flow tips to explicit_call).
**Another session may switch YOUR worktree's branch** (happened twice on 2026-09-09; two commits landed on other desks'
branches): run `git branch --show-current` before every commit and check a PR's file list before merging it.
**Parallel Claude sessions:** the shared test DB (`zargar_test`) is dropped/recreated per test —
concurrent sessions corrupt each other's runs (phantom FK errors, DROP deadlocks). When another
session may be testing, create your own DB on :5433 and set
`ZARGAR_TEST_DATABASE_URL=postgresql+asyncpg://zargar:zargar@127.0.0.1:5433/zargar_test_<name>`. The runtime also holds positions
for **days or weeks** (BUILT 2026-08-27: `execution/positions.py` + `policies.py` + `simulate.py`;
guide in `docs/BUILDING-A-TECHNIQUE.md` §2b): exits are policies-as-data (ladder / trailing / time /
DTE / credit-target), state is write-ahead and restored regardless of date, shares held overnight get
a venue-side GTC stop, options overnight require `app_managed` + the explicit acknowledgement, and
the chaos suite (`tests/test_position_chaos.py`, 14 scenarios incl. live-vs-simulate parity) is the
acceptance gate — real money holds overnight only after an Alpaca-paper pass + practice soak.
**Sign-in (2026-08-26):** `docs/AUTH.md`. `zargar/auth.py` verifies Google ID tokens (PyJWT + Google JWKS)
and gates on `ZARGAR_GOOGLE_ALLOWED_EMAILS`, then issues an HS256 session (HttpOnly `zargar_session`
cookie + token in the body for WS `?token=`). `require_auth` accepts static token, bearer session, cookie
or `?token=`; `/api/auth/*` are the only public routes. Microsoft/Office 365 are listed as disabled
providers on the login page (`AuthService.providers()`). Frontend: `pages/LoginPage.tsx` gates `App`
when `auth.required && !user`; a 401 anywhere flips the store to the login screen.
**Mobile (built 2026-08-26):** `docs/MOBILE-PLAN.md` (phases, decisions) and `docs/MOBILE-ACCESS.md`
(Tailscale/HTTPS/token handoff, real-device checklist). Phones (< 640px, or landscape ≤ 500px tall,
`lib/viewport.ts`) get a bottom tab bar (Now · Trade · Tips · Portfolio · More), no sidebar, a
compact TopBar with HALT always visible, and `Sheet` instead of modals/popovers (`components/Sheet.tsx`;
`Modal` becomes a Sheet on phones). `src/mobile.css` is the ONLY place for phone/touch rules — it loads
after `styles.css`; never add `@media (max-width…)` to `styles.css`. Armed "Now" (`components/armed/
NowView.tsx`) is the phone home fed by `GET /api/technique/armed/summary`. Safety: `mobile.exit_only`
(default on) + RiskGate `phone_entry_blocked` — the API stamps `OrderIntent.client` from the
`X-Zargar-Client` header, never from the body. Push: `zargar/push.py` (pywebpush, VAPID + subscriptions
in settings), SW at `frontend/public/sw.js` (shell only, never `/api`). Gate every UI change with
`cd frontend && npm run mobile-audit` (Playwright device matrix; screenshots in `frontend/.mobile-shots/`,
gitignored; sign-in is enforced, so pass `ZARGAR_SESSION=$(python -m zargar.tools.mint_session)` from
`backend/` or every route screenshots the login page); `scripts/start.ps1` rebuilds dist when sources are newer — don't run `npm run build` in
parallel with it.
**Trade check (2026-12-06, v0.9.75; INFORMATION ONLY):** `zargar/research/trade_check.py` - multi-day Monte Carlo of a buy's stop from the stock's own days (full history AND last 60 sessions; the worse leads), history replay, headlines, next earnings. Used by Scout's agent (`odds`/`news` tools, `ScoutAgentProposal.tradeCheck`), every armed standing-order BUY (card + `TradeCheck` event, never blocks), `GET /api/trade-check/{symbol}` and the Standing orders page. Never let it gate anything before the preregistered 2026-12-21 review (docs/techniques/scout/PLAN.md 9.11). Claude Code skills for decisions live in `.claude/skills/` (`/trade-check` + MIT day-trader-skill tools); their working files go to the gitignored `trader/`.
**Bug-missed trades (2026-09-02):** replay them AFTER the fix into the counterfactual ledger (`execution/counterfactual.py`, `technique_review counterfactual <run> --trigger r1 --reason ...`, Armed > History "Missed by a bug") - NEVER book a synthetic fill into a portfolio (PLATFORM-RULES invariant).
**EM flow confirmation (T-12): MEASURED AND REJECTED on history 2026-09-09** - `docs/techniques/enhanced-market/FLOW-CONFIRMATION-PLAN.md` (verdicts in TRADING-RULES T-12). The sweep detector is research tooling only: `research/optiontrades.py` (Alpaca option trades -> sweeps; history uses the tick test, live would use the NBBO), `flow_sweeps` table, `tools/optiontrades_backfill.py` / `flow_variant.py` / `flow_sweep_universe.py`. Neither the confirm gate nor sweeps-as-trigger had an edge (847 sweep trades mean -13% premium); no `flow_confirm` runtime knob exists and none is planned unless 10 sessions of live NBBO-classified sweeps say otherwise.
**EM external review (2026-09-14):** packet `docs/techniques/enhanced-market/reviews/DEV-TEAM-HANDOFF-2026-09-14.md`; Delivery A done (`reviews/DELIVERY-A-RESPONSE-2026-09-14.md`, reviewer cases adopted as `tests/test_em_review_*.py` - never weaken them), closure review `reviews/2026-09-14-fa-closure-review.md` (FC-01: the final entry guard judges the CURRENT quote via the pure hook `judge_entry_quote`), Delivery B designed (`reviews/DELIVERY-B-DESIGN-2026-09-14.md`) and its FIRST PR built (source revisions/artifacts/jobs ledger `technique/source_revisions.py`, backfill tool `tools/em_source_backfill.py`, order-free boundary `execution/origins.py` - a `scenario:*` run never arms; the 19-note backfill was applied 2026-09-14; next PR built the same evening: gateway deletions as tombstone revisions, transcription/extraction through fenced artifacts + checkpoints - `tests/test_em_source_wiring.py`; WI-01..05 ownership/revision fixes - `tests/test_codex_worker_revision_ownership.py`, `tests/test_em_worker_ownership.py`; WF-01..03 - `tests/test_codex_worker_followup_boundaries.py`, `tests/test_em_worker_followup.py`; the runner's optional `authorize` arm boundary), cleared and DEPLOYED as v0.7.75 build 0014640 (release verdict `reviews/2026-09-14-3f1d665-release-verdict.md`), C/D open. `/api/health.build` is the launch-bound SHA: a process started before a file edit does not contain the edit. FIX-01 repair: `tools/em_reconcile_fallback.py` (dry run; `--apply` is a human step). **Strategy research (2026-09-14/15, order-free):** `reviews/STRATEGY-PROPOSAL-2026-09-14.md` - source candidates `tools/em_source_candidates.py` (ledger in `research/`), shadow exit observations `TechniqueExitShadow`, target-distance diagnostic `TechniqueTargetDistance`; nothing from them arms or trades. **Deterministic live entry (2026-09-15, user decision, `deterministic-entry-v1`):** EM's live entry decision is made by
application rules (`technique/entry_decision.py`, pure, over the actual tracker transition) through the runner hook
`fire_review_policy` / `fire_decision`; the fire-time critic is off the entry path (setting
`techniques.enhanced_market.fire_decision_mode` deterministic | legacy rollback; `fire_evidence_mode` off | after_close =
optional evidence-only review via `tools/em_entry_evidence.py`); other desks keep the legacy hook default; plan + rule map in
`reviews/deterministic-entry-2026-09-15/`; migration preview `tools/em_fire_policy_migration.py`.
**Profitability cohorts (2026-09-15, reviewers' P-01..P-03):** frozen definitions
`research/PROFITABILITY-COHORTS-2026-09-15.md`, per-session order-free report `tools/em_profitability.py` ->
`research/profitability/<date>.md` (baseline beside the `long_bounce_next_resistance` cohort, `small-position-exit-v1`
unknown until the observer + `shadow_p02_candidate` are activated, contract friction with an 8% ranking marker that is
never a gate).
**EM method change plan (2026-09-12, IMPLEMENTED the same day on the user's decision; C3 on, C4/C5 off after sweeps):** `docs/techniques/enhanced-market/METHOD-CHANGE-PLAN-2026-09-12.md` (C1 tradeable-vehicle universe, C2 shares fallback in Practice, C3 gap-day policy, C4 targeted scratch, C5 consolidation-break trigger, C6 keep/measure). Verdicts in TRADING-RULES §5 2026-09-12.
**EM stop rule + scorecard (2026-09-22, user decision):** `technique/em_scorecard.py` / `python -m zargar.tools.em_scorecard` - after 20 evaluable baseline sessions (from 2026-09-22) with cumulative R <= 0 and bootstrap upper mean R < +0.1R the paid review stops (`techniques.enhanced_market.paid_review` false, a human step); preregistered tests with fixed samples (shares fallback, short puts prime, stop vs volatility, one-touch levels, rules vs model) - a partial reading is never a verdict, don't tune those knobs before a test is ready. Recurring prep: `scripts/em-evening-batch.py` + `scripts/em-install-session-checks.ps1`. `TechniqueExitQuote` records each EM exit's decision quote. A US share class (BRK.B) streams from Alpaca (`is_us_share_class`).
**EM fully deterministic (2026-09-23, user decision, v0.8.37):** `technique/em_deterministic_prep.py` prepares the BASELINE book from the graded sheet by rules (zero model calls) once `techniques.enhanced_market.preparation_policy=deterministic`; the paid evening batch stands down (`paid_review=false`). Rollback = both keys back. Only author-note ingestion still calls a model automatically.
**One Practice book per technique (2026-09-08):** `techniques.<id>.default_portfolio` routes each technique's fills (EM also `technique.arm.default_portfolio`); the old shared book is archived, never a fallback (PLATFORM-RULES invariant 15).
**New technique? Start at `docs/BUILDING-A-TECHNIQUE.md`** — the engine's capabilities (marketstructure,
PlanRunner hooks, settings resolver `techniques.<id>.<key>` → `execution.<key>`, scheduler, calendar,
chain snapshots, tags/caps, never-list) and the testing bar. **`docs/PLATFORM-RULES.md` is the shared judgement log** (invariants, engine-level findings, shared-knob
change log) — read it before touching the runtime. **`docs/techniques/enhanced-market/TRADING-RULES.md` is
EM's own judgement log** — findings, open questions with
decision thresholds (e.g. is `gap_void_r=1.0` too strict), theories, and the change log
of every rule/parameter change. Update it whenever a session teaches something about
the METHOD (not the code); date every claim and cite its run/scorecard/sweep. Check its
"Rules under observation" before tuning any technique threshold.

Tests default to `postgresql+asyncpg://zargar@127.0.0.1:5433/zargar_test`
(override: `ZARGAR_TEST_DATABASE_URL`). Runtime default is port 5432 per
docker-compose.

## Versioning

For technique-page layout and interaction consistency, follow
[docs/UI-CONVENTIONS.md](docs/UI-CONVENTIONS.md); Team2 is the compact desk reference.

App version = `frontend/src/changelog.ts` (`APP_VERSION` + the curated CHANGELOG the
top-bar `v…` chip shows), mirrored in `frontend/package.json`, `backend/zargar/__init__.py`
and `backend/pyproject.toml` — bump all four together. Every user-visible change adds a
CONCISE entry (tag: major/new/improved/fixed/security) to the current release's block;
start a new block when the user calls a release. `/api/health` reports the version.
**Version races are real (three collisions on one weekend):** four desks bump
concurrently — ALWAYS re-read main at release time, take the next FREE number, and on
a collision renumber YOUR block (never rewrite another desk's released block). Run
`npm run build` BEFORE committing any changelog merge: a bad union once shipped two
`APP_VERSION` consts and dropped a desk's release notes.
**Numbering (user decision 2026-09-16):** the 0.7.x series ENDED at 0.7.99; the next release was 0.8.01 and
the series moves up from there (0.8.02, 0.8.03, …) — never 0.7.100 and never a fourth component.
`npm run check-release` verifies these values and the package lockfile; the
frontend production build runs this check automatically.

## Hard rules

- **Every order goes through `RiskGate.evaluate()`** — no code path may submit
  to an executor without it (bracket children are the one exception; they only
  reduce exposure). Kill-switch state must always be honored — in all four scopes
  (global switch, per-book daily-loss halt, per-technique day-loss pause, per-book PAUSE that
  survives restart and day rollover; PLATFORM-RULES 2026-09-04 + 2026-09-15): runners ask `engine.trading_halted(portfolio_id)`, never `halt.engaged` alone.
- **Journal every decision** via `Journal.append()` (`events` table is
  append-only; never update/delete rows). Quotes are never journaled.
- Money paths are write-ahead: persist the intent before routing; on unknown
  outcomes reconcile, never resubmit blindly.
- New runtime knobs go in `settings_service.DEFAULTS` (dot-keys) so they're
  UI-editable and journaled — not in env config, unless needed pre-DB.
- Wire format is camelCase (REST + WS). WS deltas are per-topic; quotes are
  conflated ~10 Hz for the UI while engine consumers read the raw bus.

## Gotchas (learned the hard way)

- `zargar/api/*.py` must NOT use `from __future__ import annotations` —
  FastAPI can't resolve locally-scoped Pydantic request models from string
  annotations (params silently become query args).
- Zustand selectors must return **stable references**: never `.filter()` /
  `Object.values()` inside a selector (React error #185 infinite loop);
  select the container, derive with `useMemo`.
- Highcharts v12: import from `highcharts/esm/...js` (e.g.
  `highcharts/esm/highstock.js`); EMA+SMA both register via
  `esm/indicators/indicators.js`; `time.useUTC` is gone (use `time.timezone`).
  Chart updates are imperative via ref — never route ticks through React props.
  Highcharts 12 keeps series data in a DataTable: `series.xData` is **undefined** — use
  `series.getColumn("x")`. Phone charts: `tooltip.followTouchMove` must be OFF or a finger
  can never pan (Pointer.pinch sets `initiated=false`); gestures live in `lib/chartTouch.ts`
  (`touch-action: pan-y`, pan/pinch/tap/double-tap, live-edge follow) — reuse it, don't re-derive.
- ib_async ≥ 2.0: `qualifyContractsAsync` returns `None` **in-slot** for
  failed contracts — always check before use. Canadian listings:
  `.TO` → `primaryExchange="TSE"`, `.V` → `"VENTURE"`, currency CAD.
- Sim engine is seedable (`ZARGAR_SIM_SEED`) — tests rely on
  `sim_tick_interval=0.03`, `sim_history_minutes=30` via
  `tests/conftest.make_test_config`.
- pydantic-settings precedence: real env vars beat `backend/.env`.
- Yahoo: the v7 `finance/quote` endpoint serves unauthenticated callers
  **hourly-frozen snapshots** (regularMarketTime pinned to the top of the
  hour) — cache-busting and crumbs don't help. The v8 `finance/chart` 1m bars
  ARE live (seconds old); the feed polls those per symbol. SnapTrade's own
  quotes endpoint requires userId/userSecret and rejects personal-key auth.
- Day change = regular-session price vs the PREVIOUS close (Yahoo chart meta
  `chartPreviousClose`/`regularMarketPrice`, carried on `Quote.prev_close` /
  `reg_price` / `session`), never today's first bar — brokers all quote it that
  way and a gap-up otherwise vanishes. Pre/after-hours moves show separately.
  Day sparklines/charts are seeded from Yahoo's real 1m session bars on
  `ensure_symbol` (not ticks-since-boot) and filtered to 09:30–16:00 ET.
  `Quote.day_high/day_low/volume` are SESSION-to-date (F19, 2026-09-04): seeded from Yahoo's
  regular-session values on every context poll, widened only by 09:30–16:00 ET prints, reset
  on a new ET session — never "since the process started".
- SnapTrade accounts hold cash in SEVERAL currencies at once (Webull CASH
  keeps a USD wallet inside a CAD account) — always sum ALL `/balances`
  entries FX-converted, never just the account-currency row.
- SnapTrade (personal auth): omit userId/userSecret; sign
  `{"content","path","query"}` as sorted-keys compact JSON, HMAC-SHA256,
  base64 in a `Signature` header (`SnapTradeClient._sign`). Accounts created
  after May 2026 get **410** from the legacy `/positions` and `/holdings`
  endpoints — use `/accounts/{id}/positions/all` (numbers arrive as strings,
  exchanges are MIC codes like XTSE, `instrument.kind` discriminates types,
  CDRs come pre-suffixed e.g. `AAPL.TO`).
- SnapTrade Connection Portal redeem tokens are session-bound: generate ONE
  re-auth URL at a time (`snaptrade_check --upgrade` enforces this) — a
  second URL from the same run dies when the first login completes.
- SnapTrade trading: soft limit 1 trade/sec/account (executor throttles);
  fills arrive by polling `recentOrders` — emit incremental deltas with
  deterministic exec ids or re-polls double-apply executions.
- Dry-run orders must NOT consume the rate/duplicate risk budget — the
  confirm dialog pre-flights every real-money order as a dry run first.
- The real-money confirm dialog triggers on `kind === "live"` portfolios
  only; sim/shadow/paper submit instantly.
- Yahoo v8 chart returns **HTTP 400** for a request window wholly in the future —
  `history.clip_request_window` ends every request at now; keep it that way.
  Walk-forward sweeps run symbols concurrently and score in a **process pool**
  (`technique.walkforward.workers`, 0 = auto; tests set 1 = thread) — the CPU half
  (`walkforward.compute_symbol_rows`) must stay pure/picklable. Sweep plans are built
  from `walkforward.plan_window()` = the same per-tf `SESSIONS_FOR_TF` windows
  `analyze()` fetches — change one, change both, or promoted runs stop matching their
  sweep rows (tests assert equality). A **plan sheet** (`start_plan_sheet`, Validation
  tab "Prepare the next session") is a sweep with `params.kind == "next"` whose rows are
  `result.pending` until `score_sheet` replays them — it mints no runs and calls no LLM.
- Technique/LLM: structured-output schemas must stay **flat** (nested models +
  enums → 400 "compiled grammar is too large"); signal extraction outgrew the
  budget entirely (nested 18-field list → "Schema is too complex" even with all
  enums flattened to str) — `signals/extraction.py` uses **prompted JSON +
  local pydantic validation** (enum vocab enforced by validators in
  `signals/schemas.py`), not `messages.parse`; Opus 5 defaults thinking display
  to `omitted` — pass `display: "summarized"` to stream it; never trust an
  image's extension, sniff the bytes (`technique/llm.py::sniff_media_type`);
  Yahoo 1m history ≈ 20 days back (8 days/request), 5m 60 d, 1h 2 y.
- Options chains come from CBOE's free delayed endpoint by default
  (`cdn.cboe.com/api/global/delayed_quotes/options/{sym}.json` — greeks + IV
  included, no auth; Tradier needs a US address so it's optional via
  `options.provider` + `ZARGAR_TRADIER_TOKEN`). CBOE is US listings
  only — `.TO`/`.V` symbols have no chain there.
- Technique settings (`technique.*`, `llm.*`) are UI-editable.
- Execution exits are **reduce-only** (`OrderIntent(reduce_only=True)`): RiskGate
  runs a safety-only list so a stop/flatten is never blocked by an entry cap, the
  rate/duplicate window or the daily-loss halt; `risk.halt_allows_exits` (default
  on) lets the kill switch still close positions. Shared execution machinery lives
  in `zargar/execution/` (`SessionListener` loops + order index, pure `exits`
  decision/intent, `ManagedTrade`); `PlanArmer` subclasses `SessionListener`. New
  techniques reuse that layer instead of re-implementing order management.
- Armed plans default to the **options** instrument, and since 2026-09-12 EM Practice arms fall back to SHARES when
  the option is untradeable (`techniques.enhanced_market.entry_fallback=shares`; the nightly `em_option_liquidity`
  screen marks 24/135 names option-tradeable; the pick retries the next strike / next expiry on a wide spread) -
  a test that expects the no-contract FAILURE path must set the fallback off. Default pick: (just-OTM call via
  `technique.option_pick`, BUY LMT at ask, SELL at bid, P&L × 100, <3 contracts
  exit in full at TP2); tests that only need share fills must arm with
  `"instrument": "shares"`. Option quotes reach the risk gate only through
  `engine.quotes.on_quote()` (not a bare bus publish), and the sim executor
  needs a quote *after* its 120 ms latency to fill — publish twice.
- SnapTrade options (verified 2026-08-21, `snaptrade_options_check`): orders go
  to `POST /accounts/{id}/trading/options` with **space-padded 21-char OCC**
  symbols (`"F     260828C00014500"`), actions `BUY_TO_OPEN`… and **string**
  prices; preview via `…/trading/options/impact`. **Webull Canada supports it,
  Wealthsimple does not** (code 1156). Personal keys get 401 on SnapTrade's
  `optionsChain`/option-quote endpoints and 404 on `/optionsHoldings` — chains
  come from CBOE, option positions from `/positions/all` (`kind == "option"`),
  live contract last/bars from Yahoo v8 chart with the **unpadded** OCC symbol.
- Schema changes: `db.create_all` also ADDs missing columns on existing tables
  (additive only — NOT NULL columns are back-filled from the mapped default).
  Dropping/renaming a column is still manual.
- Every technique run carries `result.trace` (one record per decision, with a
  prose reason) and `config` (prompt/rulebook/code/process versions, thresholds,
  settings, `barsAssetId`). Add a `vp.note(...)` when you add a step to the
  pipeline; never strip the trace. `technique_runs`/`events` are never edited —
  reviews and replays are new rows.
- **Gap rules are judged on the 09:30 bar only** (`TriggerTracker`); a plan armed/restored
  after the open fetches the opening bars from history first (`_complete_opening_bars`),
  else the trigger runs `gap_unchecked`. Never evaluate a gap on "the first bar seen".
- **R2 is measured where the position exits** (`technique.rr_gate_target=auto` → TP2 for
  < 3 contracts); tests that encode the book's TP3 arithmetic pin `tp3` in their rig.
- Live 1m bars: `BarAggregator` holds a sampled bar ~5 s for the Alpaca exchange bar
  (`feed.exchange_bar_hold_seconds`); consumers get ONE bar per minute (`source: exchange`
  when corrected). The fire→decision→order chain runs off the bar loop (`_spawn_fire`; EM's decision is the pure deterministic rule set since 2026-09-15, the critic only under `legacy`);
  tests/manual feeds call `armer.on_bar()` which awaits `wait_fires()`.
- **Both sides are planned** (`technique.long_only` off): trigger kinds `bounce`/`breakout`/
  `wedge_break` (long, calls) and `reject`/`breakdown` (short, PUTS only — never share
  shorting). Everything price-relative (tracker, `outcome.simulate_plan`, `exits.plan_exit`,
  `quote_stop_breach`, option pick `min_strike`) takes the direction; keep mirrors in sync.
- Universe = `technique/universe.py`: core list (`technique.walkforward.symbols`, 117 liquid
  names) + `technique.universe.extra` + daily auto most-actives (price floor) − exclude;
  `service.universe()` / `GET /api/technique/universe`. Don't hand-edit the core in settings
  DEFAULTS — it is `CORE_UNIVERSE`.
- Stops exit on the bar CLOSE (`technique.stop_on_close`), the 0.25R quote breach is the
  crash brake; sizing is risk-based (`technique.arm.contracts`=0) with Friday/0DTE
  multipliers; 0DTE only before `technique.arm.avoid_0dte_after` (10:30).
- Pre-open (09:25 ET): `PlanArmer._preopen_check` judges plans against the pre-market print
  and may re-plan with `build_session_plan(reference_price=)`; a re-planned run's
  `referencePrice` is the tracker's prev_close for the gap rule.
- Auto mode never arms without a loss halt (`_ensure_loss_halt`, fallback
  `technique.arm.daily_loss_fallback`). **EM's live entry is DETERMINISTIC since 2026-09-15**
  (`techniques.enhanced_market.fire_decision_mode=deterministic`, `deterministic-entry-v1`: the app's rules judge
  the tracker's actual transition in <1 ms, journal `TechniqueEntryDecision` with frozen snapshot + bars, no model
  on the entry path; `fire_evidence_mode=off` | `after_close` = optional evidence-only model pass later). The
  critic machinery below applies only under the explicit `legacy` rollback (and to other desks' runners): the
  critic fails OPEN with a timeout + per-day budget (`technique.arm.critic_fail_budget`) that pauses the plan, and
  its veto is a knob (`execution.critic_mode` = veto | momentum_only | advisory; EM ran `momentum_only`
  2026-09-09..15 - TRADING-RULES §1.4, §5). EM doc map + state of play: `docs/techniques/enhanced-market/README.md`.
- Armed plans also run a ~2s **quote stop watch** (`technique.arm.quote_exit*`):
  exit-only, fires when the underlying's live quote is decisively through the stop
  (excess_r × risk beyond, N consecutive polls). Never add an entry path to
  `SessionListener.on_quote_watch` — sub-minute entries cannot be validated (no 5s history).
  The same loop also runs the **premium stop** (options bleeding past
  `technique.arm.premium_stop_pct`) and the **failed-exit watchdog** (market retry
  every 30s ×5, then alert). Armed-plan failures escalate through `PlanArmer._alert`
  (log + journal + WS toast + Telegram) and surface as `needsAttention` on the
  snapshot — wire new failure modes through those two, not bare log lines.
- **Armed plans can trade.** `technique/arming.py` modes: alert / proposal / auto. Auto mode
  places orders only via `OrderManager.place()` (RiskGate inside) and honours the kill
  switch; auto on a live/paper account needs `technique.arm.allow_live_auto`,
  `trading.mode=live` AND the per-arm `allowLive` acknowledgement. Order `source` is
  `technique` (the column is 12 chars). Exits are managed on closed 1m bars; everything is
  journaled under the plan run id (`GET /api/technique/armed/{id}/audit`).
- **R6 schedule is enforced** (`technique.enforce_session_windows`): a setup found
  outside 09:30–10:30 / 14:45–16:00 ET is watch-only; an as-of outside the session makes
  `analyze()` build a *plan* (`mode="plan"`, verdict `plan`) instead of a fill; scans and
  the backtester are window-gated. Plan triggers and live arming share
  `walkforward.TriggerTracker` — change one path, both change.
- Outcomes (`technique_outcomes`) are scored by `outcome.simulate_plan`, the same
  walk-forward the backtester uses — change one, change both. Yahoo 1m depth
  (~20 d) bounds how late a run can still be scored; the bars snapshot saved per
  run is what makes replay possible after that.
- **Bars have provenance (F75, 2026-09-09):** `Bar.source` / `bars.source` (exchange | sampled | sim | unknown); write only
  through `persist_bars` (precedence upsert, calendar gate, sim refused unless `persist_sim_bars`); a decision that reads
  history validates sessions and cites `marketdata.dataset_version`. Repair/audit: `python -m zargar.tools.bars_repair`. **Team2 contracts (F104/F105, 2026-09-10):** the read walks the plan's
  `listedStrikes` (stamped from the chain at the first bar; sweeps walk the grid and say so) and the live picker re-prices
  candidates on the NBBO before any refusal — never re-introduce a delayed-ask veto or a synthetic strike grid on the live path.
  **Restarts go through `scripts/start.ps1`'s readiness check** (`/api/ops/restart-check`); assistants use the scheduler's
  `ZargarRestart` task, never `start.ps1` from their own shell (PLATFORM-RULES invariants 17–18).
- **"Today" has ONE anchor and it is the server's** (2026-09-14, PLATFORM-RULES 21):
  `PositionKeeper.day_start_equity(pid)` = the last PERSISTED equity point before 04:00 ET
  (the previous session's close — same basis as the day-change rule for prices above), and it
  ships as `dayStart` beside `equity` on `/api/portfolios`, the snapshot and the 30 s portfolio
  push. Never derive a day move from a chart array: those are session-filtered, thinned and
  flat-collapsed, so the baseline moves on every reload — the Dashboard read RED on a green
  morning for exactly that reason. A broker sync shifts the anchor (it is a level-set, not P&L).
- **An option is valued on its book, not on a print** (2026-09-14, PLATFORM-RULES 22):
  `PositionKeeper._mark` takes the mid whenever there is an ask (`ask > 0 and ask >= bid`,
  a 0 bid included); a lone `last` is used only when there is no ask at all. Shares are
  unchanged. `frontend/src/lib/liveEquity.ts` mirrors this rule — change one, change both.
  One stale print on a thin 0DTE contract put +$1,406 into a book's persisted equity history.
- **Downsampling keeps the extremes** (2026-09-14, PLATFORM-RULES 23): `portfolio._decimate`
  (and the client thinning in `DashboardPage`) keep each bucket's min and max, never every Nth
  sample — the same 1D window otherwise reported a different high depending on where the
  buckets fell.
- **The board follows the tape.** The engine pushes equity per book every 30 s on the
  `portfolio` topic; the store keeps those in `equityTicks` and charts extend themselves from
  it (`useAsync` is fetch-on-mount — anything that must stay current needs more than a fetch).
  Between pushes, running totals mark live off the quote stream (`useLiveEquity`), so the top
  bar, the Dashboard headline and the curve's NOW all show the same number at the same instant.
- Patching files from scripts on Windows: open with `encoding="utf-8"`
  (the default cp1252 silently corrupts em dashes / arrows).

## Testing conventions

- Integration tests drive the real `Engine` on the sim broker and the real
  API via `httpx.ASGITransport` (lifespan not run — engine started manually).
- LLM extraction is never called in tests: build `ExtractionResult` fixtures
  and call `signals_service.handle_extraction()` directly (see
  `tests/test_api_and_pipeline.py::canned_extraction`).
- Async predicate waits use `tests/conftest.wait_for` — no bare sleeps.
- UI verification: build, then Playwright against the served app
  (`/opt/pw-browsers` chromium in the dev container).
**Team2 technique — RETIRED 2026-10-05 (user decision, "for now"): `techniques.team2.enabled=false`, no plans minted or armed, experiments + selection study off (S1 stopped at 10/60, no result), books archived; all books lost on price before fees (45 entries, -$4,135 gross / -$6,425 net); closing record + revival steps `docs/techniques/team2/notes/research/2026-10-05-retirement.md` — read it before touching Team2; a settings reset would re-enable it (code default is True). What follows describes the desk as it ran. (BUILT v0.1 2026-09-03; the Team2 desk = this session's group):** `docs/techniques/team2/` — Casey/@Team2Trading's SPY/QQQ/IWM 0DTE method (4 levels + 13/48/200 EMA on 2m + 15m-close confirmation, EMA13 pullback entries, ~$0.50 premium-targeted contracts, +50/+100% trims, flatten 15:45). `README.md` (doc map, capture recipe), `METHOD.md` (numbered rules, §7b/§7c from images + videos), `PLAN.md` (decisions D1–D14, engine list §3b, review §3c, phases with checkboxes), `TRADING-RULES.md`, `SOURCES.md` + `notes/` (49 posts, 2 transcripts, 145 images — jpg local only). Code: `zargar/techniques/team2/` (rules/regime/scenario/levels/plan/premium/**session.py = the one pure read**/runner/service), `api/routes_team2.py`, `frontend/src/pages/Team2Page.tsx`, `tools/team2_sweep.py`. **Built completely separately from EM** — shared engine additions (ext-hours bars, `marketstructure/aggregate|indicators|dailylevels|market_calendar`, `options/pick`, `research/macro_calendar`, per-technique 0DTE RiskGate policy `techniques.<id>.zero_dte`) are logged in PLATFORM-RULES; never edit EM's `zargar/technique/` for Team2. User decision 2026-09-03: **Team2 IS a 0DTE technique** (its own gated policy). Tests: `pytest tests/test_team2_*.py tests/test_codex_*.py tests/test_marketstructure_extended.py` (own DB `zargar_test_team2` on :5433; `test_codex_*` = reviewers' regressions adopted verbatim). **Status 2026-09-16 (live v0.7.94):** AUTO on the `Team2 Practice` book ($10k) since 2026-09-08; cohort v2 (from 2026-09-11) is the evaluation set — listed strikes, live NBBO the only contract authority (`require_fresh_quote`), one warm-up rule, the full candidate→quote→order→fill→exit trail journaled (`TechniquePlanContract`); first v2 fills 2026-09-16; twenty sessions trigger a review, never a promotion (PLAN §3d). The 2026-09-14 EOD corrective batch is CLOSED (v0.7.82: durable refusal overlay on the shared `state_extras`/`entry_gate`/`entry_guard_predicate` hooks, decision watermark, `SubmitUncertain` resolved only by the venue's report with cumulative fills, orphan stop); F127 0DTE cap clamp v0.7.88. F81b (`target_replan=structure`, gap days) ON under observation. Research knobs OFF: `no_trade_zone` (C1 conjunction), `pm_room_atr`, `min_target_atr`, `key_levels` (C2 D1/D2/D3, built + accepted, sweeps via `zargar.tools.team2_c2_report` once C6 lands; validation 09-14..10-09 sealed); C4/C5 undefined; near-ITM eligibility = user decision. **Profitability track:** exploratory comparisons + sheet rev. 2 accepted (sizing cap `size_full=0.5` first, C1 follow-on; sampled −$800 MTM threshold → per-book PAUSE `POST /api/portfolios/{id}/pause`, never auto-revert); parallel experiments BUILT and OFF on three labelled sim books (`Team2 Control` / `Team2 Sizing 0.5` / `Team2 C1 Conjunction`; `techniques.team2.experiments` whole-map schema with roles, overrides frozen on the plan at mint, per-book counters, verified transitions; read-only receipt `zargar.tools.team2_receipt` = PREPARED, blocker C6) — activation needs the reviewed `notes/research/c6-evidence.json` + the other team's GO; sim-only, never real money. Deploys only via the `ZargarRestart` task after `/api/ops/restart-check` (assistant shells are elevated; `start.ps1` refuses them). Watch job `team2-market-watch` RETIRED 2026-09-24 (log archived under `notes/archive/`); after each close run the study status, `zargar.tools.team2_exit_review` and the opportunity audit; findings F13–F131 in TRADING-RULES. **Plan of record: `notes/research/2026-09-24-sharp-pencil-plan.md`.** **Profitability study 2026-09-19, corrected pass (`notes/research/profitability-2026-09-19/00-decision-sheet.md`): INSUFFICIENT EVIDENCE of an after-cost edge - simulated execution on REAL option prints gives -3.7%/trade (date-clustered 95% -7.9..+0.8) at the books' fee, ~0 with no fee, -7.6% at one tick/leg; the print proxy errs ~$0.03/leg vs our fills; nine preregistered variants failed their criterion; the sweep's Black-Scholes premium formula is unreliable in level and sign (+22% on the same trades) - never quote a Team2 sweep number that was not priced on real prints, never call replay numbers fills, use date-clustered intervals (harness in that folder; run its scripts with PYTHONPATH set to the worktree's backend or they import the running checkout).** State of play: PLAN §3e; known gaps: README "Known gaps, risks and what could be wrong"; the week-37 plan: `notes/research/2026-09-12-week37-review-and-change-plan.md`; C2 spec: `notes/research/2026-09-13-c2-key-levels-spec.md`. A change to `session.py` touches the live read unless a before/after test proves otherwise (the 0.7.60 lesson).

**Options Cartel documentation:** current guide in `docs/techniques/options-cartel/README.md`; operating policy in `DAILY-PREPARATION.md`, source/pilot distinction in `IGNITION.md`, current implementation limits in `DELIVERY-STATUS.md`. Historical plan/test/deployment records are not live state. Prospective studies and fair baseline scheduling are documented in `PROFITABILITY-RESEARCH.md`; actual daily accounting is separate from research proxies. Use `RELEASE-HANDOFF.md` for reviewed-source, full-artifact and restoration checks.
**Cartel state 2026-09-22 (0.8.33):** start at the README's "State of play" and `reviews/2026-09-22-plan/PLAN.md`.
Practice book = `Options Cartel Practice 10k` (`297d8b39…`, since 2026-09-23; $1,000/plan, ask cap $10, 10 slots; the
$1m `e7b246c9…` is archived); trade flow is the problem (24 plan-days,
11 touches, 0 orders). Versioned switches, all legacy by default and snapshotted per arm: `contractPolicy.selectionVersion`
(`diverse_liquidity_v1` ON in Practice), `rankingVersion` (Practice `executable_cost_v2` since 2026-09-23 20:26 ET;
`executable_cost_v1` drifts to deep-ITM contracts), Practice also ON: `entry.gap_policy=retest_v1`, `setups.dry_up_rule=
non_increasing_v1`; daily history via the shared Alpaca-first path (`nativeDailyBatch=false`: the native path only completes a
day at midnight ET), `entryCadence` (`breakout_5m_v1` Practice-only, long-only, 15m matched
control in `state.control` that outlives the executing lane; unlabelled non-15m saved entries = `legacy_timeframe`),
`entry.gap_policy=retest_v1`, `setups.dry_up_rule=non_increasing_v1`, `minArmTargetR`. Selection deadlines bound expiry,
chain and refresh requests (`_bounded`); a result after the deadline is recorded, never selected. Daily review attribution
(`review_attribution.py`) names the first KNOWN blocker; later windows are not proven counterfactuals. Reviewer probes
`tests/test_pr246_review_boundaries.py` and the end-to-end fixture `tests/test_cartel_end_to_end.py` must stay green.
Dated one-off records live in `docs/techniques/options-cartel/archive/2026-09/`.
**Cartel 2026-09-24..27 (0.8.50/0.8.53):** research collectors OFF (method lab, profitability, intraday, ignition);
entry-grid replay (`tools/cartel_entry_grid.py [--near-miss]`, read-only; run under a memory guard) kept the entry rule
(5m pilot NOT activated). A PREREGISTERED 20-session Practice experiment runs from 2026-09-28: dry-up `ratio_v1` 1.5x,
`minMinuteCoverage` 0.95 (C0 screen), `minArmTargetR` 0.5 - fewer than 8 trades or net <= 0 after fees stops
development (`reviews/2026-09-24-sharp-pencil/PLAN.md` §9). Don't tune its thresholds mid-sample.
**Cartel 2026-10-12 (0.9.28):** the 09-28 sample was INTERRUPTED (shared `trading.mode=live` silently disabled
preparation 10-05..10-12) and RESTARTED for 20 sessions from 2026-10-13 (PLAN §10). Cartel's lane is its own setting
`techniques.options_cartel.workspace` (never derive it from `trading.mode` alone); a disabled preparation alerts. The
trial's score is ONE tool: `python -m zargar.tools.cartel_scorecard` (closed campaigns, net of commissions, no marks).
Real money = Webull Canada via SnapTrade when the staged gates pass (no SnapTrade order has ever been sent; a held
option has no broker stop); `techniques.options_cartel.allow_live_auto` is the user's explicit go only.


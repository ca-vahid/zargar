# Standing orders (built 2026-11-14, v0.9.50)

For combined sales, see [Exit Plans](EXIT-PLANS.md). Use one plan per stock and account. Existing standing sales remain independent until the owner explicitly replaces them. A plan does not inherit a standing sale's timing automatically.

The user's own order plans, executed by the app after **the user** arms them. First use: the ANT IPO week
(test sells/buys Mon 2026-11-16 on Webull + Wealthsimple; ANT buys Thu 2026-11-19, +10% take profit / -10% stop).

## Who does what
| Step | Who |
|---|---|
| Say the plan in plain words ("sell all SPCX on Webull, buy ANT with everything when it lists, TP +10 / SL -10") | user |
| Size and split it across accounts, draft every order as ONE plan (`POST /api/standing/plan`) | Claude |
| Review on **Standing orders** page, press **Arm plan** (one click + confirm) | user |
| Real-money books only: the switch **Allow armed standing orders to trade real accounts** (`execution.standing_orders.allow_live`) | user, once |
| Trigger, price, route, re-price, fill, exits | the app |
| Watch, diagnose, push the user, fix app bugs, draft corrected orders | Claude |

Claude never flips `allow_live` and never submits a real-money order outside a standing order. Claude arms orders only while the user's **delegation** is active (below); otherwise the user arms.

## Order fields
`portfolioId, symbol, side` (BUY/SELL), `qty` **or** `budget` (buys: whole shares that fit), `trigger`
(`now` | `at` + `notBefore` "HH:MM" ET | `listing` = a new issue's first regular-session prints), `expiresOn`
(ET date; unfilled after it = expired), `maxPrice` (buy cap) / `minPrice` (sell floor), `slippagePct`
(limit = ask x (1+s) / bid x (1-s), default 0.5), buys: `takeProfitPct`, `stopLossPct`.

## Execution (zargar/execution/standing.py)
- Every `execution.standing_orders.poll_seconds` (5 s) during 09:30-16:00 ET with a fresh two-sided quote.
- Always a DAY **limit** order through `OrderManager.place` (RiskGate inside; the kill switch blocks buys; sells
  are `reduce_only`). Source `standing`, tag `standing:<id>`.
- Write-ahead: the row is `placing` before the call; after a crash it is reconciled from the tagged order, never
  re-sent.
- Unfilled after `fill_wait_seconds` (60) -> cancelled -> re-priced next tick, up to `max_attempts` (5).
- Refusals keep the venue's reason in `lastError`, are journaled (`StandingOrder` stage `refused`) and pushed.
- A filled buy with exits is adopted by the position manager: fixed stop at avg x (1 - SL), one full-size
  target at avg x (1 + TP), judged on 5m bars; the stop also rests at the venue as a GTC order where the venue
  accepts one (`overnight=venue_stop`).

## Known limits / to verify on the first real orders
- SnapTrade stop orders on Webull CA / Wealthsimple are untested - if a venue refuses the GTC stop, the position
  is app-managed (needs the app running) and the manager raises an attention alert.
- A brand-new symbol may not resolve at SnapTrade for a while after it lists (ANT).
- RiskGate caps apply to real books too (`risk.max_position_pct` 50% of a book's equity, `risk.price_collar_pct`
  5%): a budget that breaches them is refused - use **preflight** on the page before arming.
- Cash by currency is not checked by the app before sending; the broker's refusal comes back as `lastError`.
- **IBKR refuses API orders on Canadian listings** (Error 201 "API/CTCI orders for Canadian products are not allowed",
  status Inactive; XIU.TO 2026-11-16). Use US listings at IBKR from Zargar. IBKR live U27762724 holds CAD only - a US
  buy needs USD there first.
- **Wealthsimple has two books named "Wealthsimple Trade (Personal)"**: c7134b99 (CAD, holds the TQQQ) and 2b821772
  (the USD sub-account - SnapTrade 400 "Account has been archived or closed"). Draft on c7134b99.
- **50% `risk.max_position_pct`** refuses a buy that takes one name past half the book (TQQQ buy-back on Wealthsimple,
  2026-11-16; an all-in ANT buy) - changing the cap is the user's decision.
- **App equity reads below the broker** (Webull -17%, Wealthsimple -32%, `BrokerSyncMismatch` 2026-11-16) - the % caps
  are judged on the lower number. Open fix.
- Fixed 2026-11-16: Yahoo 429s starved Yahoo-only symbols (0.9.53); a due order on a Yahoo-only quote fetches a fresh one
  (0.9.54); **a standing SELL is capped at the whole shares held and fails before any venue contact when there are none**
  (0.9.55 - before it a sell with no shares reached IBKR; on a US name it could have opened a short).
- First real fills 2026-11-16: Webull SELL 1 SPCX @ 139.03 (09:45), BUY 1 AAPL @ 353.99 (10:00) - each filled within
  seconds of the first limit; Zargar positions matched.

## Delegated arming (2026-11-16, user decision)
The user switches it on from **Standing orders -> Delegate arming** (accounts, window up to 31 days, max per buy, max
total buys, explicit confirm; phrase `I DELEGATE ARMING`). While it is active Claude may arm plans itself with the
confirm `DELEGATED <id[:8]>` - the user's chat plans, repairs of failed orders, and Scout ideas ("i can tell you to
listen to scout and you do the trading"). The APP enforces on every delegated arm: the delegation is active (not
revoked/expired), the account is covered, the order expires inside the window, a buy has a budget or a max price, the
buy's bound is within the per-order cap, and everything armed under the delegation stays within the total cap (open
orders reserve their remaining commitments, filled shares count at remaining FIFO cost, and confirmed sales restore
only the cost of matched delegated shares). The cap is checked for a whole plan before arming. Each
delegated arm is stamped `armedBy=claude:delegation:<id>`, journaled and pushed to the user. Revoke stops new
delegated arms (working orders carry on). Never under delegation: `allow_live`, risk caps, kill switch, cash/FX,
account links. Rows: `standing_delegations`.

## Repairs inherit the user's arm (2026-11-17, user decision)
"Once you have a directive, the corrected plan should be auto armed in the app because it was already discussed."
When an order the USER armed (or a delegation armed) fails or cannot fill as drafted - wrong sub-account, a listing
the venue refuses, a cap refusal - Claude posts the corrected order to `POST /api/standing/repair` (each order names
`repairOf`) and the app arms it at once, with no second click, stamped `armedBy=claude:repair:<original id>` and pushed
to the user. The app bounds every repair: same side; same broker connection (another sub-account of the same login
is allowed); never more shares, and a buy never able to spend more than the original at its cap; never past the
original's expiry (an expired original needs the user or a delegation); at most 2 repairs per original; a SELL may
change symbol only to one the same repair buys (a test round trip); a waiting original is cancelled when its repair
arms. `allow_live` and every RiskGate check still apply. Claude repairs as soon as a failure is diagnosed - the
2026-11-16 Wealthsimple and IBKR corrections waited for a click and expired unfilled.

## Spend-all buys and per-book position caps (2026-11-17, ANT)
- A BUY with `spendAll: true` sizes at fire time from the book's cash, converted to the stock's currency at the live
  FX rate (never 1:1; no rate = wait), less `execution.standing_orders.spend_all_reserve_pct` (3%) for the broker's FX
  fee and drift; a `budget`, when also set, is a ceiling. It WAITS until every SELL of the same plan in the same account
  is finished, so the sale proceeds are part of the money.
- `risk.max_position_pct_by_portfolio` ({portfolioId: pct}) beats the global `risk.max_position_pct` for that book only.
  User decision 2026-11-17 for ANT: remove the cap on Webull (Cash) 5e63e107, Wealthsimple (Personal) c7134b99 and
  Live (IBKR) 2d173f44 (set to 100); the automated desks keep the global cap.
- Webull Canada on the ANT IPO (2026-11-17 client notice): no 9:30 open; an opening auction at a time Nasdaq announces,
  limit orders only until trading starts, orders placed before it queue unexecuted, early trading volatile with
  possible halts. The `listing` trigger sends nothing until the first regular prints with volume, every order is a
  limit inside the user's max price, and buys wait out a halt (RiskGate `not_halted`).

## Questions for the user (2026-11-18, v0.9.60)
When a decision is the user's (a max price, convert-or-skip, a plan outside any delegation or repair bound), Claude
asks through the app, not only in chat: `python -m zargar.tools.ask_user ask "<question>" --option A --option B
[--detail ...] [--wait 600]` (API `POST /api/questions`). The question is pushed, sits at the top of the phone's
Home with its answer buttons, and the answer is read back with `ask_user wait <id>` / `GET /api/questions/<id>`.
An answer is words on the record (`DeskQuestion` journal events): it never arms, approves or moves anything by
itself - Claude acts on it under the rules above. `create_plan` also pushes "A plan is waiting for your arm".

## Price conditions (trigger=conditions, 2026-12-06, v0.9.72)

A BUY can wait for the user's price rules instead of a clock: `conditions = {notBefore, until, bandPct, maxUpPct,
reboundPct}` (defaults 09:45 / 15:30 / 1 / 1 / 2). Judged on every tick from the live quote's move vs the previous
close (`Quote.prev_close`) and the session low (`Quote.day_low`): inside +-band -> buy; above +maxUp -> wait; below
-band -> wait while falling, buy once it is `reboundPct` off the session low. Outside the window nothing fires; after
`until` the order EXPIRES unbought. Pure rule: `standing.conditions_met` (tests/test_standing_conditions.py).

## Trade check (2026-12-06, v0.9.75) - information only

Every armed BUY gets a background trade check (`zargar/research/trade_check.py`): 10,000 simulated paths of the
holding window (`execution.standing_orders.trade_check_days`, default 10) from the stock's own real days - full
history AND the last 60 sessions - plus the same stop replayed on every past day (entry band = the order's
`conditions.bandPct`), headlines and the next earnings date. Stored on the row (`tradeCheck`, shown on the card),
journaled `TradeCheck`; it never changes, delays or blocks the order. On demand: `GET /api/trade-check/{symbol}`
(the Standing orders page's Trade check box) and `POST /api/standing/{id}/trade-check` (re-run for an open buy).
Scout's agent has the same check as tools (`odds`, `news`) and records it on every accepted proposal
(ScoutAgentProposal.tradeCheck) - user decision: information only for ~2 weeks, then judge whether the warnings
predicted the losers before anything gates on it.

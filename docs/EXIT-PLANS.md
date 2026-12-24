# Exit Plans for held stocks

## Operating the plan

Open **Protect / Sell** beside a positive whole-share stock holding in Dashboard, Portfolios, Trade, phone Now or Standing orders. Check the account and practice or live label. The workspace switch only changes the view. Starting a plan authorizes the engine to act while the browser is closed.

1. Add prices, or tap **Half now, half later** and replace the two prices. Enter shares, percentages, `half` or `all`. A blank final quantity takes the balance. Dollar prices are absolute. Signed percentages resolve against the fresh bid at submission.
2. Set a floor or trailing distance, or choose **None**. A minimum sale price on the protective exit can leave shares unsold. The gain and loss figures use average cost in the instrument’s currency, before fees. They assume the stated price and do not predict fills.
3. Choose **Today only** or **Until I stop it**. A fresh holding starts with today selected. This browser remembers choices per account and stock. Near-close selling starts off even if the previous plan used it. Four minutes before close follows early closes. An explicit clock time is Eastern and capped at the final regular-session minute.
4. Review the summary and start once. A marketable price changes the button to disclose the possible immediate sale. A normal floor waits for two separate qualifying quotes. An overnight gap through protection can trigger on the first fresh opening quote. A marketable limit can fill below the trigger or fail to fill.
5. Save an edit in place. **Undo** restores the prior rules for ten seconds after an edit or stop. Sent sales and completed fills cannot be undone. Stopping requests cancellation of any working sale. The order continues to reserve shares until a final report arrives.

**This plan needs your PC on.** Regular hours only. “PC only” means the engine is monitoring the protection rule. “Not protected” includes paused plans, missing protection rules, connection issues and missing fresh prices. The last known status in an offline browser is not proof of coverage.

## API for the trading desks

Use the existing authenticated session. Requests operate on an explicit portfolio. The owner must choose the account, prices, quantities and timing. A chat client can use the same API without an additional order path or a separate draft. Do not infer delegated buying authority from access to these endpoints.

```json
{
  "portfolioId": "<portfolio from the holding>",
  "symbol": "ANT",
  "qty": 100,
  "targets": [{"qty":"half","price":154},{"price":160}],
  "protection": {"kind":"floor","price":148},
  "timedExit": {"minutesBeforeClose":4},
  "ends": "today"
}
```

- `POST /api/exit-plans/preview` only calculates the summary, profit estimates, immediate quantity, owners, conflicting standing sales and connectivity. Preview does not reserve a price or send a sale.
- `POST /api/exit-plans` starts the plan. Use a unique `Idempotency-Key` header or `idempotencyKey` body field and retain it when retrying the same action. Reuse with a different payload returns 409. Use `ends: "until_stopped"` for overnight monitoring, `timedExit: null` for no timed sale, or `{"time":"15:56"}` for a clock time.
- Protection accepts `{"kind":"none"}` or `{"kind":"trailing","value":3,"unit":"percent"}` as alternatives. The unit can be `dollars`. A floor or trail can include `limit`.
- `GET /api/exit-plans` lists current plans. Use `?active=false` for recent history or append `/{id}` for one. The WebSocket message type is `exit_plan`. Refresh on reconnect.
- `PATCH /api/exit-plans/{id}` with `{"version":3,"protection":{"kind":"floor","price":150}}` edits protection only. Send all desired fields within a replaced group, including any limit. A target list describes the remaining shares. A subsequent purchase is excluded until explicitly added with `addShares`. On conflict reload before editing.
- `POST /api/exit-plans/{id}/sell-now` takes a fresh key and a quantity. The actions `pause`, `resume`, `stop`, and `undo` use the same URL pattern. Include the current version for all controls.
- An explicit `takeOver:true` requests managed-position release. Verify any refused release before resuming. Conversion requires the full matching `convertStandingIds` list and only applies to untouched armed sales. Review old timing, expiration and quantities when replacing those instructions.

## Engine and recovery

The standing service owns the plan runner. The schema is additive through the existing startup table creation. The unique active key is the portfolio and symbol. Stock order admission is serialized by the same pair in the single owning engine. Open quantities include unconfirmed and partially filled orders across sources in Zargar. Direct broker orders outside its ledger are only visible to the extent the broker integration imports them. Never run a competing engine or an external exit script for the holding.

The service polls active plans every 250 ms. A quote must be fresh, two-sided and tradable. Floor or trail takes precedence over the clock, then targets. The runner journals a client order ID before submitting through OrderManager and RiskGate. A crash before the order row exists requires a new quote. Where a submission or cancellation is uncertain the order remains reserved pending reconciliation. Repricing waits for final evidence and subtracts late fills. The cadence is a polling goal. Broker throttling, account sync and cancel acknowledgements can increase latency.

On a mismatch check the portfolio, broker holdings, working orders and executions before resuming. A disappearance or suspected split prompts review. Automatic detection is limited to available holding and cost evidence. A smaller synced position shrinks the outstanding plan. New shares require explicit inclusion. Changing a holding outside Zargar between syncs can leave its local quantity stale.

### Recovery and warnings in 0.9.88

- **Not protected** appears in red on Now with a reason and a link to review the affected plan. The phone’s review count includes interrupted plans. A plan without a floor or trail does not sell on a drop. When a usable bid and ask are unavailable, the editor warns before starting.
- After 60 seconds without usable prices during regular hours, notify the owner. Repeat no more than every 15 minutes and send a recovery message. The normal mobile delivery preferences still apply. Two fresh floor observations can be spaced more than ten seconds apart. A new session, recovery from disconnect, a valid price above the floor or a minute between observations resets the sequence.
- A confirmed zero-fill broker refusal on an automated sale gets up to three retries after 5, 10 and 20 seconds. Each retry goes through the account, pricing, trading-session and quantity checks. A target retry cannot delay a protective sale. An exhausted protective exit requires review. Risk refusals, uncertain outcomes and manual sales do not get automatic retries. Do not re-submit an uncertain order.
- A timed instruction left unfilled at close does not become a market-open sale the next day. A valid opening gap through a floor is a separate trigger. Converting an armed full-balance timed sale pre-fills its ET time separately from the price targets.
- Recovery asks the sync worker to refresh holdings. Requests share a worker with a minimum five-second interval. The runner only resumes after a verified post-fault snapshot and a new quote. A cash conversion delay alone does not invalidate fresh share evidence. Missing holdings, a disabled authorization or an account mismatch still block sales.
- The account display distinguishes when Zargar checked holdings from the broker’s last reported refresh. The connected headline excludes disabled or explicitly closed accounts. Unverified empty accounts remain individually labeled. Cash awaiting FX prevents unreliable new-buy sizing and daily-return calculations. Recheck the wallet, FX and broker totals if a warning persists.
- The new delegation calculation includes investments from earlier grants on the same covered accounts. Broker snapshots recorded from this release onward can reconcile outside reductions. Where older evidence is incomplete, verify unmatched lots manually before relying on newly available room.

### Independent outage alert

For a host-independent watchdog, provision a dedicated check at [Healthchecks](https://healthchecks.io/docs/) with a one-minute period, a suitable grace period and an owner-approved notification destination. Set the private UUID ping URL as `ZARGAR_EXIT_HEARTBEAT_URL` in the engine process environment or its private backend `.env`. The runner only contacts the HTTPS hc-ping.com UUID path and sends no trade data. Keep the URL out of source, logs and browser settings. Without that environment variable and an external destination, whole-PC outage alerts are inactive. Confirm delivery by stopping an isolated test instance and observing one outage and one recovery. Do not interrupt a trading process to test delivery.

### Release checks

Use `scripts/test-codex.ps1` against the disposable Codex test database, one process at a time. The core tests are `test_exit_plans.py`, `test_exit_engine.py`, `test_exit_recovery.py` and `test_exit_api.py`. In frontend, run `npm run build`, then `node scripts/exit-plans-check.mjs` with Chrome or Playwright Chromium. The latter intercepts all network traffic. Run `npm run mobile-audit -- http://127.0.0.1:8421` only with the verified isolated preview and preview audit flag. Scripted completion is separate from a timed novice usability study.

| Broker | One-share target, floor, timed exit | Resting backup, cancel, late fill and replacement | Extended hours |
| --- | --- | --- | --- |
| IBKR | Pending owner session | Unverified, hidden | Hidden |
| Webull Canada | Pending owner session | Unverified, hidden | Hidden |
| Wealthsimple | Pending owner session | Unverified, hidden | Hidden |

No live broker validation is implied by simulator results. Before enabling a backup per venue, record the account type, session, exact order instructions, broker acknowledgement, stop persistence while disconnected, reservation behavior, cancel confirmation, late fills and final position. Keep personal identifiers out of shared evidence. Before rollback stop all active plans, wait for final broker evidence and verify remaining holdings. An older build will not supervise these plans.

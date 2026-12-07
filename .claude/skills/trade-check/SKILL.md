---
name: trade-check
description: >-
  Trade Check. Confirms (or questions) a buy before it goes in: the user's own plan - symbol, account, budget,
  entry rules, stop % - checked against the stock's real history and today's news, in one plain report. Runs the
  multi-day Monte Carlo + history replay (tradecheck.py: 10,000 paths of N trading days from the stock's own days,
  the last-60-day regime beside the 2-year one), the news and 8-K check (/trader-news), earnings (/trader-analyst
  when an SEC contact is set), and Zargar's own state (cash in the account's currency, any armed standing order,
  open positions). Use when the user says "check this trade", "should I buy X", "confirm the strategy",
  "is the stop OK", "trade check NVDA", "what are the odds", or before arming a standing-order buy.
---

# Trade Check (Zargar)

The goal: help the user decide trades like "buy TQQQ on Wealthsimple Monday on my rules with a 15% stop" - not to
pick stocks for them. Present facts and odds; never tell them what to do with their money (say you are not a
licensed adviser when they ask for a recommendation). Nothing here places an order: orders go through the app's
standing orders + RiskGate, armed by the user or under their active delegation.

## Steps

1. **Pin the plan.** Symbol, account (Webull / Wealthsimple / IBKR), budget or shares, entry rules (e.g.
   standing-order `conditions`: band / maxUp / rebound), stop %, optional target %, how long they mean to hold
   (default 10 trading days). If the plan already exists as an armed standing order, read it from the DB
   (`standing_orders`) instead of asking.
2. **Odds** - run from this folder (use the backend venv python):
   `python tradecheck.py <SYM> --stop-pct <S> [--target-pct <T>] --days <N> [--band <entry band %>]`
   Read both Monte Carlo lines. When the recent-60-day line is much worse than the 2-year line, LEAD with it:
   the stock's behaviour has changed and the long average understates the risk.
3. **News** - `python ../trader-news/news.py --tickers <SYM> --no-sec --hours 72` (headlines + the day's move).
   With the user's SEC contact configured (`SEC_USER_AGENT` or `trader/config.json`), drop `--no-sec` to add
   8-K filings, and run `python ../trader-analyst/facts.py <SYM>` for the latest quarter. Flag earnings or
   other scheduled events inside the holding window - a stop does not protect against a gap through it.
4. **Zargar facts** - cash in the stock's currency in that account (USD wallets: Webull, Wealthsimple, IBKR -
   a buy bigger than the USD balance may trigger a ~1.5% conversion at Wealthsimple), any armed standing order
   for the symbol, and an existing position.
5. **Report** - a short table: plan, odds (2y vs recent), history replay, news/events, cash check, and a
   plain-words read of what the numbers say about THIS plan (stop too tight? event in the window? budget vs
   cash?). Offer concrete changes the user can choose (wider/narrower stop, smaller size, wait for the event),
   then do what they pick (edit / re-create the standing order).

## Notes

- Free data only (Yahoo daily bars, Yahoo RSS, SEC EDGAR). Odds are from the stock's own past days - not a
  forecast. Daily bars: a day touching both stop and target counts as stop-first (worst case).
- The intraday day-trader skills live beside this one (`/trader-scanner`, `/trader-entry`, `/trader-exit`,
  `/trader-timemachine`, `/trader-news`, `/trader-analyst`; MIT, Jakeschincariol/day-trader-skill). Use
  `/trader-timemachine` for a same-day trade; use this skill for anything held overnight.

# Scout Research Lab

Open **Techniques → Scout → Research lab** on desktop or the mobile web layout. This
page is a research view. The Practice and Real selectors do not change its inputs.
It has no account controls, no order controls and no provider calls.

## What to try

1. Start with a 60-day window. Use **Latest model proposals** when the latest session
   has only rules-based picks. Dates marked “model picks” include at least one proposal,
   including proposals rejected by the original checks.
2. Choose a candidate. Compare its original status with the Lab assessment. Read the
   initial thesis and its invalidation. Expand **Matched evidence** to inspect the
   relevant excerpts. Source IDs apply to one run only.
3. Change the hypothetical entry. The first target multiple is
   `(target1 - price) / (price - stop)`. A price outside that open interval invalidates
   the example. The calculator makes no request and stores no price or order. Its output
   excludes fees and the probability of filling.
4. Open **Compare lanes**. Compare simulated books separately from broker paper
   records. Expand any row to see skips and missing observations. Changing the session
   changes the candidate panel only. Changing the window also changes the comparisons.

## Evidence flow

The original model remains responsible for its proposal. At the end of each model lane
the coordinator processes the proposal and that lane's saved inputs. It never calls a
script in a skill directory. The eight roles are implemented with bounded Python readers.

| Role | Evidence and limits |
| --- | --- |
| Scanner | Stored rank, flags and the most recent completed US session chart, scoped to the symbol |
| Analyst | Matching numbered facts from the issuer's recorded sheet. Free-form release text is excluded. |
| News | Saved next earnings dates and headline availability. Unknown timing stays unresolved. An overlap uses the proposed holding window starting at the decision session. A delayed fill can move that window. |
| Entry | Checked reference, distance to the stop and explicit entry type |
| Exit | Planned multiples at each target. This describes geometry only. |
| Trade Check | Full and recent stop-hit frequencies, requested paths and available daily observations. The recorded check models the stop without a target ladder. |
| Time Machine | Saved daily replay windows. No intraday sequence is inferred. |
| Technique review | Evidence challenge using the initial inputs, missing data and conflicting screen observations |

**Supported** means the structural evidence checks passed, **Needs review** means there
is a specific caveat, and **Incomplete** means essential inputs are missing. Screen-only
plans are baselines. The coordinator considers at most one matching citation per reader
and normalized quote. A match requires a saved result belonging to the symbol and run.
New observations must be timestamped before or at the cutoff. Excerpts are clipped for
display. The check establishes a text match. Claim accuracy, publisher independence and historical
issuer identity require separate verification. Daily replay and Trade Check
are informational. No lab result can change the original decision or grant standing authority.

## Storage and replay

- Authenticated `GET /api/scout/lab?days=60&day=YYYY-MM-DD`. The optional US session
  date must fall in the chosen rolling window of 1–365 calendar days ending today in New York.
  Omitting the date selects the latest available research session. An empty window is valid.
- The route reads the existing tables using one repeatable-read snapshot. It does not call
  the operational Scout Agent or Lanes GET handlers. It neither submits a job nor contacts
  any broker, quote feed or model. The UI requests data on open, window change, date
  change and explicit reload.
- New runs store `observedAt` alongside transcript results and `cutoff` and a compact
  `lab` receipt with each proposal. The receipt contains a version, verdict, citation count
  and SHA-256 digest of the displayed assessment without its UI identifier. This digest
  allows replay drift detection. It is not a signature of the source material. No schema
  migration or historical rewrite is needed. Previously stored inputs lack the new time
  evidence and cannot receive full support. The model never receives this metadata.
- Model decisions are distinct from subsequent paper and simulated outcomes. The cohort
  query groups by planned entry date and uses the latest stored outcomes. It cannot
  reconstruct an earlier account balance. Missing closed net makes the total unavailable.
  Invalid or missing positive initial risk excludes a row from mean R only.
- Claude controls use the stored matched candidate ID. A valid closed pair requires both
  returns. The stricter subset also requires the same actual US entry date. The unpaired
  mean uses every valid close in each lane, which changes the sample. GPT does not have
  an assigned control. No threshold, significance test or promotion is inferred.
- Chart history is keyed by symbol, session and requested days. A 400-day chart and a
  760-day odds request no longer reuse the shorter sample. Actual data coverage still
  depends on the source. The longer request can change future odds inputs and reads.

## Verification and rollback

Run the project’s isolated Codex test wrapper sequentially for `tests/test_scout_lab.py`,
`tests/test_scout_lab_metrics.py` and `tests/test_scout_agent.py`. The browser contract
uses `npm run build` followed by `node scripts/scout-desk-check.mjs` under frontend,
using the installed headless Chrome channel. All browser fixtures are synthetic.

To withdraw the Lab, remove its tab, read route and assessment capture together. Existing
JSON records remain readable by the earlier app. Do not replay proposals or orders to
regenerate Lab history. Physical Android verification is separate from mobile web coverage.

## Independent reviews before entry · 0.9.83

**Settings → Independent research** enables a separate paid study. The default is off.
This requires enabled Scout agents and paper planning, working model credentials, configured model
rates and an EDGAR contact. The daily estimated allowance starts at USD 2 total, split equally
between the two reviewers. The control accepts USD 0–10. Zero prevents new paid reviews. The
existing scanner, normal model runs, paper admissions, protections and live grants are unaffected.

### Session sequence

1. In **Settings**, choose independent paper selection to run the 07:25 Eastern paper screen.
   It ranks completed charts and excludes the paper account's own positions, plans and active buys.
   Up to three plans get separate paper and simulated control entries. The simulator cannot
   reserve a stock for itself or use a paper slot. The older mirror mode remains available.
2. At 08:15 Eastern, freeze today's pending plans and exclude carried, submitted or invalid
   entries. With discovery on, each model first receives only public chart indicators. Each
   can nominate zero to two names, including stocks outside Scout's universe. Require a recent
   completed chart, minimum price and liquidity. Then give both models the same paper plans
   plus each model's own verified ideas. An overlap requires only one assessment. A model can
   run without a paper list. Flag ambiguous lists and lists above eight names per reviewer.
   Keep internal IDs, holdings, broker credentials, Discord and later outcomes out of prompts.
3. Each reviewer independently requests searches and then chooses follow-ups. If a ticker
   lacks a search for issuer material or reporting, Scout requests that missing source type.
   When a topical search lacks current evidence, try a broader search within the same limits.
   If necessary open an available SEC document for that issuer. Reviewers cannot
   browse arbitrary URLs. They have no trading tools.
4. The last turn returns one assessment per name with a thesis, opposing evidence and a
   condition that would change the assessment. Take keeps the existing simulated plan.
   Pass keeps cash. Uncertain expresses missing support or a decision the reviewer cannot make.
   Unsupported or ambiguous verdicts stay uncertain. The app stores matched quotes, source dates,
   links, the search status, the run version, timing and estimated cost.
5. Open **Scout → Research lab → Independent research**. Choose the same session and ticker to
   view both reviews. A missing run stays missing. A partial or late review cannot be scored as
   if it had been ready at decision time. Refreshing the page only reads recorded results.

### Sources and reliability

| Type | Coverage | Limit |
| --- | --- | --- |
| Issuer filings | SEC submissions and the selected filing | 120 days |
| Announcements | 8-K and 6-K filings, preferring an attached EX-99 release | 45 days |
| Reporting | Dated Google News search results from selected publishers | Seven days, headlines only |

Issuer time is the SEC acceptance time and may be later than the announcement. The reader
uses the filing header for near-cutoff ambiguity. Only source records available by the run
cutoff can support an opinion. A non-uncertain assessment requires a verbatim excerpt from
an opened issuer document plus one from separate reporting for the same ticker. The reader
deduplicates URLs and repeated headlines. Matching a quote establishes textual support.
It cannot prove the interpretation, the independence of reporting or that every event was covered.

The provider adapters follow the [OpenAI function calling guide](https://developers.openai.com/api/docs/guides/function-calling)
and [Anthropic tool definitions](https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools).
The original Scout model names and credentials are reused. Each reviewer has three model
turns plus an optional first turn for discovery within the same daily allowance. Research runs have no automatic SDK retry. Only normalized ticker and
topic terms reach the reporting search. Only SEC document references returned by the reader
can be opened. An empty response, stale source, unavailable provider and invalid request are
distinct. No commercial news subscription or full-article fetch is included.

### Measuring the difference

In independent mode the reference is the paper screen's simulated control. Old mirrored
plans retain the original shadow reference and can reflect that simulator's holdings.
The Lab reports model discoveries separately. An evidenced take can become a plan in that
model's simulation only. An unsupported name, unavailable chart, duplicate holding or pass
creates no new simulated position. Nominations, supported takes, fills and closed results
have different denominators. A nomination alone has no measured return.

Each model is compared with the corresponding original shadow book only. A valid match
requires an unambiguous candidate, the original symbol and source, verified source evidence,
a completed review before its simulated fill on the same US session and a closed trade with
valid positive initial risk. The policy mean counts a pass as zero. The take-only mean is
conditional. Unknown, late and unresolved results are shown separately. Counts and the number
of days matter. No inference or permission follows from a difference in averages. Broker P&L,
spare capacity, replacement trades, opportunity cost and model costs are outside this return
calculation. Research cost is shown separately.

### Operating limits

The application creates the additive `scout_research_runs` table on ordinary startup.
A unique session and lane claim precedes any model work. No second run spends the allowance
on a retry. The estimate uses configured model rates, a byte-based input allowance and the
maximum response. Missing prices or insufficient remaining budget stop new calls. An unknown
provider charge stays unknown. Actual billing can differ. The review is bounded by six minutes
and a 09:55 Eastern cutoff. Missed sessions get no retrospective decisions. A crash can leave
a running claim for investigation. Do not delete a claim or replay a paid session to fill a gap.

Each research turn rechecks the global, model and paper controls and the remaining
estimate. Reducing the budget can stop an active review. Increasing it does not expand
a run that has started. A request already sent may still complete and incur a charge.
Generic headline labels are excluded from the evidence match. A running claim still
unfinished one minute past the six-minute limit appears as interrupted. This display
does not write to the claim or retry the model. Keep collected data local. No trading
settings change on rollback.
The separate browser and backend regression fixtures use synthetic data. Real credentials,
network availability, provider-specific model compatibility and paid execution must be verified
independently before treating the study as operational.

## Deeper reviews and execution comparisons · 0.9.84

* Independent v2 can open two different filing excerpts per ticker. It reads
  [SEC Company Facts](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
  for historical USD income statement flows with three-month durations. A filing without
  a time becomes usable the following day. A missing fourth quarter stays missing. The
  model receives period end dates, distinct metric names and available values.
* The [Alpaca news feed](https://docs.alpaca.markets/us/reference/news-3) can supply article bodies.
  Keep a bounded excerpt after publisher, symbol, issuer, date and last-update checks. Never
  follow publisher links, send portfolio information, or load a URL supplied by a model.
  Google News remains a headline-only fallback. Both issuer and independent reporting
  quotes must match the stored words before a firm assessment counts. Provider access and
  available sources vary. The total paid estimate and per-model limits are unchanged.
* The selected session follows passed and uncertain nominations, standard proposals and
  paper ideas using stored exchange-labelled minute prices. Compare the 10:00 ET open to
  the last regular minute of sessions one, five and ten. The first 30 minutes use 09:30
  through 09:59 ET. A missing mark or late model decision cannot produce a trade return.
  These are gross price changes and include no assumed trades, fees or stop executions.
* For each new paper screen candidate, an extra simulator book starts trailing by one
  initial risk unit once that gain is reached. It keeps the original time cutoff and the
  existing staged exit for multi-share lots. A single share exits at the first target.
  The original control remains unchanged. Compare net results only on closed matched pairs.
* The Tips panel follows active USD stock simulations, separated by source and entry method.
  It excludes mixed-attribution, carried-in and unfinished cycles. Each completed cycle
  uses proceeds less purchase cost and a modeled dollar per filled order. The score is the
  mean of per-entry-day average returns divided by their sample standard deviation. Rank
  only after ten cycles on five days and positive dispersion. Do not infer an option result,
  a live return or a reliable edge from this descriptive ranking.

### Session detail · 0.9.85

The session view separates IBKR paper status and entry attempts from both simulation results.
A skipped, unfilled, mistimed, same-book, unequal-quantity or otherwise invalid pair is excluded
as soon as the mismatch is known. An open position on the other side stays managed as before.
Only two eligible, closed shadow positions with matching candidate, symbol, quantity and
entry session contribute to the comparison. Excluded rows earn no imputed return.

Independent v3 attaches the nominating model's question to the corresponding paper review
when the same company appears in both lists. The other model's question and the frozen
paper list remain independent. A quarterly comparison needs an unambiguous prior-year
period for the same revenue concept. Endpoints must be 355–375 days apart, durations
within seven days, and both revenue values positive. Margin comparisons additionally
require identical dates for income and revenue. Changes in margin are percentage points.
Unavailable comparisons remain blank. These calculations are part of the original SEC
source and do not qualify as separate reporting. Old decisions and costs are unchanged.

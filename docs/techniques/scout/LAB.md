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

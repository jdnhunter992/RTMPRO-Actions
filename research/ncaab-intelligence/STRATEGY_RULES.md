# NCAAB Day 1 Strategy Rules and Review

These are versioned first-pass screening rules for simulated wagers. They use only the current RTM PRO PropLine game-odds JSON and NCAAB current-season profile JSON. They do not use historical games, historical odds, outside injury feeds, or backtesting.

## Quantitative v2.1 — point projection edge

Project mean possessions as the average of the two teams' current-season pace. For each team, project offensive rating as `team offensive rating + opponent defensive rating - 100`. Here defensive rating is points allowed per 100 possessions, so a higher opponent rating means a weaker defense and raises the scoring projection. Convert that to points using projected possessions. Compare projected score/margin with each exact full-game market line.

Qualify only when all gates pass:

- Projection edge is at least **8 points** against a spread or **12 points** against a total.
- Each team's all-season profile contains at least **6 games**.
- Best available price at that exact line is **-115 or better**.
- The quote is no more than **60 minutes old** at decision time.
- At least **two non-Pinnacle books** quote that exact selection and line, and the selected market has an exact opposing side.
- Target quote is not Pinnacle; at most **one line per game and market** is selected, choosing the highest qualifying point edge.

## Comparative v2.0 — points-for/against cross-check

Project the away score as the average of away points per game and home points allowed per game. Project the home score as the average of home points per game and away points allowed per game. Compare that projection with each exact full-game market line.

Use the same sample, odds, freshness, breadth, two-sided-market, and one-pick-per-game-market gates as Quantitative v2.1, with higher point-edge thresholds: **10 points** against a spread and **15 points** against a total.

## Market v1.0 — price-shopping screen

For a selection at an exact total or spread line, derive a no-vig probability from the two-sided Pinnacle prices. Compare it with the best non-Pinnacle offered price at that same line. Qualify only when the proxy EV is at least **+0.03 units per unit risked**, the target and Pinnacle quote timestamps are each within **60 minutes**, at least **two non-Pinnacle books** offer that same threshold, and the target is not Pinnacle.

## Recording and limitations

- Every eligible side/line is recorded as `BET` or `NO_BET`; qualifying heuristic strategies select no more than one line per game/market. Each simulated bet risks **1 unit**.
- Quantitative v2.1 and Comparative v2.0 output **no probability or EV estimate**. Their point thresholds are hand-set, uncalibrated hypotheses—not evidence of positive expected value or profitability.
- Inputs lack schedule-adjusted ratings, confirmed injuries, venue/neutral status, betting limits, liquidity, and some provider-specific fees/settlement details. These gaps are stored with each evaluation.
- The first v1.0 decisions remain unchanged. An initial Quantitative v2.0 run reversed the opponent-defensive-rating sign; its simulated picks are preserved but explicitly voided in `simulated_bet_corrections`. Quantitative v2.1 fixes that sign. Comparative v2.0 uses a separate points-for/against calculation and was not affected.
- V2 rules were authored after the slate began; only games still scheduled after a new decision cutoff can receive new simulated bets. Treat these runs as exploratory, not a clean preregistered study. Do not tune thresholds to today's final scores.
- Later work should grade these bets after final results, record closing quotes separately, and evaluate the frozen rules prospectively over new slates before claiming edge.

## Day 1 outcome review (Dec 8 slate)

The 32 active one-unit simulated tickets settled **13–19 for −6.84 units (−21.4% ROI)** at the quoted prices. This is a one-slate diagnostic, not evidence that any strategy is profitable or unprofitable. Scores were checked against the public [Dec 8 scoreboard](https://www.warrennolan.com/basketball/2027/scores-live?date=2026-12-08&type=All+Games) and [ESPN scoreboard](https://www.espn.com/mens-college-basketball/scoreboard/_/date/20261208); DePaul and Maine official pages resolved the early Maine–DePaul score discrepancy at 74–52. No score payload was added to the permanent database because the existing source audit still blocks automated ESPN retention pending authorization.

| Day 1 strategy | Settled tickets | Record | Net units | Diagnostic |
|---|---:|---:|---:|---|
| Quantitative v2.1 | 22 | 11–11 | −0.66 | Spreads 5–3 (+1.70u); totals 6–8 (−2.36u). Across its 18 picked games, projected totals averaged 25.4 points above the observed totals. |
| Comparative v2.0 | 8 | 2–6 | −4.17 | The simple PPG/points-allowed projection was particularly weak on margins; selected-game margin MAE was about 25 points. |
| Market v1.0 | 2 | 0–2 | −2.00 | Two proxy-price candidates lost; this sample is too small to validate or reject the screen. |
| **All active tickets** | **32** | **13–19** | **−6.84** | Overlapping strategies can select the same game and side, so tickets are not independent bets. |

The largest process failures were the Quantitative v2.0 defensive-rating sign reversal (23 picks were voided before grading), repeated identical-quote records (9 were superseded), and treating uncalibrated point differences as betting evidence. Quantitative v2.1 and Comparative v2.0 had no probability or expected-value mapping, so thresholds like an 18- or 25-point “edge” did not mean an 18- or 25-point forecast advantage with known reliability. The crude current-season inputs were not schedule-adjusted; the comparative method also ignored pace. Both methods materially overpredicted scoring on this selected slate.

## Changes for subsequent research runs

- New method versions are Quantitative **v2.2**, Comparative **v2.1**, and Market **v1.1**. The Day 1 rows and grades remain unchanged.
- All three methods are **shadow-only by default** because none produces a validated probability. A point-edge or Pinnacle no-vig proxy can be recorded as a candidate, but it cannot create an active simulated wager unless the explicitly named `--allow-uncalibrated-research-bets` flag is supplied.
- Comparative projections are now written to their own `projected_margin` and `projected_total` fields. Previously those database columns incorrectly repeated the Quantitative projection, even though the comparative evidence JSON held its own values.
- Keep Quantitative v2.2 as a diagnostic projection only. Retain Comparative v2.1 only as a comparison column; do not use it to activate selections. Keep Market v1.1 as an unvalidated price screen, not a probability model.
- Before enabling active simulated bets by default, add a point-in-time calibrated probability model, out-of-sample evaluation, explicit uncertainty, schedule-adjusted inputs, and net-of-fees/limits execution assumptions. Do not tune thresholds to this one slate.

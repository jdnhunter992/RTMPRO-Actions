# Opening market model alerts

The odds publisher keeps its existing Slack delivery. Once enabled, it dispatches
new NBA markets to the analysis workflow after publishing the opening snapshot.
The workflow checks out the current private RTM-PRO main branch and runs its
NBA game-line model with its existing stats and injury handlers. It sends only
model-approved plays to Pushover. CBB uses the separate opening workflow described below. Raw Slack messages remain independent of model alerts.

## Configuration

In RTMPRO-Actions, add these Actions repository secrets under Settings → Secrets
and variables → Actions:

| Secret | Value |
| --- | --- |
| `PUSHOVER_APP_TOKEN` | API token for your registered Pushover application |
| `PUSHOVER_USER_KEY` | Your Pushover user key |
| `OPENING_MARKET_SLACK_WEBHOOK` | Existing Slack incoming webhook used for opening-market notifications |
| `MODEL_REPO_READ_TOKEN` | Fine-grained GitHub token with Contents read access to private RTM-PRO |

Keep credentials in GitHub Secrets. The RTM PRO application source is checked
out only on the ephemeral runner and is never included in uploaded artifacts.
After merging and setting the secrets, add repository variable
`OPENING_MODEL_DISPATCH_ENABLED` with value `true`. The next odds publication
enrolls NBA markets using the existing baseline logic. Existing markets do not
generate opening alerts.

The app model's default thresholds apply unless the repository variable
`NBA_MODEL_THRESHOLDS_JSON` is set. Example
`{"spreadEdgeMin":3,"totalEdgeMin":6,"moneylineMinimumOdds":-160,"moneylineWinMargin":2.5}`.
Spread and total thresholds use the model's strict greater-than comparison.
Moneyline selection uses the model's existing rules. App backtest settings are
not automatically synchronized with this variable.

## NBA operation

Each workflow uses the first observed quote for the particular event,
sportsbook, and market. Notifications include the model score, selected side,
price, and book. Check the current available line before placing a bet.
The workflow records model version, commit, opening quote and projection in a
90-day Actions artifact. It does not place bets. Closing lines and results
grading are not implemented.

Failed model inputs or notification delivery fail the analysis workflow.
Review its sanitized results artifact and rerun the failed job once the
problem is resolved. Reruns can repeat already sent notifications. A successful
dispatch records acceptance, so a later analysis failure requires a rerun.
NBA upstream endpoints may block hosted runners. If that occurs, the existing
Base44-hosted data path needs a secure bridge or a supported runner before
alerts can work reliably.

## CBB opening model

**Publish PropLine game odds JSON** retrieves the usual full-game markets once. With `OPENING_CBB_MODEL_ENABLED=true`, it records the NCAAB response before the dashboard filters it and binds the market IDs detected in this publication to that snapshot. After publication, it dispatches **Analyze CBB opening markets** with the publisher run ID and a SHA-256 receipt covering the panel and original records. The job reads the exact run artifact, even if a newer snapshot has been published. A single invocation processes all new CBB openings. Quiet polls maintain the evidence of earlier availability. They do not produce alerts. A stale dispatch cannot consume a later snapshot.

The analysis loads the NCAAB Team Stats `ncaab-prop-center/v1/latest.json` from
the `ncaab-prop-center-data` branch. Its `cbbModel` section contains the
pregame inputs for each ESPN fixture. The private runtime reconstructs the
decision boards from those inputs without requesting basketball or odds feeds
during analysis. The publisher checks the reconstructed forecasts and probability
distributions against the source model before publishing.

If the snapshot is missing, over 24 hours old, incompatible, or lacks an exact
match for an opening, analysis dispatches NCAAB Team Stats with the original
PropLine run ID. That publisher includes the receipt's fixture dates, and analysis
waits for its successful publication. Unresolved matches or an unsuccessful
refresh stop analysis with an error. The original opening prices remain unchanged.
The existing private adapter reconciles released finals and reloads updated book
history before scoring. Only new, matched, full-game main markets including
overtime can trigger an alert. The existing NBA workflow continues separately.

* A total uses the first two-sided quote at the opening book.
* A standard spread uses the line and payout that triggered the agreement.
* A qualifying underdog moneyline can produce a positive-point spread at the same book’s original opening line and price. No direct moneyline is sent.

All PropLine books can supply totals, spreads and the paired underdog signal. A provider's appearance is recorded even when its price is unusable. Empty unsuspended market shells are treated as absent. New books start with no history of their own, then accumulate verified observations. No seven-book filter or fixed count applies. The earlier seven-book tests do not measure the performance of the expanded panel.

The entry policy is `CBB-locked-3-first-quote-v1`. No follow-up request is made. A game can have one total and one spread across all books and both spread paths. Equal-time decisions favor the standard spread. There are no orders. First observed prices may change before the notification arrives.

When CBB analysis completes, the action posts a Slack report for every newly detected opening market in the receipt. Each entry includes its quoted market, projected score/total/spread, and TAKE or PASS with the rule reason. The report also shows the poll sequence, take count, and Pushover delivery count; large reports are split into Slack-sized parts. It uses the existing `OPENING_MARKET_SLACK_WEBHOOK` secret. Missing or failed Slack delivery fails the analysis action so the receipt can be retried.

PropLine identifies the first listing at each book. Neither previous poll timing nor the age of a receipt, projection, history or notification determines eligibility. The team pair and scheduled tip identify the fixture. The tip comparison distinguishes fixtures and imposes no minimum time to tipoff. Quoted prices are never rechecked or shopped before delivery.

### Deployment and recovery

Deploy the private opening adapter, opening.patch, and
`models/cbb-opening/build_boards_from_inputs.py` to RTM-PRO main before the
Actions workflows. Run NCAAB Team Stats once to publish the new snapshot, or
allow analysis to refresh it on demand. The Actions workflow token needs Actions write access to dispatch and wait for
Team Stats, and Contents write access for the existing state and ledger.
Keep the existing Pushover secrets and `MODEL_REPO_READ_TOKEN` with Contents and Actions read access on RTM-PRO. Preserve the existing publisher schedule and `OPENING_CBB_MODEL_ENABLED` switch. No second paid odds feed is used. Disable the switch to pause CBB detection and analysis without affecting the normal NBA or Slack configuration.

The first successful recipient validation uses the Pushover user validation endpoint without sending a test notification. Accepted alert deliveries appear in the job’s sent counts.

The runner seals its private model state with AES-256-GCM on the dedicated `cbb-first-quote-state-v1` data branch. Each update requires the previous branch revision. A separate `cbb-alert-ledger` branch holds hashed delivery claims across jobs. A definite rejection releases its claim. An ambiguous delivery retains the claim to prevent duplicates. Reruns can retry only the most recently processed receipt. Never reset these branches to recover from a failed job.

For a new installation a random `CBB_STATE_KEY` secret of at least 32 characters may be supplied before the first cycle. With existing credentials the default key is derived from both Pushover secrets using HKDF. Preserve the key material. Before adding or changing the state key or rotating these credentials, pause CBB and migrate the snapshot with the original material first. Failed authentication stops analysis.

Check the publisher's coverage counts, then the CBB job's matched, skipped and sent counts. Investigate unresolved finals or failed data refreshes. Reconciled observations advance after accepted finals are released. The private repository contains the complete model and refresh documentation. The public `cbb-model-projections` feed keeps the original app format and includes the current policy version. No full model distributions or unencrypted model state are published.

### Local checks

Use Python 3.12 with the encryption dependency pinned in the CBB workflow. Run `PYTHONPATH=scripts python -m unittest discover -s tests -p 'test_*.py'` and `node --test tests/opening_model_adapter.test.mjs`. The CBB tests use local Git storage, simulated odds and mocked notifications.

# Opening market model alerts

The odds publisher keeps its existing Slack delivery. Once enabled, it dispatches
new NBA markets to the analysis workflow after publishing the opening snapshot.
The workflow checks out the current private RTM-PRO main branch and runs its
NBA game-line model with its existing stats and injury handlers. It sends only
model-approved plays to Pushover. CBB remains on the existing Slack pipeline
until a validated CBB model adapter is added.

## Configuration

In RTMPRO-Actions, add these Actions repository secrets under Settings → Secrets
and variables → Actions:

| Secret | Value |
| --- | --- |
| `PUSHOVER_APP_TOKEN` | API token for your registered Pushover application |
| `PUSHOVER_USER_KEY` | Your Pushover user key |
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

## Operation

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

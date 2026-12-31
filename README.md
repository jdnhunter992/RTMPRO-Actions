# RTM-PRO Actions and published data

This repository runs RTM-PRO sports-data publishers. Data is stored directly in
GitHub, using **one permanent branch for every publisher**. Cloudflare R2 is
not required.

## Publishing design

- `main`: workflow definitions, scripts, and shared helpers only.
- Each publisher has an independent permanent output branch.
- A job restores only its own branch's current data, builds and validates the
  next generation, then replaces that branch with a new **root commit**.
- The publish uses a force-with-lease check, so concurrent updates to the same
  branch cannot silently overwrite each other. Workflow concurrency also
  serializes each individual publisher. Different publishers run in parallel.
- File paths within each branch remain stable; previous reachable generations
  are not kept in commit history.
- GitHub may retain unreachable objects until its own garbage collection;
  this approach does **not** guarantee constant physical repository size.
- Branches are created automatically on the first successful publish, and
  then reused indefinitely.
- Empty or missing outputs are rejected. Some feeds enforce extra validations.

The publishing helper is `scripts/snapshot_git.py`. Workflows need
`permissions: contents: write` and `GH_TOKEN: ${{ github.token }}`.

## Publisher branches

| Workflow | Permanent data branch |
| --- | --- |
| cfb-player-game-logs-publish | `cfb-player-game-logs-data` |
| cfb-team-stats-publish | `cfb-team-stats-data` |
| cfbdepth-injuries | `cfbdepth-injuries-data` |
| line-movement-graphs | `line-movement-graphs-data` |
| mlb-prop-center-publish | `mlb-prop-center-data` |
| nba-injury-report-publish | `nba-injury-report-data` |
| nba-matchups-publish | `nba-matchups-data` |
| nba-prop-center-publish | `nba-prop-center-data` |
| nba-stats-publish | `nba-team-stats-data` |
| ncaab-prop-center-publish | `ncaab-prop-center-data` |
| nfl-injury-report-publish | `nfl-injury-report-data` |
| nfl-matchups-publish | `nfl-matchups-data` |
| nfl-projection-backtest | `nfl-projection-backtest-data` |
| nfl-team-stats-publish | `nfl-team-stats-data` |
| nhl-team-stats-publish | `nhl-team-stats-data` |
| pikkit-consensus | `Pikkit-Consensus` |
| propline-game-odds-publish | `propline-game-odds-data` |
| propline-publish | `propline-player-odds-data` |
| sharp-tracker-publish | `sharp-tracker` |
| sharp-odds-ncaaf-publish | `sharpodds-data` |
| wnba-prop-center-publish | `wnba-prop-center-data` |

### NBA team stats

Base44's **NBA Team Stats — Daily** workflow dispatches `nba-stats-publish.yml`
at 4:30 a.m. Central. There is no GitHub schedule. The same Base44 run checks
for a complete file around 10:15 a.m. Central and retries only if needed.

The job uses the existing `MODEL_REPO_READ_TOKEN` to read the pinned NBA V3
kit and shared NBA calculations from the private RTM-PRO repository. It stages
one file at `nba-team-stats/v1/latest.json` on `nba-team-stats-data`. This
file includes all 30 teams and pregame inputs for today's upcoming games.
Game Detail computes the projections locally. Missing nightly releases leave
the previous snapshot intact. See `models/nba-v3/README.md` in RTM-PRO for
the input contract, release order and local checks.

### Reading the JSON

A file in branch `BRANCH` at path `FILE` is publicly accessible at:

`https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/BRANCH/FILE`

For example:

`https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/cfb-team-stats-data/cfb-team-stats/index.json`

**Update app/Base44 URLs** that still point to `data.rtmpro.org` or
`propline-data`. PropLine now has independent branches for its game-odds and
player-odds publishers. A browser app should test GitHub raw response behavior,
cache freshness, and rate limits before relying on it for heavy traffic.

### Important runtime caveat

Changing the publication destination does not fix upstream API errors, missing
Python dependencies, or publisher generation bugs. After deploying, run one
workflow at a time and verify the generated JSON on its branch before switching
the live frontend to the new URL.

## Sharp Tracker publisher

`scripts/publish_sharp_tracker.py --live` fetches the RTM Pro event indexes
from the `propline-game-odds-data` branch and retrieves the source's
server-rendered full-game analysis pages over ordinary HTTP. It discovers event
and market links from the schedule and event pages, then parses the rendered
Bet Splits, Money Risked, and best/worst bettor group sections. It does not use
browser automation or access private account data. Collection stops on 401,
403, 429, or an access challenge. The user has confirmed permission for live
collection.

The source currently displays public bet share, money share, best-ranked and
worst-ranked group shares, the published group differential, best/worst group
bet counts, tracked bet count, per-side dollars risked, and total dollars at
risk for each full-game market. It does not expose a stable line association on
these analysis pages, so spread and total line values remain `null` and the
market scope is explicitly `market_level`.

Event matching uses exact normalized names, explicit aliases, mascot suffix
removal, and a bounded scheduled-time match; it never fuzzy-matches by name
alone. Cached event and market URLs, conditional request headers, refresh
intervals based on game start time, bounded concurrency, and a per-run request
budget that limits repeated requests. Individual market failures preserve the last
successful same-event data as stale. Each sport is written independently and
unmatched events or parser failures are included in `diagnostics.json`.

The RTM event universe is currently the seven published `game-odds/{sport}`
indexes. If RTM Pro later surfaces an event without a corresponding game-odds
index entry, this publisher will not discover that event until the event index
contains it.

The published event window is the next 7 days for NFL and CFB and the next 2
days for every other sport.

Base44 dispatches `.github/workflows/sharp-tracker-publish.yml` every 30
minutes. GitHub Actions has no cron schedule and always performs a live publish
when Base44 sends `workflow_dispatch`. Manual sport-specific refreshes remain
available. The publisher writes normalized files under `sharp-tracker/v1/`
(`index.json`, `nfl.json`, `cfb.json`,
`ncaab.json`, `nhl.json`, `mlb.json`, `wnba.json`, and `nba.json`) on the
dedicated `sharp-tracker` data branch.

Run the publisher test suites with:

```sh
python3 -m unittest discover -s tests -p 'test_sharp_tracker_*.py' -v
```

The raw URLs are:

```text
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/index.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/nfl.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/cfb.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/ncaab.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/nhl.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/mlb.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/wnba.json
https://raw.githubusercontent.com/jdnhunter992/RTMPRO-Actions/sharp-tracker/sharp-tracker/v1/nba.json
```

## Existing source credentials

Publisher data-source credentials remain unchanged, including `PROPLINE_API_KEY`,
`PIKKIT_AUTH_TOKEN`, `SHARP_API_KEY`, `BROWSERLESS_TOKEN`, and any
publisher-specific source secrets. R2 credentials are no longer consumed by
the 20 converted publisher workflows.

## Deferred refreshes

The PropLine game and player publishers request gzip to reduce daily bandwidth.
Both use `PROPLINE_API_KEY` and share only the cooldown expiry through GitHub
Actions cache. Short throttles retry within the capture window. For a long 429
with an existing snapshot, the run summary shows the retry time in UTC and
publication is skipped. No opening alerts or model dispatches use that stale
capture. A history-only limit skips the affected closing-line lookup.

CFBDepth uses the existing `BROWSERLESS_TOKEN` for the public team registry
and injury pages. A denial or service-wide failure stops collection. With a
complete prior snapshot, the job posts a warning in the summary and leaves
the data branch unchanged. Persistent access denials require approved access
from CFBDepth. Invalid Browserless credentials fail the job.

A full injury refresh needs a report for every school and at least seven
eighths of reports freshly collected. Retained teams keep their original
`fetched_at` and are flagged `data_stale`. Check `refreshed_teams`,
`stale_teams` and `errors` in `injuries.json` for individual failures.

## Opening-market agent notifications

The existing PropLine game-odds workflow compares its newly validated
`game-card-odds/v2/latest.json` against a bounded first-observed registry. It
uses the same bulk odds requests and the existing Base44-dispatched schedule.
No additional PropLine calls or separate publisher are needed.

By default only **NCAAB full-game main moneyline, spread and total** markets
with valid two-sided prices on each book are enrolled. To monitor additional
leagues, set repository Actions variable `OPENING_MARKET_SPORTS` to a
comma-separated combination of `ncaab,nba,wnba,mlb,nfl,nhl,cfb`. Price or
point movement and temporary market disappearance are not new openings.
The first enrollment seeds existing observations from the previous feed and
historical per-event caches, avoiding a flood of old markets; newly observed
markets are labeled as such, not necessarily the sportsbook's true opener.

The state/outbox is `opening-market-alerts/v1/state.json` on the existing
`propline-game-odds-data` branch. It retains immutable first-observed quotes
(not subsequent line moves) for enrolled markets and removes records 24 hours
after scheduled start. Unsent alerts expire at the event start. Previously
published odds file paths and schemas are unchanged.

### Enable the Slack agent bridge

1. Create a private Slack channel to receive opening-market events.
2. Create a Slack app with an incoming webhook for that channel
   (https://api.slack.com/messaging/webhooks).
3. In this GitHub repository, add the URL only as an Actions secret named
   `OPENING_MARKET_SLACK_WEBHOOK`. Never commit the URL to source or send it
   in public messages.
4. Connect Slack to ChatGPT, invite @ChatGPT to the channel, and create an
   event-triggered ChatGPT task for new messages in the channel. The task
   should accept only verified RTM PRO publisher messages starting with
   `RTMPRO_OPENING_MARKETS_V1` and parse their structured JSON payload.
   Verify that webhook-created Slack messages trigger the task in the
   actual workspace before relying on this system.
5. Ensure the cloud agent can read current model predictions independently
   of any local computer. It should validate data freshness and game
   identity, compare the recorded first-observed quote to projections and
   still-available lines, and notify the user of significant disagreements.
   Record individual `alert_id` values for idempotency. Do not place wagers.

The normal odds publish completes before any Slack dispatch. With no webhook
configured, detection still runs and pending alerts remain in the outbox until
the game starts. Slack delivery failures are retried on the next run and do
not invalidate an odds publish. Up to twelve batches of at most 3,500 characters are sent per
run, spaced approximately one second apart so each Slack message preserves
its complete JSON and event prefix. Each contains stable per-market IDs and
a deterministic batch ID. After
Slack acknowledges a batch, delivery state is saved to the same snapshot
branch. A cancellation/crash between Slack acknowledgement and the receipt
publish may replay an alert: downstream tasks must deduplicate by alert ID.
Slack delivery status does not prove that ChatGPT successfully started or
completed analysis. Check Slack and the ChatGPT task activity for end-to-end
health.

Run opening-market tests:

```sh
python3 -m unittest discover -s tests -p 'test_notify_opening_markets.py' -v
```

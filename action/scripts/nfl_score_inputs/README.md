# NFL score inputs

The daily NFL team stats workflow writes data to the existing snapshot branch. All score calculations run on the user’s device.

## Local check

Use Python 3.12 from the Actions repository root. The workflow runs the same test suite before collecting inputs.

```sh
python -m pip install -r action/scripts/nfl_score_inputs/requirements.txt
python -m unittest discover -s action/scripts/nfl_score_inputs/tests
python action/scripts/nfl_score_inputs/build_inputs.py \
  --download --official --weather \
  --supplement action/scripts/nfl_score_inputs/announcements-17.json \
  --cache /tmp/rtm-nfl-cache --output-root /tmp/rtm-nfl-check
```

Base44 dispatches **Refresh NFL team stats cache** at 4:30 a.m. Central daily. A manual dispatch after a new week is scheduled or a key announcement refreshes it sooner. Capture each week before the first kickoff. The app checks for new inputs every five minutes while a game is open. Refreshing in the app never starts a workflow.

If preparation fails, the action still publishes the ordinary team stats with the last valid input snapshot restored from Git. The run then reports the failure so a missed refresh stays visible.

## Files

- `data/nfl-team-stats/score-v1/2026/latest.json` contains `schema`, `generatedAt`, `slate`, `history` and `warnings`. Your existing snapshot script publishes `nfl-team-stats/score-v1/2026/latest.json` to `nfl-team-stats-data`.
- `pregame-17.json` and subsequent `pregame-{week}.json` files under the same output folder preserve pregame inputs for games that have kicked off. Keep these in the restored snapshot. The smaller Week 17 file bundled here contains dated field, QB and weather inputs for initializing history if you arrive after a game starts.
- `workload.json.gz` seeds per-player historical appearances and usage through Week 16. The publisher rolls the measures forward from completed games. Keep it beside `records.py`.
- The disposable download cache defaults to `.nfl-input-cache/` outside the data directory. Keep it out of version control. For local runs use `--cache /tmp/rtm-nfl-cache` or a similar scratch directory.

To check an existing packet from the Actions root, run the following command.

```sh
python action/scripts/nfl_score_inputs/validate.py /tmp/rtm-nfl-check/nfl-team-stats/score-v1/2026/latest.json
```

## What gets collected

| Need | Source and handling |
| --- | --- |
| Schedule, rest, head coaches, stadium, neutral site, division and prior actual starters | [nflverse games](https://github.com/nflverse/nfldata/blob/master/data/games.csv). The publisher ignores the target game's future QB, scores and prices. |
| Player IDs, roster, dated depth, weekly designations, IR and PUP | [nflverse data releases](https://github.com/nflverse/nflverse-data/releases). The latest eligible depth chart is limited to ten days. Reserve placements use transactions strictly before the cutoff day, with short windows to limit double counting. |
| Historical updates after Week 16 | nflverse play-by-play, Next Gen Stats passing, snap counts, weekly player stats and completed game records. Price-based fields use prior completed games only. |
| Team practice and injury designations | `--official` reads [NFL injury tables](https://www.nfl.com/injuries/) and the two clubs' official regular-season tables where accessible. It matches opponents and roster identities. Missing tables are not evidence that everyone is healthy. |
| Weather | `--weather` uses [NWS](https://www.weather.gov/documentation/services-web-api) hourly forecasts for known outdoor home sites. The RTM card can also use its existing weather function. Supply a dated forecast yourself for neutral sites. |
| Confirmed QB switches, late inactives and trusted news | Use `--supplement` or pass dated updates in the app. The optional table reader does not scrape news articles or guarantee automatic inactive lists. |

The Giants use a dynamic club widget, so their practice updates come from the official NFL report. The app uses the time-stamped Yahoo injury report and its stadium forecast alongside these inputs.

## Maintain the personnel supplement

`announcements-17.json` holds five dated facts for 2026 Week 17, including the Giants and Steelers QB announcements. The source URLs are included. The file has no projections. Only exact matching game IDs are applied. Replace superseded facts and add later weeks' confirmed starters or inactives to your own file. Point `--supplement` at that file in the workflow.

- Each entry in `updates` needs `gameId`, `team`, `id`, `source`, `status` and `at`. Use the nflverse team codes and GSIS IDs found in the packet. `posted` is the original time and `at` is when you obtained the information.
- Use `league` or `club` plus `START` for an announced starter. Use `inactive` with `INACTIVE` or `EMERGENCY_QB` for official inactive lists. Roster additions must exist in the input roster before you can apply an update.
- The optional `weather` map uses game IDs as keys. Values are `{at, forecast}` or `{at, observation}`. Wind is mph, temperature is Fahrenheit and precipitation is a fraction. Use only weather available before kickoff.

## Roll forward and recover

Week 17 needs no earlier results in the file. Later packets include all complete weeks since the Week 16 checkpoint, in order. During an active week the builder freezes played games at their stored pregame inputs. It never fills missing pregame observations using a final box score. The first fully processed historical batch is retained on subsequent refreshes.

If stats have not caught up at a week boundary, wait for the missing play, snap and passing files and refresh again. If a pregame capture is missing or kickoff was rescheduled, restore a real, matching pregame archive. Keep the prior packet intact on failure. A packet more than six hours old prompts an app warning. The card rejects a mismatched fixture or a started game.

For a reproducible offline run, use `--raw /path/to/captured-nflverse-files --as-of <original-zoned-time>` in place of `--download --official --weather`. Use only the original capture timestamp and original raw files. The CLI prevents backdating a live download. It does not reconstruct unavailable historical reports.

Use each provider's data in accordance with its terms, including any redistribution requirements. There are no API credentials in this extension.

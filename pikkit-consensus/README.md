# Pikkit HTTP consensus collector — SportsEdgeAI

**Replacement for the Playwright collector.** Uses the authenticated HTTP responses you verified locally. Run only within the scope of your Pikkit authorization.

## Deploy
1. This HTTP collector replaces the earlier Playwright Pikkit collector; keep only one Pikkit workflow enabled.
2. Add GitHub Actions secret `PIKKIT_AUTH_TOKEN` containing a fresh authorization header value. Do not commit it, publish it, or share it in chat.
3. In Settings → Actions → General, enable **Read and write permissions** for workflows.
4. Actions → **Pikkit Consensus HTTP Publisher** → **Run workflow**. For a focused test choose `NCAAB` or another supported league. The days input defaults to `7`; daily leagues including NCAAB are capped at one schedule day, while NFL/NCAAFB use their current weekly schedule.
5. Successful runs publish a lightweight `data/<league>.json` index and one full event file at `data/events/<league>/<event_id>.json` per game to the `Pikkit-Consensus` branch. The index `detail_path` points to each event file; all timestamps are UTC. The GitHub workflow has no cron schedule; the hourly Base44 trigger dispatches all seven frontend leagues: MLB, NFL, NCAAFB, NBA, NCAAB, WNBA, and NHL.

## What is collected
- `/league/events`, following explicit offsets or probing past full 20-game lists without a cursor; event IDs deduplicated across the chosen dates.
- `/event/foryou/<id>` per event; parses `community.breakdowns` for moneyline, spread, and total.
- Each sport index contains event IDs, team names, start times, and a `detail_path`; each event file contains that game’s full splits. When a game drops out of a refresh, its last verified detail and capture time stay available within 36 hours of both capture and kickoff. Empty refreshes never wipe a league. A new result for the same event replaces the previous one.
- Waits a random 5–10 seconds between event detail scrapes to reduce rate limiting. The delay is applied only between events, not after the final event.
- Each market has home/away or over/under with **bet_pct and money_pct in 0–100 percent units**, bet counts, dollar handles and labels. Additional fields include home/away teams, game UTC time, source, total event wagering and picks.
- Schedule dates and football weeks use America/New_York with daylight saving by default. A PIKKIT_UTC_OFFSET override selects a fixed offset for both the date and the API request. Capture timestamps remain in UTC. Events with no community consensus data are logged and skipped; they do not block other valid events from publishing.

## Safety and operations
- Only the `PIKKIT_AUTH_TOKEN` Actions secret is used; no Playwright, browser credentials, or npm dependencies.
- HTTP 401/403 fails the job; the script does not attempt to bypass verification. Retry with delay only for 429, 5xx and transient network errors.
- Missing community data on an event is treated as a skip. Missing individual markets stay `null`.
- The workflow restores the existing index and passes its directory to `--previous`. After a transient network or server failure, the collector retries that event after the rest of the slate. If just one event still fails, staging can keep its previous detail and original capture time for up to 36 hours. The league, event ID, start time and any supplied team names must agree.
- Authentication errors, malformed responses, widespread failures, a missing or invalid fallback, and a run with no fresh games stop publication.
- Token validity on **GitHub's runner** is not yet tested; successful Mac Terminal access does not guarantee success on GitHub.
- `all` may include sports other than the ones you use. It is usually better to test selected leagues first. Published data is sourced from **Pikkit community betting**, not sportsbook-wide handle.
- `data/*.json` is committable; tokens are never written to files.
- Long-term history is *not* included: each refresh replaces the latest per-league JSON. Add a separate history database if you need movement over time.
- Do not publish these feeds publicly unless your authorization covers redistribution.

## Local test
Run this from the Actions repository root:

```bash
read -s -p 'Pikkit token: ' PIKKIT_AUTH_TOKEN; echo
export PIKKIT_AUTH_TOKEN
python3 scripts/collect.py --leagues NCAAB --days 1
unset PIKKIT_AUTH_TOKEN
```

## Base44 integration
A Base44 server-side function can fetch the sport index from the `Pikkit-Consensus` branch (GitHub token required for private repos), match teams and `start_time` to a Propline event, then fetch that index row’s `detail_path`. Validate `complete === true` in both files and cache the event snapshot in an entity. This ZIP implements GitHub publishing, **not** the Base44 ingestion function.

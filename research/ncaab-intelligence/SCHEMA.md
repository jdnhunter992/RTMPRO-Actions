# Canonical NCAAB Data and Point-in-Time Contract

## Storage layers

1. **Raw object layer**: immutable upstream/provider payloads (compressed without semantic edits), content SHA-256, source URL/release tag, source asset ID, collection run, ETag/Last-Modified when provided, license code and collection timestamp.
2. **Normalized facts**: append-only Parquet tables partitioned by sport, season/event date, source and capture date. Row corrections are new versions; no historical partition is replaced.
3. **Research ledger**: append-only SQLite during the initial experiment, with the same DDL intended to migrate to PostgreSQL if concurrent writes become necessary. Each decision points to exact source-artifact and normalized-row IDs.
4. **Query layer**: DuckDB reads Parquet locally or from R2 using S3-compatible credentials; no single mutable DuckDB object is the warehouse.

## Core tables

| Table | Grain / primary key | Required timing and provenance |
|---|---|---|
| `source_artifacts` | One unique raw payload hash per source asset/capture | `collected_at`, `source_published_at`, `source_updated_at`, `availability_at`, `availability_basis`, URL, external ID, license code, checksum, raw bytes/path |
| `source_artifact_observations` | One source-payload observation per capture timestamp | Collection/availability time, response metadata, ETag/Last-Modified, payload reference; repeated identical payloads share raw bytes but retain each observation |
| `teams`, `team_aliases` | Canonical school ID; alias scoped to source and validity interval | Canonical ESPN team ID where present; raw names and mapping version retained |
| `players` | Provider athlete ID (ESPN ID when present) | Source IDs and roster/team validity intervals; name alone never a global key |
| `games` | Canonical event ID (ESPN event ID where present) | Start time, venue/neutral flag if licensed source provides it, schedule/source IDs, status revisions append-only |
| `team_game_stats` | Source/game/team/revision | Full raw team boxscore columns plus normalized stats; historical availability basis explicit |
| `player_game_stats` | Source/game/player/revision | Full row-level boxscore, DNP/minutes, source player and team IDs |
| `team_stat_snapshots` | Team/season/frame/source/captured-at | Exact values and formula version; `all`, recent-window and home/away frames are not overwritten |
| `game_market_quotes` | Event/book/market/period/selection/line/source-update/revision | American and decimal odds, limits when provider supplies them, source time, observed time, line/main/alternate status, settlement rules |
| `line_movement` | Quote identity plus movement timestamp | Raw line/price sequence and parent artifact; never reconstruct an unavailable opening line as observed fact |
| `injury_snapshots` | Event/player/status/source/captured-at | Status, note, source timestamp, actual observation timestamp, status mapping version |
| `derived_features` | Event/team/feature-set/version/as-of time | Input artifact IDs, formulas, lookback, point-in-time eligibility and calculation code version |
| `strategy_runs`, `market_evaluations`, `decisions` | Strategy version × exact event/market/selection/line × decision time | BET/NO BET, odds/book, estimates only if reproducible, supporting/opposing evidence, assumptions and missing sources |
| `simulated_bets`, `closing_lines`, `game_results`, `grades` | Bet ID + grading/version | 1 unit risked, separate later closing/result/grade rows; original decisions immutable |
| `simulated_bet_corrections` | Bet ID + correction reason | Append-only void/supersession notices; do not edit the original wager or decision row |
| `research_hypotheses` | Hypothesis ID/version | Proposed mechanism, preregistered test, supporting/counterevidence, sample and status |

## Point-in-time rules

- `collected_at`: when RTM PRO/the lake actually received the data. This is the safest eligibility timestamp for prospective decision replay.
- `source_updated_at`: the provider's time, when provided. Keep distinct from collection time; it is not automatically proof that the data was accessible to RTM PRO at that instant.
- `availability_at`: the time a decision-time query is allowed to use the row. For prospective captures, default to `collected_at`. For historical boxscores only, use a labeled conservative event-date proxy and make the backtest opt in to proxy-grade data.
- A query for decision timestamp `T` must filter `availability_at <= T` before computing any aggregate, rank, injury status or market feature. It must not use a current season profile snapshot for an earlier date.
- SportsDataverse seasonal boxscore releases are revised after games. Preserve each changed source asset hash and its release/asset timestamps. Historical row corrections are revisions, not updates.
- Line movement must be sorted by the original quote timestamp but become model-visible no earlier than its first lake-observed time. This avoids claiming that retroactively imported market history was known to the old decision engine.
- Final scores, closing prices and grading outcomes enter separate append-only tables only after event completion. They never update a decision row.

## IDs, de-duplication and validation

- Preferred keys: `espn:<event_id>`, `espn:<team_id>`, `espn:<athlete_id>`. Keep each provider's source ID and raw name alongside the canonical key.
- Market quote identity includes source event, bookmaker, market, period, selection, exact line, price, provider update time and raw outcome ID. Same-event same-time changes to line/price are separate rows.
- Object names include source, dataset, season/event date, capture ID and source-payload SHA-256. Identical content-addressed artifacts are reused; changed source content creates a new immutable object.
- Quality checks cover row counts, empty-source replacement, duplicate natural keys within a source version, unresolved team/player identity, impossible scores/stat values, incomplete home/away game pairs, inconsistent final results, quote freshness, missing two-sided markets, source coverage and checksum verification.
- Incomplete/unresolved rows remain in raw storage and are excluded from modeling until repaired. No name-only fuzzy join is silently promoted to canonical identity.

## Simulated decision and grading rules

Every evaluated market has one immutable decision row, including `NO BET`. Only BETs create `simulated_bets` with one unit risked. A revision before tip-off is a new decision version and retains the old row. A bet's closing line and final result are added later in separate append-only records. Grading distinguishes win/loss/push/void, units, ROI, CLV, prediction error, Brier/log loss where probabilities are valid, and missing/late data. Agreement portfolios key on exact same event, market, selection and line threshold; overlapping strategy decisions are not counted as independent bets. Any wager with an entry in `simulated_bet_corrections` is void or superseded and must not be counted as an active stake or graded as an independent wager.

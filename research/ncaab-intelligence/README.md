# RTM PRO NCAAB Intelligence Data Foundation

This package is an isolated NCAAB research database and simulated-decision ledger. It does not change the RTM PRO application or publish picks. The Day 1 capture uses only the current JSON outputs from RTM PRO's existing NCAAB publishers. It performs no backtest and imports no historical games or odds. Any later historical backfill must come directly from the upstream provider, never from RTM PRO snapshot branches.

## Storage choice

**Target design, not yet deployed:** an append-only object lake in Cloudflare R2 for immutable raw source artifacts and normalized, partitioned Parquet; DuckDB for local queries; and an append-only SQLite decision ledger initially. GitHub JSON branches and Base44 entities remain application delivery/cache layers, not historical storage.

The repository contains an R2 client in `scripts/r2_data.py`, but R2 credentials are not configured in this environment. The Day 1 database is a local SQLite artifact. Automatic cloud archiving is not active; it needs configured R2 credentials and a scheduled collector before it can accumulate snapshots unattended.

## Components

- `SOURCE_AUDIT.md`: inventory of existing NCAAB providers, publishers, app endpoints, entities, calculations, coverage, cadence, retention and rights status.
- `SCHEMA.md`: canonical record shapes and point-in-time rules.
- `STRATEGY_RULES.md`: versioned Day 1 screening rules and limitations.
- `schema.sql`: SQLite research ledger schema with append-only triggers.
- `source_registry.json`: machine-readable source, cadence, coverage and rights register.
- `scripts/ncaab_day1.py`: ingests the two current publisher JSON files into SQLite, normalizes current-season team/player profiles and game market quotes, records three shadow decision strategies and quality checks, and renders the report. New versions do not create active simulated bets by default because none is probability-calibrated; an explicit research-only flag is required to emit them.
- `SOURCE_AUDIT.md`: records existing data providers/publishers and rights/coverage gaps. Historical import and scheduled cloud archiving are future work, not implemented by this Day 1 capture.

## Historical and current collection

Historical boxscore/shot backfill is not part of this experiment and has not been run. If authorized and requested later, it should read SportsDataverse release assets directly, never a RTM PRO data branch. Current RTM PRO JSON is labeled as publisher output, not the original provider payload.

New PropLine game and player market observations are captured from the existing publisher run. Provider quote time, publisher time, and lake-observed time stay separate. The PropLine terms permit a customer to retain their own records for research/backtesting and use AI, while prohibiting bulk republication or resale; raw odds objects must remain private.

ESPN-derived sources, Covers, ScoresAndOdds, TeamRankings, Pikkit, and Juice Reel are listed in the audit with their current collection/rights gate. The new archive does not scrape those services unless there is a documented authorized interface or written permission. Existing data that the RTM PRO app receives from an unapproved scraper is not automatically a license to retain it in a commercial warehouse.

## Run locally

Python 3.12 is recommended. The SQLite live-slate capture uses only the standard library:

```sh
python3 research/ncaab-intelligence/scripts/ncaab_day1.py capture \
  --odds-file /path/to/propline_ncaab_game_odds.json.gz \
  --stats-file /path/to/ncaab_prop_center_latest.json.gz \
  --database /path/to/ncaab_intelligence.sqlite \
  --decision-at 2026-12-08T22:08:37Z
```

Historical ingestion is a different command and has a separate source register. For current season/backfill/permission limitations and provider usage notes, see the audit and schema documents.

All selections written by this package are simulated. No book credentials, wager placement, or sportsbook account integration is present.

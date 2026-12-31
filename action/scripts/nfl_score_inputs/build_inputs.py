"""Add a versioned input-only feed under nfl-team-stats. Never compute or publish scores."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sys
import tempfile
from urllib.request import Request, urlopen
import pandas as pd
from records import ROOT, SEASON, THROUGH, schedule, finished_tables, finals, Rosters, clean
from validate import validate

BASE = "https://github.com/nflverse/nflverse-data/releases/download/"
SCHEDULE = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
FILES = {
    "games.csv": SCHEDULE,
    "players.parquet": BASE + "players/players.parquet",
    "roster_weekly_2026.parquet": BASE + "weekly_rosters/roster_weekly_2026.parquet",
    "injuries_2026.parquet": BASE + "injuries/injuries_2026.parquet",
    "transactions_2026.parquet": BASE + "transactions/transactions_2026.parquet",
    "depth_charts_2026.parquet": BASE + "depth_charts/depth_charts_2026.parquet",
}
PAST = {
    "play_by_play_2026.parquet": BASE + "pbp/play_by_play_2026.parquet",
    "ngs_passing.parquet": BASE + "nextgen_stats/ngs_passing.parquet",
    "snap_counts_2026.parquet": BASE + "snap_counts/snap_counts_2026.parquet",
    "stats_player_week_2026.parquet": BASE + "stats_player/stats_player_week_2026.parquet",
}


def current():
    return pd.Timestamp(datetime.now(timezone.utc))


def fetch(raw, items):
    raw.mkdir(parents=True, exist_ok=True)

    def pull(row):
        name, url = row
        for count in range(3):
            try:
                req = Request(url, headers={"User-Agent": "RTM-NFL-inputs/1.0"})
                with urlopen(req, timeout=85) as response:
                    data = response.read()
                if name.endswith(".parquet"):
                    if data[:4] != b"PAR1" or data[-4:] != b"PAR1":
                        raise ValueError("Not a parquet file")
                elif not data.startswith(b"game_id,season,"):
                    raise ValueError("Unexpected schedule format")
                (raw / (name + ".part")).write_bytes(data)
                (raw / (name + ".part")).replace(raw / name)
                return
            except (OSError, ValueError) as err:
                if count == 2:
                    raise RuntimeError("Failed to retrieve " + name) from err

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(pull, items.items()))


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def save(path, payload):
    encoded = json.dumps(clean(payload), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf8") as temp:
        temp.write(encoded + "\n")
    Path(temp.name).replace(path)


def small(game):
    # Only the archived raw pregame fields used by the weekly rating updates.
    out = game.copy()
    for side in ["home", "away"]:
        team = out[side].copy()
        team["roster"] = [p for p in team["roster"] if p["position"] == "QB"]
        team.update(updates=[], reportsKnown=False)
        out[side] = team
    return out


def stored(folder, week):
    name = "pregame-" + str(week) + ".json"
    base = {}
    for path in (ROOT / name, folder / name):
        if path.is_file():
            data = load(path)
            if data["season"] != SEASON or data["week"] != week:
                raise ValueError("Wrong pregame archive " + str(path))
            for g in data["games"]:
                if pd.Timestamp(g["asOf"]) >= pd.Timestamp(g["kickoff"]):
                    raise ValueError("Late pregame snapshot")
                base[g["id"]] = g
    return base


def match(old, row):
    return (
        old
        and old["home"]["team"] == row.home_team
        and old["away"]["team"] == row.away_team
        and pd.Timestamp(old["kickoff"]) == row.kickoff
        and pd.Timestamp(old["asOf"]) < row.kickoff
    )


def historical(folder, past, now, raw, prior):
    if past.empty:
        return []
    existing = {item["finals"]["week"]: item for item in prior.get("history", [])}
    complete = [int(x) for x in sorted(past.week.unique())]
    stats, passers = finished_tables(raw, past)
    result = []
    for week in complete:
        rows = past[past.week == week]
        previous = stored(folder, week)
        fixtures = []
        for r in rows.itertuples():
            old = previous.get(r.game_id)
            if not match(old, r):
                raise ValueError(
                    "Need a dated pregame input for "
                    + r.game_id
                    + " in pregame-"
                    + str(week)
                    + ".json. No postgame substitution is allowed."
                )
            fixtures.append(small(old))
        before = dict(version=1, season=SEASON, week=week, games=fixtures)
        after = finals(week, rows, stats, passers, now)
        # Once a week has closed, do not backfill subsequent revisions into a prior forecast.
        if week in existing:
            previous = existing[week]
            if {r["id"] for r in previous["finals"]["games"]} != set(rows.game_id):
                raise ValueError("Revised historical schedule")
            result.append(previous)
        else:
            result.append(dict(pregame=before, finals=after))
    return result


def enrich(game, events, warnings):
    for event in events.get("updates", []):
        if event.get("gameId") != game["id"]:
            continue
        side = next((game[s] for s in ("home", "away") if game[s]["team"] == event.get("team")), None)
        if side is None:
            raise ValueError("Update team is missing from " + game["id"])
        if not any(p["id"] == event["id"] for p in side["roster"]):
            raise ValueError("Unmatched GSIS ID " + event["id"] + " for " + game["id"])
        if event.get("source") == "rotowire" and event.get("status") == "START":
            raise ValueError("Pass confirmed personnel updates, not a third-party starting projection")
        record = {
            k: event[k] for k in ("id", "at", "status", "source", "practice", "url", "posted") if k in event
        }
        if pd.Timestamp(record["at"]) > pd.Timestamp(game["asOf"]):
            raise ValueError("Future personnel report")
        side["updates"].append(record)
    weather = events.get("weather", {}).get(game["id"])
    if weather:
        if pd.Timestamp(weather["at"]) > pd.Timestamp(game["asOf"]):
            raise ValueError("Future weather")
        game["weather"] = weather


def build(raw, folder, now, events=None, live=None):
    full = schedule(raw)
    active = full[(full.week > THROUGH) & ~full.final]
    if active.empty:
        raise ValueError(
            "No scheduled incomplete 2026 matchups. Do not reuse these weights for a new season."
        )
    week = int(active.week.min())
    rows = full[full.week.eq(week)]
    if rows.kickoff.isna().any():
        raise ValueError("Wait for confirmed kickoff times for the full slate")
    if rows.kickoff.min() <= pd.Timestamp("2026-12-30T15:35:18Z"):
        raise ValueError("The slate precedes the model checkpoint")
    if week > 22:
        raise ValueError("Unexpected postseason week")
    past = full[(full.week > THROUGH) & (full.week < week)]
    if past.kickoff.ge(now).any() or not past.final.all():
        raise ValueError("Future or unfinished history")
    if set(past.week) != set(range(THROUGH + 1, week)):
        raise ValueError("Missing entire completed week")
    prior = load(folder / "latest.json") if (folder / "latest.json").is_file() else {}
    if prior and pd.Timestamp(prior["generatedAt"]) > now:
        raise ValueError("Refusing to replace a more recent feed")
    warnings = []
    history = historical(folder, past, now, raw, prior)
    rosters = Rosters(raw, full, past, week, now, warnings)
    frozen = stored(folder, week)
    slate = dict(version=1, season=SEASON, week=week, games=[], schedule=[])
    for row in rows.itertuples():
        slate["schedule"].append([row.home_team, row.away_team])
        old = frozen.get(row.game_id)
        if row.final or now >= row.kickoff:
            if match(old, row):
                slate["games"].append(old)
            else:
                warnings.append(
                    row.game_id
                    + " is locked without a pregame capture. Recover its archive before the next week."
                )
            continue
        if pd.isna(row.stadium_id):
            warnings.append(row.game_id + " venue is unverified. Outdoor conditions will be ignored.")
        game = dict(
            id=row.game_id,
            kickoff=row.kickoff.isoformat(),
            asOf=now.isoformat(),
            type=row.game_type,
            neutral=row.location != "Home",
            stadium=row.stadium_id if pd.notna(row.stadium_id) else "UNVERIFIED",
            divisional=bool(row.div_game),
            home=rosters.side(row, "home"),
            away=rosters.side(row, "away"),
        )
        if live:
            live(game, warnings)
        enrich(game, events or {}, warnings)
        slate["games"].append(game)
    if not slate["games"]:
        raise ValueError("No pregame inputs to save")
    if not any(g.get("weather") for g in slate["games"]):
        warnings.append(
            "No outdoor forecasts in this packet. Supply weather from the app or a dated weather file."
        )
    return clean(
        dict(
            schema="rtm.nfl.inputs.v1",
            generatedAt=now.isoformat(),
            history=history,
            slate=slate,
            warnings=warnings,
        )
    )


def publish(folder, packet):
    # Update the prior snapshot only after validating both the envelope and the inputs.
    validate(packet)
    save(folder / ("pregame-" + str(packet["slate"]["week"]) + ".json"), packet["slate"])
    save(folder / "latest.json", packet)
    print(
        f"Saved {len(packet['slate']['games'])} games and {len(packet['history'])} historical weeks to {folder / 'latest.json'}"
    )
    for issue in packet["warnings"][:10]:
        print("Warning:", issue, file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--raw", type=Path, help="Existing directory of dated nflverse raw inputs")
    source.add_argument("--download", action="store_true", help="Fetch public nflverse sources")
    parser.add_argument("--cache", type=Path, default=Path(".nfl-input-cache"))
    parser.add_argument(
        "--as-of", help="The actual timestamp of a saved raw capture, for offline reproduction"
    )
    parser.add_argument(
        "--output-root", type=Path, default=Path(os.environ.get("NFL_TEAM_STATS_OUTPUT_DIR", "data"))
    )
    parser.add_argument("--supplement", type=Path, help="Dated updates and weather from your data provider")
    parser.add_argument("--official", action="store_true", help="Fetch official NFL and team injury tables")
    parser.add_argument("--weather", action="store_true", help="Fetch outdoor hourly NWS forecasts")
    parser.add_argument(
        "--observations",
        type=Path,
        help="Save a copy of normalized, optional live observations for offline review",
    )
    args = parser.parse_args()
    if args.as_of and (args.download or args.official or args.weather):
        parser.error("Live data cannot be backdated")
    if args.raw and not args.as_of:
        parser.error("Use --as-of with the capture timestamp of the saved raw inputs")
    if args.download:
        raw = args.cache
        fetch(raw, FILES)
        s = schedule(raw)
        if s[s.week.gt(THROUGH) & ~s.final].week.min() > THROUGH + 1:
            fetch(raw, PAST)
    else:
        raw = args.raw
    overlay = None
    if args.official or args.weather:
        from observations import collect

        facts, issues = collect(schedule(raw), args.official, args.weather)
        if args.observations:
            save(args.observations, facts)
        from observations import join

        def overlay(g, w):
            join(g, facts, w)

    now = pd.Timestamp(args.as_of) if args.as_of else current()
    if now.tz is None or now > current() + pd.Timedelta(minutes=1):
        parser.error("Expected a real capture timestamp with timezone")
    now = now.tz_convert("UTC")
    target = args.output_root / "nfl-team-stats" / "score-v1" / str(SEASON)
    packet = build(raw, target, now, load(args.supplement) if args.supplement else None, overlay)
    if overlay:
        packet["warnings"].extend(issues)
    publish(target, packet)


if __name__ == "__main__":
    main()

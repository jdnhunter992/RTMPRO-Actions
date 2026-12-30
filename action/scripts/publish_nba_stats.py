#!/usr/bin/env python3
"""Build one bounded NBA snapshot from the same source history as independent V3."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

# Packed tables retain full input precision without repeating keys for each row.
BOX = ["pts", "fgm", "fga", "fg3m", "fg3a", "ftm", "fta", "orb", "drb", "ast",
       "stl", "blk", "tov", "pf", "fast", "pot", "paint"]
COLUMNS = ["game_id", "date", "away", "home"] + [
    f"{side}_{stat}" for side in ("away", "home") for stat in BOX]
H2H_LIMIT = 10
MAX_BYTES = 16 * 1024 * 1024


def team_data(directory, season, through, current):
    """Keep one season for splits, plus at most ten prior meetings per pairing."""
    import pandas as pd
    from nba_lines import data, sources

    games = current.loc[current.stage.eq("regular")].sort_values(["date", "game_id"])
    if games.empty or games.date.max() > through or not games.game_id.is_unique:
        raise ValueError("No valid completed NBA season")
    schedule = games.set_index("nba_id")
    refs = pd.read_parquet(sources.fetch("logs", season, directory))
    refs = refs.loc[refs.game_id.isin(schedule.index)].sort_values("game_date")
    clubs = {r.team_abbreviation: dict(id=str(r.team_id), displayName=r.team_name)
             for r in refs.drop_duplicates("team_id", keep="last").itertuples()}
    if set(clubs) != set(data.TEAMS) or len(set(games.home) | set(games.away)) != 30:
        raise ValueError("NBA season is missing one or more of the 30 teams")
    official = pd.read_parquet(sources.fetch("nba_players", season, directory))
    played = official.minutes.fillna("").astype(str).str.match(r"^(?!0+:00$)\d+:\d+")
    players = {code: [] for code in clubs}
    for r in official.loc[played & official.game_id.isin(schedule.index)].itertuples():
        game = schedule.loc[r.game_id]
        team = r.team_tricode
        if team not in (game.home, game.away):
            raise ValueError(f"Player box does not match NBA game {r.game_id}")
        players[team].append([game.game_id, game.date, str(r.person_id),
                              f"{r.first_name} {r.family_name}".strip(), r.position or "",
                              r.minutes, int(r.points)])
    for team, rows in players.items():
        expected = set(games.loc[games.home.eq(team) | games.away.eq(team), "game_id"])
        if {row[0] for row in rows} != expected:
            raise ValueError(f"Missing NBA player boxes for {team}")
    prior = data.read_games()
    prior = prior.loc[prior.season.lt(season) & prior.stage.eq("regular")].sort_values("date")
    pairs = prior.apply(lambda r: "-".join(sorted((r.away, r.home))), axis=1)

    def pack(frame):
        # Missing optional box fields are null, never NaN or a fabricated zero.
        return frame[COLUMNS].astype(object).where(frame[COLUMNS].notna(), None).values.tolist()

    # The ESPN release carries these two game-log details outside the fitted fields.
    extras = pd.read_parquet(sources.fetch("teams", season, directory))
    extras = extras.set_index([extras.game_id.astype(str), "team_home_away"])
    extended = COLUMNS.copy()
    for side in ("away", "home"):
        for stat in ("largest_lead", "lead_changes"):
            column = f"{side}_{stat}"
            games[column] = games.game_id.map(extras.xs(side, level=1)[stat])
            extended.append(column)
    history = {pair: pack(group.tail(H2H_LIMIT)) for pair, group in prior.groupby(pairs)}
    return dict(clubs=clubs, playerGames=players, boxes=games[extended].astype(object).where(games[extended].notna(), None).values.tolist(),
                boxFields=extended, priorMeetings=history)


def preseason_logs(season, clubs, previous=None):
    """Include the season's finished exhibitions for game logs and opening night."""
    import requests

    # The preseason is final once the regular season has started. Carry over
    # only that fixed block, never yesterday's regular games or model inputs.
    if previous and previous.is_file() and previous.stat().st_size <= MAX_BYTES:
        try:
            old = json.loads(previous.read_text()).get("preseason")
            if (old and old["season"] == season and old["boxes"]
                    and set(old["playerGames"]) == set(clubs)):
                return old
        except (ValueError, KeyError, TypeError, AttributeError):
            pass

    def logs(kind):
        response = requests.get(
            "https://stats.nba.com/stats/leaguegamelog",
            params=dict(Counter="0", DateFrom="", DateTo="", Direction="ASC", LeagueID="00",
                        PlayerOrTeam=kind, Season=f"{season-1}-{season%100:02d}",
                        SeasonType="Pre Season", Sorter="DATE"),
            headers={"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9",
                     "Origin": "https://www.nba.com", "Referer": "https://www.nba.com/",
                     "User-Agent": "Mozilla/5.0 (compatible; RTM PRO NBA Stats/1.0)"}, timeout=15)
        response.raise_for_status()
        result = response.json()["resultSets"][0]
        return [dict(zip(result["headers"], row, strict=True)) for row in result["rowSet"]]

    try:
        matches, visitors = {}, {}
        for row in logs("T"):
            matches.setdefault(row["GAME_ID"], []).append(row)
            code = row["TEAM_ABBREVIATION"]
            if code not in clubs:
                visitors[code] = dict(id=str(row["TEAM_ID"]), displayName=row["TEAM_NAME"])
        players = {code: [] for code in clubs}
        for row in logs("P"):
            code = row["TEAM_ABBREVIATION"]
            if row["GAME_ID"] in matches and code in players:
                players[code].append([row["GAME_ID"], row["GAME_DATE"], str(row["PLAYER_ID"]),
                                      row["PLAYER_NAME"], "", row["MIN"], row["PTS"]])
        if not all(players.values()):
            raise ValueError("Missing preseason player logs")
        boxes, neutral = [], []
        for gid, pair in matches.items():
            away, home = sorted(pair, key=lambda row: "@" not in row["MATCHUP"])
            if "@" in home["MATCHUP"]:
                # NBA lists both clubs as visitors at some neutral sites.
                neutral.append(gid)
            box = [gid, away["GAME_DATE"], away["TEAM_ABBREVIATION"], home["TEAM_ABBREVIATION"]]
            for side in (away, home):
                box.extend(side.get({"orb": "OREB", "drb": "DREB"}.get(key, key.upper())) for key in BOX)
            boxes.append(box)
        return dict(season=season, boxes=boxes, playerGames=players, visitors=visitors, neutral=neutral)
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
        print(f"::warning::Preseason archive unavailable ({type(exc).__name__}). Regular season unaffected.")
        return None


def build(directory, previous=None):
    from stats import nightly_history, upcoming_inputs, quick
    day, through, year, games, schedule = nightly_history(directory, quick._now())
    league = team_data(directory, year, through, games)
    inputs = upcoming_inputs(directory, day, through, year, schedule)
    return dict(schemaVersion=2, season=year, seasonType="Regular Season", teamCount=len(league["clubs"]),
                asOfDate=day.isoformat(), through=through, modelInputs=inputs,
                preseason=preseason_logs(year, league["clubs"], previous), **league)


def publish(model, output, payload):
    """Never merge yesterday's data. Only replace the owned directory after validation."""
    import shutil

    root = output / "nba-team-stats"
    output.mkdir(exist_ok=True, parents=True)
    with TemporaryDirectory(dir=output) as temp:
        stage = Path(temp) / "nba-team-stats"
        destination = stage / "v1" / "latest.json"
        destination.parent.mkdir(parents=True)
        payload["updatedAt"] = datetime.now(timezone.utc).isoformat()
        subprocess.run(["node", model / "finishSnapshot.mjs", destination], check=True,
                       input=json.dumps(payload, separators=(",", ":"), allow_nan=False), text=True)
        size = destination.stat().st_size
        if not 0 < size <= MAX_BYTES:
            raise ValueError(f"Unexpected NBA snapshot size: {size}")
        if root.is_symlink():
            raise ValueError("Invalid NBA output directory")
        if root.exists():
            shutil.rmtree(root)
        stage.replace(root)
    print(f"Ready: nba-team-stats/v1/latest.json ({size:,} bytes), "
          f"{payload['teamCount']} teams, {len(payload['modelInputs']['games'])} matchups")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--app-model", required=True, type=Path)
    cli.add_argument("--output", type=Path, required=True, help="The runner's data staging directory")
    cli.add_argument("--previous", type=Path, help="Restored snapshot for completed preseason logs")
    cli.add_argument("--defer-late-release", action="store_true",
                     help="Leave the last snapshot intact for the Base44 retry")
    args = cli.parse_args()
    model = args.app_model.resolve()
    sys.path.insert(0, str(model))
    from kit import load_kit
    with TemporaryDirectory() as temp:
        work = Path(temp)
        load_kit(work)
        from stats import NightlyReleasePending
        try:
            payload = build(work / "raw", args.previous)
        except NightlyReleasePending as exc:
            if not args.defer_late_release:
                raise
            print(f"::warning::NBA sources still updating. Base44 will check again. {exc}")
            return
        publish(model, args.output.resolve(), payload)


if __name__ == "__main__":
    main()

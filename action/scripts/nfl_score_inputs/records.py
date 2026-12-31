"""Build observations for the app. This module contains no forecast coefficients."""

import gzip
import json
from collections import defaultdict
from pathlib import Path
from datetime import timedelta
import numpy as np
import pandas as pd
from stats import ALIASES, KEY, PLAY_COLUMNS, FIELDS, play_stats, game_measures

ROOT = Path(__file__).resolve().parent
SEASON = 2026
THROUGH = 16
EAST = "America/New_York"
UNITS = "T OT LT RT G C OG LG RG OL WR TE RB FB HB DE OLB EDGE DT DL NT LB ILB MLB CB FS SS DB S K P LS KR PR QB".split()
NAMES = {
    "LDE": "DE",
    "RDE": "DE",
    "LDT": "DT",
    "RDT": "DT",
    "RCB": "CB",
    "LCB": "CB",
    "NB": "CB",
    "LOLB": "OLB",
    "ROLB": "OLB",
    "WLB": "LB",
    "SLB": "LB",
    "MLB": "LB",
    "OC": "C",
    "PK": "K",
    "SAF": "S",
    "DLB": "DL",
}
PRACTICE = {
    "Did Not Participate In Practice": "DNP",
    "Limited Participation in Practice": "Limited",
    "Full Participation in Practice": "Full",
}


def position(p):
    p = str(p).strip().upper()
    p = NAMES.get(p, p)
    return p if p in UNITS else None


def clean(val):
    if isinstance(val, dict):
        return {k: clean(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [clean(v) for v in val]
    if pd.isna(val):
        return None
    if isinstance(val, np.generic):
        return val.item()
    if isinstance(val, pd.Timestamp):
        return val.isoformat()
    return val


def valid(**obj):
    return {k: v for k, v in obj.items() if v is not None and (isinstance(v, (dict, list)) or pd.notna(v))}


def record(file, year=True):
    return file + ("_" + str(SEASON) if year else "") + ".parquet"


def schedule(raw):
    d = pd.read_csv(raw / "games.csv", low_memory=False)
    d = d.loc[d.season.eq(SEASON)].sort_values(["week", "gameday", "game_id"]).copy()
    if d.empty or d.game_id.duplicated().any():
        raise ValueError("Missing or repeated schedule")
    d["kickoff"] = (
        pd.to_datetime(d.gameday + " " + d.gametime, format="%Y-%m-%d %H:%M", errors="coerce")
        .dt.tz_localize(EAST)
        .dt.tz_convert("UTC")
    )
    d["final"] = d.home_score.notna() & d.away_score.notna() & d.result.notna()
    if d[d.week.le(THROUGH)].final.sum() != 240:
        raise ValueError("Schedule is missing a final in the model history")
    for s in ["away", "home"]:
        d[s + "_team"] = d[s + "_team"].replace(ALIASES)
    return d


def finished_tables(raw, past):
    """Summarize finished weeks only. Original IDs, points and prices stay on this path."""
    if past.empty:
        return {}, {}
    if not past.final.all():
        raise ValueError("A past week is still incomplete")
    pbp = pd.read_parquet(
        raw / record("play_by_play"),
        columns=sorted((set(PLAY_COLUMNS) | set(FIELDS)) - {"weather"}),
        filters=[("game_id", "in", past.game_id.tolist())],
    )
    core, qbs = play_stats(pbp)
    team = core.merge(game_measures(pbp), on=KEY, how="left", validate="1:1")
    if len(team) != len(past) * 2:
        raise ValueError("Play-by-play has not caught up with completed games")
    ngs = pd.read_parquet(
        raw / record("ngs_passing", False),
        columns=[
            "season",
            "week",
            "player_gsis_id",
            "avg_time_to_throw",
            "aggressiveness",
            "completion_percentage_above_expectation",
        ],
    )
    ngs = ngs.loc[ngs.season.eq(SEASON) & ngs.week.gt(0)].rename(
        columns={
            "player_gsis_id": "passer_id",
            "avg_time_to_throw": "release",
            "completion_percentage_above_expectation": "ngs_cpoe",
        }
    )
    qbs = qbs.merge(past[["game_id", "week", "season"]], on="game_id", validate="m:1")
    qbs = qbs.merge(ngs, on=["season", "week", "passer_id"], how="left", validate="m:1")
    # Match the reference stats storage precision before the JS weekly updates.
    for frame in (team, qbs):
        for col in frame.select_dtypes(include="float"):
            frame[col] = frame[col].astype("float32")
    passers = defaultdict(list)
    for r in qbs.drop(columns=["week", "season"]).to_dict("records"):
        key = r.pop("game_id"), r.pop("team")
        r["id"] = r.pop("passer_id")
        passers[key].append(clean(r))
    values = {}
    for r in team.to_dict("records"):
        key = r.pop("game_id"), r.pop("team")
        values[key] = clean(r)
    return values, passers


def finals(week, rows, stats, passers, completed_at):
    def side(s, g):
        team = getattr(g, s + "_team")
        k = g.game_id, team
        if k not in stats or not passers[k]:
            raise ValueError("Missing completed stats for " + str(k))
        return dict(
            team=team,
            score=int(getattr(g, s + "_score")),
            qb=getattr(g, s + "_qb_id"),
            stats=stats[k],
            passers=passers[k],
        )

    if not rows.final.all() or not len(rows):
        raise ValueError("Expected a full week of results")
    games = []
    for g in rows.itertuples():
        has = pd.notna(g.spread_line) and pd.notna(g.total_line)
        games.append(
            dict(
                id=g.game_id,
                home=side("home", g),
                away=side("away", g),
                closingHomeMargin=g.spread_line if has else None,
                closingTotal=g.total_line if has else None,
            )
        )
    return clean(dict(version=1, season=SEASON, week=int(week), games=games, completedAt=completed_at))


def games_by_team(full):
    games = defaultdict(list)
    for g in full.itertuples():
        for team in (g.home_team, g.away_team):
            games[team].append((int(g.week), g.gameday, g.game_id))
    return games


def profiles(raw, people, full, past):
    with gzip.open(ROOT / "workload.json.gz", "rt", encoding="utf8") as f:
        history = json.load(f)
    if past.empty:
        return history
    schedule_index = games_by_team(full)
    ordinals = {(gid, team): j for team, rows in schedule_index.items() for j, (_, _, gid) in enumerate(rows)}
    mapping = people.dropna(subset=["pfr_id"]).set_index("pfr_id").gsis_id
    snaps = pd.read_parquet(
        raw / record("snap_counts"),
        columns=[*KEY, "pfr_player_id", "position", "offense_pct", "defense_pct", "st_pct"],
    )
    snaps = snaps[snaps.game_id.isin(past.game_id)].copy()
    snaps["gsis_id"] = snaps.pfr_player_id.map(mapping)
    snaps.team = snaps.team.replace(ALIASES)
    stat = "targets carries receiving_yards rushing_yards receiving_epa rushing_epa def_sacks def_qb_hits def_tackles_for_loss def_tackles_solo def_pass_defended def_interceptions def_fumbles_forced".split()
    box = pd.read_parquet(raw / record("stats_player_week"), columns=[*KEY, "player_id", *stat]).rename(
        columns={"player_id": "gsis_id"}
    )
    box.team = box.team.replace(ALIASES)
    if not set(past.game_id) <= set(snaps.game_id) & set(box.game_id):
        raise ValueError("Waiting for weekly player stats and snap counts")
    rows = snaps.dropna(subset=["gsis_id"]).merge(box, on=[*KEY, "gsis_id"], how="left", validate="1:1")
    rows = rows.merge(past[["game_id", "gameday", "week"]], on="game_id", validate="m:1")
    rows[stat] = rows[stat].fillna(0)
    rows["share"] = rows[["offense_pct", "defense_pct"]].max(axis=1).fillna(0).clip(0, 1)
    rows.loc[rows.position.isin(["P", "K", "LS"]), "share"] = 1
    rows["special"] = rows.st_pct.fillna(0)
    for p in rows.sort_values("week", kind="stable").itertuples():
        k = p.gsis_id
        old = history.get(k, {"games": 0, "peak": 0})
        count = old["games"] + 1
        # Same adjusted exponential averages as the initial 2013–2026 workload series.
        weight = 0.22 / (1 - 0.78**count)
        value = dict(
            share=p.share,
            touches=p.targets + 0.45 * p.carries,
            yards=p.receiving_yards + 0.65 * p.rushing_yards,
            efficiency=p.receiving_epa + p.rushing_epa,
            rush=p.def_qb_hits + 0.8 * p.def_sacks + 0.45 * p.def_tackles_for_loss,
            picks=p.def_pass_defended + 0.65 * p.def_interceptions + 0.5 * p.def_fumbles_forced,
            stops=p.def_tackles_solo,
            special=p.special,
        )
        avg = {key: weight * x + (1 - weight) * old.get(key, 0) for key, x in value.items()}
        history[k] = dict(
            **avg,
            games=count,
            peak=max(old["peak"], avg["share"]),
            priorKey=SEASON * 100 + p.week,
            lastDate=p.gameday,
            team=p.team,
            position=p.position,
            ordinal=ordinals[p.game_id, p.team],
        )
    return history


def restrictions(tx, games, team, day, asof):
    today = asof.tz_convert(EAST).tz_localize(None).normalize()
    cutoff = min(today, pd.Timestamp(day))
    known = tx[(tx.date < cutoff) & tx.gsis_id.notna()].copy()
    known["placed"] = known.transaction_code.isin(["RE01", "RE04"])
    known = known.sort_values(
        ["gsis_id", "date", "placed"], ascending=[True, True, False], kind="stable"
    ).drop_duplicates("gsis_id", keep="last")
    output = {}
    for r in known[known.placed & known.from_team.eq(team)].itertuples():
        if (pd.Timestamp(day) - r.date).days > 56:
            continue
        count = sum(
            r.date < pd.Timestamp(dt) <= pd.Timestamp(day) for w, dt, gid in games[team] if pd.notna(dt)
        )
        if not count:
            continue
        at = (r.date + timedelta(days=1)).tz_localize(EAST).tz_convert("UTC").isoformat()
        output[r.gsis_id] = (
            r.date,
            count,
            dict(status="IR" if r.transaction_code == "RE01" else "PUP", at=at),
        )
    return output


class Rosters:
    def __init__(self, raw, full, past, week, asof, warnings):
        self.games = games_by_team(full)
        # Use actual starters from strictly earlier completed weeks. Never read
        # the current game's listed or predicted starting quarterback.
        self.starters = {}
        for game in full[full.final & full.week.lt(week)].itertuples():
            for s in ("away", "home"):
                team = getattr(game, s + "_team")
                who = getattr(game, s + "_qb_id")
                if pd.notna(who):
                    self.starters[team] = who
        pe = pd.read_parquet(
            raw / "players.parquet",
            columns=[
                "gsis_id",
                "pfr_id",
                "display_name",
                "position",
                "draft_year",
                "draft_pick",
                "football_name",
                "last_name",
            ],
        )
        pe = pe.dropna(subset=["gsis_id"]).drop_duplicates("gsis_id")
        self.lookup = pe.set_index("gsis_id").to_dict("index")
        self.history = profiles(raw, pe, full, past)
        self.now = asof
        self.warn = warnings
        self.week = week
        tx = pd.read_parquet(
            raw / record("transactions"), columns=["date", "from_team", "gsis_id", "transaction_code"]
        )
        tx.date = pd.to_datetime(tx.date)
        tx.from_team = tx.from_team.replace(ALIASES)
        self.tx = tx
        reported = pd.read_parquet(raw / record("injuries"))
        reported.team = reported.team.replace(ALIASES)
        self.reported = reported[reported.week.eq(week)]
        d = pd.read_parquet(
            raw / record("depth_charts"),
            columns=["dt", "team", "gsis_id", "player_name", "pos_abb", "pos_rank"],
        ).dropna(subset=["gsis_id", "pos_rank"])
        d.team = d.team.replace(ALIASES)
        d["at"] = pd.to_datetime(d.dt, utc=True, format="mixed")
        d = d[d["at"].between(asof - pd.Timedelta(days=10), asof)]
        self.depth = d[d["at"].eq(d.groupby("team")["at"].transform("max"))].sort_values(
            ["pos_rank", "gsis_id"]
        )
        roster = pd.read_parquet(
            raw / record("roster_weekly"),
            columns=["team", "week", "gsis_id", "position", "full_name", "yahoo_id"],
        )
        roster.team = roster.team.replace(ALIASES)
        roster = roster[roster.week.le(week)].dropna(subset=["gsis_id"])
        self.roster = roster[roster.week.eq(roster.groupby("team").week.transform("max"))]

    def side(self, g, where):
        team = getattr(g, where + "_team")
        coach = getattr(g, where + "_coach")
        qb = self.starters.get(team)
        ordinal = next(i for i, (_, _, gid) in enumerate(self.games[team]) if gid == g.game_id)
        players = {}

        def ensure(who, name=None, pos=None, override=False):
            if pd.isna(who):
                return None
            info = self.lookup.get(who, {})
            label = name if pd.notna(name) else info.get("display_name")
            role = position(pos) or position(info.get("position"))
            if who in players:
                if override and role:
                    players[who]["position"] = role
                return players[who]
            if not role:
                return None
            old = self.history.get(who)
            pick = (
                info.get("draft_pick")
                if pd.notna(info.get("draft_year")) and info["draft_year"] <= SEASON
                else None
            )
            p = valid(id=who, name=label, position=role)
            if pd.notna(info.get("football_name")) and pd.notna(info.get("last_name")):
                other = (info["football_name"] + " " + info["last_name"]).strip()
                if other and other != label:
                    p["alternateName"] = other
            if role != "QB":
                usage = valid(draftPick=pick, games=0, missed=0)
                if old and old["priorKey"] >= SEASON * 100 + self.week:
                    raise ValueError("Late player statistics")
                if old and (pd.Timestamp(g.gameday) - pd.Timestamp(old["lastDate"])).days <= 480:
                    usage.update(
                        {
                            k: old[k]
                            for k in (
                                "games",
                                "peak",
                                "priorKey",
                                "share",
                                "touches",
                                "yards",
                                "efficiency",
                                "rush",
                                "picks",
                                "stops",
                                "special",
                            )
                        }
                    )
                    usage["missed"] = (
                        int(np.clip(ordinal - old["ordinal"] - 1, 0, 40)) if old["team"] == team else 0
                    )
                p["usage"] = usage
            players[who] = p
            return p

        for r in self.roster[self.roster.team.eq(team)].itertuples():
            p = ensure(r.gsis_id, r.full_name, r.position)
            if p and pd.notna(r.yahoo_id) and str(r.yahoo_id).strip():
                p["yahooId"] = str(r.yahoo_id).strip()
        chart = self.depth[self.depth.team.eq(team)]
        ranking = []
        for r in chart.itertuples():
            p = ensure(r.gsis_id, r.player_name, r.pos_abb)
            if not p:
                continue
            if r.pos_abb not in ("NB", "FB"):
                p.setdefault("rank", int(r.pos_rank))
            if r.pos_abb == "QB" and p["position"] == "QB" and r.gsis_id not in ranking:
                ranking.append(r.gsis_id)
        if not ranking:
            self.warn.append(team + " has no current QB depth chart")
        if qb not in players or players[qb]["position"] != "QB":
            qb = None
        report = self.reported[self.reported.team.eq(team)].drop_duplicates("gsis_id", keep="last")
        interim = report.report_status.count() == 0
        for r in report.itertuples():
            p = ensure(r.gsis_id, r.full_name, r.position, True)
            if not p:
                continue
            status = r.report_status
            practice = PRACTICE.get(r.practice_status, "Unknown")
            info = str(
                r.report_primary_injury if pd.notna(r.report_primary_injury) else r.practice_primary_injury
            ).lower()
            if any(
                s in info
                for s in ["non-injury", "non injury", "resting", "not injury", "personal", "suspension"]
            ):
                continue
            if p["position"] == "QB":
                if status in ("Out", "Doubtful"):
                    p["blocked"] = dict(status=status, at=self.now.isoformat())
                continue
            if interim and practice in ("DNP", "Limited"):
                status = "Practice only"
            if status in ("Out", "Doubtful", "Questionable", "Probable", "Practice only"):
                p["report"] = dict(status=status, practice=practice, at=self.now.isoformat())
        for who, (placed, count, report_) in restrictions(
            self.tx, self.games, team, g.gameday, self.now
        ).items():
            old = self.history.get(who)
            info = self.lookup.get(who, {})
            if info.get("position") == "QB" and count <= 4:
                p = ensure(who, None, "QB", True)
                if p:
                    p["blocked"] = report_
            elif (
                count <= 3
                and old
                and old["team"] == team
                and pd.Timestamp(old["lastDate"]) < placed
                and old["position"] != "QB"
            ):
                p = ensure(who, None, old["position"], True)
                if p:
                    p["report"] = report_
        if pd.isna(coach):
            self.warn.append(team + " has no head coach in the schedule")
        return valid(
            team=team,
            rest=int(getattr(g, where + "_rest")),
            coach=coach if pd.notna(coach) else "Unknown",
            listedQb=qb,
            baseDepth=ranking,
            roster=list(players.values()),
            updates=[],
            reportsKnown=bool(len(report)),
            depthAt=chart["at"].max() if len(chart) else None,
        )

"""Aggregate historical nflverse plays. No game is scored by this module."""

import numpy as np
import pandas as pd

ALIASES = {"STL": "LA", "OAK": "LV", "SD": "LAC", "LAR": "LA", "WSH": "WAS"}
KEY = ["game_id", "team"]
PLAY_COLUMNS = [
    "game_id",
    "posteam",
    "play_type",
    "qtr",
    "fixed_drive",
    "fixed_drive_result",
    "game_seconds_remaining",
    "half_seconds_remaining",
    "score_differential",
    "down",
    "ydstogo",
    "yardline_100",
    "yards_gained",
    "qb_dropback",
    "epa",
    "qb_epa",
    "passer_id",
    "air_yards",
    "cpoe",
    "first_down",
    "sack",
    "qb_hit",
    "interception",
    "fumble_lost",
    "complete_pass",
    "qb_scramble",
    "shotgun",
    "no_huddle",
    "weather",
]
FIELDS = [
    "game_id",
    "play_type",
    "qtr",
    "down",
    "posteam",
    "yardline_100",
    "yards_gained",
    "first_down",
    "touchdown",
    "fumble",
    "fumble_lost",
    "interception",
    "qb_dropback",
    "qb_scramble",
    "series_success",
    "fixed_drive",
    "fixed_drive_result",
    "score_differential",
    "game_seconds_remaining",
    "half_seconds_remaining",
    "epa",
    "penalty_team",
    "penalty_type",
    "penalty_yards",
    "penalty",
    "punt_attempt",
    "kick_distance",
    "return_yards",
    "kickoff_attempt",
]
EXTRA = [
    "series_rate",
    "xnet",
    "firsts",
    "reach",
    "three",
    "longdrv",
    "td_freq",
    "neutral_td",
    "drives10",
    "drives25",
    "opponent",
    "clock_drive",
    "fair",
    "e_pass",
    "e_run",
    "early_fair",
    "trunc",
    "pass1d",
    "scram",
    "pass_fair",
    "fumbles",
    "progress",
    "punt_yards",
    "punt_value",
    "fg_value",
    "fg_len",
    "ko_value",
    "pen_lost",
    "pen_gained",
    "false_start",
    "holding",
    "offside",
    "dpi",
    "penalty_epa",
]


def play_stats(p):
    """Return game/team and game/passer summaries for completed games."""
    p = p.loc[p.posteam.notna() & p.posteam.ne("") & p.qtr.le(4)].copy()
    p["team"] = p.posteam.replace(ALIASES)
    kicks = p.loc[p.play_type.isin(["punt", "kickoff", "field_goal", "extra_point"])]
    special = kicks.epa.clip(-5, 5).groupby([kicks.game_id, kicks.team]).sum().rename("kick_epa")
    p = p.loc[p.play_type.isin(["pass", "run"]) & p.epa.notna()].copy()
    drop = p.qb_dropback.eq(1)
    early = p.down.le(2)
    normal = (p.half_seconds_remaining > 120) & (p.score_differential.abs() <= 10)
    competitive = (p.score_differential.abs() <= 16) | (p.qtr <= 2)
    positive = p.epa.gt(0).astype(float)
    yards = p.yards_gained.clip(-15, 50)
    capped = p.epa.clip(-2.5, 3)
    giveaways = (p.fumble_lost.eq(1) | p.interception.eq(1)).astype(float)
    elapsed = -p.groupby(KEY + ["fixed_drive"]).game_seconds_remaining.diff()
    stats = pd.DataFrame(
        {
            "epa": p.epa,
            "stable": capped.where(competitive),
            "early": capped.where(early & competitive),
            "success": positive,
            "late_success": positive.where(~early),
            "first": p.first_down,
            "yards": yards,
            "pass_yards": yards.where(drop),
            "rush_yards": yards.where(~drop),
            "pass_epa": p.epa.where(drop),
            "rush_epa": p.epa.where(~drop),
            "pass_success": positive.where(drop),
            "rush_success": positive.where(~drop),
            "pass_stable": capped.where(drop & competitive),
            "rush_stable": capped.where(~drop & competitive),
            "completion": p.complete_pass.where(drop),
            "cpoe": p.cpoe,
            "depth": p.air_yards,
            "sack": p.sack.where(drop),
            "hit": p.qb_hit.where(drop),
            "giveaways": giveaways,
            "pass_rate": drop.astype(float).where(normal & early),
            "explosive": yards.ge(15).astype(float),
            "shotgun": p.shotgun.where(normal),
            "hurry": p.no_huddle.where(normal),
            "pace": elapsed.where(normal & elapsed.between(3, 46)),
            "red_zone": positive.where(p.yardline_100.le(20)),
            "distance": p.ydstogo.where(p.down.eq(3)),
        }
    )
    team = stats.groupby([p.game_id, p.team]).mean()
    drives = p.groupby(KEY + ["fixed_drive"], sort=False).agg(
        start=("yardline_100", "first"),
        result=("fixed_drive_result", "first"),
        plays=("epa", "size"),
        yards=("yards_gained", "sum"),
        clock=("half_seconds_remaining", "first"),
        quarter=("qtr", "first"),
        penetration=("yardline_100", "min"),
    )
    # Drop desperation possessions beginning at the end of a half.
    drives = drives.loc[drives.clock.gt(35) | drives.quarter.isin([1, 3])].copy()
    drives["ppd"] = drives.result.map({"Touchdown": 7, "Field goal": 3}).fillna(0)
    drives["scoring_range"] = (drives.penetration <= 35).astype(float)
    by_team = drives.groupby(level=KEY)
    series = by_team.agg(
        start=("start", "mean"),
        drives=("plays", "size"),
        per_drive=("plays", "mean"),
        drive_yards=("yards", "mean"),
        ppd=("ppd", "mean"),
        range_rate=("scoring_range", "mean"),
    )
    q = p.loc[drop & p.passer_id.notna() & p.passer_id.ne("")].copy()
    q["stable"] = q.qb_epa.clip(-2.5, 3)
    q["success"] = q.qb_epa.gt(0).astype(float)
    qb = q.groupby(KEY + ["passer_id"]).agg(
        dropbacks=("qb_epa", "size"),
        epa=("qb_epa", "mean"),
        stable=("stable", "mean"),
        success=("success", "mean"),
        yards=("yards_gained", "mean"),
        sack=("sack", "mean"),
        hits=("qb_hit", "mean"),
        cpoe=("cpoe", "mean"),
        depth=("air_yards", "mean"),
        scramble=("qb_scramble", "mean"),
        completion=("complete_pass", "mean"),
        picks=("interception", "mean"),
    )
    return team.join(series).join(special).reset_index(), qb.reset_index()


def game_measures(p):
    p = p.loc[p.posteam.notna() & p.posteam.ne("") & p.qtr.le(4)].copy()
    p["team"] = p.posteam.replace(ALIASES)
    g = [p.game_id, p.team]
    own = p.penalty_team.eq(p.posteam)
    accepted = p.penalty_yards.fillna(0)
    kind = p.penalty_type.fillna("")
    flags = (
        pd.DataFrame(
            dict(
                pen_lost=accepted.where(own, 0),
                pen_gained=accepted.where(~own, 0),
                false_start=kind.str.contains("False Start|Delay of Game").astype(float),
                offside=kind.str.contains("Offside|Neutral Zone|Encroachment").astype(float),
                holding=kind.eq("Offensive Holding").astype(float),
                dpi=kind.eq("Defensive Pass Interference").astype(float),
                penalty_epa=p.penalty.eq(1) * p.epa.fillna(0),
            )
        )
        .groupby(g)
        .sum()
    )
    punt = p.punt_attempt.eq(1)
    field = p.play_type.eq("field_goal")
    kicks = (
        pd.DataFrame(
            dict(
                punt_yards=(p.kick_distance - p.return_yards.fillna(0)).where(punt),
                punt_value=p.epa.where(punt).clip(-2, 2),
                fg_value=p.epa.where(field).clip(-3, 3),
                fg_len=p.kick_distance.where(field),
                ko_value=p.epa.where(p.kickoff_attempt.eq(1)).clip(-2, 2),
            )
        )
        .groupby(g)
        .mean()
    )
    p = p.loc[p.play_type.isin(["pass", "run"]) & p.epa.notna() & p.down.notna()].copy()
    early = p.down.le(2)
    close = p.score_differential.abs().le(16) | p.qtr.le(2)
    drop = p.qb_dropback.eq(1)
    y = p.yards_gained.clip(-12, 45)
    # Standardize the cost of turnovers to reduce the influence of return yardage.
    fair = p.epa.where(p.interception.ne(1), -0.90).where(p.fumble_lost.ne(1), -1.1).clip(-2, 2.25)
    gained = p.first_down.eq(1) | p.touchdown.eq(1)
    rates = (
        pd.DataFrame(
            dict(
                fair=fair.where(close),
                early_fair=fair.where(early & close),
                e_pass=fair.where(early & drop & close),
                e_run=fair.where(early & ~drop & close),
                pass_fair=fair.where(drop & close),
                trunc=y.clip(-4, 15).where(close),
                fumbles=p.fumble,
                pass1d=gained.where(drop & close),
                scram=p.qb_scramble.where(drop),
                series_rate=p.series_success.where(p.down.eq(1) & close),
            )
        )
        .astype(float)
        .groupby([p.game_id, p.team])
        .mean()
    )
    p["forward"] = (p.yardline_100 - y).clip(0, 100)
    p["goal"] = p.touchdown.eq(1) & p.interception.ne(1) & p.fumble_lost.ne(1)
    drives = p.groupby(KEY + ["fixed_drive"], sort=False).agg(
        start=("yardline_100", "first"),
        clock=("half_seconds_remaining", "first"),
        reach=("forward", "min"),
        down=("first_down", "sum"),
        td=("goal", "max"),
        quarter=("qtr", "first"),
        time_start=("game_seconds_remaining", "first"),
        time_end=("game_seconds_remaining", "last"),
    )
    drives = drives.loc[drives.clock.gt(35) | drives.quarter.isin([1, 3])]
    dist = drives.reach
    # A smooth field-position proxy that gives credit for advancing before a
    # missed kick or turnover. These fixed anchors are not fitted on final scores.
    reach_value = np.interp(
        dist,
        [0, 5, 15, 25, 35, 40, 45, 50, 60, 80, 100],
        [6.9, 5, 3.7, 3.0, 2.1, 1.1, 0.5, 0.25, 0.12, 0.03, 0],
    )
    start_value = 1.85 + 0.047 * (72 - drives.start)
    progression = (
        pd.DataFrame(
            dict(
                xnet=reach_value - start_value,
                three=drives.down.eq(0),
                longdrv=drives.down.ge(3),
                firsts=drives.down,
                reach=100 - dist,
                progress=drives.start - dist,
                drives10=dist.le(10),
                drives25=dist.le(25),
                opponent=dist.le(50),
                td_freq=drives.td,
                clock_drive=(drives.time_start - drives.time_end).clip(0, 550),
                neutral_td=drives.td.where(drives.start.ge(55)),
            )
        )
        .groupby(level=KEY)
        .mean()
    )
    return rates.join(progression).join(kicks).join(flags)[EXTRA].reset_index()

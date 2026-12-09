#!/usr/bin/env python3
"""Capture current RTM PRO NCAAB JSON and write an immutable Day 1 research ledger.

This script does not fetch historical odds or run backtests. Input data is limited
to current RTM PRO publisher JSON snapshots. The source JSON is retained in the
SQLite artifact; only the current season is normalized from the prop-center file.
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import gzip
import hashlib
import json
import math
import re
import sqlite3
import sys
import unicodedata
import uuid
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "schema.sql"
DEFAULT_ALIASES = ROOT.parents[1] / "scripts" / "ncaab_team_aliases.json"
TZ = ZoneInfo("America/Chicago")
METHODS = {
    "quantitative": "2.2",
    "comparative": "2.1",
    "market": "1.1",
}
STRATEGY_RULES = {
    "quantitative": {
        "rule_id": "point_projection_edge_v2_2_shadow",
        "projection": "current-season offensive rating plus opponent defensive rating minus 100; mean pace; 100 points per 100 possessions baseline",
        "min_team_games": 6, "min_spread_edge_points": 8.0, "min_total_edge_points": 12.0,
        "max_price_vig": -115, "max_quote_age_minutes": 60, "min_non_pinnacle_books": 2,
        "one_pick_per_game_market": True, "probability_calibrated": False,
        "active_use": "shadow_only_until_calibrated",
    },
    "comparative": {
        "rule_id": "points_for_against_matchup_edge_v2_1_shadow",
        "projection": "away expected points=(away PPG + home points allowed/game)/2; home expected points=(home PPG + away points allowed/game)/2",
        "min_team_games": 6, "min_spread_edge_points": 10.0, "min_total_edge_points": 15.0,
        "max_price_vig": -115, "max_quote_age_minutes": 60, "min_non_pinnacle_books": 2,
        "one_pick_per_game_market": True, "probability_calibrated": False,
        "active_use": "shadow_only_until_calibrated",
    },
    "market": {
        "rule_id": "exact_line_pinnacle_no_vig_v1_1_shadow", "min_ev_units": 0.03,
        "max_quote_age_minutes": 60, "min_non_pinnacle_books": 2,
        "requires_exact_two_sided_pinnacle": True, "probability_calibrated": False,
        "active_use": "shadow_only_until_calibrated",
    },
}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def iso(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(value):
    if not value:
        return None
    try:
        out = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return out if out.tzinfo else out.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def read_json(path: Path):
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    return json.loads(raw), raw


def norm_name(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value)).strip()


def alias_variants(value: str):
    base = norm_name(value)
    if not base:
        return set()
    tokens = base.split()
    variants = {base}
    for old, new in (("st", "state"), ("state", "st"), ("st", "saint"), ("saint", "st"), ("mt", "mount"), ("mount", "mt")):
        if old in tokens:
            variants.add(" ".join(new if token == old else token for token in tokens))
    return variants


def make_team_alias_index(stats, alias_path):
    directory = stats.get("teamDirectory") or {}
    teams_by_id = {}
    aliases = defaultdict(set)
    for abbr, row in directory.items():
        tid = str((row or {}).get("id") or "").strip()
        if not tid:
            continue
        teams_by_id[tid] = {"team_id": f"espn:{tid}", "provider_id": tid, "abbr": abbr, "name": row.get("name") or row.get("location") or abbr}
        for name in (abbr, row.get("name"), row.get("location"), row.get("shortDisplayName")):
            for variant in alias_variants(name or ""):
                aliases[variant].add(tid)
    try:
        source = json.loads(alias_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        source = {}
    for team in source.get("teams") or []:
        tid = str(team.get("id") or "").strip()
        if not tid:
            continue
        for name in team.get("aliases") or []:
            for variant in alias_variants(name):
                aliases[variant].add(tid)
    # RTM PRO's current publisher also carries a short-name -> abbreviation map.
    # Resolve only values that point to an unambiguous current team-directory ID.
    for raw_alias, abbr in (stats.get("teamAliases") or {}).items():
        team = directory.get(str(abbr))
        tid = str((team or {}).get("id") or "").strip()
        if tid:
            for variant in alias_variants(raw_alias):
                aliases[variant].add(tid)
    # Market feed display names used on this slate, mapped to the current ESPN IDs.
    for raw_alias, tid in (("Connecticut Huskies", "41"), ("University at Albany", "399")):
        for variant in alias_variants(raw_alias):
            aliases[variant].add(tid)
    return teams_by_id, aliases


def resolve_team(value, aliases, teams_by_id):
    matches = set()
    for variant in alias_variants(value):
        matches.update(aliases.get(variant, set()))
    if len(matches) == 1:
        tid = next(iter(matches))
        return teams_by_id.get(tid, {"team_id": f"espn:{tid}", "provider_id": tid, "abbr": None, "name": str(value)})["team_id"]
    return None


def american_to_decimal(value):
    try:
        odds = int(float(value))
    except (TypeError, ValueError):
        return None
    if odds == 0:
        return None
    return 1 + (odds / 100 if odds > 0 else 100 / abs(odds))


def implied_probability(value):
    dec = american_to_decimal(value)
    return 1 / dec if dec and dec > 1 else None


def stable_id(*parts):
    return sha("|".join(str(p) for p in parts).encode("utf-8"))


def add_artifact(db, *, source_id, publisher, uri, collected_at, source_published_at,
                 source_updated_at, license_code, raw, media_type, metadata):
    raw_sha = sha(raw)
    compressed = gzip.compress(raw, compresslevel=6, mtime=0)
    artifact_id = f"{source_id}:{raw_sha}"
    db.execute("""INSERT OR IGNORE INTO source_artifacts (
        artifact_id, source_id, publisher, source_uri, source_asset_id, source_asset_name,
        source_published_at, source_updated_at, collected_at, information_available_at,
        availability_basis, license_code, media_type, source_sha256, bytes_raw,
        bytes_stored, local_path, raw_content, metadata_json
      ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (artifact_id, source_id, publisher, uri, metadata.get("source_asset_id"), metadata.get("source_asset_name"),
       source_published_at, source_updated_at, collected_at, collected_at, "first_observed_by_day1_capture",
       license_code, media_type, raw_sha, len(raw), len(compressed), metadata.get("local_path"), compressed,
       json.dumps(metadata, sort_keys=True, separators=(",", ":"))))
    observation_id = stable_id("observation", artifact_id, collected_at)
    db.execute("""INSERT OR IGNORE INTO source_artifact_observations (
      observation_id,artifact_id,collected_at,information_available_at,availability_basis,
      source_published_at,source_updated_at,http_etag,http_last_modified,http_status,response_bytes,metadata_json
    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
      (observation_id, artifact_id, collected_at, collected_at, "first_observed_by_day1_capture",
       source_published_at, source_updated_at, metadata.get("http_etag"), metadata.get("http_last_modified"),
       metadata.get("http_status", 200), len(raw), json.dumps(metadata, sort_keys=True, separators=(",", ":"))))
    return artifact_id, raw_sha


def insert_team(db, team_id, info, observed_at, artifact_id):
    db.execute("""INSERT OR IGNORE INTO teams
      (team_id, provider, provider_team_id, current_name, abbreviation, first_seen_at, last_seen_at, source_artifact_id)
      VALUES (?,?,?,?,?,?,?,?)""",
      (team_id, "ESPN", info.get("provider_id"), info.get("name"), info.get("abbr"), observed_at, observed_at, artifact_id))


def insert_game(db, game_id, source_id, source_event_id, season, start, away_id, home_id,
                away_name, home_name, observed_at, artifact_id):
    db.execute("""INSERT OR IGNORE INTO games
      (game_id, source_id, source_event_id, season, scheduled_start_at, status,
       away_team_id, home_team_id, away_name_raw, home_name_raw, venue, neutral_site,
       source_artifact_id, observed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (game_id, source_id, str(source_event_id), season, start, "scheduled", away_id, home_id,
       away_name, home_name, None, None, artifact_id, observed_at))
    db.execute("""INSERT OR IGNORE INTO game_source_ids
      (source_id, source_event_id, game_id, observed_at, source_artifact_id, mapping_method)
      VALUES (?,?,?,?,?,?)""", (source_id, str(source_event_id), game_id, observed_at, artifact_id,
                                  "same publisher event payload; teams/start retained"))


def read_current_quotes(db, odds, observed_at, artifact_id, aliases, teams_by_id, day, decision_at=None):
    game_rows = []
    quality = {"unresolved_team_names": [], "games_excluded_non_d1": 0, "games_excluded_started": 0,
               "quotes_inserted": 0, "events_in_feed": len(odds.get("games") or [])}
    cutoff = parse_ts(decision_at) or parse_ts(observed_at)
    for event in odds.get("games") or []:
        start = parse_ts(event.get("gameTime") or event.get("start_time") or event.get("commence_time"))
        if not start or start.astimezone(TZ).date().isoformat() != day:
            continue
        if cutoff and start <= cutoff:
            quality["games_excluded_started"] += 1
            continue
        away_name = str(event.get("awayTeam") or event.get("away_team") or "").strip()
        home_name = str(event.get("homeTeam") or event.get("home_team") or "").strip()
        away_id = resolve_team(away_name, aliases, teams_by_id)
        home_id = resolve_team(home_name, aliases, teams_by_id)
        if not away_id or not home_id:
            quality["games_excluded_non_d1"] += 1
            quality["unresolved_team_names"].extend(name for name, value in ((away_name, away_id), (home_name, home_id)) if not value)
            continue
        event_id = str(event.get("id") or event.get("event_id") or event.get("gameId") or "")
        if not event_id:
            quality["games_excluded_non_d1"] += 1
            continue
        game_id = f"ncaab:{day}:{away_id}:{home_id}"
        insert_game(db, game_id, "propline", event_id, 2027, iso(start), away_id, home_id,
                    away_name, home_name, observed_at, artifact_id)
        insert_team(db, away_id, teams_by_id.get(away_id.split(":", 1)[1], {"provider_id": away_id.split(":", 1)[1], "name": away_name}), observed_at, artifact_id)
        insert_team(db, home_id, teams_by_id.get(home_id.split(":", 1)[1], {"provider_id": home_id.split(":", 1)[1], "name": home_name}), observed_at, artifact_id)
        game_rows.append({"game_id": game_id, "event_id": event_id, "start": iso(start), "away_id": away_id,
                          "home_id": home_id, "away": away_name, "home": home_name, "books": event.get("books") or [],
                          "observed_at": observed_at, "feed_generated_at": odds.get("generated_at")})
        for book in event.get("books") or []:
            bookmaker = str(book.get("key") or "unknown").lower()
            bookmaker_name = book.get("book") or book.get("title") or bookmaker
            updated = book.get("last_update") or odds.get("generated_at")
            quotes = [
                ("moneyline", "away", None, book.get("awayML"), away_name),
                ("moneyline", "home", None, book.get("homeML"), home_name),
                ("spread", "away", book.get("awaySpread"), book.get("awaySpreadOdds"), away_name),
                ("spread", "home", book.get("homeSpread"), book.get("homeSpreadOdds"), home_name),
                ("total", "over", book.get("over"), book.get("overOdds"), "Over"),
                ("total", "under", book.get("under"), book.get("underOdds"), "Under"),
            ]
            for market, side, line, price, raw_name in quotes:
                dec = american_to_decimal(price)
                if dec is None:
                    continue
                try:
                    line_num = float(line) if line is not None else None
                except (TypeError, ValueError):
                    continue
                qid = stable_id("propline", event_id, bookmaker, market, side, line_num, int(float(price)), updated, observed_at)
                db.execute("""INSERT OR IGNORE INTO game_market_quotes
                  (quote_id, source_id, source_event_id, game_id, bookmaker_key, bookmaker_name,
                   market_type, period, selection, selection_name_raw, line, american_odds,
                   decimal_odds, bet_limit, currency, is_main_line, is_alternate_line,
                   source_updated_at, observed_at, information_available_at, availability_basis,
                   settlement_rules, source_outcome_id, source_artifact_id, raw_json)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (qid, "propline", event_id, game_id, bookmaker, bookmaker_name, market,
                   "full_game", side, raw_name, line_num, int(float(price)), dec, None, None,
                   1, 0, updated, observed_at, observed_at, "publisher_snapshot_observed_at",
                   None, None, artifact_id, json.dumps(book, sort_keys=True, separators=(",", ":"))))
                quality["quotes_inserted"] += 1
    return game_rows, quality


def get_frames(stats, season):
    return (stats.get("teamProfilesBySeason") or {}).get(str(season), {})


def current_profiles(stats, season=2027):
    frames = get_frames(stats, season)
    out = {}
    for abbr, team_frames in frames.items():
        out[str(abbr)] = {key: (value or {}).get("values") or {} for key, value in team_frames.items()}
        out[str(abbr)]["_games"] = {key: int((value or {}).get("games") or 0) for key, value in team_frames.items()}
    return out


def book_side_quotes(game):
    rows = []
    for book in game["books"]:
        key = str(book.get("key") or "unknown").lower()
        for market, side, line_key, odds_key, team_name in (
            ("spread", "away", "awaySpread", "awaySpreadOdds", game["away"]),
            ("spread", "home", "homeSpread", "homeSpreadOdds", game["home"]),
            ("total", "over", "over", "overOdds", "Over"),
            ("total", "under", "under", "underOdds", "Under"),
        ):
            raw_line, raw_odds = book.get(line_key), book.get(odds_key)
            dec = american_to_decimal(raw_odds)
            if raw_line is None or dec is None:
                continue
            try:
                line = float(raw_line)
                american = int(float(raw_odds))
            except (TypeError, ValueError):
                continue
            updated_raw = book.get("last_update") or game.get("feed_generated_at")
            rows.append({"book": key, "market": market, "side": side, "line": line, "american": american,
                         "decimal": dec, "updated_at": parse_ts(updated_raw), "updated_at_raw": updated_raw,
                         "observed_at": game.get("observed_at"), "team_name": team_name})
    return rows


def group_candidates(game):
    grouped = defaultdict(list)
    for quote in book_side_quotes(game):
        grouped[(quote["market"], quote["side"], quote["line"])].append(quote)
    result = []
    for (market, side, line), quotes in grouped.items():
        quotes.sort(key=lambda row: (row["decimal"], row["updated_at"] or dt.datetime.min.replace(tzinfo=dt.timezone.utc)), reverse=True)
        result.append({"market": market, "side": side, "line": line, "quotes": quotes, "best": quotes[0]})
    return result


def pin_probability(candidate, game):
    quotes = book_side_quotes(game)
    line = candidate["line"]
    market, side = candidate["market"], candidate["side"]
    pin = [q for q in quotes if q["book"] == "pinnacle" and q["market"] == market]
    if market == "spread":
        pin_own = next((q for q in pin if q["side"] == side and abs(q["line"] - line) < 1e-8), None)
        opposite_side = "home" if side == "away" else "away"
        pin_other = next((q for q in pin if q["side"] == opposite_side and abs(q["line"] + line) < 1e-8), None)
    else:
        pin_own = next((q for q in pin if q["side"] == side and abs(q["line"] - line) < 1e-8), None)
        opposite_side = "under" if side == "over" else "over"
        pin_other = next((q for q in pin if q["side"] == opposite_side and abs(q["line"] - line) < 1e-8), None)
    if not pin_own or not pin_other:
        return None, None, "no exact two-sided Pinnacle market at this line"
    p1, p2 = implied_probability(pin_own["american"]), implied_probability(pin_other["american"])
    if not p1 or not p2:
        return None, None, "invalid Pinnacle price pair"
    return p1 / (p1 + p2), pin_own, None


def matchup_features(game, profiles, teams_by_id):
    away_abbr = teams_by_id.get(game["away_id"].split(":", 1)[1], {}).get("abbr")
    home_abbr = teams_by_id.get(game["home_id"].split(":", 1)[1], {}).get("abbr")
    away = profiles.get(str(away_abbr), {})
    home = profiles.get(str(home_abbr), {})
    av, hv = away.get("all", {}), home.get("all", {})
    al5, hl5 = away.get("l5", {}), home.get("l5", {})
    if not av or not hv:
        return {"away_abbr": away_abbr, "home_abbr": home_abbr, "away": av, "home": hv,
                "projected_margin": None, "projected_total": None, "signals": [],
                "away_games": 0, "home_games": 0}
    pace_a, pace_h = av.get("pace"), hv.get("pace")
    off_a, def_a = av.get("offensiveRating"), av.get("defensiveRating")
    off_h, def_h = hv.get("offensiveRating"), hv.get("defensiveRating")
    proj_margin = proj_total = None
    if None not in (pace_a, pace_h, off_a, def_a, off_h, def_h):
        poss = (float(pace_a) + float(pace_h)) / 2
        # Raw efficiency vs an explicit 100-point neutral reference. It is not
        # schedule-adjusted and has no calibrated error distribution.
        # Defensive rating is points allowed per 100 possessions; a higher
        # opponent defensive rating means a weaker defense and raises scoring.
        away_eff = float(off_a) + float(def_h) - 100
        home_eff = float(off_h) + float(def_a) - 100
        away_pts, home_pts = poss * away_eff / 100, poss * home_eff / 100
        proj_margin, proj_total = home_pts - away_pts, home_pts + away_pts
    signals = []
    categories = [
        ("offensive rebounding", "offensiveReboundPct", "defensiveReboundPct", "share", "higher"),
        ("shot efficiency", "effectiveFgPct", "opponentEffectiveFgPct", "share", "higher"),
        ("three-point matchup", "threePointPct", "opponentThreePointPct", "share", "higher"),
        ("turnover pressure", "turnoverPct", "opponentTurnoverPct", "share", "lower"),
        ("free-throw pressure", "freeThrowAttemptRate", "opponentFreeThrowRate", "share", "higher"),
    ]
    for label, offense, defense, _unit, direction in categories:
        for side, own, opposing in (("away", av, hv), ("home", hv, av)):
            a, b = own.get(offense), opposing.get(defense)
            if a is None or b is None:
                continue
            val = float(a) - float(b)
            if direction == "lower":
                val = -val
            signals.append({"team_side": side, "category": label, "own_stat": offense,
                            "own_value": a, "opponent_stat": defense, "opponent_value": b,
                            "directional_difference": round(val, 4)})
    recent = {
        "away_offense_recent_vs_season": round(float(al5.get("offensiveRating")) - float(av.get("offensiveRating")), 2)
        if al5.get("offensiveRating") is not None and av.get("offensiveRating") is not None else None,
        "home_offense_recent_vs_season": round(float(hl5.get("offensiveRating")) - float(hv.get("offensiveRating")), 2)
        if hl5.get("offensiveRating") is not None and hv.get("offensiveRating") is not None else None,
    }
    return {"away_abbr": away_abbr, "home_abbr": home_abbr, "away": av, "home": hv,
            "projected_margin": proj_margin, "projected_total": proj_total, "possessions": (pace_a + pace_h) / 2,
            "signals": signals, "recent_form": recent,
            "away_games": away.get("_games", {}).get("all", 0),
            "home_games": home.get("_games", {}).get("all", 0)}


def comparative_projection(features):
    """Simple points-for/points-allowed cross-check, intentionally uncalibrated."""
    away, home = features.get("away", {}), features.get("home", {})
    a_ppg, h_allowed = away.get("pointsPerGame"), home.get("pointsAllowedPerGame")
    h_ppg, a_allowed = home.get("pointsPerGame"), away.get("pointsAllowedPerGame")
    if None in (a_ppg, h_allowed, h_ppg, a_allowed):
        return None, None, None, None
    away_points = (float(a_ppg) + float(h_allowed)) / 2
    home_points = (float(h_ppg) + float(a_allowed)) / 2
    return home_points - away_points, home_points + away_points, away_points, home_points


def heuristic_edge(strategy, candidate, features, game):
    if strategy == "quantitative":
        margin, total = features.get("projected_margin"), features.get("projected_total")
        projection = {"projected_home_margin": margin, "projected_total": total,
                      "away_team_games": features.get("away_games"), "home_team_games": features.get("home_games")}
    else:
        margin, total, away_points, home_points = comparative_projection(features)
        projection = {"projected_home_margin": margin, "projected_total": total,
                      "projected_away_points": away_points, "projected_home_points": home_points,
                      "away_team_games": features.get("away_games"), "home_team_games": features.get("home_games")}
    if candidate["market"] == "spread" and margin is not None:
        projected_selection_margin = margin if candidate["side"] == "home" else -margin
        edge = projected_selection_margin + candidate["line"]
        threshold = STRATEGY_RULES[strategy]["min_spread_edge_points"]
    elif candidate["market"] == "total" and total is not None:
        edge = total - candidate["line"] if candidate["side"] == "over" else candidate["line"] - total
        threshold = STRATEGY_RULES[strategy]["min_total_edge_points"]
    else:
        edge, threshold = None, None
    # A gap between a raw point projection and a line is not a statistical edge.
    projection["candidate_line_gap_points"] = round(edge, 2) if edge is not None else None
    projection["required_edge_points"] = threshold
    return edge, threshold, projection


def assess_heuristic_candidate(strategy, candidate, features, game, all_candidates, decision_at):
    edge, threshold, projection = heuristic_edge(strategy, candidate, features, game)
    best = candidate["best"]
    now = parse_ts(decision_at)
    age = (now - best["updated_at"]).total_seconds() / 60 if now and best["updated_at"] else None
    distinct_non_pin = {q["book"] for q in candidate["quotes"] if q["book"] != "pinnacle"}
    opposite = "home" if candidate["side"] == "away" else "away" if candidate["side"] == "home" else "under" if candidate["side"] == "over" else "over"
    opposite_line = -candidate["line"] if candidate["market"] == "spread" else candidate["line"]
    has_opposite = any(c["market"] == candidate["market"] and c["side"] == opposite and
                       abs(c["line"] - opposite_line) < 1e-8 for c in all_candidates)
    min_games = STRATEGY_RULES[strategy]["min_team_games"]
    sample_ok = min(features.get("away_games", 0), features.get("home_games", 0)) >= min_games
    fresh = age is not None and 0 <= age <= STRATEGY_RULES[strategy]["max_quote_age_minutes"]
    price_ok = best["american"] >= STRATEGY_RULES[strategy]["max_price_vig"]
    breadth_ok = len(distinct_non_pin) >= STRATEGY_RULES[strategy]["min_non_pinnacle_books"]
    target_ok = best["book"] != "pinnacle"
    gates = {"sample_size": sample_ok, "quote_freshness": fresh, "price_at_least_-115": price_ok,
             "two_non_pinnacle_books_at_exact_line": breadth_ok, "two_sided_exact_market": has_opposite,
             "target_not_pinnacle": target_ok, "point_edge_threshold": edge is not None and threshold is not None and edge >= threshold,
             "game_still_pregame": parse_ts(game["start"]) > now if now else False}
    return {"edge": edge, "threshold": threshold, "projection": projection, "gates": gates,
            "qualifies": all(gates.values()), "non_pinnacle_book_count": len(distinct_non_pin),
            "quote_age_minutes": round(age, 1) if age is not None else None}


def select_heuristic_winners(games, candidates, features, decision_at):
    assessments, winners = {}, {}
    for game in games:
        rows = candidates[game["game_id"]]
        for strategy in ("quantitative", "comparative"):
            for candidate in rows:
                assessment = assess_heuristic_candidate(strategy, candidate, features[game["game_id"]],
                                                       game, rows, decision_at)
                key = (game["game_id"], candidate["market"], candidate["side"], candidate["line"])
                assessments[(strategy,) + key] = assessment
                if not assessment["qualifies"]:
                    continue
                market_key = (strategy, game["game_id"], candidate["market"])
                current = winners.get(market_key)
                rank = (assessment["edge"], candidate["best"]["decimal"])
                if current is None or rank > current[0]:
                    winners[market_key] = (rank, key)
    return assessments, {key: value[1] for key, value in winners.items()}


def best_market_evaluation(candidate, game, decision_at, edge_threshold=0.03, max_quote_age_minutes=60):
    best = candidate["best"]
    fair_p, pin_quote, pin_error = pin_probability(candidate, game)
    break_even = 1 / best["decimal"]
    ev = fair_p * (best["decimal"] - 1) - (1 - fair_p) if fair_p is not None else None
    now = parse_ts(decision_at)
    updated = best["updated_at"] or parse_ts(game.get("feed_generated_at"))
    pin_updated = pin_quote["updated_at"] if pin_quote else None
    fresh = bool(updated and now and 0 <= (now - updated).total_seconds() <= max_quote_age_minutes * 60)
    pin_fresh = bool(pin_updated and now and 0 <= (now - pin_updated).total_seconds() <= max_quote_age_minutes * 60)
    breadth = sum(1 for q in candidate["quotes"] if q["book"] != "pinnacle")
    missing = []
    if pin_error:
        missing.append(pin_error)
    if not fresh:
        missing.append("best offered quote older than freshness limit or missing source timestamp")
    if not pin_fresh:
        missing.append("Pinnacle comparator older than freshness limit or missing source timestamp")
    if breadth < 2:
        missing.append("fewer than two non-Pinnacle books quote this exact threshold")
    if best["book"] == "pinnacle":
        missing.append("Pinnacle quote itself cannot be the target shop versus its own no-vig price")
    bet = bool(ev is not None and ev >= edge_threshold and fresh and pin_fresh and breadth >= 2 and best["book"] != "pinnacle")
    return {"probability": fair_p, "break_even": break_even, "ev": ev, "bet": bet,
            "pin_quote": pin_quote, "fresh": fresh, "pin_fresh": pin_fresh,
            "breadth": breadth, "missing": missing, "best": best}


def quality(db, run_id, source_id, name, status, observed=None, expected=None, details=None, at=None, artifact=None):
    db.execute("""INSERT OR IGNORE INTO data_quality_checks
      (quality_check_id,run_id,source_id,check_name,status,observed_value,expected_value,details,checked_at,source_artifact_id)
      VALUES (?,?,?,?,?,?,?,?,?,?)""",
      (stable_id(run_id, source_id, name), run_id, source_id, name, status, None if observed is None else str(observed),
       None if expected is None else str(expected), details, at, artifact))


def capture(args):
    decision_at = parse_ts(args.decision_at) or dt.datetime.now(dt.timezone.utc)
    decision_at = iso(decision_at)
    day = parse_ts(decision_at).astimezone(TZ).date().isoformat()
    odds_path, stats_path = Path(args.odds_file), Path(args.stats_file)
    odds, odds_raw = read_json(odds_path)
    stats, stats_raw = read_json(stats_path)
    stats_generated = stats.get("generatedAt") or stats.get("generated_at")
    odds_generated = odds.get("generated_at") or odds.get("updated_at")
    odds_collected = args.odds_observed_at or odds_generated or decision_at
    stats_collected = args.stats_observed_at or stats_generated or decision_at
    aliases_path = Path(args.aliases_file)
    teams_by_id, aliases = make_team_alias_index(stats, aliases_path)
    source_meta = {}
    db_path = Path(args.database)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    run_id = f"day1-ncaab-{day}-{parse_ts(decision_at).strftime('%H%M%S')}Z"
    experiment_id = f"ncaab-day1-{day}"
    try:
        odds_artifact, odds_sha = add_artifact(db, source_id="rtm_proline_game_odds_json", publisher="RTM PRO PropLine publisher",
             uri=args.odds_uri or "RTMPRO-Actions/propline-game-odds-data/NCAAB Dashboard/latest.json",
             collected_at=odds_collected, source_published_at=odds_generated, source_updated_at=odds_generated,
             license_code="propline_customer_private_research", raw=odds_raw, media_type="application/json",
             metadata={"local_path": str(odds_path), "season": 2027, "publisher_schema": odds.get("schema_version"),
                       "sport": odds.get("sport"), "generated_at": odds_generated, "markets": odds.get("markets"),
                       "http_etag": args.odds_etag, "http_last_modified": args.odds_last_modified})
        stats_artifact, stats_sha = add_artifact(db, source_id="rtm_ncaab_prop_center_json", publisher="RTM PRO NCAAB Team Stats publisher",
             uri=args.stats_uri or "RTMPRO-Actions/ncaab-prop-center-data/ncaab-prop-center/v1/latest.json",
             collected_at=stats_collected, source_published_at=stats_generated, source_updated_at=stats_generated,
             license_code="sportsdataverse_cc_by_4_0_upstream_espn_rights_review", raw=stats_raw, media_type="application/json",
             metadata={"local_path": str(stats_path), "current_season": stats.get("currentSeason"),
                       "previous_season_present_but_not_normalized": stats.get("previousSeason"), "source": stats.get("source"),
                       "generated_at": stats_generated, "http_etag": args.stats_etag,
                       "http_last_modified": args.stats_last_modified})
        source_meta = {"odds_artifact": odds_artifact, "stats_artifact": stats_artifact,
                       "odds_sha256": odds_sha, "stats_sha256": stats_sha,
                       "odds_generated_at": odds_generated, "stats_generated_at": stats_generated,
                       "odds_collected_at": odds_collected, "stats_collected_at": stats_collected}

        season = int(stats.get("currentSeason") or 2027)
        profiles = current_profiles(stats, season)
        for abbr, team in (stats.get("teamDirectory") or {}).items():
            provider_id = str((team or {}).get("id") or "")
            if not provider_id:
                continue
            tid = f"espn:{provider_id}"
            info = teams_by_id.get(provider_id) or {"provider_id": provider_id, "abbr": abbr, "name": team.get("name") or team.get("location")}
            insert_team(db, tid, info, stats_collected, stats_artifact)
            alias_list = [abbr, team.get("name"), team.get("location")]
            for raw_alias in alias_list:
                if not raw_alias:
                    continue
                aid = stable_id(tid, raw_alias, "rtm-current-team-directory")
                db.execute("""INSERT OR IGNORE INTO team_aliases
                  (alias_id,team_id,source_id,raw_alias,normalized_alias,mapping_method,mapping_version,source_artifact_id)
                  VALUES (?,?,?,?,?,?,?,?)""",
                  (aid, tid, "rtm_ncaab_prop_center_json", raw_alias, norm_name(raw_alias), "publisher teamDirectory ESPN id", "1", stats_artifact))
            for frame, values in profiles.get(str(abbr), {}).items():
                if frame.startswith("_") or not isinstance(values, dict):
                    continue
                snap_id = stable_id(stats_artifact, tid, season, frame)
                games_n = profiles.get(str(abbr), {}).get("_games", {}).get(frame, 0)
                db.execute("""INSERT OR IGNORE INTO team_stat_snapshots
                  (snapshot_id,source_id,team_id,season,frame,games_in_sample,values_json,captured_at,
                   information_available_at,availability_basis,calculation_version,source_artifact_id)
                  VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (snap_id, "rtm_ncaab_prop_center_json", tid, season, frame, games_n,
                   json.dumps(values, sort_keys=True, separators=(",", ":")), stats_collected,
                   stats_collected, "publisher snapshot first observed by Day 1 capture", "rtm-publish-ncaab-prop-center-v1", stats_artifact))
        player_profiles = stats.get("playerProfiles") or {}
        for player_id, player in player_profiles.items():
            current = (player.get("seasons") or {}).get(str(season))
            if not current:
                continue
            team_name = player.get("team")
            team_id = resolve_team(team_name or "", aliases, teams_by_id)
            profile = dict(current)
            for key in ("playerName", "position", "team", "espnPlayerId"):
                if player.get(key) is not None:
                    profile[key] = player.get(key)
            snap_id = stable_id(stats_artifact, player_id, season)
            db.execute("""INSERT OR IGNORE INTO player_stat_snapshots
              (snapshot_id,source_id,player_id,team_id,season,values_json,captured_at,information_available_at,
               availability_basis,calculation_version,source_artifact_id)
              VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
              (snap_id, "rtm_ncaab_prop_center_json", str(player.get("espnPlayerId") or player_id), team_id, season,
               json.dumps(profile, sort_keys=True, separators=(",", ":")), stats_collected,
               stats_collected, "publisher snapshot first observed by Day 1 capture", "rtm-publish-ncaab-prop-center-v1", stats_artifact))

        games, odds_quality = read_current_quotes(db, odds, odds_collected, odds_artifact, aliases, teams_by_id, day, decision_at)
        quality(db, run_id, "rtm_proline_game_odds_json", "feed_schema", "pass" if odds.get("schema_version") == 1 else "fail",
                observed=odds.get("schema_version"), expected="1", at=decision_at, artifact=odds_artifact)
        q_age = None
        if parse_ts(odds_generated):
            q_age = round((parse_ts(decision_at) - parse_ts(odds_generated)).total_seconds() / 60, 1)
        quality(db, run_id, "rtm_proline_game_odds_json", "feed_age_minutes", "pass" if q_age is not None and q_age <= 45 else "warn",
                observed=q_age, expected="<=45", details="Age from publisher generated_at to decision timestamp; individual book timestamps are retained separately.", at=decision_at, artifact=odds_artifact)
        quality(db, run_id, "rtm_ncaab_prop_center_json", "current_season_team_count", "pass" if len(profiles) >= 300 else "warn",
                observed=len(profiles), expected=">=300", at=decision_at, artifact=stats_artifact)
        quality(db, run_id, "rtm_proline_game_odds_json", "eligible_d1_games", "pass" if games else "fail",
                observed=len(games), expected="nonzero", details=json.dumps(odds_quality, sort_keys=True), at=decision_at, artifact=odds_artifact)
        quality(db, run_id, "rtm_proline_game_odds_json", "unresolved_team_names", "pass" if not odds_quality["unresolved_team_names"] else "warn",
                observed=len(odds_quality["unresolved_team_names"]), expected="0",
                details=json.dumps(sorted(set(odds_quality["unresolved_team_names"])), ensure_ascii=False), at=decision_at, artifact=odds_artifact)

        features = {g["game_id"]: matchup_features(g, profiles, teams_by_id) for g in games}
        candidates = {g["game_id"]: group_candidates(g) for g in games}
        heuristic_assessments, heuristic_winners = select_heuristic_winners(games, candidates, features, decision_at)
        run_ids = {}
        for strategy in ("quantitative", "comparative", "market"):
            run_uuid = f"{run_id}:{strategy}"
            run_ids[strategy] = run_uuid
            db.execute("""INSERT OR IGNORE INTO strategy_runs
              (strategy_run_id,experiment_id,strategy_id,methodology_version,started_at,completed_at,input_cutoff_at,
               status,source_artifact_ids_json,method_json) VALUES (?,?,?,?,?,?,?,?,?,?)""",
              (run_uuid, experiment_id, strategy, METHODS[strategy], decision_at, decision_at, decision_at,
               "completed", json.dumps([odds_artifact, stats_artifact]), json.dumps({"selection_scope":"pregame full-game spread and total only",
                 "no_player_props":True,"no_live_markets":True,"no_historical_backtest":True,"flat_stake_units":1,
                 "strategy":STRATEGY_RULES[strategy],
                 "allow_uncalibrated_research_bets":bool(args.allow_uncalibrated_research_bets)}, sort_keys=True)))
            for game in games:
                feat = features[game["game_id"]]
                for candidate in candidates[game["game_id"]]:
                    best = candidate["best"]
                    decision = "NO_BET"
                    heuristic_candidate = False
                    market_candidate = False
                    probability = break_even = ev = None
                    proj_margin, proj_total = (feat.get("projected_margin"), feat.get("projected_total")) if strategy == "quantitative" else (None, None)
                    support, opposing, hypotheses, assumptions, missing = [], [], [], [], []
                    if strategy in ("quantitative", "comparative"):
                        heuristic_key = (game["game_id"], candidate["market"], candidate["side"], candidate["line"])
                        assessment = heuristic_assessments[(strategy,) + heuristic_key]
                        selected_key = heuristic_winners.get((strategy, game["game_id"], candidate["market"]))
                        heuristic_candidate = assessment["qualifies"] and selected_key == heuristic_key
                        if strategy == "comparative":
                            # Store the projection that actually generated this strategy's edge.
                            # Previously these columns accidentally repeated the Quantitative projection.
                            proj_margin = assessment["projection"].get("projected_home_margin")
                            proj_total = assessment["projection"].get("projected_total")
                        if heuristic_candidate and (STRATEGY_RULES[strategy]["probability_calibrated"] or args.allow_uncalibrated_research_bets):
                            decision = "BET"
                        support.append({"type":"versioned_point_edge_rule", "rule_id":STRATEGY_RULES[strategy]["rule_id"],
                                        **assessment["projection"], "non_pinnacle_book_count":assessment["non_pinnacle_book_count"],
                                        "quote_age_minutes":assessment["quote_age_minutes"],
                                        "screen_candidate":heuristic_candidate,
                                        "activated_for_simulation":decision == "BET"})
                        failed_gates = [name for name, passed in assessment["gates"].items() if not passed]
                        if assessment["qualifies"] and selected_key != heuristic_key:
                            failed_gates.append("another qualifying line in this game/market had the higher point edge")
                        if failed_gates:
                            opposing.append({"type":"rule_gates_not_met", "failed_gates":failed_gates})
                        if heuristic_candidate and decision == "NO_BET":
                            opposing.append({"type":"activation_gate", "failed_gates":["model probability not calibrated"],
                                             "detail":"The point-edge rule remains a shadow candidate until its probability and expected value are validated."})
                        opposing.append({"type":"model_limit", "detail":"This point-edge trigger is a hand-set, uncalibrated heuristic. It has no probability mapping or demonstrated profitability."})
                        if strategy == "quantitative":
                            assumptions.extend(["Uses current-season RTM PRO offensive/defensive ratings and mean pace with 100 points per 100 possessions as neutral reference.",
                                                "No venue, neutral-court, opponent-strength or injury adjustment is available in this snapshot."])
                            missing.extend(["schedule-adjusted ratings", "venue or neutral-site adjustment", "injury/availability context", "historical calibration data"])
                        else:
                            assumptions.extend(["Expected points average each team's current-season points per game with the opponent's points allowed per game.",
                                                "This simple boxscore comparison does not adjust for pace or opponent strength."])
                            missing.extend(["pace adjustment", "opponent-strength adjustment", "injury/availability context", "historical calibration data"])
                        hypotheses.append(f"{STRATEGY_RULES[strategy]['rule_id']} is a first-pass point-edge hypothesis; thresholds are not fitted to historical outcomes.")
                        if best["decimal"]:
                            break_even = 1 / best["decimal"]
                    else:
                        market_eval = best_market_evaluation(candidate, game, decision_at, args.min_market_edge, args.max_quote_age_minutes)
                        probability, break_even, ev = market_eval["probability"], market_eval["break_even"], market_eval["ev"]
                        market_candidate = market_eval["bet"]
                        if market_candidate:
                            if STRATEGY_RULES[strategy]["probability_calibrated"] or args.allow_uncalibrated_research_bets:
                                decision = "BET"
                            support.append({"type":"pinnacle_no_vig_comparison","probability_proxy":round(probability,5),"expected_roi_proxy":round(ev,5),
                                            "target_book":best["book"],"pinnacle_price":market_eval["pin_quote"]["american"],
                                            "screen_candidate":True,"activated_for_simulation":decision == "BET"})
                            if decision == "NO_BET":
                                opposing.append({"type":"activation_gate","failed_gates":["market probability proxy not independently calibrated"],
                                                 "detail":"The price-shopping screen remains a shadow candidate until its probability and expected value are validated."})
                        else:
                            opposing.append({"type":"market_screen","expected_roi_proxy":round(ev,5) if ev is not None else None,
                                             "failed_gates":market_eval["missing"]})
                        missing.extend(["book-specific bet limits", "market-depth/liquidity", "independent sharp consensus", "line settlement/provider rule differences"])
                        hypotheses.append("A no-vig Pinnacle market probability can serve as a screening proxy for exact-threshold price shopping; this hypothesis is not yet prospectively validated.")
                    team_selection = game["away"] if candidate["side"] == "away" else game["home"] if candidate["side"] == "home" else candidate["side"].title()
                    eval_id = stable_id(run_uuid, game["game_id"], candidate["market"], team_selection, candidate["line"], decision_at)
                    if strategy in ("quantitative", "comparative"):
                        concise = (f"BET: {STRATEGY_RULES[strategy]['rule_id']} cleared its point-edge and market-quality gates; heuristic unvalidated."
                                   if decision == "BET" else
                                   f"NO BET: {STRATEGY_RULES[strategy]['rule_id']} passed as a shadow candidate, but the probability is not calibrated."
                                   if heuristic_candidate else
                                   f"NO BET: {STRATEGY_RULES[strategy]['rule_id']} did not clear all recorded gates or was not the top line in its game/market.")
                    else:
                        concise = ("NO BET: exact-line market screen did not clear freshness, breadth, matched-Pinnacle and edge gates."
                                   if decision == "NO_BET" else "BET: exact-line market screen cleared the recorded threshold; proxy unvalidated.")
                        if market_candidate and decision == "NO_BET":
                            concise = "NO BET: the exact-line price screen passed as a shadow candidate, but its probability proxy is not calibrated."
                    db.execute("""INSERT OR IGNORE INTO evaluated_markets
                      (evaluation_id,strategy_run_id,experiment_id,strategy_id,methodology_version,game_id,scheduled_start_at,
                       decision_at,market_type,selection,line,offered_american_odds,offered_decimal_odds,bookmaker_key,quote_id,
                       decision,stake_units,projected_margin,projected_total,estimated_probability,break_even_probability,estimated_ev_units,
                       confidence_label,supporting_evidence_json,opposing_evidence_json,hypotheses_json,assumptions_json,
                       missing_information_json,invalidation_conditions_json,source_artifact_ids_json,concise_rationale)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (eval_id, run_uuid, experiment_id, strategy, METHODS[strategy], game["game_id"], game["start"], decision_at,
                       candidate["market"], str(team_selection), candidate["line"], best["american"], best["decimal"], best["book"],
                       stable_id("propline", game["event_id"], best["book"], candidate["market"], candidate["side"], candidate["line"], best["american"], best.get("updated_at_raw"), game.get("observed_at")),
                       decision, 1.0 if decision == "BET" else 0.0, proj_margin, proj_total, probability, break_even, ev,
                       "unvalidated_market_proxy" if strategy == "market" and probability is not None else
                       "unvalidated_point_edge" if strategy in ("quantitative", "comparative") else "descriptive_only",
                       json.dumps(support, sort_keys=True), json.dumps(opposing, sort_keys=True), json.dumps(hypotheses),
                       json.dumps(assumptions), json.dumps(sorted(set(missing))),
                       json.dumps(["A material injury report appears after the recorded decision.", "Best target quote or Pinnacle comparator becomes stale before confirmation."]),
                       json.dumps([odds_artifact, stats_artifact]), concise))
                    if decision == "BET":
                        db.execute("""INSERT OR IGNORE INTO simulated_bets
                          (simulated_bet_id,evaluation_id,created_at,stake_units_risked,status) VALUES (?,?,?,?,?)""",
                          (stable_id("bet", eval_id), eval_id, decision_at, 1.0, "open"))

        # Cross-strategy comparison happens only after all independent rows exist.
        all_eval = db.execute("""SELECT evaluation_id,strategy_id,game_id,market_type,selection,line,decision
                                 FROM evaluated_markets WHERE experiment_id=? AND decision_at=?""", (experiment_id, decision_at)).fetchall()
        by_key = defaultdict(dict)
        for row in all_eval:
            by_key[(row["game_id"], row["market_type"], row["selection"], float(row["line"]))][row["strategy_id"]] = row
        portfolios = (("quantitative+comparative", ("quantitative", "comparative")),
                      ("quantitative+market", ("quantitative", "market")),
                      ("comparative+market", ("comparative", "market")),
                      ("unanimous", ("quantitative", "comparative", "market")))
        for (game_id, market_type, selection, line), rows in by_key.items():
            for portfolio_id, required in portfolios:
                if not all(strategy in rows for strategy in required):
                    continue
                bets = [rows[s] for s in required if rows[s]["decision"] == "BET"]
                status = "agree" if len(bets) == len(required) else "disagree" if bets else "no_bet"
                aid = stable_id(experiment_id, portfolio_id, game_id, market_type, selection, line, decision_at)
                db.execute("""INSERT OR IGNORE INTO strategy_agreements
                  (agreement_id,experiment_id,portfolio_id,game_id,market_type,selection,line,decision_at,evaluation_ids_json,agreement_status)
                  VALUES (?,?,?,?,?,?,?,?,?,?)""",
                  (aid, experiment_id, portfolio_id, game_id, market_type, selection, line, decision_at,
                   json.dumps([rows[s]["evaluation_id"] for s in required]), status))
        # Preserve the earlier quantitative v2.0 records but append explicit
        # void notices: its opponent-defensive-rating sign was reversed.
        invalidated = db.execute("""SELECT b.simulated_bet_id,e.evaluation_id,e.game_id,e.market_type,e.selection,e.line
          FROM simulated_bets b JOIN evaluated_markets e USING(evaluation_id)
          WHERE e.experiment_id=? AND e.strategy_id='quantitative' AND e.methodology_version='2.0' AND e.decision='BET'""",
          (experiment_id,)).fetchall()
        for old in invalidated:
            correction_id = stable_id("void", old["simulated_bet_id"], "quantitative_v2_defensive_rating_sign_error")
            replacement = db.execute("""SELECT evaluation_id FROM evaluated_markets
              WHERE experiment_id=? AND strategy_id='quantitative' AND methodology_version=? AND decision_at=?
                AND game_id=? AND market_type=? AND selection=? AND line=? LIMIT 1""",
              (experiment_id, METHODS["quantitative"], decision_at, old["game_id"], old["market_type"], old["selection"], old["line"])).fetchone()
            db.execute("""INSERT OR IGNORE INTO simulated_bet_corrections
              (correction_id,simulated_bet_id,corrected_at,action,reason_code,reason,superseding_evaluation_id)
              VALUES (?,?,?,?,?,?,?)""",
              (correction_id, old["simulated_bet_id"], decision_at, "void", "quantitative_v2_defensive_rating_sign_error",
               "Quantitative v2.0 subtracted opponent defensive rating; high points-allowed should increase expected scoring. Do not grade this simulated selection as an active wager.",
               replacement[0] if replacement else None))
        repeated = db.execute("""SELECT b.simulated_bet_id,new.evaluation_id
          FROM simulated_bets b JOIN evaluated_markets old ON old.evaluation_id=b.evaluation_id
          JOIN evaluated_markets new ON new.experiment_id=old.experiment_id AND new.strategy_id=old.strategy_id
            AND new.methodology_version=old.methodology_version AND new.game_id=old.game_id
            AND new.market_type=old.market_type AND new.selection=old.selection AND new.line=old.line
            AND new.quote_id=old.quote_id AND new.decision_at=? AND new.decision='BET'
          WHERE old.experiment_id=? AND old.decision='BET' AND old.decision_at<?
            AND NOT EXISTS (SELECT 1 FROM simulated_bet_corrections c WHERE c.simulated_bet_id=b.simulated_bet_id)""",
          (decision_at, experiment_id, decision_at)).fetchall()
        for old in repeated:
            correction_id = stable_id("superseded", old["simulated_bet_id"], "same_quote_re_evaluation")
            db.execute("""INSERT OR IGNORE INTO simulated_bet_corrections
              (correction_id,simulated_bet_id,corrected_at,action,reason_code,reason,superseding_evaluation_id)
              VALUES (?,?,?,?,?,?,?)""",
              (correction_id, old["simulated_bet_id"], decision_at, "superseded", "same_quote_re_evaluation",
               "A later decision run repeated the same strategy, selection, line, and quote; count only the latest identical-quote simulated wager.", old["evaluation_id"]))
        db.commit()
        summary = summarize(db, experiment_id, decision_at, run_id, day, games, odds_quality, source_meta, q_age)
        summary["allow_uncalibrated_research_bets"] = bool(args.allow_uncalibrated_research_bets)
        if args.report:
            Path(args.report).parent.mkdir(parents=True, exist_ok=True)
            Path(args.report).write_text(render_report(summary), encoding="utf-8")
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        db.close()


def summarize(db, experiment_id, decision_at, run_id, day, games, odds_quality, source_meta, q_age):
    counts = db.execute("""SELECT strategy_id,COUNT(*),SUM(decision='BET'),SUM(decision='NO_BET')
      FROM evaluated_markets WHERE experiment_id=? AND decision_at=? GROUP BY strategy_id ORDER BY strategy_id""",
      (experiment_id, decision_at)).fetchall()
    selections = db.execute("""SELECT e.strategy_id,g.away_name_raw,g.home_name_raw,e.market_type,e.selection,e.line,
      e.offered_american_odds,e.bookmaker_key,e.estimated_probability,e.estimated_ev_units,e.concise_rationale,
      e.supporting_evidence_json,e.confidence_label
      FROM evaluated_markets e JOIN games g USING(game_id)
      WHERE e.experiment_id=? AND e.decision_at=? AND e.decision='BET' ORDER BY e.strategy_id,g.scheduled_start_at""",
      (experiment_id, decision_at)).fetchall()
    bet_rows = [dict(row) for row in selections]
    nearest = db.execute("""SELECT e.strategy_id,g.away_name_raw,g.home_name_raw,e.market_type,e.selection,e.line,
      e.offered_american_odds,e.bookmaker_key,e.projected_margin,e.projected_total,e.estimated_ev_units,e.opposing_evidence_json
      FROM evaluated_markets e JOIN games g USING(game_id)
      WHERE e.experiment_id=? AND e.decision_at=? ORDER BY
        CASE WHEN e.estimated_ev_units IS NULL THEN 1 ELSE 0 END, ABS(COALESCE(e.estimated_ev_units,0)) DESC,
        ABS(COALESCE(e.projected_margin,0)) DESC LIMIT 12""", (experiment_id, decision_at)).fetchall()
    agreements = db.execute("""SELECT portfolio_id,agreement_status,COUNT(*) n FROM strategy_agreements
      WHERE experiment_id=? AND decision_at=? GROUP BY portfolio_id,agreement_status ORDER BY portfolio_id,agreement_status""",
      (experiment_id, decision_at)).fetchall()
    quality_rows = db.execute("""SELECT source_id,check_name,MAX(status) status,MAX(observed_value) observed_value,
      MAX(expected_value) expected_value,MAX(details) details FROM data_quality_checks WHERE run_id=?
      GROUP BY source_id,check_name ORDER BY source_id,check_name""", (run_id,)).fetchall()
    correction_counts = {r[0]: r[1] for r in db.execute("SELECT action,COUNT(*) FROM simulated_bet_corrections WHERE corrected_at=? GROUP BY action", (decision_at,))}
    market_counts = db.execute("""SELECT market_type,COUNT(DISTINCT game_id),COUNT(*) FROM game_market_quotes
      WHERE source_id='propline' AND observed_at=? GROUP BY market_type ORDER BY market_type""", (source_meta["odds_collected_at"],)).fetchall()
    return {"experiment_id": experiment_id, "day_ct": day, "decision_at": decision_at,
            "eligible_games": len(games), "evaluations_by_strategy":[dict(strategy=r[0],evaluated=r[1],bets=r[2] or 0,no_bets=r[3] or 0) for r in counts],
            "unique_market_quotes_by_type":[dict(market_type=r[0],games=r[1],quote_rows=r[2]) for r in market_counts],
            "bet_selections":bet_rows, "near_misses_and_rejections":[dict(r) for r in nearest],
            "agreement_summary":[dict(portfolio_id=r[0],status=r[1],count=r[2]) for r in agreements],
            "data_quality":[dict(r) for r in quality_rows], "feed_generated_at":source_meta["odds_generated_at"],
            "voided_prior_simulated_bets":correction_counts.get("void", 0),
            "superseded_prior_simulated_bets":correction_counts.get("superseded", 0),
            "odds_collected_at":source_meta["odds_collected_at"], "stats_collected_at":source_meta["stats_collected_at"],
            "feed_age_minutes":q_age, "stats_generated_at":source_meta["stats_generated_at"],
            "odds_artifact_id":source_meta["odds_artifact"],"stats_artifact_id":source_meta["stats_artifact"],
            "odds_sha256":source_meta["odds_sha256"],"stats_sha256":source_meta["stats_sha256"],
            "odds_quality":odds_quality,"all_wagers_simulated":True}


def render_report(summary):
    lines = [f"# RTM PRO NCAAB Day 1 — {summary['day_ct']}", "",
             f"Decision cutoff: `{summary['decision_at']}`. Eligible D-I games: **{summary['eligible_games']}**.",
             f"Odds JSON generated at `{summary['feed_generated_at']}` and captured locally at `{summary['odds_collected_at']}` (age at decision: {summary['feed_age_minutes']} min).",
             f"Team/player profile JSON generated at `{summary['stats_generated_at']}` and captured locally at `{summary['stats_collected_at']}`.", "",
             "## Strategy decisions", ""]
    for row in summary["evaluations_by_strategy"]:
        lines.append(f"- **{row['strategy']}**: {row['evaluated']} exact market/line opportunities; {row['bets']} BET, {row['no_bets']} NO BET.")
    lines.extend(["", "This run uses only the current RTM PRO publisher JSON snapshots. No historical games/odds were imported and no backtest was run. All BETs are simulated at 1.0 unit risk. Point-edge thresholds below are hand-set hypotheses, not fitted probabilities.", "",
      "These v2 rules were authored after the Dec 8 slate had begun; this run includes only games still scheduled after its decision cutoff. It is an exploratory first application, not a clean preregistered study.", "",
      f"- **Quantitative v{METHODS['quantitative']}**: current-season offensive/defensive rating and mean pace projection. It requires at least {STRATEGY_RULES['quantitative']['min_spread_edge_points']:.0f} points of spread edge or {STRATEGY_RULES['quantitative']['min_total_edge_points']:.0f} of total edge.",
      f"- **Comparative v{METHODS['comparative']}**: expected points average each team's current-season points per game with its opponent's points allowed per game. It requires at least {STRATEGY_RULES['comparative']['min_spread_edge_points']:.0f} points of spread edge or {STRATEGY_RULES['comparative']['min_total_edge_points']:.0f} of total edge.",
      "- Both point-edge rules require at least six games in each team sample, odds no worse than -115, a fresh quote within 60 minutes, two non-Pinnacle quotes at the exact line, a two-sided market, and the strongest qualifying line in each game/market. Neither rule outputs a probability or EV.",
      "- **Market v1.1** compares an exact-line, two-sided no-vig Pinnacle probability proxy with the best non-Pinnacle price. A shadow candidate requires at least 3% proxy EV, quote timestamps within 60 minutes, and at least two non-Pinnacle quotes at that exact threshold. The proxy is not independently calibrated.",
      "- All three strategies are shadow-only by default because none has a validated probability-to-EV mapping. An explicit `--allow-uncalibrated-research-bets` flag is available only for controlled research simulations.",
      "", "## BET selections", ""])
    if summary.get("voided_prior_simulated_bets"):
        idx = lines.index("## BET selections")
        lines[idx:idx] = [f"Correction: {summary['voided_prior_simulated_bets']} Quantitative v2.0 simulated BETs are void due to a reversed opponent-defensive-rating sign. They remain in the audit trail but are not active wagers or grading candidates.", ""]
    if summary.get("superseded_prior_simulated_bets"):
        idx = lines.index("## BET selections")
        lines[idx:idx] = [f"{summary['superseded_prior_simulated_bets']} earlier simulated BET rows were superseded because the later run repeated the exact same quote and selection; only the latest identical-quote row should be graded.", ""]
    if summary["bet_selections"]:
        for b in summary["bet_selections"]:
            p = b.get("estimated_probability")
            ev = b.get("estimated_ev_units")
            proxy = f" Pinnacle no-vig probability proxy {p:.2%}; expected-value proxy {ev:+.3f} units per unit risked." if p is not None and ev is not None else ""
            edge = ""
            try:
                support = json.loads(b.get("supporting_evidence_json") or "[]")
                point = next((x.get("candidate_line_gap_points") for x in support if x.get("candidate_line_gap_points") is not None), None)
                if point is not None:
                    edge = f" Raw projection-to-line gap {point:+.2f} points (uncalibrated)."
            except (TypeError, json.JSONDecodeError):
                pass
            lines.append(f"- **{b['strategy_id']}**: {b['selection']} {b['line']} {b['market_type']} for {b['away_name_raw']} at {b['home_name_raw']} — {b['offered_american_odds']} ({b['bookmaker_key']});{edge}{proxy} This is simulated and unvalidated; missing limits and settlement/fee details can change the comparison.")
    else:
        if summary.get("allow_uncalibrated_research_bets"):
            lines.append("No strategy emitted an active simulated BET. The screened rules remain uncalibrated; candidates, if any, are recorded as shadow evaluations.")
        else:
            lines.append("No active simulated BETs are emitted by default. Uncalibrated projection and market-price candidates remain in the evaluation ledger as shadow evidence. The explicit `--allow-uncalibrated-research-bets` option is only for controlled research simulations.")
    lines.extend(["", "## Data gaps and checks", ""])
    lines.append(f"The RTM PRO publisher returned {summary['eligible_games']} current pregame D-I games after excluding started games and unresolved/non-D-I matchups. Current odds only include publisher-selected main game lines; limits, alternate lines, current injury confirmations, venue/neutral flags, and betting splits were not available in this JSON snapshot.")
    for q in summary["data_quality"]:
        lines.append(f"- `{q['source_id']} / {q['check_name']}` — **{q['status']}** (observed `{q['observed_value']}`, expected `{q['expected_value']}`). {q['details'] or ''}")
    lines.extend(["", "## Cross-strategy agreement", ""])
    if summary["agreement_summary"]:
        for row in summary["agreement_summary"]:
            lines.append(f"- {row['portfolio_id']}: {row['status']} — {row['count']}")
    else:
        lines.append("No exact-line agreement portfolio had a BET; rejected markets remain in the ledger.")
    lines.extend(["", "## Grading status", "", "Final results, closing lines and grades are not available at this pregame decision cutoff. The database has append-only result and grading tables, but this report makes no ROI, CLV or profitability claim.", "",
      "## Storage", "", f"SQLite database contains immutable raw JSON artifacts and append-only quotes, team/player snapshots, market evaluations, simulated bets, quality results, and agreement rows. Artifact IDs: `{summary['odds_artifact_id']}`, `{summary['stats_artifact_id']}`.", ""])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    cap = sub.add_parser("capture")
    cap.add_argument("--odds-file", required=True)
    cap.add_argument("--stats-file", required=True)
    cap.add_argument("--aliases-file", default=str(DEFAULT_ALIASES))
    cap.add_argument("--database", required=True)
    cap.add_argument("--decision-at", required=True)
    cap.add_argument("--odds-observed-at")
    cap.add_argument("--stats-observed-at")
    cap.add_argument("--odds-uri")
    cap.add_argument("--stats-uri")
    cap.add_argument("--odds-etag")
    cap.add_argument("--stats-etag")
    cap.add_argument("--odds-last-modified")
    cap.add_argument("--stats-last-modified")
    cap.add_argument("--report")
    cap.add_argument("--min-market-edge", type=float, default=0.03)
    cap.add_argument("--max-quote-age-minutes", type=int, default=60)
    cap.add_argument("--allow-uncalibrated-research-bets", action="store_true",
                     help="Explicitly create simulated BET rows from uncalibrated shadow candidates; research only, never real wagering.")
    args = parser.parse_args()
    if args.command == "capture":
        capture(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise

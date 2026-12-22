#!/usr/bin/env python3
"""Publish the Sharp Tracker dataset from authorized live pages or fixtures."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from email.utils import parsedate_to_datetime
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from .sharp_tracker_live import aliases_for_app as canonical_team_aliases, same_teams as canonical_same_teams
except ImportError:  # Support direct execution from the scripts directory.
    from sharp_tracker_live import aliases_for_app as canonical_team_aliases, same_teams as canonical_same_teams

SPORTS = {
    "nfl": "nfl", "cfb": "ncaaf", "ncaab": "ncaab", "nhl": "nhl",
    "mlb": "mlb", "wnba": "wnba", "nba": "nba",
}
EXTENDED_LOOKAHEAD_SPORTS = {"nfl", "cfb"}


def lookahead_days_for(sport: str) -> int:
    return 7 if sport in EXTENDED_LOOKAHEAD_SPORTS else 2


MARKETS = ("moneyline", "spread", "total")
SELECTIONS = {"moneyline": ("home", "away"), "spread": ("home", "away"), "total": ("over", "under")}
STAT_FIELDS = ("sharp_pct", "mush_pct", "public_bet_pct", "money_pct", "money_risked")
STATUS_VALUES = {
    "available", "insufficient_data", "not_available", "unmatched_event",
    "fetch_error", "parse_error", "stale", "access_restricted",
}
SOURCE_NAME = "Juice Reel"  # Attribution only; the publisher and dataset are Sharp Tracker.


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read valid JSON at {path}: {exc}") from exc


def rows(payload: Any, key: str = "events") -> list[dict]:
    if isinstance(payload, list):
        result = payload
    elif isinstance(payload, dict) and isinstance(payload.get(key), list):
        result = payload[key]
    else:
        raise ValueError(f"Expected a JSON array or an object containing '{key}'")
    if not all(isinstance(item, dict) for item in result):
        raise ValueError(f"'{key}' must contain only objects")
    return result


def parse_time(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def retry_delay(attempt: int, retry_after: str | None = None, now: datetime | None = None) -> float:
    """Bounded retry policy for a future approved HTTP JSON feed client."""
    if retry_after:
        try:
            return min(120.0, max(0.0, float(retry_after)))
        except (TypeError, ValueError):
            try:
                when = parsedate_to_datetime(retry_after)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                return min(120.0, max(0.0, (when.astimezone(timezone.utc) - (now or datetime.now(timezone.utc))).total_seconds()))
            except (TypeError, ValueError, OverflowError):
                pass
    return min(60.0, float(2 ** max(0, min(int(attempt), 6))))


def event_sport(event: dict) -> str:
    value = str(event.get("sport") or event.get("league") or "").lower()
    if value in SPORTS:
        return value
    return next((sport for sport, league in SPORTS.items() if value == league), "")


def event_time(event: dict) -> Any:
    return event.get("commence_time") or event.get("scheduled_start_utc") or event.get("start_time") or event.get("game_datetime") or event.get("date")


def utc_iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    try:
        raw = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid scheduled start time {value!r}; expected ISO 8601 with UTC offset") from exc
    if raw.tzinfo is None:
        raise ValueError(f"scheduled start time {value!r} is missing a UTC offset")
    parsed = parse_time(value)
    if parsed is None:
        raise ValueError(f"invalid scheduled start time {value!r}; expected ISO 8601 with UTC offset")
    return parsed.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def same_teams(left: dict, right: dict) -> tuple[bool, bool]:
    """Use the live collector's exact sport-specific identity crosswalk."""
    return canonical_same_teams(left, right)


def match_source_event(app_event: dict, source_events: list[dict]) -> tuple[dict | None, bool, str]:
    sport = event_sport(app_event)
    app_id = str(app_event.get("source_event_id") or app_event.get("provider_event_id") or "")
    identity_matches: list[tuple[dict, bool]] = []
    for candidate in source_events:
        source_sport = event_sport(candidate)
        source_league = str(candidate.get("league") or "").lower()
        if source_sport != sport and source_league != SPORTS[sport]:
            continue
        candidate_id = str(candidate.get("event_id") or candidate.get("source_event_id") or "")
        if app_id and candidate_id == app_id:
            same, reversed_teams = same_teams(app_event, candidate)
            if same:
                return candidate, reversed_teams, "provider_id"
        same, reversed_teams = same_teams(app_event, candidate)
        if same:
            identity_matches.append((candidate, reversed_teams))
    if not identity_matches:
        return None, False, "unmatched"

    app_dt = parse_time(event_time(app_event))
    dated: list[tuple[dict, bool, float]] = []
    for candidate, reversed_teams in identity_matches:
        src_dt = parse_time(event_time(candidate))
        if not app_dt or not src_dt:
            continue
        distance = abs((app_dt - src_dt).total_seconds())
        # Events may cross UTC date boundaries. The window is deliberately
        # bounded; same-day doubleheaders without IDs remain ambiguous.
        if distance <= 36 * 3600:
            dated.append((candidate, reversed_teams, distance))
    if not dated:
        return None, False, "date_mismatch"
    dated.sort(key=lambda item: item[2])
    if len(dated) > 1 and abs(dated[0][2] - dated[1][2]) < 5 * 60:
        return None, False, "ambiguous_match"
    return dated[0][0], dated[0][1], "team_time"


def number_or_none(value: Any, name: str) -> int | float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number or null")
    return value


def normalize_selection(value: Any, label: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(f"{label} selection must be an object or null")
    result = {field: number_or_none(value.get(field), f"{label}.{field}") for field in STAT_FIELDS}
    source_diff = value.get("source_differential", value.get("differential"))
    source_diff = number_or_none(source_diff, f"{label}.source_differential")
    sharp, mush = result["sharp_pct"], result["mush_pct"]
    computed = sharp - mush if sharp is not None and mush is not None else None
    result["differential"] = source_diff if source_diff is not None else computed
    result["selection_differential"] = computed
    return result


def empty_market(status: str, fetched_at: str | None = None) -> dict:
    return {"status": status, "home": None, "away": None, "over": None, "under": None,
            "market_scope": "market_level",
            "source_differential": None, "favored_selection": None,
            "sharp_bet_count": None, "mush_bet_count": None,
            "ranked_bet_count": None, "total_bet_count": None,
            "total_money_risked": None, "source_url": None,
            "source_updated_at": None, "fetched_at": fetched_at}


def normalize_market(raw: Any, market_name: str, reversed_teams: bool, fetched_at: str) -> dict:
    if raw is None:
        result = empty_market("not_available")
        if market_name == "spread": result.update(home_line=None, away_line=None)
        if market_name == "total": result["line"] = None
        return result
    if not isinstance(raw, dict):
        raise ValueError(f"{market_name} market must be an object")
    status = str(raw.get("status") or "insufficient_data")
    if status not in STATUS_VALUES:
        raise ValueError(f"{market_name} has unknown status {status!r}")
    if status not in ("available", "stale", "insufficient_data", "parse_error"):
        result = empty_market(status)
        for field in ("source_url", "source_updated_at", "fetched_at", "graph_checked_at", "source_etag", "source_last_modified", "market_scope"):
            if field in raw:
                result[field] = raw[field]
        if market_name == "spread":
            result.update(home_line=raw.get("away_line" if reversed_teams else "home_line"),
                          away_line=raw.get("home_line" if reversed_teams else "away_line"))
        if market_name == "total": result["line"] = raw.get("line")
        if isinstance(raw.get("graph"), dict): result["graph"] = raw["graph"]
        if raw.get("graph_file"): result["graph_file"] = raw["graph_file"]
        return result
    result = empty_market(status, raw.get("fetched_at") or fetched_at)
    if market_name == "spread":
        result.update(home_line=None, away_line=None)
    if market_name == "total":
        result["line"] = None
    keys = SELECTIONS[market_name]
    for side in keys:
        source_side = side
        if reversed_teams and market_name in ("moneyline", "spread"):
            source_side = "home" if side == "away" else "away"
        result[side] = normalize_selection(raw.get(source_side), f"{market_name}.{source_side}")
    for field in ("source_differential", "sharp_bet_count", "mush_bet_count", "ranked_bet_count",
                  "total_bet_count", "total_money_risked", "source_url", "source_updated_at", "fetched_at", "graph_checked_at",
                  "source_etag", "source_last_modified", "market_scope"):
        if field in raw:
            result[field] = raw[field] if field in ("source_url", "source_updated_at", "fetched_at", "graph_checked_at", "source_etag", "source_last_modified", "market_scope") else number_or_none(raw[field], f"{market_name}.{field}")
    if isinstance(raw.get("validation_errors"), list):
        result["validation_errors"] = [str(value) for value in raw["validation_errors"]]
    if market_name == "spread":
        result["home_line"] = raw.get("away_line" if reversed_teams else "home_line")
        result["away_line"] = raw.get("home_line" if reversed_teams else "away_line")
    elif market_name == "total":
        result["line"] = raw.get("line")
    result["favored_selection"] = raw.get("favored_selection")
    if isinstance(raw.get("graph"), dict):
        result["graph"] = raw["graph"]
    if raw.get("graph_file"):
        result["graph_file"] = raw["graph_file"]
    if reversed_teams and market_name in ("moneyline", "spread") and result["favored_selection"] in ("home", "away"):
        result["favored_selection"] = "home" if result["favored_selection"] == "away" else "away"
    return result


def prior_market(previous: dict | None, event_id: str, market: str) -> dict | None:
    if not isinstance(previous, dict):
        return None
    for event in previous.get("events", []):
        if str(event.get("event_id")) == event_id:
            raw = event.get("markets", {}).get(market)
            if isinstance(raw, dict) and raw.get("status") in ("available", "stale", "insufficient_data"):
                return raw
    return None


def make_event(app_event: dict, source: dict | None, reversed_teams: bool, match_status: str,
               fetched_at: str, previous: dict | None = None) -> dict:
    sport = event_sport(app_event)
    if sport not in SPORTS:
        raise ValueError(f"unsupported RTM sport {app_event.get('sport') or app_event.get('league')!r}")
    event_id = str(app_event.get("event_id") or app_event.get("id") or "")
    if not event_id:
        raise ValueError("RTM event is missing event_id/id")
    home = app_event.get("home_team") or app_event.get("homeTeam") or app_event.get("home") or ""
    away = app_event.get("away_team") or app_event.get("awayTeam") or app_event.get("away") or ""
    if not str(home).strip() or not str(away).strip():
        raise ValueError("RTM event is missing home_team or away_team")
    commence_time = utc_iso(event_time(app_event))
    home_abbr = app_event.get("home_abbr") or app_event.get("homeAbbr")
    away_abbr = app_event.get("away_abbr") or app_event.get("awayAbbr")
    source_home_side = ("away" if reversed_teams else "home")
    source_away_side = ("home" if reversed_teams else "away")
    source_home_team = (source.get(f"{source_home_side}_team") or source.get(source_home_side)) if source else None
    source_away_team = (source.get(f"{source_away_side}_team") or source.get(source_away_side)) if source else None

    def aliases_for(side: str, app_team: Any, app_abbr: Any, source_team: Any,
                    source_side: str) -> list[str]:
        values = [app_team, app_abbr, *canonical_team_aliases(app_event, side), source_team]
        if source:
            values.extend(canonical_team_aliases(source, source_side))
        result: list[str] = []
        seen: set[str] = set()
        for value in values:
            if isinstance(value, dict):
                value = value.get("displayName") or value.get("name") or value.get("abbreviation") or value.get("abbr")
            label = str(value or "").strip()
            key = re.sub(r"[^a-z0-9]+", "", label.casefold())
            if label and key and key not in seen:
                seen.add(key)
                result.append(label)
        return result

    home_aliases = aliases_for("home", home, home_abbr, source_home_team, source_home_side)
    away_aliases = aliases_for("away", away, away_abbr, source_away_team, source_away_side)
    markets: dict[str, dict] = {}
    for name in MARKETS:
        if source is None:
            status = match_status if match_status in ("fetch_error", "parse_error", "access_restricted") else "unmatched_event"
            market = empty_market(status)
            if name == "spread": market.update(home_line=None, away_line=None)
            if name == "total": market["line"] = None
        else:
            source_markets = source.get("markets")
            if not isinstance(source_markets, dict):
                market = empty_market("parse_error")
                if name == "spread": market.update(home_line=None, away_line=None)
                if name == "total": market["line"] = None
            else:
                try:
                    market = normalize_market(source_markets.get(name), name, reversed_teams, fetched_at)
                except ValueError:
                    market = empty_market("parse_error")
                    if name == "spread": market.update(home_line=None, away_line=None)
                    if name == "total": market["line"] = None
        if market["status"] in ("fetch_error", "parse_error"):
            last = prior_market(previous, event_id, name)
            if last:
                failed_status = market["status"]
                market = dict(last)
                market["status"] = "stale"
                market["previous_status"] = failed_status
        markets[name] = market
    return {
        "event_id": event_id,
        "source_event_id": str(source.get("event_id") or source.get("source_event_id")) if source else None,
        "sport": sport,
        "league": SPORTS[sport],
        "home_team": home,
        "away_team": away,
        "source_home_team": source_home_team,
        "source_away_team": source_away_team,
        "home_aliases": home_aliases,
        "away_aliases": away_aliases,
        "home_abbr": home_abbr,
        "away_abbr": away_abbr,
        "commence_time": commence_time,
        "status": app_event.get("status") or "scheduled",
        "match_status": "matched" if source else (match_status if match_status in ("fetch_error", "parse_error", "access_restricted") else "unmatched_event"),
        "source_url": source.get("source_url") if source else None,
        "last_successfully_fetched_at": fetched_at if source else None,
        "source_data_timestamp": (source.get("source_updated_at") or source.get("source_data_timestamp")) if source else None,
        "markets": markets,
    }


def should_keep_upcoming(event: dict, now: datetime, include_historical: bool) -> bool:
    status = str(event.get("status") or "").lower()
    if any(token in status for token in ("final", "complete", "completed", "closed")) and not include_historical:
        return False
    start = parse_time(event_time(event))
    if not start:
        return True
    in_progress = any(token in status for token in ("live", "in_progress", "in progress", "in-progress"))
    if not include_historical and start < now and not in_progress:
        return False
    return start <= now + timedelta(days=lookahead_days_for(event_sport(event)))


def validate_market(market: dict, name: str) -> list[str]:
    errors: list[str] = []
    status = market.get("status")
    if status not in STATUS_VALUES:
        errors.append(f"{name}: invalid status {status!r}")
        return errors
    for field in ("source_differential", "home_line", "away_line", "line"):
        value = market.get(field)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value)):
            errors.append(f"{name}.{field}: must be finite number or null")
        if field == "source_differential" and value is not None and not -100 <= value <= 100:
            errors.append(f"{name}.{field}: differential outside -100 to 100")
    valid_favored = {"home", "away", "over", "under", None}
    if market.get("favored_selection") not in valid_favored:
        errors.append(f"{name}.favored_selection: invalid selection")
    for field in ("sharp_bet_count", "mush_bet_count", "ranked_bet_count", "total_bet_count"):
        value = market.get(field)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            errors.append(f"{name}.{field}: must be a nonnegative integer")
    total_money = market.get("total_money_risked")
    if total_money is not None and (not isinstance(total_money, (int, float)) or isinstance(total_money, bool) or not math.isfinite(total_money) or total_money < 0):
        errors.append(f"{name}.total_money_risked: must be a nonnegative finite number")
    for side in (*SELECTIONS[name],):
        value = market.get(side)
        if value is None:
            continue
        if not isinstance(value, dict):
            errors.append(f"{name}.{side}: expected object or null")
            continue
        for field in STAT_FIELDS:
            number = value.get(field)
            if number is None:
                continue
            if not isinstance(number, (int, float)) or isinstance(number, bool) or not math.isfinite(number):
                errors.append(f"{name}.{side}.{field}: must be a finite number or null")
            elif field.endswith("_pct") and not 0 <= number <= 100:
                errors.append(f"{name}.{side}.{field}: percentage outside 0-100")
            elif field == "money_risked" and number < 0:
                errors.append(f"{name}.{side}.money_risked: must be nonnegative")
        for field in ("differential", "selection_differential"):
            number = value.get(field)
            if number is not None and (not isinstance(number, (int, float)) or isinstance(number, bool) or not math.isfinite(number) or not -100 <= number <= 100):
                errors.append(f"{name}.{side}.{field}: differential outside -100 to 100")
    graph = market.get("graph") if isinstance(market.get("graph"), dict) else {}
    graph_points = graph.get("all", {}).get("chart_points", []) if isinstance(graph.get("all"), dict) else []
    graph_has_other_bets = False
    for point in graph_points if isinstance(graph_points, list) else []:
        if not isinstance(point, dict):
            continue
        for field in ("other_bets", "other_units_risked"):
            try:
                graph_has_other_bets |= float(point.get(field) or 0) > 0
            except (TypeError, ValueError):
                pass
    for field in ("sharp_pct", "mush_pct", "public_bet_pct", "money_pct"):
        a, b = market.get(SELECTIONS[name][0]), market.get(SELECTIONS[name][1])
        av, bv = (a or {}).get(field), (b or {}).get(field)
        if status in ("available", "stale") and av is not None and bv is not None and abs(av + bv - 100) > 3.5 and not graph_has_other_bets:
            errors.append(f"{name}.{field}: two-sided percentages sum to {av + bv}, outside rounding tolerance")
    return errors


def validate_dataset(payload: dict) -> list[str]:
    errors: list[str] = []
    if payload.get("schema_version") != 1:
        errors.append("schema_version must be 1")
    sport = payload.get("sport")
    if sport not in SPORTS:
        errors.append(f"unsupported sport {sport!r}")
    events = payload.get("events")
    if not isinstance(events, list):
        return errors + ["events must be a list"]
    if payload.get("event_count") != len(events):
        errors.append("event_count does not match events length")
    ids: set[str] = set()
    for i, event in enumerate(events):
        event_id = str(event.get("event_id") or "")
        if not event_id:
            errors.append(f"events[{i}] missing event_id")
        if event_id in ids:
            errors.append(f"duplicate event_id {event_id}")
        ids.add(event_id)
        if event.get("sport") != sport:
            errors.append(f"events[{i}] has mismatched sport")
        markets = event.get("markets")
        if not isinstance(markets, dict):
            errors.append(f"events[{i}].markets must be an object")
            continue
        if set(markets) != set(MARKETS):
            errors.append(f"events[{i}] must contain exactly moneyline, spread and total")
        for name, market in markets.items():
            if name not in MARKETS or not isinstance(market, dict):
                errors.append(f"events[{i}] has invalid market {name}")
                continue
            errors.extend(f"events[{i}].{message}" for message in validate_market(market, name))
    return errors


def summarize(sport: str, events: list[dict]) -> dict:
    counts = Counter()
    matched = 0
    for event in events:
        matched += event.get("match_status") == "matched"
        for name, market in event.get("markets", {}).items():
            counts[f"{name}:{market.get('status')}"] += 1
    return {
        "file": f"{sport}.json", "event_count": len(events), "matched_event_count": matched,
        "unmatched_event_count": len(events) - matched,
        "events_with_available_data": sum(any(market.get("status") == "available" for market in event.get("markets", {}).values()) for event in events),
        "available_markets": sum(count for key, count in counts.items() if key.endswith(":available")),
        "stale_markets": counts.get("moneyline:stale", 0) + counts.get("spread:stale", 0) + counts.get("total:stale", 0),
        "failed_requests": sum(count for key, count in counts.items() if key.endswith(":fetch_error") or key.endswith(":parse_error")),
        "market_status_counts": dict(sorted(counts.items())),
        "coverage_pct": round(100 * matched / len(events), 2) if events else 0,
    }


def build_payloads(app_events: list[dict], source_events: list[dict], now: datetime,
                   include_historical: bool, selected_sports: set[str],
                   previous: dict[str, dict] | None = None, source_disabled: bool = False,
                   source_failures: dict[str, str] | None = None) -> tuple[dict[str, dict], list[str]]:
    issues: list[str] = []
    eligible = [event for event in app_events if event_sport(event) in selected_sports and should_keep_upcoming(event, now, include_historical)]
    seen: set[tuple[str, str]] = set()
    per_sport: dict[str, list[dict]] = {sport: [] for sport in SPORTS if sport in selected_sports}
    accepted_app_events: dict[str, list[dict]] = {sport: [] for sport in per_sport}
    generated_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    for app_event in eligible:
        sport = event_sport(app_event)
        event_id = str(app_event.get("event_id") or app_event.get("id") or "")
        key = (sport, event_id)
        if key in seen:
            issues.append(f"duplicate RTM event ignored: sport={sport} event_id={event_id}")
            continue
        duplicate = False
        for old_event in accepted_app_events[sport]:
            same, _ = same_teams(old_event, app_event)
            old_time, new_time = parse_time(event_time(old_event)), parse_time(event_time(app_event))
            if same and old_time and new_time and abs((old_time - new_time).total_seconds()) <= 5 * 60:
                issues.append(f"duplicate RTM matchup ignored: sport={sport} event_id={event_id} duplicates={old_event.get('event_id') or old_event.get('id')}")
                duplicate = True
                break
        if duplicate:
            continue
        accepted_app_events[sport].append(app_event)
        seen.add(key)
        if source_failures and sport in source_failures:
            source, reversed_teams, why = None, False, source_failures[sport]
        elif source_disabled:
            source, reversed_teams, why = None, False, "access_restricted"
        else:
            source, reversed_teams, why = match_source_event(app_event, [row for row in source_events if event_sport(row) in (sport, SPORTS[sport]) or row.get("league") == SPORTS[sport]])
        if source is None:
            if why in ("fetch_error", "parse_error", "access_restricted"):
                issues.append(f"{why}: sport={sport}; event rows preserved from RTM schedule")
            else:
                issues.append(f"{why}: sport={sport} event_id={event_id} away={app_event.get('away_team') or app_event.get('awayTeam')} home={app_event.get('home_team') or app_event.get('homeTeam')}")
        source_markets = source.get("markets") if isinstance(source, dict) else None
        if isinstance(source_markets, dict):
            for market_name, raw_market in source_markets.items():
                if not isinstance(raw_market, dict):
                    continue
                if raw_market.get("status") in ("fetch_error", "parse_error", "access_restricted"):
                    detail = "; ".join(str(message) for message in raw_market.get("validation_errors", []))
                    issues.append(f"{raw_market.get('status')}: sport={sport} event_id={event_id} market={market_name}{': ' + detail if detail else ''}")
        try:
            event = make_event(app_event, source, reversed_teams, why, generated_at, (previous or {}).get(sport))
        except ValueError as exc:
            issues.append(f"parse_error: sport={sport} event_id={event_id}: {exc}")
            continue
        per_sport[sport].append(event)
    output: dict[str, dict] = {}
    for sport, events in per_sport.items():
        events.sort(key=lambda e: (str(e.get("commence_time") or ""), e["event_id"]))
        payload = {"schema_version": 1, "source": "Sharp Tracker", "source_provider": SOURCE_NAME,
                   "sport": sport, "league": SPORTS[sport], "generated_at": generated_at,
                   "event_count": len(events), "events": events}
        errors = validate_dataset(payload)
        if errors:
            issues.extend(f"validation_error: {sport}: {message}" for message in errors)
        output[sport] = payload
    return output, issues


def write_output(payloads: dict[str, dict], output_dir: Path, issues: list[str], generated_at: str) -> dict:
    version_dir = output_dir / "sharp-tracker" / "v1"
    version_dir.mkdir(parents=True, exist_ok=True)
    summaries = {}
    referenced_graphs: set[str] = set()
    for sport, payload in payloads.items():
        errors = validate_dataset(payload)
        if errors:
            raise ValueError(f"Refusing to write invalid {sport} dataset: {'; '.join(errors)}")
        for event in payload.get("events", []):
            event_id = str(event.get("event_id") or "")
            for market_name, market in event.get("markets", {}).items():
                if not isinstance(market, dict):
                    continue
                if isinstance(market.get("graph_file"), str):
                    referenced_graphs.add(market["graph_file"])
                if not isinstance(market.get("graph"), dict):
                    continue
                digest = hashlib.sha256(f"{sport}:{event_id}".encode("utf-8")).hexdigest()[:20]
                relative = f"graphs/{sport}/{digest}/{market_name}.json"
                graph_path = version_dir / relative
                graph_path.parent.mkdir(parents=True, exist_ok=True)
                graph_path.write_text(json.dumps(market.pop("graph"), ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")
                market["graph_file"] = relative
                referenced_graphs.add(relative)
        path = version_dir / f"{sport}.json"
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
        summaries[sport] = {**summarize(sport, payload["events"]), "refreshed_at": payload["generated_at"]}
    # Remove orphaned graph caches for refreshed sports while preserving other
    # sports that were not part of this run.
    for sport in payloads:
        sport_graph_dir = version_dir / "graphs" / sport
        if not sport_graph_dir.exists():
            continue
        for graph_path in sport_graph_dir.rglob("*.json"):
            relative = graph_path.relative_to(version_dir).as_posix()
            if relative not in referenced_graphs:
                graph_path.unlink(missing_ok=True)
        for directory in sorted((p for p in sport_graph_dir.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            try:
                directory.rmdir()
            except OSError:
                pass
    for path in sorted(version_dir.glob("*.json")):
        sport = path.stem
        if sport in summaries or sport not in SPORTS:
            continue
        try:
            old_payload = read_json(path)
            if old_payload.get("sport") == sport and isinstance(old_payload.get("events"), list):
                summaries[sport] = {**summarize(sport, old_payload["events"]),
                                    "relative_path": f"./{sport}.json",
                                    "refreshed_at": old_payload.get("generated_at")}
        except ValueError:
            issues.append(f"preserved dataset is invalid and omitted from index: {path.name}")
    for sport, summary in summaries.items():
        summary.setdefault("relative_path", f"./{sport}.json")
    index = {"schema_version": 1, "generated_at": generated_at, "publisher": "Sharp Tracker",
             "source_provider": SOURCE_NAME,
             "overall_health": "warning" if issues else "ok",
             "sports": summaries, "diagnostic_count": len(issues)}
    index_path = version_dir / "index.json"
    index_path.write_text(json.dumps(index, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
    diag_path = output_dir / "sharp-tracker" / "diagnostics.json"
    diag_path.parent.mkdir(parents=True, exist_ok=True)
    diag_path.write_text(json.dumps({"generated_at": generated_at, "issues": issues}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return index


def load_previous(output_dir: Path, sports: set[str]) -> dict[str, dict]:
    result = {}
    for sport in sports:
        path = output_dir / "sharp-tracker" / "v1" / f"{sport}.json"
        if path.exists():
            try:
                result[sport] = read_json(path)
                version_dir = path.parent
                for event in result[sport].get("events", []):
                    for market in event.get("markets", {}).values():
                        relative = market.get("graph_file") if isinstance(market, dict) else None
                        if not isinstance(relative, str):
                            continue
                        graph_path = (version_dir / relative).resolve()
                        if version_dir.resolve() not in graph_path.parents:
                            continue
                        if graph_path.is_file():
                            try:
                                market["graph"] = read_json(graph_path)
                            except ValueError:
                                print(f"warning: ignoring invalid graph cache {graph_path}", file=sys.stderr)
            except ValueError:
                print(f"warning: ignoring invalid prior snapshot {path}", file=sys.stderr)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-events", type=Path, help="RTM event-universe JSON export")
    parser.add_argument("--source-events", type=Path, help="authorized structured feed JSON; omit while live access is disabled")
    parser.add_argument("--source-dir", type=Path, help="per-sport authorized JSON files ({sport}.json), allowing independent sport failures")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--sports", default=",".join(SPORTS), help="comma-separated app sports")
    parser.add_argument("--max-requests", type=int, default=240, help="maximum total upstream page and event-index requests")
    parser.add_argument("--concurrency", type=int, default=4, help="maximum concurrent source requests (1-6)")
    parser.add_argument("--include-historical", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument("--live", action="store_true", help="fetch RTM event indexes and authorized public analysis pages")
    args = parser.parse_args(argv)
    selected = {item.strip().lower() for item in args.sports.split(",") if item.strip()}
    unknown = selected - set(SPORTS)
    if unknown or not selected:
        parser.error(f"unsupported or empty sports selection: {sorted(unknown or selected)}")
    if args.max_requests < 1 or args.max_requests > 5000:
        parser.error("--max-requests must be from 1 to 5000")
    if args.concurrency < 1 or args.concurrency > 6:
        parser.error("--concurrency must be from 1 to 6")
    if args.live and (args.app_events or args.source_events or args.source_dir):
        parser.error("--live fetches both RTM events and source pages; omit fixture input files")
    if not args.live and not args.app_events:
        parser.error("--app-events is required unless --live is enabled")
    if args.source_events and args.source_dir:
        parser.error("use either --source-events or --source-dir, not both")
    try:
        previous = load_previous(args.output_dir, selected)
        source_failures: dict[str, str] = {}
        live_request_count = 0
        if args.live:
            from sharp_tracker_live import collect_live_sources
            app_events, source_events, source_failures, live_request_count = collect_live_sources(
                selected, previous, datetime.now(timezone.utc),
                args.max_requests, args.concurrency, args.debug,
            )
        else:
            app_events = rows(read_json(args.app_events))
            source_events = []
        if not args.live and args.source_events:
            source_events = rows(read_json(args.source_events))
        elif not args.live and args.source_dir:
            for sport in selected:
                path = args.source_dir / f"{sport}.json"
                if not path.is_file():
                    source_failures[sport] = "fetch_error"
                    continue
                try:
                    source_events.extend(rows(read_json(path)))
                except ValueError:
                    source_failures[sport] = "parse_error"
        now = datetime.now(timezone.utc)
        payloads, issues = build_payloads(app_events, source_events, now,
                                          args.include_historical, selected, previous,
                                          source_disabled=not args.live and args.source_events is None and args.source_dir is None,
                                          source_failures=source_failures)
        generated_at = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        index = write_output(payloads, args.output_dir, issues, generated_at)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"SHARP TRACKER PUBLISHER ({'live collection' if args.live else 'fixture mode'})")
    print("SPORT  EVENTS  MATCHED  ML  SPR  TOT")
    for sport, stats in index["sports"].items():
        counts = stats["market_status_counts"]
        vals = [sum(v for k, v in counts.items() if k.startswith(f"{market}:") and k.endswith(":available")) for market in MARKETS]
        print(f"{sport.upper():5} {stats['event_count']:7} {stats['matched_event_count']:8} {vals[0]:3} {vals[1]:4} {vals[2]:4}")
    print(f"Diagnostics: {len(issues)}; output: {args.output_dir / 'sharp-tracker' / 'v1'}")
    if args.live:
        print(f"Live HTTP requests: {live_request_count}/{args.max_requests}")
    if args.debug:
        for issue in issues:
            print(f"- {issue}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

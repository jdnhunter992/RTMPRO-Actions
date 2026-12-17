#!/usr/bin/env python3
"""Detect first observed upcoming full-game main markets and dispatch Slack alerts.

Uses existing game-card JSON; makes no upstream odds requests. A bounded state
file travels with the publisher's snapshot, retaining pending alerts on failure.
Delivery is at-least-once: alert_id is stable for downstream deduplication.
"""
import argparse
import hashlib
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

VERSION = 1
SPORTS = {"ncaab", "nba", "wnba", "mlb", "nfl", "nhl", "cfb"}
MARKETS = ("moneyline", "spread", "total")
RETENTION = timedelta(hours=24)
# Keep each event intact: Slack split a live 15k-character webhook into
# separate ~4k-character messages, breaking the JSON and trigger prefix.
MAX_MESSAGE_CHARS = 3500
MAX_BATCHES_PER_RUN = 12
SLACK_SEND_INTERVAL = 1.1


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def number(value, *, price=False):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or (price and value == 0):
        return None
    return int(value) if value.is_integer() else value


def read_json(path, optional=False):
    if optional and not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def identity(sport, event_id, book, market):
    return hashlib.sha256(json.dumps([sport, event_id, book, market], separators=(",", ":")).encode()).hexdigest()[:32]


def quote(book, market):
    if market == "moneyline":
        values = {s: {"price": number(book.get(s + "ML"), price=True)} for s in ("away", "home")}
    elif market == "spread":
        values = {s: {"line": number(book.get(s + "Spread")), "price": number(book.get(s + "SpreadOdds"), price=True)}
                  for s in ("away", "home")}
    else:
        values = {s: {"line": number(book.get(s)), "price": number(book.get(s + "Odds"), price=True)}
                  for s in ("over", "under")}
    if any(v is None for side in values.values() for v in side.values()):
        return None
    if market == "spread" and not math.isclose(values["away"]["line"], -values["home"]["line"], abs_tol=1e-8):
        return None
    if market == "total" and not math.isclose(values["over"]["line"], values["under"]["line"], abs_tol=1e-8):
        return None
    return values


def collect(payload, sports, now):
    if not isinstance(payload, dict) or payload.get("schema_version") != 2 or not isinstance(payload.get("games"), list):
        raise ValueError("Unexpected game-card odds schema")
    records = {}
    for game in payload["games"]:
        if not isinstance(game, dict):
            continue
        sport = game.get("sport")
        start = timestamp(game.get("gameTime") or game.get("start_time"))
        eid = str(game.get("event_id") or game.get("id") or "").strip()
        if sport not in sports or not eid or not start or start <= now:
            continue
        for book in game.get("books") or []:
            if not isinstance(book, dict):
                continue
            bk = str(book.get("key") or "").strip().lower()
            if not bk:
                continue
            for market in MARKETS:
                prices = quote(book, market)
                if not prices:
                    continue
                alert_id = identity(sport, eid, bk, market)
                records[alert_id] = {
                    "alert_id": alert_id,
                    "sport": sport,
                    "event_id": eid,
                    "away_team": game.get("awayTeam") or game.get("away_team"),
                    "home_team": game.get("homeTeam") or game.get("home_team"),
                    "start_time": start.isoformat(),
                    "bookmaker": bk,
                    "bookmaker_title": book.get("title") or book.get("book") or bk,
                    "market": market,
                    "period": "full_game",
                    "quote": prices,
                    "provider_last_update": book.get("last_update"),
                    "first_observed_at": now.isoformat(),
                    "snapshot_generated_at": payload.get("generated_at"),
                }
    return records


def seed_history(records, root, sports, now):
    """On enrollment, remember older temporarily unavailable markets too.

    The publisher's old per-event caches contain previously observed sides.
    Historical-only keys are baseline entries and are never dispatched.
    """
    names = {"h2h": "moneyline", "spreads": "spread", "totals": "total"}
    for sport in sports:
        for file in (root / sport / "events").glob("*.json"):
            cache = read_json(file)
            if not isinstance(cache, dict):
                continue
            start = timestamp(cache.get("commence_time"))
            eid = str(cache.get("event_id") or "").strip()
            if not eid or not start or start <= now:
                continue
            sides = {}
            for row in cache.get("history") or []:
                if not isinstance(row, dict):
                    continue
                bk = str(row.get("bookmaker") or "").strip().lower()
                market = names.get(row.get("market"))
                side = row.get("side")
                expected = ("over", "under") if market == "total" else ("away", "home")
                if not bk or not market or side not in expected or number(row.get("price"), price=True) is None:
                    continue
                if market != "moneyline" and number(row.get("line")) is None:
                    continue
                sides.setdefault((bk, market), set()).add(side)
            for (bk, market), available in sides.items():
                if len(available) != 2:
                    continue
                aid = identity(sport, eid, bk, market)
                records.setdefault(aid, {
                    "alert_id": aid, "sport": sport, "event_id": eid,
                    "bookmaker": bk, "market": market, "period": "full_game",
                    "start_time": start.isoformat(), "first_observed_at": None,
                    "status": "baseline",
                })


def detect(current, previous, previous_history, state, sports, now):
    present = collect(current, sports, now)
    if state is None:
        state = {"schema_version": VERSION, "initialized_sports": [], "markets": {}}
    if state.get("schema_version") != VERSION or not isinstance(state.get("markets"), dict) or not isinstance(state.get("initialized_sports"), list):
        raise ValueError("Unexpected opening-market state schema; refusing to reset deduplication")
    saved = state["markets"]
    initialized = set(state["initialized_sports"])
    new_sports = sports - initialized
    if new_sports:
        baseline = collect(previous if previous is not None else current, new_sports, now)
        seed_history(baseline, previous_history, new_sports, now)
        for key, record in baseline.items():
            # A baseline is known to predate enrollment, not a verified opener.
            record["first_observed_at"] = None
            saved.setdefault(key, {**record, "status": "baseline"})
        initialized.update(new_sports)
    new_count = 0
    for key, record in present.items():
        if key not in saved:
            saved[key] = {**record, "status": "pending"}
            new_count += 1
        else:
            # Keep original quote and observation timestamp; accept reschedules.
            saved[key]["start_time"] = record["start_time"]
    for key, record in list(saved.items()):
        start = timestamp(record.get("start_time"))
        if not start or start <= now - RETENTION:
            del saved[key]
        elif record.get("status") == "pending" and start <= now:
            record["status"] = "expired"
    state["initialized_sports"] = sorted(initialized)
    state["updated_at"] = now.isoformat()
    print(f"Opening markets: {new_count} new, {sum(r.get('status') == 'pending' for r in saved.values())} pending, {len(saved)} retained; scope={','.join(sorted(sports))}")
    return state


def alert_payload(records):
    """Render first CBB openings as a readable Slack status and line list."""
    lines = [f"Latest run found {len(records)} opening markets for CBB events"]
    for row in records:
        away, home = row.get("away_team") or "?", row.get("home_team") or "?"
        quote = row["quote"]
        market = row["market"]
        book = row.get("bookmaker_title") or row.get("bookmaker") or "unknown book"
        if market == "total":
            detail = f"total {quote['over']['line']:g} ({quote['over']['price']:+d})"
        elif market == "spread":
            offer = quote["home"]
            detail = f"{home} {offer['line']:+g} ({offer['price']:+d}) spread"
        else:
            offer = quote["home"]
            detail = f"{home} moneyline ({offer['price']:+d})"
        lines.append(f"{away} vs {home} {detail} {book}")
    lines.append("All listed opening markets were sent to the model.")
    return "\n".join(lines)


def batches(records):
    chunk = []
    for row in records:
        if len(alert_payload([row])) > MAX_MESSAGE_CHARS:
            raise ValueError("Market alert exceeds Slack message size")
        if chunk and len(alert_payload([*chunk, row])) > MAX_MESSAGE_CHARS:
            yield chunk
            chunk = []
        chunk.append(row)
    if chunk:
        yield chunk


def send_slack(webhook, message):
    url = urlsplit(webhook)
    if url.scheme != "https" or url.hostname not in {"hooks.slack.com", "hooks.slack-gov.com"} or not url.path.startswith("/services/") or url.username or url.password:
        raise ValueError("Expected an HTTPS Slack incoming webhook URL")
    request = urllib.request.Request(
        webhook, data=json.dumps({"text": message, "unfurl_links": False, "unfurl_media": False}).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=8) as response:
        if response.status != 200 or response.read(1024).strip() != b"ok":
            raise RuntimeError("Slack did not acknowledge the incoming webhook")


def deliver(path, webhook, now, send=send_slack, sports=None):
    if not webhook:
        print("Opening-market Slack delivery disabled: configure OPENING_MARKET_SLACK_WEBHOOK.")
        return 0
    state = read_json(path)
    if state.get("schema_version") != VERSION or not isinstance(state.get("markets"), dict):
        raise ValueError("Unexpected opening-market state schema")
    pending = sorted((r for r in state["markets"].values()
                      if r.get("status") == "pending" and (sports is None or r.get("sport") in sports)
                      and (start := timestamp(r.get("start_time"))) and start > now),
                     key=lambda r: (r["first_observed_at"], r["alert_id"]))
    count = 0
    for i, batch in enumerate(batches(pending)):
        if i >= MAX_BATCHES_PER_RUN:
            break
        try:
            if i:
                time.sleep(SLACK_SEND_INTERVAL)
            send(webhook, alert_payload(batch))
        except urllib.error.HTTPError as exc:
            print(f"::warning::Opening-market Slack delivery failed (HTTP {exc.code}); pending markets will retry next run.")
            break
        except Exception as exc:
            # Never log exception messages: urllib errors may contain the secret URL.
            print(f"::warning::Opening-market Slack delivery failed ({type(exc).__name__}); pending markets will retry next run.")
            break
        for row in batch:
            row["status"] = "delivered"
            row["delivered_at"] = now.isoformat()
        count += len(batch)
        write_json(path, state)
    print(f"Opening-market alert delivery: {count} markets acknowledged by Slack.")
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["detect", "deliver"])
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--current", type=Path)
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--previous-history", type=Path)
    parser.add_argument("--cbb-panel", type=Path)
    parser.add_argument("--sports", default="ncaab")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    sports = {s.strip().lower() for s in args.sports.split(",") if s.strip()}
    if not sports or not sports <= SPORTS:
        raise ValueError("Opening market sports must be comma-separated supported sport keys")
    if args.operation == "detect":
        if not args.current or not args.previous or not args.previous_history:
            parser.error("detect requires --current, --previous and --previous-history")
        state = detect(read_json(args.current), read_json(args.previous, optional=True),
                       args.previous_history, read_json(args.state, optional=True), sports, now)
        state.pop("cbb_receipt", None)
        if os.environ.get("OPENING_CBB_MODEL_ENABLED") == "true" and args.cbb_panel:
            panel = read_json(args.cbb_panel, optional=True)
            if panel:
                from cbb_poll import attach
                count = attach(state, panel, now)
                print(f"CBB model input has {count} new opening markets")
            else:
                print("::warning::CBB full panel unavailable. Skipping this analysis cycle.")
        write_json(args.state, state)
    else:
        deliver(args.state, os.environ.get("OPENING_MARKET_SLACK_WEBHOOK", "").strip(), now, sports=sports)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)

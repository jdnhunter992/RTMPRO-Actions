#!/usr/bin/env python3
"""Export current, pregame CBB feature inputs using the private locked runtime.

The public export contains current matchup features only. Historical game data,
training state, coefficients and risk parameters remain in the private runtime.
"""
import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
import time

EAST = ZoneInfo("America/New_York")


def verify_prior_source(model, season):
    """Check the live Torvik archive against the model's accepted vintage."""
    import csv

    with (model / "data/prior_sources.csv").open(newline="") as f:
        entries = [r for r in csv.DictReader(f) if int(r["season"]) == season]
    if len(entries) != 1:
        raise ValueError(f"No accepted Torvik vintage for season {season}")
    entry = entries[0]
    url = f"https://barttorvik.com/{season}_preseason.json"
    if entry["url"] != url:
        raise ValueError("Unexpected Torvik source URL")
    request = Request(url, headers={"User-Agent": "RTMPro-CBB-Publisher/1.0"})
    # Torvik intermittently rejects GitHub-hosted runner IPs. Retry only fetch
    # failures; the pinned digest below still rejects changed or untrusted data.
    for attempt in range(4):
        try:
            with urlopen(request, timeout=45) as response:
                data = response.read()
            break
        except HTTPError as exc:
            if exc.code not in {403, 408, 429, 500, 502, 503, 504} or attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))
        except URLError:
            if attempt == 3:
                raise
            time.sleep(2 ** (attempt + 1))
    digest = hashlib.sha256(data).hexdigest()
    if digest != entry["sha256"]:
        raise ValueError("Torvik preseason archive changed; review the vintage and team mapping before publishing")
    rows = json.loads(data)
    if not rows or any(not isinstance(row, list) or len(row) < 4 for row in rows):
        raise ValueError("Invalid Torvik preseason archive")
    return {"url": url, "sha256": digest, "available_from": entry["available_from"]}


def build(model, opening_state=None):
    import numpy as np
    import pandas as pd
    import build_board
    import calendar_rest
    import make_sides
    import score_models
    from refresh_locked import released_history, event_dates, results
    from refresh_board import schedule as normalize_schedule
    from lab.v0live.forecast import restore, terminal
    from ratings import COLUMNS
    from project_from_inputs import project_many

    now = datetime.now(UTC)
    today = now.astimezone(EAST).date()
    if not "2026-11-01" <= str(today) <= "2027-04-30":
        return {
            "schemaVersion": 1, "modelVersion": "CBB-locked-3-first-quote-v1",
            "generatedAt": now.isoformat(), "status": "outside_model_season",
            "games": {},
        }
    prior_source = verify_prior_source(model, 2027)
    if str(today) < prior_source["available_from"]:
        raise ValueError("Accepted preseason vintage is not yet available")
    games, schedule = build_board.refresh(event_dates(opening_state) if opening_state else ())
    games = released_history(games, now)
    schedule = normalize_schedule(schedule)
    schedule = schedule.loc[pd.to_datetime(schedule.tipoff, utc=True, format="mixed") > now]
    schedule = schedule.sort_values(["date", "game_id"], kind="stable").reset_index(drop=True)
    if games.empty or schedule.empty:
        raise ValueError("No released history or confirmed upcoming schedule")
    prior_calendar = calendar_rest.past(games, schedule, model / "cache", now)

    # Capture inference-boundary inputs from the actual locked pipeline. The
    # player/PBP and venue models supply intermediate features, never final scores.
    captured = {}
    original_combine, original_overlay = score_models.combine, score_models.overlay

    def capture_combine(g, u, x, v1, d39p, raw):
        result, parts, source = original_combine(g, u, x, v1, d39p, raw)
        captured["x"] = x.copy()
        captured["d39p"] = np.asarray(d39p).copy()
        captured["parts"] = parts.copy()
        return result, parts, source

    def capture_overlay(*args, **kwargs):
        result, parts, source = original_overlay(*args, **kwargs)
        captured["graph"] = parts.copy()
        return result, parts, source

    try:
        score_models.combine, score_models.overlay = capture_combine, capture_overlay
        with calendar_rest.calendar_context(prior_calendar):
            sides, live, expanded = make_sides.prepare(
                games, schedule, model / "cache", refresh=True, now=now
            )
    finally:
        score_models.combine, score_models.overlay = original_combine, original_overlay

    cfg = restore()
    alt_state = terminal(cfg, games.loc[games.season.eq(2027)].reset_index(drop=True), schedule)
    alt, _ = calendar_rest.contextual_inputs(
        alt_state, {"ridge": cfg["ridge"]}, schedule, prior_calendar
    )
    x, parts, graph = captured["x"], captured["parts"], captured["graph"]
    for frame in (x, alt, parts, graph):
        if list(frame.game_id.astype(int)) != list(schedule.game_id.astype(int)):
            raise ValueError("Unaligned model input rows")
    records = {}
    for i, row in enumerate(schedule.itertuples()):
        gid = int(row.game_id)
        inputs = {
            "v1": x.loc[i, COLUMNS].astype(float).tolist(),
            "v0": alt.loc[i, COLUMNS].astype(float).tolist(),
            "d39p": captured["d39p"][i].tolist(),
            "venueDelta": [float(parts.loc[i, "venue_" + k]) for k in ("margin_delta", "total_delta")],
            "lowerDelta": [float(parts.loc[i, "lower_" + k]) for k in ("margin_delta", "total_delta")],
            "graphRaw": [float(graph.loc[i, k]) for k in ("raw_margin", "raw_total", "raw_pace")],
            "graphDay": (pd.Timestamp(row.date) - pd.Timestamp("2026-11-01")).days,
        }
        records[str(gid)] = {
            "game_id": gid, "season": int(row.season), "date": str(row.date),
            "tipoff": str(row.tipoff), "home_id": int(row.home_id),
            "away_id": int(row.away_id), "home": str(row.home_location),
            "away": str(row.away_location), "neutral": bool(row.neutral_site),
            "home_conference_id": int(row.home_conference_id),
            "away_conference_id": int(row.away_conference_id),
            "inputs": inputs,
        }
    rebuilt = project_many([r["inputs"] for r in records.values()], COLUMNS)
    for (gid, _), projection in zip(records.items(), rebuilt, strict=True):
        side, total = sides["games"][gid], live["games"][gid]
        expected = {
            "home_score": (total["total"] + side["margin"]) / 2,
            "away_score": (total["total"] - side["margin"]) / 2,
            "home_spread": -side["margin"], "total": total["total"],
        }
        if any(not np.isfinite(v) or abs(projection[k] - v) > 1e-7 for k, v in expected.items()):
            raise ValueError(f"Locked projection mismatch for game {gid}")
    payload = {
        "schemaVersion": 1, "modelVersion": "CBB-locked-3-first-quote-v1",
        "boardVersion": live["version"], "generatedAt": now.isoformat(),
        "status": "ready", "resultsThrough": live["through"],
        "source": {
            "results": "sportsdataverse ESPN men's college basketball team boxscores and schedules",
            "schedule": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
            "preseason": prior_source, "extended": expanded["sources"],
        },
        "featureColumns": COLUMNS, "games": records,
        "historyGames": len(games),
        "seasonGames": int(games.season.eq(2027).sum()),
        "released": results(games, model / "cache/mbb_schedule_2027.parquet"),
    }
    # Verify the complete decision distributions against the source pipeline
    # before publishing any new model inputs.
    from build_boards_from_inputs import build as rebuild_boards
    rebuilt_live, rebuilt_sides, _ = rebuild_boards(payload)
    for gid in records:
        for rebuilt, original, keys in (
            (rebuilt_live, live, ("margin", "total", "alternate_margin", "alternate_total",
                                 "home_win", "alternate_home_win", "pmf", "alternate_pmf",
                                 "margin_pmf", "alternate_margin_pmf")),
            (rebuilt_sides, sides, ("margin", "total", "m_v1", "m_V0", "m_E2",
                                   "home_win", "alternate_win", "margin_pmf")),
        ):
            for key in keys:
                if not np.allclose(rebuilt["games"][gid][key], original["games"][gid][key],
                                   rtol=0, atol=1e-7):
                    raise ValueError(f"Decision board mismatch: {gid} {key}")
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--app-model", type=Path, required=True)
    parser.add_argument("--opening-state", type=Path)
    args = parser.parse_args()
    model = args.model.resolve()
    sys.path.insert(0, str(args.app_model.resolve()))
    sys.path.insert(0, str(model))
    opening_state = json.loads(args.opening_state.read_text()) if args.opening_state else None
    payload = build(model, opening_state)
    # Preserve the existing Team Stats contract and embed the model in that
    # same latest.json. No separate browser fetch is required.
    existing = json.loads(args.output.read_text(encoding="utf-8"))
    if not isinstance(existing, dict) or not existing.get("success"):
        raise ValueError("A successful NCAAB Team Stats manifest is required")
    existing["cbbModel"] = payload
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as f:
        json.dump(existing, f, allow_nan=False, separators=(",", ":"))
    os.replace(f.name, args.output)
    print(f"Published input snapshot prepared: {len(payload['games'])} games; {payload['status']}")


if __name__ == "__main__":
    main()

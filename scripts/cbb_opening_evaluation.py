"""Bind alerts to this exact PropLine receipt and its new opening rows."""

import copy
from collections import Counter, defaultdict

from cbb_poll import MARKETS, canonical, digest, stamp

POLICY = "CBB-locked-3-first-quote-v1"


def verify_receipt(state, expected):
    env = state["cbb_receipt"]
    data = env["data"]
    poll = data["poll"]
    if (
        state["schema_version"] != 1
        or env["id"] != expected
        or digest(data) != expected
        or digest({k: state["markets"][k] for k in data["new_ids"]})
        != data["opening_digest"]
        or poll["complete"] is not True
        or poll["including_ot"] is not True
        or set(poll["markets"]) != set(MARKETS)
        or type(poll["sequence"]) is not int
    ):
        raise ValueError("Wrong CBB receipt")
    return data


def merge_aliases(defaults, supplied):
    aliases = dict(defaults)
    for label, team_id in supplied.items():
        if type(team_id) is not int or team_id <= 0:
            raise ValueError("Invalid ESPN identity")
        if label in defaults and defaults[label] != team_id:
            aliases.pop(label, None)
        else:
            aliases[label] = team_id
    return aliases


def fixture_index(games, aliases, events):
    pairs = defaultdict(list)
    for g in games.values():
        pairs[tuple(sorted((g["home_id"], g["away_id"])))].append(g)
    matches = {}
    for event in events:
        h, a = aliases.get(event["home_team"]), aliases.get(event["away_team"])
        if not h or not a or h == a:
            continue
        group = pairs[tuple(sorted((h, a)))]
        candidates = [
            g["game_id"]
            for g in group
            if abs((stamp(g["tipoff"]) - stamp(event["commence_time"])).total_seconds())
            <= 900
        ]
        if len(candidates) == 1:
            matches[event["id"]] = candidates[0]
    return matches


def new_markets(data, state, matches, resolved):
    events = {e["id"]: e for e in data["poll"]["events"]}
    index = {}
    for aid in data["new_ids"]:
        row = state["markets"][aid]
        eid = row["event_id"]
        event = events.get(eid)
        if (
            row["alert_id"] != aid
            or row["sport"] != "ncaab"
            or row["period"] != "full_game"
            or row["market"] not in {"spread", "moneyline", "total"}
            or row["status"] == "baseline"
            or row["first_observed_at"] != state["updated_at"]
            or not event
            or row["away_team"] != event["away_team"]
            or row["home_team"] != event["home_team"]
            or stamp(row["start_time"]) != stamp(event["commence_time"])
        ):
            raise ValueError("Market does not belong to this panel")
        if not matches.get(eid) or resolved.get(aid, matches[eid]) != matches[eid]:
            continue
        key = eid, canonical(row["bookmaker"]), row["market"]
        index[key] = None if key in index else row
    return {k: v for k, v in index.items() if v is not None}


def side_openings(poll, openings):
    """Overlay immutable first quotes. Keep other observations for team history only."""
    snapshot = copy.deepcopy(poll)
    eligible = set()
    for event in snapshot["events"]:
        for book in event["bookmakers"]:
            for market in book["markets"]:
                key = event["id"], book["key"], MARKETS[market["key"]]
                row = openings.get(key)
                if not row:
                    continue
                quote = row["quote"]
                market["outcomes"] = [
                    dict(
                        name=event[side + "_team"],
                        price=quote[side]["price"],
                        point=quote[side].get("line"),
                    )
                    for side in ("home", "away")
                ]
                eligible.add(key)
    return snapshot, eligible


def total_quote(row, game, observed):
    over, under = row["quote"]["over"], row["quote"]["under"]
    if over["line"] != under["line"]:
        raise ValueError("Unpaired total")
    return {
        **{k: game[k] for k in ("game_id", "home_id", "away_id", "tipoff", "neutral")},
        "market": "full_game_total_including_ot",
        "status": "pregame",
        "main": True,
        "is_opening": True,
        "observed_at": observed,
        "book": canonical(row["bookmaker"]),
        "total": over["line"],
        "over_price": over["price"],
        "under_price": under["price"],
    }


def evaluate(model, state, data, aliases, resolved):
    poll = data["poll"]
    seen = stamp(poll["observed_at"])
    matches = fixture_index(model.totals.board["games"], aliases, poll["events"])
    new = new_markets(data, state, matches, resolved)
    counts = Counter(
        openings=len(data["new_ids"]), unmatched=len(data["new_ids"]) - len(new)
    )
    alerts = []
    for (eid, book, kind), row in sorted(new.items()):
        if kind != "total":
            continue
        try:
            game = model.project(matches[eid])
            q = total_quote(row, game, poll["observed_at"])
            result = model.total(q)
        except (ValueError, KeyError, TypeError):
            counts["invalid_total"] += 1
            continue
        alerts.extend(result["alerts"])
        counts["total_" + result["reason"]] += 1

    snapshot, eligible = side_openings(poll, new)
    result = model.sides(snapshot, openings=eligible)
    if result["version"] != POLICY:
        raise ValueError("Wrong CBB decision policy")
    alerts.extend(result["alerts"])
    counts.update(result["reasons"])
    counts["matched_games"] = result.get("matched", 0)
    counts["registered_books"] = result["registered_books"]

    titles = {b["key"]: b.get("title") for e in poll["events"] for b in e["bookmakers"]}
    titles.update(
        {canonical(row["bookmaker"]): row["bookmaker_title"] for row in new.values()}
    )
    old_lines = defaultdict(set)
    for row in state["markets"].values():
        if (
            row.get("sport") == "ncaab"
            and row.get("market") == "total"
            and row.get("quote")
        ):
            old_lines[matches.get(row["event_id"])].add(row["quote"]["over"]["line"])
    out = []
    for alert in alerts:
        gid = alert["game_id"]
        game = model.project(gid)
        # Lock the outbound boundary, including the secondary route.
        if (
            (alert["market"], alert["category"], alert["rule"])
            not in {
                ("total", "total", "combined"),
                ("spread", "spread", "F_AND"),
                ("spread", "underdog_spread", "dog"),
            }
            or alert["orders"] is not False
            or alert["paper_only"] is not True
        ):
            raise ValueError("Unexpected CBB output")
        if (
            stamp(alert["at"]) != seen
            or stamp(alert.get("first_at", alert["at"])) != seen
            or (
                alert["rule"] == "dog" and (alert["line"] <= 0 or alert["price"] < -150)
            )
        ):
            raise ValueError("Unexpected CBB opening terms")
        starts = [
            stamp(e["commence_time"])
            for e in poll["events"]
            if matches.get(e["id"]) == gid
        ]
        if len(starts) != 1:
            counts["ambiguous_fixture"] += 1
            continue
        out.append(
            {
                "alert": alert,
                "game": game,
                "title": titles.get(alert["book"]),
                "legacy_lines": sorted(old_lines[gid]),
                "provider_tip": starts[0].isoformat(),
            }
        )
    return out, counts

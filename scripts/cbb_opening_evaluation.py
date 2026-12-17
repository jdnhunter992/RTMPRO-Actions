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



def _opening_details(model, state, data, matches, new):
    rows = []
    index = {}
    events = {event["id"]: event for event in data["poll"]["events"]}
    for aid in data["new_ids"]:
        row = state["markets"].get(aid)
        if not row:
            continue
        eid = row.get("event_id")
        book = canonical(row.get("bookmaker", "unknown"))
        kind = row.get("market", "unknown")
        game_id = matches.get(eid)
        event = events.get(eid, {})
        quote = row.get("quote") or {}
        if kind == "total":
            over, under = quote.get("over", {}), quote.get("under", {})
            quoted = f"Over {over.get('line', '?')} ({over.get('price', '?')}) / Under {under.get('line', '?')} ({under.get('price', '?')})"
        elif kind == "spread":
            away, home = quote.get("away", {}), quote.get("home", {})
            quoted = f"{row.get('away_team', 'Away')} {away.get('line', '?')} ({away.get('price', '?')}) / {row.get('home_team', 'Home')} {home.get('line', '?')} ({home.get('price', '?')})"
        else:
            away, home = quote.get("away", {}), quote.get("home", {})
            quoted = f"{row.get('away_team', 'Away')} ML {away.get('price', '?')} / {row.get('home_team', 'Home')} ML {home.get('price', '?')}"
        projection = None
        projection_error = None
        if game_id:
            try:
                g = model.project(game_id)
                projection = {
                    k: g[k]
                    for k in (
                        "away", "home", "away_score", "home_score",
                        "total", "home_spread", "away_spread",
                    )
                }
            except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
                # One bad matchup must not abort evaluation of the whole receipt.
                projection_error = type(exc).__name__
        entry = {
            "game_id": game_id, "event_id": eid,
            "away": row.get("away_team", event.get("away_team", "Away")),
            "home": row.get("home_team", event.get("home_team", "Home")),
            "book": book, "book_title": row.get("bookmaker_title", book),
            "market": kind, "quote": quoted, "projection": projection,
            "_quote": quote, "_projection_error": projection_error,
            "decision": "PASS",
            "reason": "No qualifying alert was selected."
        }
        key = (eid, book, kind)
        if not game_id:
            entry["reason"] = "No unique supported matchup was found; projection unavailable."
        elif key not in new:
            entry["reason"] = "Not eligible for evaluation: unmatched, ambiguous, incomplete, or not a usable full-game main opening."
        rows.append(entry)
        index[key] = entry if key not in index else None
    return rows, index


def evaluate(model, state, data, aliases, resolved, *, audit=None):
    poll = data["poll"]
    seen = stamp(poll["observed_at"])
    matches = fixture_index(model.totals.board["games"], aliases, poll["events"])
    new = new_markets(data, state, matches, resolved)
    audit_rows, audit_index = _opening_details(model, state, data, matches, new)
    counts = Counter(
        openings=len(data["new_ids"]), unmatched=len(data["new_ids"]) - len(new)
    )
    alerts = []
    for (eid, book, kind), row in sorted(new.items()):
        if kind != "total":
            continue
        entry = audit_index.get((eid, book, kind))
        try:
            game = model.project(matches[eid])
            q = total_quote(row, game, poll["observed_at"])
            diagnostic = model.totals.evaluate(q, rule="combined", live=True)
            result = model.total(q)
        except (ValueError, KeyError, TypeError) as exc:
            counts["invalid_total"] += 1
            if entry is not None:
                if entry.get("_projection_error"):
                    entry["reason"] = (
                        f"Projection unavailable ({entry['_projection_error']}); "
                        "no total decision was made."
                    )
                elif isinstance(exc, ValueError) and str(exc) == "Review two-sided book margin":
                    entry["reason"] = (
                        "Quote rejected: combined implied probability exceeds the 120% limit "
                        "(book margin is above 20%); no total decision was made."
                    )
                elif isinstance(exc, ValueError) and str(exc) == "Use American odds":
                    entry["reason"] = "Quote rejected: prices must be valid American odds."
                elif isinstance(exc, ValueError) and str(exc) == "Review total line":
                    entry["reason"] = "Quote rejected: total line is outside the model's supported range."
                else:
                    entry["reason"] = (
                        f"Invalid or unavailable quote ({type(exc).__name__}); "
                        "no total decision was made."
                    )
            continue
        alerts.extend(result["alerts"])
        counts["total_" + result["reason"]] += 1
        if entry is not None:
            if result["alerts"]:
                entry["decision"] = "TAKE"
                entry["reason"] = f"{result['alerts'][0]['side']} passes: gap {diagnostic['gap']:+.1f} points; models agree; primary EV {diagnostic['mixed_ev']:.2%} and robust EV {diagnostic['lower_model_ev']:.2%} meet the combined rule."
            elif result["reason"] == "game_already_flagged":
                entry["reason"] = "Another total for this game was already selected; one total alert per game."
            elif result["reason"] == "already_seen":
                entry["reason"] = "This game and book were already processed; duplicate opening suppressed."
            else:
                failures = []
                if abs(diagnostic["gap"]) < 4:
                    failures.append(f"gap {abs(diagnostic['gap']):.1f} < 4 points")
                if diagnostic.get("signals", {}).get("gap4") != diagnostic.get("signals", {}).get("robust2"):
                    failures.append("model directions do not agree")
                if diagnostic["mixed_ev"] < 0.02:
                    failures.append(f"primary EV {diagnostic['mixed_ev']:.2%} < 2%")
                if diagnostic["lower_model_ev"] < 0.02:
                    failures.append(f"robust EV {diagnostic['lower_model_ev']:.2%} < 2%")
                entry["reason"] = "Combined totals rule failed: " + ("; ".join(failures) or "no side cleared all gates") + "."

    snapshot, eligible = side_openings(poll, new)
    result = model.sides(snapshot, openings=eligible)
    if result["version"] != POLICY:
        raise ValueError("Wrong CBB decision policy")
    alerts.extend(result["alerts"])
    side_alerts = result["alerts"]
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
    if audit is not None:
        selected_spreads = [item["alert"] for item in out if item["alert"]["market"] == "spread"]
        for entry in audit_rows:
            if entry["market"] == "total":
                entry.pop("_row", None)
                entry.pop("_quote", None)
                continue
            related = [a for a in selected_spreads if a["game_id"] == entry["game_id"]]
            if entry["market"] == "spread":
                matching = []
                for alert in related:
                    if alert["book"] != entry["book"]:
                        continue
                    side_key = "home" if alert["team"] == entry["home"] else "away"
                    offered = (entry["_quote"] if "_quote" in entry else {}).get(side_key, {})
                    if offered.get("price") == alert["price"] and offered.get("line") == alert["line"]:
                        matching.append(alert)
                if matching:
                    entry["decision"] = "TAKE"
                    rule = matching[0]["rule"]
                    entry["reason"] = ("F_AND passed: >=1.5-point edge, F_H1/F_SC agreement, and pricing checks." if rule == "F_AND" else "Selected positive-point spread for a qualifying paired underdog signal; no second odds check.")
                elif related:
                    entry["reason"] = f"PASS: one spread per game; selected {related[0]['team']} at {related[0]['book']}."
                else:
                    entry["reason"] = "PASS: no F_AND signal met the 1.5-point edge, F_H1/F_SC agreement and pricing checks, and no routed underdog spread was selected."
            elif entry["market"] == "moneyline":
                entry["reason"] = "PASS as a direct moneyline: this market is signal-only; qualifying underdog signals route to positive-point spreads."
            entry.pop("_row", None)
            entry.pop("_quote", None)
        audit.extend(audit_rows)
    return out, counts

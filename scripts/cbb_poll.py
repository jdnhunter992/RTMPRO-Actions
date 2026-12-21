"""Normalize the existing PropLine league response while both source clocks exist."""

import hashlib
import json
import math
import re
from datetime import datetime, timezone

ALIASES = {
    "bet mgm": "betmgm",
    "bet rivers": "betrivers",
    "fan duel": "fanduel",
    "draft kings": "draftkings",
    "fanatics sportsbook": "fanatics",
    "caesars sportsbook": "williamhill_us",
    "circa sports": "circasports",
    "caesars": "williamhill_us",
    "caesars_sportsbook": "williamhill_us",
    "circa": "circasports",
    "circa_sports": "circasports",
}
MARKETS = {"h2h": "moneyline", "spreads": "spread"}


def canonical(key):
    name = " ".join(str(key).casefold().split())
    if not re.fullmatch(r"[a-z0-9][a-z0-9 ._'+-]{0,79}", name):
        return "propline_" + digest(name)[:32]
    return ALIASES.get(name, name)


def stamp(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not dt.tzinfo:
        raise ValueError("Provider timestamp needs a timezone")
    return dt.astimezone(timezone.utc)


def digest(data):
    return hashlib.sha256(
        json.dumps(
            data, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def unavailable(row):
    flags = (
        "closed",
        "suspended",
        "is_suspended",
        "completed",
        "is_live",
        "is_finished",
        "canceled",
        "cancelled",
        "is_alternate_line",
        "alternate",
        "regulation_only",
    )
    if any(k in row and row[k] is not False for k in flags):
        return True
    if any(
        k in row and row[k] is not True
        for k in (
            "active",
            "available",
            "main",
            "is_main",
            "including_ot",
            "includes_overtime",
        )
    ):
        return True
    return str(row.get("status", "pregame")).lower() not in {
        "open",
        "active",
        "pregame",
        "scheduled",
        "upcoming",
        "pre_game",
        "not_started",
    }


def incomplete(body, size):
    for row in (body, body.get("meta"), body.get("pagination")):
        if not isinstance(row, dict):
            continue
        if (
            row.get("partial")
            or row.get("truncated")
            or row.get("has_more")
            or row.get("next_page")
            or row.get("next_cursor")
            or row.get("next")
            or row.get("complete") is False
            or row.get("success") is False
        ):
            return True
        if any(
            isinstance(row.get(k), int) and row[k] > size
            for k in ("total", "total_count")
        ):
            return True
    return False


def market_quote(book, event, kind, picked, full_game):
    """Return absent, unusable sighting, or the exact pair used by the publisher."""
    markets = [
        m
        for m in book["markets"]
        if m["key"] == kind
        and full_game(m)
        and not m.get("is_alternate_line")
        and not m.get("alternate")
    ]
    if not markets:
        return None
    # The provider can include an empty market shell before prices exist.
    # Explicit suspensions and partial offers always remain sightings.
    if all(m.get("outcomes") == [] and not unavailable(m) for m in markets):
        return None
    blocked = {"key": kind, "suspended": True}
    if len(picked) != 2:
        return dict(blocked, reason="unpaired")
    if unavailable(event) or unavailable(book):
        return dict(blocked, reason="unavailable")
    # Never splice two sides from different markets or infer a nonexistent update.
    sources = [
        m
        for m in markets
        if all(any(c["outcome"] is x for x in m.get("outcomes") or []) for c in picked)
    ]
    if len(sources) != 1:
        return dict(blocked, reason="split")
    source = sources[0]
    sides = [c["outcome"] for c in picked]
    if any(unavailable(row) for row in [source, *sides]):
        return dict(blocked, reason="closed")
    # PropLine can flag a plain two-outcome H2H as non-main. It has no
    # handicap ladder. Explicit alternates are still rejected above.
    if kind != "h2h" and any(
        row.get("is_main_line") is False for row in [source, *sides]
    ):
        return dict(blocked, reason="non_main")
    if kind != "h2h":
        lines = {
            abs(x["point"])
            for m in markets
            for x in m.get("outcomes") or []
            if not unavailable(x)
            and x.get("is_main_line") is not False
            and type(x.get("point")) in (int, float)
        }
        if len(lines) > 1 and not all(c["is_main"] for c in picked):
            return dict(blocked, reason="ambiguous_ladder")
    outcomes = []
    for c in picked:
        price = c["price"]
        if (
            type(price) not in (int, float)
            or not math.isfinite(price)
            or int(price) != price
            or abs(price) < 100
        ):
            return blocked
        name = event[c["side"] + "_team"] if kind in MARKETS else c["side"]
        outcome = {"name": name, "price": int(price)}
        if kind != "h2h":
            if type(c["line"]) not in (int, float) or not math.isfinite(c["line"]):
                return blocked
            outcome["point"] = c["line"]
        elif c["line"] not in (None, 0):
            return blocked
        outcomes.append(outcome)
    updated = source.get("last_update")
    if not updated and all(x.get("last_update") for x in sides):
        updated = min((x["last_update"] for x in sides), key=stamp)
    # Preserve the raw source clocks separately from the receipt timestamp.
    return {"key": kind, "last_update": updated, "outcomes": outcomes}


def exchange_rows(eid, book, raw, event, full_game):
    """Keep individual full-game asks separate from main-line model inputs."""
    if book not in ("novig", "kalshi") or unavailable(raw) or unavailable(event):
        return
    def closed(row):
        return unavailable({k: v for k, v in row.items()
                            if k not in ("alternate", "is_alternate_line", "main", "is_main")})
    offers = {}
    for market in raw["markets"]:
        if market.get("key") != "spreads" or not full_game(market) or closed(market):
            continue
        for o in market.get("outcomes") or []:
            if not isinstance(o, dict) or closed(o):
                continue
            side = next((s for s in ("home", "away") if o.get("name") == event[s + "_team"]), None)
            line, price = o.get("point"), o.get("price")
            if (not side or type(line) not in (int, float) or not -80 <= line <= 80
                    or not (2 * float(line)).is_integer()
                    or type(price) not in (int, float) or not 100 <= abs(price) <= 100000
                    or int(price) != price):
                continue
            try:
                times = [stamp(r["last_update"]) for r in (raw, market, o) if r.get("last_update")]
                if not times or not (market.get("last_update") or o.get("last_update")):
                    continue
            except (AttributeError, TypeError, ValueError, OverflowError):
                continue
            key = side, line
            row = [eid, book, side, line, int(price), min(times).isoformat()]
            if key in offers and offers[key] != row:
                offers[key] = None
            else:
                offers[key] = row
    yield from filter(None, offers.values())


def build_panel(events, clocks, sequence, selected, full_game):
    """The only input is the full, unfiltered response of the existing league request."""
    obs = stamp(clocks["observed_at"])
    if type(sequence) is not int or sequence < 1 or clocks.get("complete") is not True:
        raise ValueError("Missing complete poll or sequence")
    if not 0 <= (obs - stamp(clocks["captured_at"])).total_seconds() <= 60:
        raise ValueError("Invalid feed capture interval")
    exchange = []
    panel, totals, seen = [], [], set()
    for raw in events:
        if raw.get("sport_key", "basketball_ncaab") != "basketball_ncaab":
            raise ValueError("Unexpected league")
        if stamp(raw["commence_time"]) <= obs:
            continue
        eid = str(raw.get("id") or "").strip()
        names = [raw.get("home_team"), raw.get("away_team")]
        if (
            not eid
            or eid in seen
            or not all(names)
            or names[0] == names[1]
            or not isinstance(raw.get("bookmakers"), list)
        ):
            raise ValueError("Missing or duplicate league event")
        seen.add(eid)
        event = {
            "id": eid,
            "sport_key": "basketball_ncaab",
            "home_team": names[0],
            "away_team": names[1],
            "commence_time": raw["commence_time"],
            "bookmakers": [],
        }
        if unavailable(raw):
            event["suspended"] = True
        indexed = {}
        for b in raw["bookmakers"]:
            key = str(b.get("key") or "").strip().lower()
            if not key or not isinstance(b.get("markets"), list):
                raise ValueError("Incomplete operator")
            picks = selected(b, raw)
            total = market_quote(b, raw, "totals", picks["totals"], full_game)
            if total and not total.get("suspended"):
                totals.append([eid, key, total["outcomes"]])
            book = canonical(key)
            if book in indexed:
                indexed[book]["suspended"] = True
                continue
            item = {
                "key": book,
                "title": b.get("title") or key,
                "last_update": b.get("last_update"),
                "markets": [],
            }
            indexed[book] = item
            exchange.extend(exchange_rows(eid, book, b, raw, full_game))
            if unavailable(b):
                item["suspended"] = True
            for kind in MARKETS:
                quote = market_quote(b, raw, kind, picks[kind], full_game)
                if quote:
                    item["markets"].append(quote)
        event["bookmakers"] = list(indexed.values())
        panel.append(event)
    return {
        "poll": {
            "sequence": sequence,
            "events": panel,
            "complete": True,
            "including_ot": True,
            "markets": ["h2h", "spreads"],
            "captured_at": clocks["captured_at"],
            "observed_at": clocks["observed_at"],
        },
        "totals": totals,
        "exchange": exchange,
    }


def attach(state, panel, detection_time):
    """Bind the panel to this run's new openings. Suppress a first enrollment backlog."""
    poll = panel["poll"]
    ids = []
    for aid, row in state["markets"].items():
        if row.get("sport") != "ncaab" or row.get("status") == "baseline":
            continue
        if row.get("first_observed_at") == detection_time.isoformat():
            if row.get("market") in {"spread", "moneyline", "total"}:
                ids.append(aid)
    enrolled = state.get("cbb_model_initialized_at")
    if not enrolled:
        state["cbb_model_initialized_at"] = detection_time.isoformat()
        ids = []
    # Totals are scoped to newly observed IDs only. The side panel includes quiet books.
    keys = {
        (state["markets"][k]["event_id"], state["markets"][k]["bookmaker"])
        for k in ids
        if state["markets"][k]["market"] == "total"
    }
    totals = [r for r in panel["totals"] if (r[0], r[1]) in keys]
    receipt = {
        "poll": poll,
        "new_ids": sorted(ids),
        "totals": totals,
        "exchange": panel.get("exchange", []),
        "opening_digest": digest({k: state["markets"][k] for k in ids}),
    }
    state["cbb_receipt"] = {"id": digest(receipt), "data": receipt}
    return len(ids)


def health(panel):
    from collections import Counter

    keys = {b["key"] for e in panel["poll"]["events"] for b in e["bookmakers"]}
    sides = [
        (b, m)
        for e in panel["poll"]["events"]
        for b in e["bookmakers"]
        for m in b["markets"]
    ]
    available = [
        (b, m) for b, m in sides if not m.get("suspended") and not b.get("suspended")
    ]
    dated = [
        (b, m) for b, m in available if b.get("last_update") and m.get("last_update")
    ]
    print(
        f"CBB coverage: {len(panel['poll']['events'])} upcoming events, {len(keys)} operators, "
        f"{len(panel['totals'])} two-sided totals, {len(sides)} side listings, "
        f"{len(available)} available, {len(dated)} with both provider clocks"
    )
    print(
        "CBB excluded listing counts",
        dict(
            Counter(
                m.get("reason", "bad_terms") for b, m in sides if m.get("suspended")
            )
        ),
    )
    if available and not dated:
        print(
            "::warning::No side quotes have both source clocks. Verify the provider's timestamps."
        )

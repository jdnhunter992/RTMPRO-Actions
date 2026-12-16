"""Compact CBB Pushover messages using ESPN scoreboard team abbreviations."""
import json
from datetime import datetime
from functools import lru_cache
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


@lru_cache(maxsize=8)
def scoreboard(day):
    url = ("https://site.api.espn.com/apis/site/v2/sports/basketball/"
           f"mens-college-basketball/scoreboard?dates={day}&groups=50&limit=500")
    try:
        with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=8) as response:
            events = json.load(response).get("events", [])
        return {str(event["id"]): event for event in events}
    except (OSError, ValueError, KeyError):
        return {}


def team_codes(game):
    tip = datetime.fromisoformat(game["tipoff"].replace("Z", "+00:00"))
    day = tip.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d")
    event = scoreboard(day).get(str(game["game_id"]), {})
    try:
        competitors = event["competitions"][0]["competitors"]
        by_side = {c["homeAway"]: c["team"] for c in competitors}
        if (str(by_side["home"]["id"]) == str(game["home_id"]) and
                str(by_side["away"]["id"]) == str(game["away_id"])):
            return (by_side["away"].get("abbreviation") or game["away"],
                    by_side["home"].get("abbreviation") or game["home"])
    except (KeyError, IndexError, TypeError):
        pass
    return game["away"], game["home"]


def format_alert(game, result, book, codes):
    away, home = codes
    return (f"{away} vs {home}\n"
            f'{result["side"].lower()} {result["line"]} ({result["price"]:+}) {book}\n'
            f'Model: {away} {game["away_score"]:.0f} - {home} {game["home_score"]:.0f}\n'
            f'Edge: {abs(result["gap"]):.1f} points ({result["lower_model_ev"]:+.2%} EV)')

"""Compact CBB Pushover messages. No price lookup during formatting."""

from datetime import datetime
from zoneinfo import ZoneInfo

BOOKS = {
    "draftkings": "DraftKings",
    "fanduel": "FanDuel",
    "betmgm": "BetMGM",
    "betrivers": "BetRivers",
    "williamhill_us": "Caesars",
    "fanatics": "Fanatics",
    "circasports": "Circa",
    "miseojeu": "Mise-o-jeu",
    "novig": "Novig",
    "kalshi": "Kalshi",
}


def format_alert(game, result, book=None, codes=None):
    away, home = codes or (game["away"], game["home"])
    title = f"{away} vs {home}"
    name = book or BOOKS.get(result["book"], result["book"])
    line, price = result["line"], result["price"]
    if result["category"] == "total":
        play = f"{result['side'].title()} {line:g} ({price:+d}) {name}"
        info = (
            f"Total {game['total']:.2f} | Edge {abs(result['gap']):.1f} pts"
            f" ({result['lower_model_ev']:+.2%} EV)"
        )
    else:
        dog = result["category"] == "underdog_spread"
        label = "Underdog spread" if dog else "Spread"
        play = f"{label} | {result['team']} {line:+g} ({price:+d}) {name}"
        fair = game["home_spread" if result["side"] == "HOME" else "away_spread"]
        info = f"Model line {result['team']} {fair:+.2f}"
        if not dog:
            info += f" | Edge {line - fair:+.1f} pts"
    when = datetime.fromisoformat(result["at"].replace("Z", "+00:00")).astimezone(
        ZoneInfo("America/New_York")
    )
    return (
        f"{title}\n{play}\n"
        f"Model {away} {game['away_score']:.1f} - {home} {game['home_score']:.1f}\n"
        f"{info}\nFirst quote · {when:%b %d %I:%M %p} ET"
    )

"""Exercise all three production CBB decisions and deliver labeled test alerts."""

import json
import os
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

MODEL_DIR = Path(os.environ["CBB_MODEL_DIR"])
sys.path.insert(0, str(MODEL_DIR))
sys.path.insert(0, str(Path("app-model/models/cbb-opening").resolve()))
from first_receipt import OpeningModel
from test_first_receipt import dog, polls
from cbb_alert_format import format_alert


def remap(pair, game):
    for snapshot in pair[:2]:
        for event in snapshot["events"]:
            old_home, old_away = event["home_team"], event["away_team"]
            event.update(home_team=game["home"], away_team=game["away"], commence_time=game["tipoff"])
            for bookmaker in event["bookmakers"]:
                for market in bookmaker["markets"]:
                    for outcome in market["outcomes"]:
                        outcome["name"] = game["home"] if outcome["name"] == old_home else game["away"]
    return pair


def send(title, message):
    data = urllib.parse.urlencode({"token": os.environ["PUSHOVER_APP_TOKEN"], "user": os.environ["PUSHOVER_USER_KEY"], "title": "TEST · " + title, "message": message}).encode()
    req = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data, method="POST")
    with urllib.request.urlopen(req, timeout=20) as response:
        if json.load(response).get("status") != 1:
            raise RuntimeError("Pushover rejected test message")


def main():
    boards = Path(os.environ["RUNNER_TEMP"]) / "board"
    data = json.loads((boards / "projections.json").read_text())
    today = os.environ["CBB_TEST_DATE"]
    games = [g for g in data["games"] if g["tipoff"][:10] == today]
    if not games:
        raise SystemExit(f"No CBB games in refreshed projections for {today}")
    print("Today's projections", json.dumps([{k:g[k] for k in ("away","home","away_score","home_score","total","home_spread")} for g in games]))
    selected = {}
    for kind in ("total", "spread", "underdog_spread"):
        for game in games:
            with tempfile.TemporaryDirectory() as state:
                model = OpeningModel(state, boards=boards, timely=False, aliases={game["home"]:game["home_id"],game["away"]:game["away_id"]})
                projection = model.project(game["game_id"])
                if kind == "total":
                    q = json.loads((MODEL_DIR / "example.json").read_text())
                    q.update({k:projection[k] for k in ("game_id","home_id","away_id","tipoff","neutral")})
                    q.update(observed_at=data["generated_at"],total=round((projection["total"]-12)*2)/2)
                    alerts = model.total(q)["alerts"]
                    if alerts:
                        selected[kind]=(alerts[0],projection)
                        break
                else:
                    pair=remap(dog() if kind=="underdog_spread" else polls(),game)
                    model.sides(pair[0])
                    openings={(e["id"],"draftkings",m) for e in pair[1]["events"] for m in ("spread","moneyline")}
                    alerts=model.sides(pair[1],openings=openings)["alerts"]
                    alert=next((a for a in alerts if a["category"]==kind),None)
                    if alert:
                        selected[kind]=(alert,projection)
                        break
        if kind not in selected:
            raise SystemExit(f"No qualifying {kind} test quote found across today's games")
    if len(selected)!=3:
        raise SystemExit("Did not produce all three threshold alerts")
    for category,(alert,projection) in selected.items():
        title,message=format_alert(projection,alert,"TEST · DraftKings").split("\n",1)
        send(title,message)
        print(f"Pushover TEST accepted: {category} {title} | {message.splitlines()[0]}")


if __name__=="__main__":
    main()

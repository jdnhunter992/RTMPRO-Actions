"""Evaluate first-observed CBB totals with the supplied model and push signals."""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, os.environ["CBB_MODEL_DIR"])
from cbb import Model
from cbb_opening_evaluation import evaluate_opening

board, state_path, matches_path = map(Path, sys.argv[1:4])
model = Model(board)
state = json.loads(state_path.read_text())["markets"]
matches = json.loads(matches_path.read_text())
ids = set(filter(None, os.environ["ALERT_IDS"].split(",")))
token, user = os.environ["PUSHOVER_APP_TOKEN"], os.environ["PUSHOVER_USER_KEY"]
if not token or not user or not ids:
    raise ValueError("Missing notification configuration or alert IDs")
seen_games = set()
counts = {"sent": 0, "pass": 0, "unmatched": 0, "invalid_or_stale": 0, "duplicate": 0}
for aid in sorted(ids, key=lambda x: (state.get(x, {}).get("first_observed_at") or "", x)):
    row = state.get(aid)
    if not row or row.get("sport") != "ncaab" or row.get("market") != "total" or aid not in matches:
        counts["unmatched"] += 1
        continue
    game = model.project(matches[aid])
    q = dict(game_id=game["game_id"], home_id=game["home_id"], away_id=game["away_id"],
             tipoff=game["tipoff"], neutral=game["neutral"],
             market="full_game_total_including_ot", status="pregame", main=True,
             observed_at=row["first_observed_at"], book=row["bookmaker_title"],
             total=row["quote"]["over"]["line"], over_price=row["quote"]["over"]["price"],
             under_price=row["quote"]["under"]["price"])
    try:
        result = evaluate_opening(model, q)
    except (ValueError, KeyError, TypeError):
        counts["invalid_or_stale"] += 1
        continue
    if result["side"] == "PASS":
        counts["pass"] += 1
        continue
    if game["game_id"] in seen_games:
        counts["duplicate"] += 1
        continue
    message = (f'{game["away"]} at {game["home"]}\n'
               f'{result["side"]} {result["line"]} ({result["price"]:+}) · {q["book"]}\n'
               f'Model: {game["away_score"]:.1f} – {game["home_score"]:.1f}\n'
               f'Total {game["total"]:.1f} · gap {result["gap"]:+.1f}\n'
               f'Lower modeled EV {result["lower_model_ev"]:.2%}\n' 
               'Opening price may have changed. Check the book.'))
    data = urllib.parse.urlencode(dict(token=token, user=user, title="RTM PRO CBB opening total",
                                        message=message)).encode()
    request = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if json.load(response).get("status") != 1:
                raise RuntimeError("Pushover rejected message")
    except Exception:
        raise RuntimeError("Pushover delivery failed") from None
    seen_games.add(game["game_id"])
    counts["sent"] += 1
print(json.dumps(counts))
if counts["unmatched"] or counts["invalid_or_stale"]:
    print("Some markets were skipped because identity, timing, or inputs could not be verified.")

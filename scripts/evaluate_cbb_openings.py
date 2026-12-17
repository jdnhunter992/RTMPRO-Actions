"""Evaluate first-observed CBB totals with the supplied model and push signals."""
import json
import os
import sys
import urllib.parse
import urllib.request
from urllib.error import HTTPError
from pathlib import Path

sys.path.insert(0, os.environ["CBB_MODEL_DIR"])
from cbb import Model
from alert_ledger import Ledger
from cbb_opening_evaluation import evaluate_opening
from cbb_alert_format import format_alert

board, state_path, matches_path = map(Path, sys.argv[1:4])
model = Model(board)
state = json.loads(state_path.read_text())["markets"]
matches = json.loads(matches_path.read_text())
ids = set(filter(None, os.environ["ALERT_IDS"].split(",")))
token, user = os.environ["PUSHOVER_APP_TOKEN"], os.environ["PUSHOVER_USER_KEY"]
if not token or not user or not ids:
    raise ValueError("Missing notification configuration or alert IDs")
ledger = Ledger()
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
    claim = ledger.claim(game, result)
    if claim is None:
        counts["duplicate"] += 1
        continue
    message = format_alert(game, result, q["book"], (game["away"], game["home"]))
    title, message = message.split("\n", 1)
    data = urllib.parse.urlencode(dict(token=token, user=user, title=title, message=message)).encode()
    request = urllib.request.Request("https://api.pushover.net/1/messages.json", data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            accepted = json.load(response).get("status") == 1
    except HTTPError as exc:
        # A definite rejection can be retried. An ambiguous timeout keeps
        # the claim to avoid sending twice after an accepted request.
        if 400 <= exc.code < 500 and exc.code != 408:
            ledger.release(claim)
        raise RuntimeError("Pushover delivery failed") from None
    except Exception:
        raise RuntimeError("Pushover delivery outcome unknown; claim retained") from None
    if not accepted:
        ledger.release(claim)
        raise RuntimeError("Pushover rejected notification")
    counts["sent"] += 1
print(json.dumps(counts))
if counts["unmatched"] or counts["invalid_or_stale"]:
    print("Some markets were skipped because identity, timing, or inputs could not be verified.")

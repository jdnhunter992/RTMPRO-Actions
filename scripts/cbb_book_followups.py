"""Follow qualifying CBB alerts to exact-line openings at selected books."""
import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from alert_ledger import game_key
from cbb_poll import canonical, stamp

BOOKS = {"fliff", "novig", "kalshi", "courtside", "polymarket", "polymarket_us"}


def register(root, queue, matches, aliases, events):
    path = root / "followups.json"
    watches = json.loads(path.read_text()) if path.exists() else {}
    home_ids = {e["id"]: aliases.get(e["home_team"]) for e in events}
    inverse = {}
    for eid, gid in matches.items():
        inverse.setdefault(gid, []).append(eid)
    for item in queue:
        a, g = item["alert"], item["game"]
        ids = inverse.get(a["game_id"], [])
        if len(ids) != 1:
            continue
        key = game_key(a["game_id"], a["market"])
        watches.setdefault(key, {"alert": a, "game": g, "event_id": ids[0], "provider_home_id": home_ids.get(ids[0])})
    path.write_text(json.dumps(watches, separators=(",", ":")))


def followups(root, state, ledger, send):
    path = root / "followups.json"
    if not path.exists():
        return
    watches = json.loads(path.read_text())
    status, file = ledger.request("GET", f"contents/{__import__('alert_ledger').PATH}?ref={__import__('alert_ledger').BRANCH}")
    if status == 404:
        return
    if status != 200:
        raise RuntimeError("Cannot read alert delivery ledger")
    claims = json.loads(base64.b64decode(file["content"]))["claims"]
    now = datetime.now(UTC)
    for key, watch in list(watches.items()):
        a, g = watch["alert"], watch["game"]
        if stamp(g["tipoff"]) <= now:
            del watches[key]
            continue
        # The original notification must have a delivery claim.
        if key not in claims:
            continue
        for row in state["markets"].values():
            book = canonical(row.get("bookmaker", ""))
            if (book not in BOOKS or row.get("sport") != "ncaab"
                or row.get("event_id") != watch["event_id"]
                or row.get("market") != a["market"] or not row.get("first_observed_at")
                or stamp(row["first_observed_at"]) < stamp(a["at"])):
                continue
            side = a["side"].lower()
            if a["market"] == "spread":
                # Resolve using the projected team name where possible; provider
                # orientation can differ for neutral-site fixtures.
                team = a.get("team")
                home_id = watch.get("provider_home_id")
                if not home_id:
                    continue
                if team == g["home"]:
                    side = "home" if home_id == g["home_id"] else "away"
                elif team == g["away"]:
                    side = "away" if home_id == g["home_id"] else "home"
                else:
                    continue
            quote = (row.get("quote") or {}).get(side, {})
            if quote.get("line") != a["line"] or quote.get("price") is None:
                continue
            if book == a["book"]:
                continue
            normalized = "polymarket" if book == "polymarket_us" else book
            raw = json.dumps(["cbb-followup", key, normalized], separators=(",", ":"))
            followkey = hashlib.sha256(raw.encode()).hexdigest()
            owner = str(uuid.uuid4())
            entry = {"owner": owner, "expires_at": (stamp(g["tipoff"])+timedelta(days=7)).isoformat()}
            if not ledger.change(followkey, entry=entry):
                continue
            title = f"{g['away']} vs {g['home']}"
            label = (f"{a['side']} {a['line']}" if a["market"] == "total"
                     else f"{a.get('team', a['side'])} {a['line']:+g}")
            try:
                ok = send(title, f"{label} ({quote['price']:+}) {row.get('bookmaker_title') or book}\nPreviously alerted market is now open.")
            except Exception:
                # Ambiguous delivery retains the claim to prevent duplicates.
                continue
            if not ok:
                ledger.release((followkey, owner))
    path.write_text(json.dumps(watches, separators=(",", ":")))

"""Follow qualifying CBB alerts to exact-line openings at selected books."""
from collections import Counter
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from alert_ledger import game_key
from cbb_poll import canonical, stamp

BOOKS = {"fliff", "novig", "kalshi", "courtside", "polymarket", "polymarket_us"}


def prepare_followup_candidates(queue, matches, aliases, events):
    """Save context with each pending alert, without authorizing a follow-up."""
    home_ids = {e["id"]: aliases.get(e["home_team"]) for e in events}
    inverse = {}
    for eid, gid in matches.items():
        inverse.setdefault(gid, []).append(eid)
    for item in queue:
        ids = inverse.get(item["alert"]["game_id"], [])
        if len(ids) == 1:
            item["followup_context"] = {
                "event_id": ids[0], "provider_home_id": home_ids.get(ids[0]),
            }


def register_accepted(root, accepted):
    path = root / "followups.json"
    watches = json.loads(path.read_text()) if path.exists() else {}
    # Old watches tracked queued candidates, not confirmed API acceptance.
    watches = {key: watch for key, watch in watches.items() if watch.get("accepted_at")}
    for item, accepted_at in accepted:
        context = item.get("followup_context")
        if context is None:
            continue
        a, g = item["alert"], item["game"]
        key = game_key(a["game_id"], a["market"])
        watches[key] = {"alert": a, "game": g, "accepted_at": accepted_at, **context}
    path.write_text(json.dumps(watches, separators=(",", ":")))


def followups(root, state, ledger, send):
    path = root / "followups.json"
    counts = Counter(followup_attempted=0, followup_accepted=0,
                     followup_rejected=0, followup_unknown=0)
    if not path.exists():
        return counts
    watches = json.loads(path.read_text())
    now = datetime.now(UTC)
    for key, watch in list(watches.items()):
        a, g = watch["alert"], watch["game"]
        if stamp(g["tipoff"]) <= now or not watch.get("accepted_at"):
            del watches[key]
            continue
        accepted_at = stamp(watch["accepted_at"])
        for row in state["markets"].values():
            book = canonical(row.get("bookmaker", ""))
            if (book not in BOOKS or row.get("sport") != "ncaab"
                or row.get("event_id") != watch["event_id"]
                or row.get("market") != a["market"] or row.get("period") != "full_game"
                or row.get("status") == "baseline" or not row.get("first_observed_at")
                or not accepted_at < stamp(row["first_observed_at"]) < stamp(g["tipoff"])):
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
            normalized = "polymarket" if book == "polymarket_us" else book
            primary_book = canonical(a["book"])
            if normalized == ("polymarket" if primary_book == "polymarket_us" else primary_book):
                continue
            raw = json.dumps(["cbb-followup", key, normalized], separators=(",", ":"))
            followkey = hashlib.sha256(raw.encode()).hexdigest()
            owner = str(uuid.uuid4())
            entry = {"owner": owner, "expires_at": (stamp(g["tipoff"])+timedelta(days=7)).isoformat()}
            if not ledger.change(followkey, entry=entry):
                continue
            title = f"{g['away']} vs {g['home']}"
            label = (f"{a['side']} {a['line']}" if a["market"] == "total"
                     else f"{a.get('team', a['side'])} {a['line']:+g}")
            counts["followup_attempted"] += 1
            try:
                ok = send(title, f"{label} ({quote['price']:+}) {row.get('bookmaker_title') or book}\nPreviously alerted market is now open.")
            except Exception:
                # Ambiguous delivery retains the claim to prevent duplicates.
                counts["followup_unknown"] += 1
                continue
            if ok:
                counts["followup_accepted"] += 1
            else:
                counts["followup_rejected"] += 1
                ledger.release((followkey, owner))
    path.write_text(json.dumps(watches, separators=(",", ":")))
    return counts

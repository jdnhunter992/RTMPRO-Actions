"""Read-only diagnostic. Report only aggregate counts and public market schema."""
import os
import json
import tempfile
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cbb_state import StateStore, key_material
from cbb_fills import api

if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        state = StateStore(work, os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"], key_material())
        path = state.restore() / "exchange-watches.json"
        print("::notice::Active watch count", len(json.loads(path.read_text())) if path.exists() else 0)
    key = load_pem_private_key(os.environ["PRIVATE_KEY"].encode(),None)
    def get(path, **params):
        return api("NOVIG", "/v3/"+path, params, os.environ["KEY_ID"], key)
    leagues = [x for x in get("types/leagues") if "NCAA" in x or "CBB" in x]
    print("::notice::College leagues", leagues)
    for league in leagues:
        if league not in ("NCAAB","NCAAM","NCAAMB","CBB","NCAAMBB"):
            continue
        events = get("catalog/events", league=league, status="OPEN_PREGAME")["items"]
        markets = get("catalog/markets", league=league, eventStatus="OPEN_PREGAME", limit=500)["items"]
        print("::notice::Public event sample", str(events[0]["description"])[:90] if events else "empty",
              sorted({m["marketType"] for m in markets})[:15])
        for m in markets:
            if "SPREAD" in m["marketType"] and m["status"]=="OPEN":
                book = get("catalog/markets/"+m["marketId"]+"/book")
                print("::notice::Book read",m["marketType"],m["strike"],m["fee"]["preGame"],
                      [(o["side"], o["name"]) for o in m["outcomes"]],len(book["orders"]))
                break

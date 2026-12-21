"""Process one current validated watch snapshot. Default to read-only planning."""
from collections import Counter
from datetime import UTC, datetime
import json
import os
import tempfile

from alert_ledger import Ledger
from cbb_depth import scan, depth, K, SERIES, Contract
from cbb_preflight import access
from decimal import Decimal as D
from cbb_execution import execute
from cbb_state import StateStore, key_material
from cbb_poll import stamp
from evaluate_cbb_openings import pushover


def authorized():
    # The repository switch must be enabled on a first attempt from main.
    return (os.getenv("CBB_MODE") == "live" and os.getenv("CBB_ARMED") == "true"
            and os.getenv("GITHUB_REF") == "refs/heads/main"
            and os.getenv("GITHUB_RUN_ATTEMPT") == "1"
            and bool(os.getenv("CBB_RECEIPT_ID")))


def kalshi_control():
    # Independent read-only smoke test, outside the set of eligible picks.
    _, read = access("kalshi")
    rows = read(K+"/markets", dict(series_ticker=SERIES,status="open",limit=10))["markets"]
    for row in rows:
        if row["status"] == "active":
            c = Contract("kalshi",row["ticker"],"yes","no",D(0),D(".07"),D(".01"),datetime.now(UTC))
            depth(c,read)
            print("::notice::Kalshi CBB order book read succeeded")
            return
    print("::warning::No active control market")


def quote_alert(item, contract, plan, ledger):
    # Share the feed notification claim so both sources cannot alert twice.
    a,g = item["alert"],item["game"]
    claim = ledger.claim_opening(g,a)
    if claim is None:
        return
    text = (f"{contract.venue.title()} | {a['team']} {contract.line:+f}\n"
            f"Displayed depth covers {plan.quantity} contracts at {plan.quote.price} "
            f"(estimated ${plan.cost_with_fees} with fees).\nNo order placed.")
    if not pushover(f"CBB depth matched | {g['away']} vs {g['home']}", text):
        ledger.release(claim)
        raise RuntimeError("Push rejected")


def process(store, submit=False):
    root = store.restore()
    path = root/"exchange-watches.json"
    watches = json.loads(path.read_text()) if path.exists() else {}
    receipt = json.loads((root/"receipt.json").read_text())
    counts = Counter(watches=len(watches))
    active = submit and authorized() and receipt["id"] == os.environ["CBB_RECEIPT_ID"]
    if os.getenv("CBB_PHASE") == "current":
        print("::notice::CBB order submission " + ("enabled" if active else "disabled"))
        if os.getenv("CBB_MODE") == "live" and not active:
            raise RuntimeError("Live receipt not authorized or not current")
    phase = os.getenv("CBB_PHASE")
    notify = phase in ("early","current") and os.getenv("CBB_MODE") == "paper"
    ledger = Ledger() if active or notify else None
    for gid,item in watches.items():
        if notify and phase == "current" and item["alert"].get("sequence") != receipt["sequence"]:
            continue
        def ready():
            return (active and authorized() and item.get("validated_poll")==receipt["sequence"]
                    and 0 <= (datetime.now(UTC)-stamp(item["checked_at"])).total_seconds() <= 300)
        results = scan(item,counts)
        if not results:
            continue
        if notify and item.get("start_notified"):
            quote_alert(item,*results[0],ledger)
        if not ready():
            counts["paper_ready"] += 1
            continue
        c,_ = results[0]
        journal = root/("order-"+str(int(gid))+".json")
        if journal.exists():
            prior = json.loads(journal.read_text())
            if prior["status"] not in ("empty","wait") or prior["sequence"] >= receipt["sequence"]:
                counts["held"] += 1
                continue
        def save(record):
            record["sequence"] = receipt["sequence"]
            journal.write_text(json.dumps(record))
            store.save()
        status = execute(item,c,ledger,save,ready)
        counts[status] += 1
        if status in ("filled","unknown","empty"):
            r = json.loads(journal.read_text())
            label = {"filled":"Full fill confirmed","unknown":"Order uncertain — check account",
                     "empty":"No fill — still watching"}[status]
            text = (f"{c.venue.title()} | {item['alert']['team']} {c.line:+f}\n"
                    f"Requested {r['quantity']} contracts at limit {r['limit']}. "
                    f"Estimated maximum cost ${r['max_cost']}.\nReference {r['client']}")
            if not pushover("CBB | "+label,text):
                raise RuntimeError("Pushover failure")
    print("::notice::CBB depth scan",dict(counts))


def main():
    with tempfile.TemporaryDirectory() as work:
        store = StateStore(work,os.environ["GITHUB_REPOSITORY"],os.environ["GH_TOKEN"],key_material())
        if os.getenv("CBB_CONTROL") == "yes":
            kalshi_control()
        process(store,submit=authorized() and os.getenv("CBB_PHASE") == "current")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"::error::CBB book scan stopped ({type(exc).__name__}). Check account before any manual retry.")
        raise SystemExit(1)

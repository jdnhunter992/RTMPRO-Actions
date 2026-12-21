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
from cbb_funding import retry_allowed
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
        journal = root/("order-"+str(int(gid))+".json")
        old = json.loads(journal.read_text()) if journal.exists() else {}
        target = None
        if (old.get("status") == "unknown" and old.get("venue") == "kalshi"
                and old.get("time") == "2026-12-21T21:43:33.298802+00:00"):
            target = old["market"]
        results = scan(item,counts,only_market=target) if target else scan(item,counts)
        if target:
            print("::notice::SMU exact strike qualified",bool(results),"current",ready())
        if not results:
            continue
        if notify and item.get("start_notified"):
            quote_alert(item,*results[0],ledger)
        if not ready():
            counts["paper_ready"] += 1
            continue
        c,_ = results[0]
        retry = None
        if journal.exists():
            prior = json.loads(journal.read_text())
            candidate = next((x for x,_ in results if retry_allowed(prior,x)),None)
            if candidate is not None and prior["sequence"] < receipt["sequence"]:
                c = candidate
                retry = prior
            elif prior["status"] not in ("empty","wait") or prior["sequence"] >= receipt["sequence"]:
                counts["held"] += 1
                continue
        def save(record):
            record["sequence"] = receipt["sequence"]
            journal.write_text(json.dumps(record))
            store.save()
        status = execute(item,c,ledger,save,ready,retry=retry)
        if retry is not None:
            print("::notice::SMU single retry",status)
        if status == "funding_unknown":
            if not pushover("CBB | Check Kalshi transfer",f"{item['alert']['team']} · No order sent. Game locked."):
                raise RuntimeError("Pushover failure")
        counts[status] += 1
        if status in ("filled","unknown","empty"):
            r = json.loads(journal.read_text())
            label = {"filled":"Full fill confirmed","unknown":"Order uncertain — check account",
                     "empty":"No fill — still watching"}[status]
            if retry and status == "empty":
                label = "No fill — retry complete"
            text = (f"{c.venue.title()} | {item['alert']['team']} {c.line:+f}\n"
                    f"Requested {r['quantity']} contracts at limit {r['limit']}. "
                    f"Estimated maximum cost ${r['max_cost']}.\nReference {r['client']}")
            if c.venue == "kalshi" and status != "filled":
                if status == "unknown":
                    text += "\nGame locked on both exchanges pending verification."
                if "http_status" in r:
                    text += f"\nHTTP {r['http_status']}"
                text += " " + r.get("reason", "zero fills")
            if not pushover("CBB | "+label,text):
                raise RuntimeError("Pushover failure")
    print("::notice::CBB depth scan",dict(counts))


def audit_orders(store):
    """Manual read-access workflow only. No state changes or order submission."""
    kid, read = access("kalshi")
    try:
        key = next(k for k in read(K+"/api_keys")["api_keys"] if k["api_key_id"] == kid)
        print("::notice::Kalshi trade permission", bool({"write","write::trade"}.intersection(key["scopes"])),
              "primary permitted", key.get("subaccount") in (None,0))
    except Exception as exc:
        print("::warning::Key scope check unavailable", type(exc).__name__)
    root = store.restore()
    rows = [json.loads(p.read_text()) for p in root.glob("order-*.json")]
    pending = [r for r in rows if r["venue"] == "kalshi" and r["status"] == "unknown"]
    print("::notice::Kalshi unresolved journals", len(pending))
    for r in pending:
        when = stamp(r["time"])
        if (datetime.now(UTC)-when).days > 7:
            continue
        print("::notice::Checking", when.isoformat(), "SMU -4.5", "SMU" in r["market"] and D(r["line"]) == D("-4.5"), "exchange ID recorded", bool(r.get("order_id")))
        try:
            args = dict(ticker=r["market"], subaccount=0, limit=100)
            orders = read(K+"/portfolio/orders",args)
            fills = read(K+"/portfolio/fills",args)
            matches = [o for o in orders["orders"] if o["client_order_id"] == r["client"]]
            print("::notice::Matching orders",len(matches),"executed",sum(o["status"]=="executed" for o in matches),
                  "canceled",sum(o["status"]=="canceled" for o in matches),
                  "ticker fills",len(fills["fills"]),"more pages",bool(orders.get("cursor") or fills.get("cursor")))
        except Exception as exc:
            print("::warning::History check unavailable",type(exc).__name__,getattr(exc,"code",None))
        try:
            market = read(K+"/markets/"+r["market"])["market"]
            balance = read(K+"/portfolio/balance",dict(subaccount=0,exchange_index=market.get("exchange_index",0)))
            print("::notice::Primary covers planned cost now",D(balance["balance"])/100 >= D(r["max_cost"]),
                  "fractional request",D(r["quantity"])%1!=0,"fractional enabled",market.get("fractional_trading_enabled") is True)
        except Exception as exc:
            print("::warning::Coverage check unavailable",type(exc).__name__,getattr(exc,"code",None))


def main():
    with tempfile.TemporaryDirectory() as work:
        store = StateStore(work,os.environ["GITHUB_REPOSITORY"],os.environ["GH_TOKEN"],key_material())
        if os.getenv("CBB_CONTROL") == "yes":
            if os.getenv("CBB_MODE") != "live":
                with tempfile.TemporaryDirectory() as directory:
                    audit_orders(StateStore(directory,os.environ["GITHUB_REPOSITORY"],os.environ["GH_TOKEN"],key_material()))
            kalshi_control()
            return process(store,submit=False)
        process(store,submit=authorized() and os.getenv("CBB_PHASE") == "current")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"::error::CBB book scan stopped ({type(exc).__name__}). Check account before any manual retry.")
        raise SystemExit(1)

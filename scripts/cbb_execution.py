"""FOK transport. All ambiguous submissions retain the game lock across venues."""
import hashlib
import json
from urllib.error import HTTPError
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from cbb_depth import K, depth, size, eligible, matches
from cbb_exchange import cap
from cbb_funding import fund
from cbb_depth import scan
from collections import Counter
from cbb_preflight import access
from cbb_sizing import RISK_USD
from alert_ledger import game_key


def payload(c, p, ref):
    if p.quote.venue != c.venue or not 0 < p.cost_with_fees <= RISK_USD:
        raise ValueError("Order terms")
    if c.venue == "novig" and p.time_in_force == "FOK" and p.quantity == int(p.quantity):
        return "/v3/orders", dict(clientId=ref, outcomeId=c.outcome,
                                  price=format(p.quote.price,"f"), qty=int(p.quantity), tif="FOK")
    if c.venue != "kalshi" or p.time_in_force != "fill_or_kill" or c.outcome not in ("yes","no"):
        raise ValueError("Unsupported contract")
    yes = c.outcome == "yes"
    price = p.quote.price if yes else 1-p.quote.price
    return K+"/portfolio/events/orders", dict(
        client_order_id=ref, ticker=c.market, side="bid" if yes else "ask",
        count=format(p.quantity,".2f"), price=format(price,".4f"),
        time_in_force="fill_or_kill", self_trade_prevention_type="taker_at_cross", subaccount=0)


def confirm(c, p, ref, reply, call):
    """Only a conclusive terminal zero can unlock. Acknowledgement is not execution."""
    if c.venue == "kalshi":
        if reply.get("client_order_id") != ref or not reply.get("order_id"):
            return "unknown"
        filled = D(reply["fill_count"])
        if D(reply["remaining_count"]) != 0:
            return "unknown"
        if filled == p.quantity:
            return "filled"
        return "empty" if filled == 0 else "unknown"
    if reply.get("clientId") != ref:
        return "unknown"
    oid = str(uuid.UUID(reply["orderId"]))
    for delay in (.25, .5, 1, 2):
        time.sleep(delay)
        row = call("/v3/orders/"+oid)
        if (row.get("clientId") != ref or row["orderId"] != oid or row["marketId"] != c.market
                or row["outcomeId"] != c.outcome or row["qty"] != p.quantity or row["tif"] != "FOK"):
            return "unknown"
        if row["status"] == "FILLED" and row["remaining"] == 0:
            return "filled"
        if row["status"] in ("CANCELED","REJECTED"):
            fills = call("/v3/portfolio/fills", {"order":oid,"limit":1})
            if fills.get("items") == [] and not fills.get("next") and row["remaining"] == row["qty"]:
                return "empty"
            return "unknown"
    return "unknown"


def prepare(item,c):
    """Re-resolve IDs and refresh actual depth immediately before a single attempt."""
    if c.venue == "novig":
        kid, call = access("novig_trading")
        _, reader = access("novig")
        addr = "/v3/account/subaccounts/"+kid+"/balance"
        if reader(addr)["keyId"] != kid or D(call(addr)["balance"]) < RISK_USD:
            return None
        if call("/v3/account/geolocation")["code"] is not None:
            return None
    else:
        _, call = access("kalshi")
    if c not in matches(item,c.venue,call):
        return None
    start = time.monotonic()
    p = size(c,depth(c,call),D(str(cap(item["alert"]["price"]))))
    if not p or time.monotonic()-start > 4 or not eligible(item,c):
        return None
    return call,p


def rejection(exc, record):
    """Never log exchange bodies or treat an arbitrary conflict as zero."""
    record["http_status"] = exc.code
    try:
        data = json.loads(exc.read(16384))
        code = data.get("error", {}).get("code")
        if code in ("fill_or_kill_insufficient_resting_volume", "insufficient_balance",
                    "insufficient_shard_balance", "invalid_order", "market_not_found",
                    "duplicate_client_order_id", "market_closed", "invalid_price"):
            record["reason"] = code
        if (exc.code == 409 and code == "fill_or_kill_insufficient_resting_volume"
                and set(data) == {"error"} and not data["error"].get("order_id")):
            return "empty"
    except Exception:
        pass
    return "unknown"


def history(record, call):
    """Read only. Missing history, partial fills and inconsistent IDs stay locked."""
    try:
        page = call(K+"/portfolio/orders", {"ticker":record["market"], "subaccount":0,"limit":100})
        rows = [r for r in page["orders"] if r["client_order_id"] == record["client"]]
        if page.get("cursor") or len(rows) != 1:
            return "unknown"
        row = rows[0]
        qty = D(record["quantity"])
        if (not row["order_id"] or row["ticker"] != record["market"]
                or row["outcome_side"] != record["outcome"]
                or D(row["initial_count_fp"]) != qty
                or D(row["remaining_count_fp"]) != 0
                or row.get("subaccount",0) != 0
                or (record.get("order_id") and record["order_id"] != row["order_id"])):
            return "unknown"
        record["order_id"] = row["order_id"]
        if row["status"] == "executed" and D(row["fill_count_fp"]) == qty:
            return "filled"
        if row["status"] == "canceled" and D(row["fill_count_fp"]) == 0:
            return "empty"
    except Exception:
        pass
    return "unknown"


def execute(item,c,ledger,save,ready,refresh=prepare):
    """save writes private audit state. ready checks activation and receipt freshness."""
    a = item["alert"]
    if not ready() or not eligible(item,c):
        return "wait"
    key = hashlib.sha256(f'cbb-execution-v1:{int(a["game_id"])}'.encode()).hexdigest()
    ref = str(uuid.uuid4())
    entry = dict(owner=ref,expires_at=(c.tip+timedelta(days=90)).isoformat())
    if not ledger.change(key,entry=entry,legacy=(game_key(a["game_id"],"spread"),)):
        return "locked"
    claim = (key,ref)
    record = dict(game_id=a["game_id"],client=ref,venue=c.venue,market=c.market,
                  outcome=c.outcome,line=str(c.line),time=datetime.now(UTC).isoformat())
    def intent(body):
        record.setdefault("transfers",[]).append(body)
        save(dict(record,status="funding"))
    try:
        # The game lock spans venue changes. Only submit if the prepared
        # contract still wins a fresh comparison after wallet preparation.
        for attempt in range(3):
            if not ready() or not eligible(item,c):
                break
            record.update(venue=c.venue,market=c.market,outcome=c.outcome,line=str(c.line))
            save(dict(record,status="reserved"))
            refreshed = refresh(item,c)
            cash = RISK_USD
            if refreshed and c.venue == "kalshi":
                call, initial = refreshed
                cash = fund(call,c,initial,lambda: ready() and eligible(item,c),intent)
            if not ready():
                break
            offers = scan(item,Counter())
            if not offers:
                break
            winner,p = offers[0]
            if winner != c:
                c = winner
                continue
            if not refreshed or cash is None or p.cost_with_fees > cash:
                break
            if not ready() or not eligible(item,c):
                break
            call = refreshed[0]
            route,body = payload(c,p,ref)
            record.update(quantity=str(p.quantity),max_cost=str(p.cost_with_fees),limit=str(p.quote.price))
            break
        if "quantity" not in record:
            save(dict(record,status="wait"))
            ledger.release(claim)
            return "wait"
    except Exception as exc:
        if record.get("transfers"):
            save(dict(record,status="funding_unknown",failure=type(exc).__name__))
            print("::warning::Kalshi transfer requires verification. No order sent.",type(exc).__name__)
            return "funding_unknown"
        ledger.release(claim)
        raise
    # The lock and encrypted intent are durable before crossing the network.
    # Never release in a finally clause, even on HTTP errors or failed notifications.
    status = "unknown"
    response = None
    try:
        response = call(route, payload=body)
        record["order_id"] = response.get("order_id") or response.get("orderId")
        status = confirm(c,p,ref,response,call)
    except HTTPError as exc:
        if c.venue == "kalshi":
            status = rejection(exc, record)
    except Exception as exc:
        record["failure"] = type(exc).__name__
    if c.venue == "kalshi" and status == "unknown":
        record.setdefault("reason", "unconfirmed_response")
        checked = history(record, call)
        if checked == "filled" or response is None:
            status = checked
    save(dict(record,status=status))
    if status == "empty":
        ledger.release(claim)
    return status

"""FOK transport. All ambiguous submissions retain the game lock across venues."""
import hashlib
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from cbb_depth import K, depth, size, eligible, matches
from cbb_exchange import cap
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
    try:
        save(dict(record,status="reserved"))
        refreshed = refresh(item,c)
        if not refreshed or not ready() or not eligible(item,c):
            save(dict(record,status="wait"))
            ledger.release(claim)
            return "wait"
        call,p = refreshed
        route,body = payload(c,p,ref)
        record.update(quantity=str(p.quantity),max_cost=str(p.cost_with_fees),limit=str(p.quote.price))
    except Exception:
        ledger.release(claim)
        raise
    # The lock and encrypted intent are durable before crossing the network.
    # Never release in a finally clause, even on HTTP errors or failed notifications.
    status = "unknown"
    try:
        response = call(route, payload=body)
        record["order_id"] = response.get("order_id") or response.get("orderId")
        status = confirm(c,p,ref,response,call)
    except Exception:
        pass
    save(dict(record,status=status))
    if status == "empty":
        ledger.release(claim)
    return status

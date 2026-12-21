"""Primary Predictions account only. Never retry a transfer on an ambiguous result."""
from decimal import Decimal as D
import uuid

from cbb_depth import K
from cbb_sizing import RISK_USD


def balances(call):
    rows = call(K+"/portfolio/subaccounts/balances")["subaccount_balances"]
    funds = {}
    for row in rows:
        if row["subaccount_number"] != 0:
            continue
        index = row["exchange_index"]
        cash = D(row["balance"])
        if (type(index) is not int or not 0 <= index <= 100 or index in funds
                or not cash.is_finite() or cash < 0):
            raise ValueError("Invalid exchange balances")
        funds[index] = cash
    return funds


def fund(call, contract, plan, ready, journal):
    target = plan.cost_with_fees
    if contract.venue != "kalshi" or not 0 < target <= RISK_USD:
        raise ValueError("Invalid budget")
    market = call(K+"/markets/"+contract.market)["market"]
    dest = market["exchange_index"]
    if (type(dest) is not int or not 0 <= dest <= 100 or market["status"] != "active"
            or market["ticker"] != contract.market):
        raise ValueError("Invalid market")
    funds = balances(call)
    available = funds.get(dest,D(0))
    if available >= target:
        return available
    if sum(funds.values()) < target:
        print("::warning::Kalshi primary Predictions cash below required cost. No order.")
        return None
    # Largest free balances first. Recheck both ends after each move.
    for src in sorted(funds, key=funds.get, reverse=True):
        if src == dest or funds.get(src,D(0)) <= 0:
            continue
        move = min(funds[src],target-available)
        amount = move * 10000
        if amount != int(amount) or not 0 < amount <= 10000*RISK_USD:
            raise ValueError("Invalid transfer precision")
        if not ready():
            return None
        body = dict(client_transfer_id=str(uuid.uuid4()), source="event_contract",
                    destination="event_contract",source_exchange_shard=src,
                    destination_exchange_shard=dest,amount=int(amount))
        journal(body)
        if not ready():
            return None
        response = call(K+"/portfolio/intra_exchange_instance_transfer",payload=body)
        if not response.get("transfer_id"):
            raise RuntimeError("Transfer unconfirmed")
        updated = balances(call)
        if (updated.get(dest,D(0)) != available+move
                or updated.get(src,D(0)) != funds[src]-move):
            raise RuntimeError("Transfer balance unconfirmed")
        funds = updated
        available = funds[dest]
        print("::notice::Kalshi primary index transfer verified",src,"to",dest)
        if available >= target:
            return available
    return None


def retry_allowed(prior,c):
    # Single previously audited attempt. Never relax other game locks.
    return (prior.get("time") == "2026-12-21T21:43:33.298802+00:00"
            and prior["status"] == "unknown" and not prior.get("order_id")
            and prior["venue"] == c.venue == "kalshi"
            and prior["market"] == c.market == "KXNCAAMBSPREAD-26DEC22OKLASMU-SMU5"
            and prior["outcome"] == c.outcome == "yes"
            and D(prior["line"]) == c.line == D("-4.5"))


def clear_history(call,c):
    event = c.market.rsplit("-",1)[0]
    orders = call(K+"/portfolio/orders",dict(event_ticker=event,subaccount=0,limit=100))
    fills = call(K+"/portfolio/fills",dict(ticker=c.market,subaccount=0,limit=100))
    return (orders["orders"] == [] and fills["fills"] == []
            and not orders.get("cursor") and not fills.get("cursor"))

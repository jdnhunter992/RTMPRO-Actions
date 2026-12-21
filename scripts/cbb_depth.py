"""Resolve full-game pregame CBB spreads and read native exchange depth."""
from dataclasses import dataclass
from decimal import Decimal as D
from datetime import UTC, datetime
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import re
import subprocess
import os
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

from cbb_preflight import access
from cbb_sizing import Quote, plan
from cbb_exchange import cap, cost
from cbb_poll import stamp

SERIES = "KXNCAAMBSPREAD"
K = "/trade-api/v2"
N = "/v3/catalog"


@dataclass(frozen=True)
class Contract:
    venue: str
    market: str
    outcome: str
    opposite: str
    line: D
    coefficient: D
    step: D
    tip: datetime


def teams(names):
    result = subprocess.run(["node", "scripts/resolve_exchange.mjs"], input=json.dumps(sorted(names)),
                            text=True, capture_output=True, check=True, timeout=10)
    return json.loads(result.stdout)


def participants(item, names, ids):
    g, a = item["game"], item["alert"]
    if len(names) != 2 or g["home_id"] == g["away_id"]:
        return None
    known = {g[s]: g[s+"_id"] for s in ("home", "away")}
    pair = [ids.get(n, known.get(n)) for n in names]
    if set(pair) != {g["home_id"], g["away_id"]} or a["team"] not in known:
        return None
    return pair.index(known[a["team"]])


def matches(item, venue, get):
    tip = min(stamp(item["game"]["tipoff"]), stamp(item["provider_tip"]))
    if venue == "novig":
        t = int(tip.timestamp()*1000)
        data = get(N+"/events", dict(league="NCAAB", status="OPEN_PREGAME",
                                    startsAfter=t-900001, startsBefore=t+900001, limit=500))
        if data.get("next"):
            raise ValueError("Incomplete catalog")
        rows = [(e, e["description"].split(" @ ")) for e in data["items"]
                if e["league"] == "NCAAB" and e["status"] == "OPEN_PREGAME"
                and abs(e["startsTs"]-t) <= 900000]
    else:
        series = get(K+"/series/"+SERIES)["series"]
        if series["fee_type"] not in ("quadratic", "quadratic_with_maker_fees") or D(str(series["fee_multiplier"])) != 1:
            return []
        data = get(K+"/events", dict(series_ticker=SERIES, status="open", limit=200,
                                     with_nested_markets="true"))
        if data.get("cursor"):
            raise ValueError("Incomplete catalog")
        day = tip.astimezone(ZoneInfo("America/New_York")).strftime("%y%b%d").upper()
        rows = [(e, e["title"].removesuffix(": Spread").split(" vs ")) for e in data["events"]
                if e["series_ticker"] == SERIES and e["event_ticker"].startswith(SERIES+"-"+day)
                and e["title"].endswith(": Spread")]
    ids = teams({s for _, pair in rows for s in pair})
    found = [(e, pair, i) for e, pair in rows if (i := participants(item, pair, ids)) is not None]
    if len(found)>1:
        raise ValueError("Ambiguous event")
    if not found:
        return []
    e, pair, i = found[0]
    if venue == "novig":
        tip = min(tip,datetime.fromtimestamp(e["startsTs"]/1000,UTC))
        data = get(N+"/markets",dict(event=e["eventId"], marketType="SPREAD", eventStatus="OPEN_PREGAME"))
        if data.get("next"):
            raise ValueError("Incomplete catalog")
        contracts = []
        for m in data["items"]:
            if (m["eventId"] != e["eventId"] or m["marketType"] != "SPREAD" or m["status"] != "OPEN"
                    or len(m["outcomes"]) != 2 or any(o["status"] != "TBD" for o in m["outcomes"])):
                continue
            outcomes = {o["side"]:o["outcomeId"] for o in m["outcomes"]}
            if set(outcomes) != {"HOME","AWAY"} or len(set(outcomes.values())) != 2:
                continue
            line = D(m["strike"]) * (1 if i else -1)
            contracts.append(Contract(venue,m["marketId"],outcomes["HOME" if i else "AWAY"],
                                      outcomes["AWAY" if i else "HOME"],line,
                                      D(m["fee"]["preGame"]["coefficient"]),D(1),tip))
        return contracts
    contracts = []
    for m in e["markets"]:
        if (m["status"] != "active" or m["event_ticker"] != e["event_ticker"]
                or m["strike_type"] != "greater" or m["market_type"] != "binary"
                or D(m["notional_value_dollars"]) != 1 or m.get("result")):
            continue
        # Kalshi occurrence is scheduled settlement time, typically tip + 3h.
        if abs((stamp(m["occurrence_datetime"])-tip).total_seconds()-10800) > 900:
            continue
        match = re.fullmatch(r"(.+) wins by over ([0-9]+\.5) points", m["yes_sub_title"])
        if not match or match[1] not in pair or D(match[2]) != D(str(m["floor_strike"])):
            continue
        yes = match[1] == pair[i]
        contracts.append(Contract(venue,m["ticker"],"yes" if yes else "no","no" if yes else "yes",
                                  D(match[2])*(-1 if yes else 1),D(".07"),
                                  D(".01") if m.get("fractional_trading_enabled") is True else D(1),tip))
    return contracts


def depth(contract, get):
    c = contract
    if c.venue == "novig":
        data = get(N+"/markets/"+c.market+"/book")
        if data["marketId"] != c.market:
            raise ValueError("Wrong book")
        bids = data["orders"].get(c.opposite, [])
        if len(set(b["orderId"] for b in bids)) != len(bids):
            raise ValueError("Repeated order")
        levels = [(b["price"], b["qty"]) for b in bids]
    else:
        data = get(K+"/markets/"+c.market+"/orderbook")
        levels = data["orderbook_fp"].get(c.opposite+"_dollars") or []
    # Kalshi displays hundredths even where we size in whole contracts.
    # Never round up available depth or change the submitted increment.
    unit = D(".01") if c.venue == "kalshi" else c.step
    asks = {}
    for p, n in levels:
        ask, qty = 1-D(p), D(n)
        if not (0 < ask < 1 and qty.is_finite() and qty >= 0 and qty % unit == 0):
            raise ValueError("Invalid depth")
        asks[ask] = asks.get(ask,D(0))+qty
    return sorted((price,(qty // c.step)*c.step) for price,qty in asks.items())


def size(c, levels, limit):
    # Fix the target from best ask before reading how much is available.
    # Wait if the top price cannot fill it. Never shrink to displayed size.
    if not levels:
        return None
    price, qty = levels[0]
    if price+c.coefficient*price*(1-price) < D(str(cost(115))):
        return None
    return plan(Quote(c.venue,price,qty,c.coefficient,c.step),limit)


def eligible(item, c):
    a,g = item["alert"],item["game"]
    fair = g["home_spread" if a["team"]==g["home"] else "away_spread"]
    return (a["market"]=="spread" and a["rule"] in ("F_AND","dog")
            and a["game_id"]==g["game_id"] and c.line%1 != 0 and (c.line*2)%1==0
            and (abs(c.line)<D("2.5") or [c.venue,1 if c.line>0 else -1] not in item.get("blocked_sides",[]))
            and c.line>=D(str(a["line"]))-D("1.5") and (a["rule"]!="dog" or c.line>0)
            and abs(c.line-D(str(fair)))<=10 and 900 <= (c.tip-datetime.now(UTC)).total_seconds() <= 129600)


def rank(offer):
    c, p = offer
    return -c.line, p.cost_with_fees / p.payout


def venue_best(item, venue, limit):
    """Read best lines first. Still compare all contracts tied on points."""
    counts = Counter()
    _, get = access(venue)
    contracts = matches(item,venue,get)
    if contracts:
        counts[venue+"_fixtures"] += 1
    best = None
    started = None
    for c in sorted(contracts,key=lambda c:c.line,reverse=True):
        if best and c.line < best[0].line:
            break
        if not eligible(item,c):
            continue
        if started is None:
            started = time.monotonic()
        levels = depth(c,get)
        counts[venue+"_books"] += 1
        plan = size(c,levels,limit)
        if plan and (not best or rank((c,plan)) < rank(best)):
            best = (c,plan)
    return best, counts, started


def scan(item, counts):
    """A failed lookup is not evidence that the other book has the best spread."""
    limit = D(str(cap(item["alert"]["price"])))
    results = []
    complete = True
    starts = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = {}
        for venue in ("novig","kalshi"):
            if os.getenv("CBB_SKIP_"+venue.upper())=="true" or counts[venue+"_restricted"]:
                complete = False
                continue
            pending[venue] = pool.submit(venue_best,item,venue,limit)
        for venue, future in pending.items():
            try:
                best, stats, started = future.result()
                counts.update(stats)
                if started is not None:
                    starts.append(started)
                if best:
                    results.append(best)
            except Exception as exc:
                complete = False
                if isinstance(exc,HTTPError) and exc.code in (401,403,451):
                    counts[venue+"_restricted"] += 1
                print(f"::warning::{venue} comparison incomplete ({type(exc).__name__})")
    if not complete or (starts and time.monotonic()-min(starts)>4):
        counts["comparison_deferred"] += 1
        return []
    counts["both_checked"] += 1
    return sorted(results,key=rank)

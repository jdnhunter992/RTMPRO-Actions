"""Paper planning for one already-qualified CBB game. No submission or credentials.

Use actual normalized outcome asks, never rounded American feed odds. Depth
is in native contracts at or better than the limit on one outcome. Size
from the risk budget first, independently of displayed liquidity.
"""
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_CEILING
from typing import Literal

RISK_USD = D("10.00")
DAILY_LIMIT_USD = None


@dataclass(frozen=True)
class Quote:
    venue: Literal["kalshi", "novig"]
    price: D  # dollar cost per dollar payout
    available: D
    coefficient: D  # verified quadratic pregame taker coefficient
    increment: D  # native order size increment for this market


@dataclass(frozen=True)
class Plan:
    quote: Quote
    quantity: D
    payout: D
    cost_with_fees: D
    time_in_force: str
    paper_only: bool = True


def plan(q: Quote, max_cost_per_dollar: D):
    """Return full target at one venue or None (keep watching).

    Assume direct Kalshi membership and standard quadratic fees. Reject
    missing or unsupported inputs. Price, fee, eligibility and depth must
    be revalidated against the exchange before any future execution.
    """
    if any(not isinstance(n, D) or not n.is_finite()
           for n in (q.price, q.available, q.increment, q.coefficient, max_cost_per_dollar)):
        return None
    if not (0 < q.price < 1 and 0 < max_cost_per_dollar < 1 and
            0 <= q.coefficient < 1 and q.available > 0):
        return None
    if q.venue == "novig" and q.increment == 1:
        value, precision, tif = D(".01"), D(".00001"), "FOK"
    elif q.venue == "kalshi" and q.increment in (1, D(".01")):
        value, precision, tif = D(1), D(".0001"), "fill_or_kill"
    else:
        return None
    p = q.price
    if p < D(".001") or p != p.quantize(D(".0001")):
        return None
    fee = q.coefficient * p * (1 - p)
    unit = q.increment * value
    steps = int(RISK_USD // (unit * (p + fee)))
    while steps:
        payout = steps * unit
        charge = (payout * fee).quantize(precision, rounding=ROUND_CEILING)
        total = (payout * p + charge).quantize(precision, rounding=ROUND_CEILING)
        if total <= RISK_USD:
            quantity = steps * q.increment
            if q.available < quantity or total > max_cost_per_dollar * payout:
                return None
            return Plan(q, quantity, payout, total, tif)
        steps -= 1
    return None


def choose(offers, max_cost_per_dollar):
    """One game and selected team. Pass only fresh, verified eligible spreads."""
    candidates = []
    for handicap, quote in offers:
        result = plan(quote, max_cost_per_dollar)
        if result:
            candidates.append((-handicap, result.cost_with_fees / result.payout, result))
    return min(candidates, key=lambda row: row[:2])[2] if candidates else None

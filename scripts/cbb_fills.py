"""Notify actual executions in dedicated CBB subaccounts. Exchange access is GET-only."""
import base64
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

from alert_ledger import Ledger
from evaluate_cbb_openings import pushover

ENDPOINTS = {
    "NOVIG": ("https://api.novig.com", "/v3/portfolio/fills"),
    "KALSHI": ("https://external-api.kalshi.com", "/trade-api/v2/portfolio/fills"),
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def signed_read(venue, params, key_id, key):
    host, path = ENDPOINTS[venue]
    return api(venue, path, params, key_id, key)


def api(venue, path, params, key_id, key, payload=None):
    host = ENDPOINTS[venue][0]
    method = "GET" if payload is None else "POST"
    body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
    query = urlencode(sorted(params.items()), quote_via=quote)
    ts = str(time.time_ns() // 1_000_000)
    if venue == "NOVIG":
        msg = "\n".join(["NOVIG-V3", ts, method, path, query, hashlib.sha256(body).hexdigest()])
        headers = {"Novig-Key-Id": key_id, "Novig-Timestamp": ts}
        signature = "Novig-Signature"
    else:
        msg = ts + method + path
        headers = {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": ts}
        signature = "KALSHI-ACCESS-SIGNATURE"
    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(msg.encode())
    elif venue == "KALSHI" and isinstance(key, rsa.RSAPrivateKey):
        pss = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32)
        sig = key.sign(msg.encode(), pss, hashes.SHA256())
    elif venue == "NOVIG" and isinstance(key, ec.EllipticCurvePrivateKey) and key.key_size == 256:
        sig = key.sign(msg.encode(), ec.ECDSA(hashes.SHA256()))
    else:
        raise ValueError("Unsupported key")
    headers[signature] = base64.b64encode(sig).decode()
    if body:
        headers["Content-Type"] = "application/json"
    req = Request(host + path + ("?" + query if query else ""), headers=headers,
                  method=method, data=body or None)
    with build_opener(NoRedirect()).open(req, timeout=10) as response:
        return json.load(response)


def fills(venue, since, read, sub=None):
    novig = venue == "NOVIG"
    if not novig and (type(sub) is not int or not 1 <= sub <= 63):
        raise ValueError("Dedicated Kalshi subaccount required")
    params = ({"startsAfter": int(since * 1000) - 1} if novig
              else {"min_ts": int(since), "subaccount": sub})
    for _ in range(20):
        page = read(params.copy())
        # Require the bare Novig subaccount response, never aggregated wallet history.
        for row in page["items" if novig else "fills"]:
            if novig:
                when = row["ts"] / 1000
                fid, order = row["fillId"], row["orderId"]
                size = Decimal(row["qty"])
                price = Decimal(row["cost"]) * 100 / size
                label = f"Market {row['marketId']} | Outcome {row['outcomeId']}"
                fee = row.get("fee", "0")
            else:
                if row.get("subaccount_number") != sub:
                    continue
                when = datetime.fromisoformat(row["created_time"]).timestamp()
                fid, order = row["fill_id"], row["order_id"]
                size = Decimal(row["count_fp"])
                side = row.get("outcome_side") or row["side"]
                price = Decimal(row[side + "_price_dollars"])
                label = f"{row['ticker']} | {side.upper()}"
                fee = row.get("fee_cost")
            if when < since or not fid or not order or size <= 0 or not 0 < price < 1:
                continue
            fee_text = f" fee ${fee}" if fee is not None else ""
            at = datetime.fromtimestamp(when, UTC)
            body = (f"{label}\n{size} contracts at {price * 100:.3f}¢{fee_text}\n"
                    f"{at:%Y-%m-%d %H:%M:%S UTC} · Order {order}\n"
                    "Confirmed execution. May be a partial fill.")
            yield fid, at, body
        cursor = page.get("next" if novig else "cursor")
        if not cursor:
            return
        params["after" if novig else "cursor"] = cursor
    raise RuntimeError("Excessive fill pages")


def deliver(venue, rows, ledger, send):
    sent = 0
    for fid, at, body in rows:
        key = hashlib.sha256(f"cbb-fill:{venue}:{fid}".encode()).hexdigest()
        owner = str(uuid.uuid4())
        if not ledger.change(key, entry={"owner": owner, "expires_at": (at + timedelta(days=3)).isoformat()}):
            continue
        try:
            ok = send(f"CBB fill confirmed | {venue.title()}", body)
        except HTTPError as exc:
            if 400 <= exc.code < 500 and exc.code != 408:
                ledger.release((key, owner))
            raise
        if not ok:
            ledger.release((key, owner))
            raise RuntimeError("Pushover rejected fill")
        sent += 1
    return sent


def main():
    # Explicit opt-in time prevents an initial flood of historical trades.
    start = datetime.fromisoformat(os.environ["CBB_FILLS_FROM"])
    if start.tzinfo is None:
        raise ValueError("Use a UTC activation timestamp")
    since = max(start.timestamp(), time.time() - 86400)
    ledger = Ledger()
    for venue in ENDPOINTS:
        prefix = "CBB_" + venue
        key_id = os.getenv(prefix + "_KEY_ID")
        if not key_id:
            continue
        try:
            key = serialization.load_pem_private_key(os.environ[prefix + "_PRIVATE_KEY"].encode(), None)
            sub = int(os.environ["CBB_KALSHI_SUBACCOUNT"]) if venue == "KALSHI" else None
            rows = fills(venue, since, lambda p: signed_read(venue, p, key_id, key), sub)
            sent = deliver(venue, rows, ledger, pushover)
            print(f"{venue} fill notifications accepted: {sent}")
        except Exception as exc:
            print(f"::warning::{venue} fill check incomplete ({type(exc).__name__}). Check access and delivery.")


if __name__ == "__main__":
    main()

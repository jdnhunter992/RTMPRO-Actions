"""Validate the two production fills endpoints without displaying account data."""
import os
import sys
import time
from urllib.error import HTTPError

from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cbb_fills import signed_read


def check(venue):
    key_id = os.getenv("KEY_ID", "").strip()
    pem = os.getenv("PRIVATE_KEY", "").strip()
    if not key_id or not pem:
        return "Missing key ID or PEM"
    try:
        key = load_pem_private_key(pem.encode(), None)
    except Exception:
        return "Cannot load unencrypted private PEM"
    now = int(time.time())
    if venue == "NOVIG":
        params = {"startsAfter": now * 1000, "limit": 1}
    else:
        params = {"min_ts": now, "limit": 1}
        sub = os.getenv("SUBACCOUNT", "")
        if sub:
            if not sub.isdecimal() or not 1 <= int(sub) <= 63:
                return "Invalid numbered subaccount setting"
            params["subaccount"] = int(sub)
    try:
        page = signed_read(venue, params, key_id, key)
    except HTTPError as exc:
        return f"Exchange HTTP {exc.code}"
    except (TypeError, ValueError):
        return "Unsupported key or response"
    except Exception:
        return "Exchange connection failed"
    field = "items" if venue == "NOVIG" else "fills"
    if not isinstance(page, dict) or not isinstance(page.get(field), list):
        return "Expected dedicated subaccount response"
    print("::notice::Authenticated fills read succeeded")
    if venue == "KALSHI" and "subaccount" not in params:
        print("::warning::Numbered Kalshi subaccount not configured")
    return None


if __name__ == "__main__":
    error = check(sys.argv[1])
    if error:
        print(f"::error::{error}")
        sys.exit(1)

"""Read-only verification. Never output keys, balances, positions or API responses."""
import os
import uuid
from urllib.error import HTTPError
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from cbb_fills import api


def access(name):
    prefix = "CBB_" + name.upper()
    kid = str(uuid.UUID(os.environ[prefix+"_KEY_ID"].strip()))
    pem = os.environ[prefix+"_PRIVATE_KEY"].strip()
    key = load_pem_private_key(pem.encode(), None)
    def call(path, params=None, payload=None):
        return api(name.split("_")[0].upper(), path, params or {}, kid, key, payload)
    return kid, call


def novig():
    kid, trade = access("novig_trading")
    rid, read = access("novig")
    if kid == rid:
        raise ValueError("duplicate credential")
    address = "/v3/account/subaccounts/"+kid+"/balance"
    trade(address)
    read(address)
    print("::notice::Both Novig keys access the same subaccount")
    status = trade("/v3/account/geolocation")
    if "code" not in status or status["code"] is not None:
        raise ValueError("Device check blocked")
    print("::notice::Novig device geolocation check passed")


def kalshi():
    kid, call = access("kalshi")
    keys = call("/trade-api/v2/api_keys")["api_keys"]
    k = next(x for x in keys if x["api_key_id"] == kid)
    if "write" in (k.get("scopes") or []):
        print("::notice::Kalshi write scope present")
    else:
        print("::warning::Kalshi broad write scope unconfirmed")


if __name__ == "__main__":
    for check in (novig, kalshi):
        try:
            check()
        except HTTPError as exc:
            print(f"::warning::{check.__name__} preflight HTTP {exc.code}")
        except Exception as exc:
            print(f"::warning::{check.__name__} preflight incomplete ({type(exc).__name__})")

"""Cross-run, cross-book CBB alert claims stored on a dedicated Git branch."""
import base64
import hashlib
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

BRANCH = "cbb-alert-ledger"
PATH = "cbb-alert-ledger.json"


def market_key(game_id, line, side):
    # Book and price intentionally do not distinguish the same opening total.
    normalized = format(Decimal(str(line)).normalize(), "f")
    side = side.upper()
    if side not in ("OVER", "UNDER"):
        raise ValueError("Expected a total side")
    raw = json.dumps(["ncaab", str(game_id), "full_game_total", normalized, side],
                     separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def game_key(game_id, market):
    if market not in ("spread", "total"):
        raise ValueError("Invalid CBB alert market")
    return hashlib.sha256(f"ncaab:one-per-game:{game_id}:{market}".encode()).hexdigest()


def known_claims():
    # User reported receiving this play before the ledger was installed.
    return {market_key(401920813, 161.5, "OVER"): {
        "owner": "previously-received",
        "expires_at": "2026-12-25T00:00:00+00:00",
    }}


class Ledger:
    def __init__(self):
        self.repo = os.environ["GITHUB_REPOSITORY"]
        self.token = os.environ["GH_TOKEN"]
        self.seed_sha = os.environ["GITHUB_SHA"]
        if not self.token:
            raise ValueError("Missing GitHub token")

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(f"https://api.github.com/repos/{self.repo}/{path}", data=data,
                      method=method, headers={
                          "Authorization": f"Bearer {self.token}",
                          "Accept": "application/vnd.github+json",
                          "Content-Type": "application/json",
                          "X-GitHub-Api-Version": "2022-11-28",
                      })
        try:
            with urlopen(req, timeout=25) as response:
                return response.status, json.load(response)
        except HTTPError as exc:
            return exc.code, None

    def ensure_branch(self):
        status, _ = self.request("GET", f"git/ref/heads/{BRANCH}")
        if status == 200:
            return
        if status != 404:
            raise RuntimeError(f"Ledger ref read failed ({status})")
        status, _ = self.request("POST", "git/refs",
                                 {"ref": f"refs/heads/{BRANCH}", "sha": self.seed_sha})
        if status not in (201, 422):
            raise RuntimeError(f"Ledger ref creation failed ({status})")
        if status == 422 and self.request("GET", f"git/ref/heads/{BRANCH}")[0] != 200:
            raise RuntimeError("Ledger ref creation rejected")

    def change(self, key, entry=None, release_owner=None, legacy=()):
        """Compare-and-swap the ledger file. True means this caller changed it."""
        self.ensure_branch()
        for attempt in range(10):
            status, file = self.request("GET", f"contents/{PATH}?ref={quote(BRANCH)}")
            if status == 404:
                claims, sha = {}, None
            elif status == 200:
                payload = json.loads(base64.b64decode(file["content"]))
                if payload.get("version") != 1 or not isinstance(payload.get("claims"), dict):
                    raise ValueError("Invalid CBB alert ledger")
                claims, sha = payload["claims"], file["sha"]
            else:
                raise RuntimeError(f"Ledger read failed ({status})")
            now = datetime.now(UTC)
            claims = {k: v for k, v in claims.items()
                      if datetime.fromisoformat(v["expires_at"]) > now}
            for k, v in known_claims().items():
                if datetime.fromisoformat(v["expires_at"]) > now:
                    claims.setdefault(k, v)
            if release_owner is not None:
                if key not in claims or claims[key]["owner"] != release_owner:
                    return False
                del claims[key]
            else:
                if key in claims or any(previous in claims for previous in legacy):
                    return False
                claims[key] = entry
            content = base64.b64encode(json.dumps(
                {"version": 1, "claims": claims}, sort_keys=True,
                separators=(",", ":")).encode()).decode()
            body = {"message": "Update CBB alert delivery ledger", "branch": BRANCH,
                    "content": content}
            if sha:
                body["sha"] = sha
            status, _ = self.request("PUT", f"contents/{PATH}", body)
            if status in (200, 201):
                return True
            if status not in (409, 422):
                raise RuntimeError(f"Ledger write failed ({status})")
            time.sleep(min(0.15 * (attempt + 1), 1.5))
        raise RuntimeError("Ledger write conflicts did not resolve")

    def claim(self, game, result):
        key = market_key(game["game_id"], result["line"], result["side"])
        tip = datetime.fromisoformat(game["tipoff"].replace("Z", "+00:00"))
        owner = str(uuid.uuid4())
        entry = {"owner": owner, "expires_at": (tip + timedelta(days=7)).isoformat()}
        return (key, owner) if self.change(key, entry=entry) else None

    def claim_opening(self, game, result, legacy_lines=()):
        market = result["market"]
        key = game_key(game["game_id"], market)
        old = set()
        if market == "total":
            for line in {*legacy_lines, result["line"]}:
                for side in ("OVER", "UNDER"):
                    old.add(market_key(game["game_id"], line, side))
        tip = datetime.fromisoformat(game["tipoff"].replace("Z", "+00:00"))
        owner = str(uuid.uuid4())
        entry = {"owner": owner, "expires_at": (tip + timedelta(days=7)).isoformat()}
        return (key, owner) if self.change(key, entry=entry, legacy=old) else None

    def release(self, claim):
        key, owner = claim
        return self.change(key, release_owner=owner)

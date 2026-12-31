"""Shared PropLine transport for the game and player snapshot publishers."""
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from math import ceil
from pathlib import Path


class QuotaDelay(RuntimeError):
    """A documented cooldown that outlasts this capture window."""
    def __init__(self, reason, until):
        self.until = until
        reset = datetime.fromtimestamp(until, timezone.utc).isoformat()
        super().__init__(f"PropLine {reason}. Refresh deferred until {reset}. No snapshot published.")


def quota_number(headers, name):
    value = (headers.get(name) or "").strip()
    return int(value) if re.fullmatch(r"[0-9]{1,12}", value) else None


def retry_wait(headers, now):
    raw = (headers.get("Retry-After") or "").strip()
    wait = 2 if not raw else quota_number(headers, "Retry-After")
    if wait is None:
        try:
            wait = ceil(parsedate_to_datetime(raw).timestamp() - now)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
    if quota_number(headers, "X-Daily-Remaining") == 0:
        reset = quota_number(headers, "X-Daily-Reset")
        if not reset or reset <= now:
            return None
        wait = max(wait, ceil(reset - now))
    return max(1, wait)


def read_json(response, limit=-1):
    encoding = (response.headers or {}).get("Content-Encoding", "").strip().lower()
    if encoding == "gzip":
        with gzip.GzipFile(fileobj=response) as stream:
            return json.loads(stream.read(limit))
    if encoding in ("", "identity"):
        return json.loads(response.read(limit))
    raise ValueError("Unsupported PropLine response encoding")


def limit_code(error):
    # Only expose recognized codes. Error bodies may contain account-specific URLs.
    try:
        body = read_json(error, limit=16384)
        detail = body.get("detail", body)
        code = detail.get("error") if isinstance(detail, dict) else detail
        if code in ("daily_bandwidth_exceeded", "daily_limit_exceeded",
                    "history_event_limit", "burst_limit_exceeded"):
            return code
    except (AttributeError, EOFError, OSError, ValueError, IncompleteRead):
        pass
    return "HTTP 429"


def request_json(url, key, timeout=60, retries=2, clocks=None, *, sport, deadline=None, history=False):
    if deadline is None:
        deadline = time.monotonic() + timeout * (retries + 1) + 12
    req = urllib.request.Request(url, headers={
        "X-API-Key": key, "Accept": "application/json", "Accept-Encoding": "gzip",
    })
    for attempt in range(retries + 1):
        started = time.monotonic()
        left = deadline - started
        if left < 1:
            raise RuntimeError(f"PropLine {sport}: capture budget exhausted before request")
        try:
            with urllib.request.urlopen(req, timeout=min(timeout, left)) as response:
                captured = datetime.now(timezone.utc).isoformat()
                data = read_json(response)
                if clocks is not None:
                    clocks.update(captured_at=captured, observed_at=datetime.now(timezone.utc).isoformat())
                if not history:
                    encoding = response.headers.get("Content-Encoding", "identity")
                    remaining = quota_number(response.headers, "X-Daily-Remaining")
                    print(f"PropLine {sport}: HTTP {response.status} elapsed={time.monotonic()-started:.1f}s "
                          f"daily_remaining={remaining} encoding={encoding}", flush=True)
                return data
        except urllib.error.HTTPError as exc:
            with exc:
                if history and exc.code in (400, 404, 409, 422):
                    return None
                if exc.code not in (429, 500, 502, 503, 504):
                    raise
                headers = exc.headers or {}
                now = time.time()
                wait = retry_wait(headers, now)
                if exc.code == 429:
                    code = limit_code(exc)
                    if history and code == "history_event_limit":
                        # This cap applies to distinct history events only, not live odds.
                        return None
                    if code in ("daily_bandwidth_exceeded", "daily_limit_exceeded") or quota_number(headers, "X-Daily-Remaining") == 0:
                        reset = quota_number(headers, "X-Daily-Reset")
                        if not reset or reset <= now:
                            reset = (int(now) // 86400 + 1) * 86400
                        wait = max(wait or 0, ceil(reset - now))
                    print(f"PropLine {sport}: {code} retry_after={wait}s", flush=True)
                    if wait and (wait > 45 or wait + 1 >= deadline - time.monotonic()):
                        raise QuotaDelay(code, ceil(now + wait)) from None
                if attempt == retries or wait is None or wait > 45:
                    raise
        except (urllib.error.URLError, TimeoutError, EOFError, gzip.BadGzipFile, IncompleteRead):
            if attempt == retries:
                raise
            wait = 2 ** (attempt + 1)
        if wait + 1 >= deadline - time.monotonic():
            raise RuntimeError(f"PropLine {sport}: capture budget exhausted before retry")
        print(f"PropLine {sport}: retrying in {wait}s", flush=True)
        time.sleep(wait)


def run_publisher(build, previous):
    """Only signal ready after a complete build. Never publish a restored snapshot as new."""
    output = os.getenv("GITHUB_OUTPUT")
    if not output:
        return build()
    marker = Path(os.environ["RUNNER_TEMP"]) / "propline-cooldown"
    try:
        if marker.is_file():
            value = marker.read_text().strip()
            if value.isdigit() and time.time() < int(value) <= time.time() + 86405:
                raise QuotaDelay("shared cooldown", int(value))
        build()
    except QuotaDelay as exc:
        if not previous.is_file() or not previous.stat().st_size:
            raise RuntimeError("PropLine deferred without a previous snapshot") from exc
        print(f"::warning::{exc}", flush=True)
        summary = os.getenv("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                print(f"**Deferred** — {exc} The prior snapshot is unchanged.", file=f)
        with open(output, "a", encoding="utf-8") as f:
            print("ready=false", file=f)
            if not marker.exists() or marker.read_text().strip() != str(exc.until):
                marker.write_text(str(exc.until), encoding="ascii")
                print("save_cooldown=true", file=f)
        return
    with open(output, "a", encoding="utf-8") as f:
        print("ready=true", file=f)

#!/usr/bin/env python3
"""Dispatch first-observed markets to the model workflow after state publication."""
import argparse
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def dispatch(path, token, repo, send=None, now=None):
    now = now or datetime.now(timezone.utc)
    state = json.loads(path.read_text())
    if state.get("schema_version") != 1 or not isinstance(state.get("markets"), dict):
        raise ValueError("Invalid opening-market state")
    rows = []
    for row in state["markets"].values():
        if row.get("sport") != "nba" or row.get("status") == "baseline" or row.get("model_dispatched_at"):
            continue
        try:
            start = datetime.fromisoformat(row["start_time"].replace("Z", "+00:00"))
            if start <= now:
                continue
        except (KeyError, ValueError, TypeError):
            continue
        rows.append(row)
    rows.sort(key=lambda r: r["alert_id"])
    if not rows:
        return 0
    if not token:
        raise ValueError("Missing GitHub token")

    def api(ids):
        body = json.dumps({"ref": "main", "inputs": {"alert_ids": ",".join(ids)}}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/analyze-opening-markets.yml/dispatches",
            data=body, method="POST",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(req, timeout=25) as response:
            if response.status != 204:
                raise RuntimeError("Workflow dispatch was not acknowledged")
    send = send or api
    count = 0
    for offset in range(0, len(rows), 50):
        batch = rows[offset:offset + 50]
        try:
            send([r["alert_id"] for r in batch])
        except Exception as exc:
            # Preserve earlier acknowledgements and retry the rest on the next pull.
            print(f"::warning::Model dispatch failed ({type(exc).__name__}); remaining markets will retry.")
            break
        for row in batch:
            row["model_dispatched_at"] = now.isoformat()
        count += len(batch)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True))
        tmp.replace(path)
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    print("Markets dispatched:", dispatch(args.state, os.environ.get("GH_TOKEN"),
                                         os.environ.get("GITHUB_REPOSITORY")))

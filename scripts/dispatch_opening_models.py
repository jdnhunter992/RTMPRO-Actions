#!/usr/bin/env python3
"""Dispatch first-observed markets after publication of the shared state."""
import argparse
import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def dispatch(path, token, repo, send=None, now=None, cbb_enabled=False, nba_enabled=True):
    now = now or datetime.now(timezone.utc)
    state = json.loads(path.read_text())
    if state.get("schema_version") != 1 or not isinstance(state.get("markets"), dict):
        raise ValueError("Invalid opening-market state")

    def save():
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True))
        tmp.replace(path)

    # Enroll CBB without notifying on the existing backlog.
    if cbb_enabled and not state.get("cbb_model_initialized_at"):
        state["cbb_model_initialized_at"] = now.isoformat()
        for row in state["markets"].values():
            if row.get("sport") == "ncaab" and row.get("market") == "total":
                row.setdefault("model_dispatched_at", "baseline")
        save()

    workflows = {}
    if nba_enabled:
        workflows["nba"] = "analyze-opening-markets.yml"
    if cbb_enabled:
        workflows["ncaab"] = "analyze-cbb-opening-markets.yml"
    count = 0
    for sport, workflow in workflows.items():
        rows = []
        for row in state["markets"].values():
            if (row.get("sport") != sport or row.get("status") == "baseline"
                    or row.get("model_dispatched_at")
                    or (sport == "ncaab" and row.get("market") != "total")):
                continue
            try:
                start = datetime.fromisoformat(row["start_time"].replace("Z", "+00:00"))
                if start <= now:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            rows.append(row)
        rows.sort(key=lambda r: r["alert_id"])
        if rows and not token:
            raise ValueError("Missing GitHub token")
        for offset in range(0, len(rows), 50):
            batch = rows[offset:offset + 50]
            ids = [r["alert_id"] for r in batch]
            try:
                if send:
                    send(ids)
                else:
                    body = json.dumps({"ref": "main", "inputs": {"alert_ids": ",".join(ids)}}).encode()
                    req = urllib.request.Request(
                        f"https://api.github.com/repos/{repo}/actions/workflows/{workflow}/dispatches",
                        data=body, method="POST",
                        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"})
                    with urllib.request.urlopen(req, timeout=25) as response:
                        if response.status != 204:
                            raise RuntimeError("Workflow dispatch was not acknowledged")
            except Exception as exc:
                print(f"::warning::Model dispatch failed ({type(exc).__name__}); remaining markets will retry.")
                break
            for row in batch:
                row["model_dispatched_at"] = now.isoformat()
            count += len(batch)
            save()
    return count


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True, type=Path)
    args = parser.parse_args()
    print("Markets dispatched:", dispatch(args.state, os.environ.get("GH_TOKEN"),
          os.environ.get("GITHUB_REPOSITORY"),
          cbb_enabled=os.environ.get("OPENING_CBB_MODEL_ENABLED") == "true",
          nba_enabled=os.environ.get("OPENING_MODEL_DISPATCH_ENABLED") == "true"))

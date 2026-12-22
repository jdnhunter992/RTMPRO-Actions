"""Trigger one CBB analysis for an intact published panel, even on a quiet cycle."""

import argparse
import json
import os
import urllib.request
from pathlib import Path

from cbb_poll import digest


def dispatch(state, repo, token, sequence, *, publisher_run, send=None):
    envelope = state.get("cbb_receipt")
    if not envelope:
        raise ValueError("No CBB receipt available")
    data = envelope["data"]
    poll = data["poll"]
    if (
        envelope["id"] != digest(data)
        or poll["sequence"] != sequence
        or poll["complete"] is not True
        or state["schema_version"] != 1
    ):
        raise ValueError("Refusing a different or incomplete publisher run")
    if not token:
        raise ValueError("Missing workflow token")
    inputs = {"receipt_id": envelope["id"], "publisher_run": publisher_run}
    if send:
        send(inputs)
    else:
        # A deliberate CBB pause must not fail the shared PropLine publisher.
        workflow = f"https://api.github.com/repos/{repo}/actions/workflows/analyze-cbb-opening-markets.yml"
        check = urllib.request.Request(workflow, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(check, timeout=20) as response:
            status = json.load(response)["state"]
        if status == "disabled_manually":
            print("CBB model paused. Skipping dispatch.")
            return
        if status != "active":
            raise RuntimeError("CBB workflow unavailable")
        body = json.dumps({"ref": "main", "inputs": inputs}).encode()
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/actions/workflows/analyze-cbb-opening-markets.yml/dispatches",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as response:
            if response.status not in (200, 204):
                raise RuntimeError("CBB analysis was not acknowledged")
    print(
        f"CBB panel {sequence} dispatched with {len(data['new_ids'])} new opening markets"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()
    dispatch(
        json.loads(args.state.read_text()),
        os.environ["GITHUB_REPOSITORY"],
        os.environ["GH_TOKEN"],
        int(os.environ["GITHUB_RUN_NUMBER"]),
        publisher_run=os.environ["GITHUB_RUN_ID"],
    )

"""Load Team Stats, refreshing it for the exact PropLine receipt if needed."""
import argparse
import json
import os
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

BRANCH = "ncaab-prop-center-data"
PATH = "ncaab-prop-center/v1/latest.json"
VERSION = "CBB-locked-3-first-quote-v1"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def fetch(repo, output):
    with output.open("wb") as f:
        run("gh", "api", "-H", "Accept: application/vnd.github.raw+json",
            f"repos/{repo}/contents/{PATH}?ref={BRANCH}", stdout=f)
    return json.loads(output.read_text())


def compatible(manifest, now):
    s = manifest.get("cbbModel", {})
    try:
        made = datetime.fromisoformat(s["generatedAt"])
        return (s["schemaVersion"] == 1 and s["modelVersion"] == VERSION
                and s["status"] == "ready" and bool(s["games"])
                and s.get("released", {}).get("complete") is True
                and timedelta(0) <= now - made <= timedelta(hours=24))
    except (KeyError, ValueError, TypeError):
        return False


def resolve(manifest, state, output):
    # The resolver uses the app's ESPN identity crosswalk and scheduled tips.
    run("node", "scripts/resolve_cbb_markets.mjs", str(manifest), str(state), str(output))
    return json.loads(output.read_text())


def covered(state, identities):
    receipt = state["cbb_receipt"]["data"]
    return all(aid in identities["matches"] for aid in receipt["new_ids"])


def refresh(repo, publisher_run):
    correlation = "cbb-inputs-" + uuid.uuid4().hex
    run("gh", "workflow", "run", "ncaab-prop-center-publish.yml", "--repo", repo,
        "--ref", "main", "-f", f"opening_run={publisher_run}", "-f", f"request_id={correlation}")
    # Correlate the dispatch to its own run even when other refreshes are queued.
    for _ in range(90):
        response = run("gh", "api",
                       f"repos/{repo}/actions/workflows/ncaab-prop-center-publish.yml/runs?event=workflow_dispatch&per_page=100",
                       capture_output=True, text=True)
        runs = json.loads(response.stdout)["workflow_runs"]
        found = [r for r in runs if r["display_title"] == correlation]
        if len(found) == 1:
            run("gh", "run", "watch", str(found[0]["id"]), "--repo", repo, "--exit-status")
            return
        time.sleep(2)
    raise RuntimeError("Could not identify the Team Stats refresh run")


def prepare(repo, publisher_run, state_path, output, identities_path):
    state = json.loads(state_path.read_text())
    manifest = fetch(repo, output)
    if compatible(manifest, datetime.now(UTC)):
        identities = resolve(output, state_path, identities_path)
        if covered(state, identities):
            return
    print("Refreshing Team Stats for the dispatched opening receipt.")
    refresh(repo, publisher_run)
    manifest = fetch(repo, output)
    if not compatible(manifest, datetime.now(UTC)):
        raise ValueError("Team Stats did not publish a current CBB input snapshot")
    identities = resolve(output, state_path, identities_path)
    missing = sum(aid not in identities["matches"] for aid in state["cbb_receipt"]["data"]["new_ids"])
    if missing:
        # Strict matching still controls eligibility in the resolver and evaluator.
        # An unverified matchup is not a model pass and must not block other games.
        print(f"::warning::CBB fixture coverage: {missing} opening row(s) have no exact match; those rows will not be evaluated.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", required=True)
    p.add_argument("--publisher-run", required=True)
    p.add_argument("--state", type=Path, required=True)
    p.add_argument("--snapshot", type=Path, required=True)
    p.add_argument("--identities", type=Path, required=True)
    args = p.parse_args()
    if not args.publisher_run.isdecimal():
        raise ValueError("Invalid PropLine run ID")
    from cbb_opening_evaluation import verify_receipt
    verify_receipt(json.loads(args.state.read_text()), os.environ["CBB_RECEIPT_ID"])
    prepare(args.repo, args.publisher_run, args.state, args.snapshot, args.identities)

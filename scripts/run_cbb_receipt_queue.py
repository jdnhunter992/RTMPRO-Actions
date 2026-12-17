"""Recover and process missing CBB opening receipts in sequence."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from cbb_opening_evaluation import verify_receipt
from cbb_state import StateStore, key_material

PUBLISHER_WORKFLOW = "propline-game-odds-publish.yml"
MAX_BACKFILL = 20


def run(args, *, check=True, timeout=120):
    return subprocess.run(
        args,
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def receipt_info(state_path, expected_id=None):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    receipt_id = expected_id or state.get("cbb_receipt", {}).get("id")
    if not receipt_id:
        raise ValueError("Publisher state has no CBB receipt")
    data = verify_receipt(state, receipt_id)
    return state, receipt_id, data["poll"]["sequence"]


def previous_sequence(repo, token, app_token, user_key, state_key):
    with tempfile.TemporaryDirectory(prefix="cbb-state-read-") as work:
        env = dict(os.environ, GH_TOKEN=token)
        if state_key:
            env["CBB_STATE_KEY"] = state_key
        else:
            env.pop("CBB_STATE_KEY", None)
        env["PUSHOVER_APP_TOKEN"] = app_token
        env["PUSHOVER_USER_KEY"] = user_key
        store = StateStore(work, repo, token, key_material(), local_remote=None)
        root = store.restore()
        path = root / "receipt.json"
        if not path.exists():
            return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
        return receipt.get("sequence")


def download_state(repo, run_id, target):
    result = run(
        [
            "gh", "run", "download", str(run_id), "--repo", repo,
            "--name", "cbb-opening-state", "--dir", str(target),
        ],
        check=False,
        timeout=90,
    )
    if result.returncode:
        return None
    files = list(Path(target).rglob("state.json"))
    if len(files) != 1:
        return None
    return files[0]


def find_missing_receipts(repo, publisher_run, first_sequence, last_sequence, current_state):
    needed = set(range(first_sequence, last_sequence))
    found = {}
    pages = 1
    current_run_id = int(publisher_run)
    while needed and pages <= 25:
        response = run(
            [
                "gh", "api",
                f"repos/{repo}/actions/workflows/{PUBLISHER_WORKFLOW}/runs"
                f"?per_page=100&page={pages}",
            ],
            timeout=45,
        )
        payload = json.loads(response.stdout)
        runs = payload.get("workflow_runs", [])
        if not runs:
            break
        for publisher in runs:
            run_id = publisher.get("id")
            if not isinstance(run_id, int) or run_id >= current_run_id:
                continue
            with tempfile.TemporaryDirectory(prefix=f"cbb-artifact-{run_id}-") as target:
                state_path = download_state(repo, run_id, target)
                if state_path is None:
                    continue
                try:
                    state, receipt_id, sequence = receipt_info(state_path)
                except (ValueError, KeyError, TypeError, OSError, json.JSONDecodeError):
                    continue
                if sequence not in needed:
                    continue
                existing = found.get(sequence)
                if existing and existing["receipt_id"] != receipt_id:
                    raise RuntimeError(
                        f"Multiple publisher receipts found for missing sequence {sequence}"
                    )
                saved_copy = Path(target) / f"state-{sequence}.json"
                saved_copy.write_text(
                    json.dumps(state, separators=(",", ":"), allow_nan=False),
                    encoding="utf-8",
                )
                found[sequence] = {
                    "publisher_run": str(run_id),
                    "receipt_id": receipt_id,
                    "state_path": str(saved_copy),
                }
                needed.discard(sequence)
            if not needed:
                break
        if len(runs) < 100:
            break
        pages += 1
    if needed:
        missing = ", ".join(map(str, sorted(needed)))
        raise RuntimeError(
            f"Could not recover CBB publisher receipts for sequence(s): {missing}"
        )
    return found


def receipt_queue(repo, publisher_run, receipt_id, current_state, token, app, user, state_key):
    _, _, current_sequence = receipt_info(current_state, receipt_id)
    prior = previous_sequence(repo, token, app, user, state_key)
    if prior is None or current_sequence <= prior + 1:
        return [{
            "publisher_run": str(publisher_run),
            "receipt_id": receipt_id,
            "state_path": str(Path(current_state).resolve()),
        }]
    count = current_sequence - prior - 1
    if count > MAX_BACKFILL:
        raise RuntimeError(
            f"CBB backlog is {count} receipts, above the safe per-run limit of {MAX_BACKFILL}"
        )
    missing = find_missing_receipts(
        repo, publisher_run, prior + 1, current_sequence, current_state
    )
    missing[current_sequence] = {
        "publisher_run": str(publisher_run),
        "receipt_id": receipt_id,
        "state_path": str(Path(current_state).resolve()),
    }
    queue = [missing[sequence] for sequence in sorted(missing)]
    if [receipt_info(item["state_path"], item["receipt_id"])[2] for item in queue] != list(
        range(prior + 1, current_sequence + 1)
    ):
        raise RuntimeError("Recovered CBB receipts are not a contiguous sequence")
    print(
        f"::notice::Recovering {count} missed CBB receipt(s) before poll {current_sequence}."
    )
    return queue


def process_receipt(item, root, model_dir):
    state_path = Path(item["state_path"])
    work = root / f"poll-{receipt_info(state_path, item['receipt_id'])[2]}"
    work.mkdir(parents=True)
    snapshot = work / "team-stats.json"
    identities = work / "matches.json"
    board = work / "board"

    run([
        sys.executable, "scripts/prepare_cbb_snapshot.py",
        "--repo", os.environ["GITHUB_REPOSITORY"],
        "--publisher-run", item["publisher_run"],
        "--state", str(state_path),
        "--snapshot", str(snapshot),
        "--identities", str(identities),
    ], timeout=7200)
    run([
        sys.executable, "app-model/models/cbb-opening/build_boards_from_inputs.py",
        str(snapshot), str(board),
        "--runtime", str(model_dir),
        "--app-model", "app-model/models/cbb-opening",
    ], timeout=3600)

    env = dict(os.environ, CBB_RECEIPT_ID=item["receipt_id"], CBB_MODEL_DIR=str(model_dir))
    run([
        sys.executable, "scripts/evaluate_cbb_openings.py",
        str(board), str(state_path), str(identities),
    ], timeout=3600, check=True) if env == os.environ else subprocess.run(
        [
            sys.executable, "scripts/evaluate_cbb_openings.py",
            str(board), str(state_path), str(identities),
        ],
        check=True,
        env=env,
        timeout=3600,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--publisher-run", required=True)
    parser.add_argument("--receipt-id", required=True)
    parser.add_argument("--state", type=Path, required=True)
    args = parser.parse_args()

    repo = args.repo
    token = os.environ["GH_TOKEN"]
    app = os.environ["PUSHOVER_APP_TOKEN"]
    user = os.environ["PUSHOVER_USER_KEY"]
    state_key = os.environ.get("CBB_STATE_KEY", "")
    if not args.publisher_run.isdecimal():
        raise ValueError("Invalid PropLine publisher run ID")

    queue = receipt_queue(
        repo, args.publisher_run, args.receipt_id, args.state,
        token, app, user, state_key,
    )
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    model_dir = runner_temp / "model" / "CBB_Locked"
    with tempfile.TemporaryDirectory(prefix="cbb-receipt-queue-") as work:
        root = Path(work)
        for item in queue:
            process_receipt(item, root, model_dir)


if __name__ == "__main__":
    main()

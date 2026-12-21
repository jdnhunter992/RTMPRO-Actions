"""Recover and process missing CBB opening receipts in sequence."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from cbb_opening_evaluation import verify_receipt
from cbb_publisher_incident import (
    BUILD_FAILURE, CANCELLED_BUILD, REASON, RESTORE_FAILURE, is_cancelled_gap,
)
from cbb_state import StateStore, key_material

PUBLISHER_WORKFLOW = "propline-game-odds-publish.yml"
MAX_BACKFILL = 20
# Already published during the 2382 incident: evaluate for records, never notify.
INCIDENT_PAPER_WINDOWS = ((2383, 2392), (2397, 2403), (2409, 2410), (2547, 2554), (2645, 2668))


def run(args, *, check=True, timeout=120, env=None):
    return subprocess.run(
        args,
        check=check,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def receipt_info(state_path, expected_id=None):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    receipt_id = expected_id or state.get("cbb_receipt", {}).get("id")
    if not receipt_id:
        raise ValueError("Publisher state has no CBB receipt")
    data = verify_receipt(state, receipt_id)
    return state, receipt_id, data["poll"]["sequence"]


def previous_sequence(repo, token):
    with tempfile.TemporaryDirectory(prefix="cbb-state-read-") as work:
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


def gh_json(repo, endpoint):
    return json.loads(run(
        ["gh", "api", f"repos/{repo}/actions/{endpoint}"], timeout=45,
    ).stdout)


def verified_publisher_gap(repo, publisher):
    # A missing/expired artifact or even a failed run is not enough.
    conclusion = publisher.get("conclusion")
    if (publisher.get("status") != "completed" or publisher.get("run_attempt") != 1
        or conclusion not in {"failure", "cancelled"}):
        return None
    run_id = publisher["id"]
    payload = gh_json(repo, f"runs/{run_id}/jobs?filter=all&per_page=100")
    jobs = payload["jobs"]
    if payload["total_count"] != 1 or len(jobs) != 1:
        return None
    job = jobs[0]
    if job.get("name") != "publish" or job.get("conclusion") != conclusion:
        return None
    names = {
        step["name"]: step["conclusion"]
        for step in job.get("steps", [])
    }
    seq = publisher["run_number"]
    identity = (seq, run_id, job["id"])
    if conclusion == "cancelled":
        if not (
            identity in CANCELLED_BUILD
            and publisher.get("path") == f".github/workflows/{PUBLISHER_WORKFLOW}"
            and publisher.get("head_branch") == "main"
            and job.get("run_id") == run_id
            and job.get("run_attempt") == 1
            and names.get("Restore propline-game-odds-data Git snapshot") == "success"
            and names.get("Build and validate a complete replacement") == "cancelled"
            and all(names.get(step) == "skipped" for step in (
                "Detect newly observed upcoming main markets",
                "Validate the opening state before archival",
                "Preserve the exact opening state for delayed analysis",
                "Publish validated odds to dedicated Git branch",
                "Send the just-published CBB opening snapshot to the model",
                "Dispatch opening-market alerts after successful publication",
                "Dispatch new NBA markets to model analysis",
            ))
        ):
            return None
        reason = REASON
    elif (names.get("Restore propline-game-odds-data Git snapshot") == "failure"
        and all(names.get(step) == "skipped" for step in (
            "Build and validate a complete replacement",
            "Detect newly observed upcoming main markets",
            "Publish validated odds to dedicated Git branch",
            "Preserve the exact opening state for delayed analysis",
        ))):
        reason = RESTORE_FAILURE
    elif (names.get("Restore propline-game-odds-data Git snapshot") == "success"
        and names.get("Prepare isolated output with the current odds history") == "success"
        and names.get("Build and validate a complete replacement") == "failure"
        and all(names.get(step) == "skipped" for step in (
            "Detect newly observed upcoming main markets",
            "Validate the opening state before archival",
            "Preserve the exact opening state for delayed analysis",
            "Publish validated odds to dedicated Git branch",
            "Send the just-published CBB opening snapshot to the model",
            "Dispatch opening-market alerts after successful publication",
            "Dispatch new NBA markets to model analysis",
        ))):
        # The failed build precedes market detection and every state/archive
        # publication step. With no artifact, this sequence had no captured
        # opening board to replay.
        reason = BUILD_FAILURE
    elif (identity == (2408, 50417280630, 155558429034)
        and names.get("Build and validate a complete replacement") == "success"
        and names.get("Detect newly observed upcoming main markets") == "success"
        and names.get("Publish validated odds to dedicated Git branch") == "failure"
        and names.get("Preserve the exact opening state for delayed analysis") == "skipped"
        and names.get("Send the just-published CBB opening snapshot to the model") == "skipped"):
        # Audited incident only: 2409's restored previous.json is identical to
        # 2407's published latest.json. 2408 never became the branch snapshot.
        reason = "capture_unpublished_2408"
    else:
        return None
    art = gh_json(repo, f"runs/{run_id}/artifacts?per_page=100")
    if art["total_count"] != 0 or art["artifacts"]:
        return None
    return {"sequence": publisher["run_number"], "run_id": run_id,
            "job_id": job["id"], "reason": reason}


def find_missing_receipts(repo, publisher_run, first_sequence, last_sequence, artifact_root):
    needed = set(range(first_sequence, last_sequence))
    found = {}
    gaps = {}
    current_run_id = int(publisher_run)
    artifact_root.mkdir(parents=True, exist_ok=True)
    for page in range(1, 26):
        if not needed:
            break
        payload = gh_json(repo, f"workflows/{PUBLISHER_WORKFLOW}/runs?per_page=100&page={page}&branch=main")
        runs = payload["workflow_runs"]
        for publisher in runs:
            run_id, sequence = publisher.get("id"), publisher.get("run_number")
            if not isinstance(run_id, int) or run_id >= current_run_id or sequence not in needed:
                continue
            gap = verified_publisher_gap(repo, publisher)
            if gap is not None:
                gaps[sequence] = gap
                needed.remove(sequence)
                print(f"::warning::Publisher run {run_id} (sequence {sequence}) recorded gap: {gap['reason']}.")
                continue
            target = artifact_root / f"publisher-{run_id}"
            target.mkdir(parents=True, exist_ok=True)
            state_path = download_state(repo, run_id, target)
            if state_path is None:
                continue
            _, receipt_id, verified_sequence = receipt_info(state_path)
            if verified_sequence != sequence:
                raise RuntimeError(f"CBB publisher artifact sequence mismatch for run {run_id}")
            found[sequence] = {
                "publisher_run": str(run_id),
                "receipt_id": receipt_id,
                "state_path": str(state_path),
            }
            needed.remove(sequence)
        if len(runs) < 100:
            break
    if needed:
        missing = ", ".join(map(str, sorted(needed)))
        raise RuntimeError(
            f"Could not recover CBB publisher receipts for sequence(s): {missing}"
        )
    return found, gaps


def receipt_queue(repo, publisher_run, receipt_id, current_state, token, artifact_root):
    _, _, current_sequence = receipt_info(current_state, receipt_id)
    prior = previous_sequence(repo, token)
    if prior is None or current_sequence <= prior + 1:
        return [{
            "publisher_run": str(publisher_run),
            "receipt_id": receipt_id,
            "state_path": str(Path(current_state).resolve()),
        }]
    # This incident has real saved receipts, not skippable publisher gaps.
    # Resume at most MAX_BACKFILL historical receipts per natural invocation.
    clock_incident = 2644 <= prior <= 2668 and current_sequence > 2645
    if clock_incident and current_sequence - prior - 1 > MAX_BACKFILL:
        limit = prior + MAX_BACKFILL + 1
        archived, gaps = find_missing_receipts(
            repo, publisher_run, prior + 1, limit, artifact_root
        )
        if gaps or sorted(archived) != list(range(prior + 1, limit)):
            raise RuntimeError("Clock incident recovery requires the exact saved receipts")
        for sequence, item in archived.items():
            if receipt_info(item["state_path"], item["receipt_id"])[2] != sequence:
                raise RuntimeError("Clock incident archive sequence mismatch")
            item["clock_recovery"] = True
        print(f"::notice::Processing verified no-send clock recovery chunk {prior + 1}–{limit - 1}.")
        return [archived[sequence] for sequence in range(prior + 1, limit)]
    count = current_sequence - prior - 1
    # Drain ordinary outages in bounded prefixes. Failing the newest dispatch
    # forever leaves the state cursor stuck and makes the backlog grow on every
    # publisher poll. A prefix keeps each Actions run bounded; subsequent
    # publisher dispatches resume from the saved receipt cursor.
    chunked = count > MAX_BACKFILL
    stop_before = (
        min(current_sequence, prior + MAX_BACKFILL + 1)
        if chunked
        else current_sequence
    )
    missing, gaps = find_missing_receipts(
        repo, publisher_run, prior + 1, stop_before, artifact_root
    )
    # Gaps are saved with the next real receipt. A whole chunk of verified
    # gaps cannot advance the cursor on its own, so find a real successor.
    while not missing and stop_before < current_sequence:
        next_stop = min(current_sequence, stop_before + MAX_BACKFILL)
        missing, more_gaps = find_missing_receipts(
            repo, publisher_run, stop_before, next_stop, artifact_root
        )
        gaps.update(more_gaps)
        stop_before = next_stop
    chunked = stop_before < current_sequence
    if len(missing) > MAX_BACKFILL:
        raise RuntimeError(f"CBB backlog has more than {MAX_BACKFILL} actual receipts")
    include_current = not chunked
    if include_current:
        missing[current_sequence] = {
            "publisher_run": str(publisher_run),
            "receipt_id": receipt_id,
            "state_path": str(Path(current_state).resolve()),
        }
    queue = []
    gap_before = []
    end = current_sequence + 1 if include_current else stop_before
    for sequence in range(prior + 1, end):
        if sequence in gaps:
            gap_before.append(gaps[sequence])
            continue
        item = missing[sequence]
        if receipt_info(item["state_path"], item["receipt_id"])[2] != sequence:
            raise RuntimeError("Recovered CBB receipt sequence mismatch")
        item["gap_before"] = gap_before
        if clock_incident and sequence < current_sequence:
            item["clock_recovery"] = True
        # Old receipts are retained as paper evidence, but an alert from a
        # delayed catch-up would advertise an opening quote hours after it was
        # observed. Only the receipt from this dispatch can emit live alerts.
        if sequence < current_sequence:
            item["paper_recovery"] = True
        queue.append(item)
        gap_before = []
    if chunked:
        print(
            f"::notice::Processing recovery chunk through poll {stop_before - 1}: "
            f"{len(queue)} receipts, {len(gaps)} verified gaps; poll {current_sequence} remains queued."
        )
    else:
        print(
            f"::notice::Recovering {count - len(gaps)} receipt(s) with {len(gaps)} verified gap(s) before poll {current_sequence}."
        )
    return queue


def process_receipt(item, root, board, snapshot):
    state_path = Path(item["state_path"])
    sequence = receipt_info(state_path, item["receipt_id"])[2]
    identities = root / f"matches-{sequence}.json"
    env = dict(os.environ, CBB_RECEIPT_ID=item["receipt_id"])
    run([
        "node", "scripts/resolve_cbb_markets.mjs",
        str(snapshot), str(state_path), str(identities),
    ], timeout=300, env=env)

    gaps = item.get("gap_before", [])
    # The first saved capture after this outage can contain long-open quotes.
    paper = (item.get("paper_recovery") is True
             or item.get("clock_recovery") is True
             or any(first <= sequence <= last for first, last in INCIDENT_PAPER_WINDOWS)
             or any(is_cancelled_gap(gap) for gap in gaps))
    env = dict(os.environ, CBB_RECEIPT_ID=item["receipt_id"],
               CBB_PRE_CAPTURE_GAPS=json.dumps(gaps),
               CBB_INCIDENT_PAPER="1" if paper else "0")
    subprocess.run(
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
    if not args.publisher_run.isdecimal():
        raise ValueError("Invalid PropLine publisher run ID")

    runner_temp = Path(os.environ["RUNNER_TEMP"])
    model_dir = runner_temp / "model" / "CBB_Locked"
    with tempfile.TemporaryDirectory(prefix="cbb-receipt-queue-") as work:
        root = Path(work)
        queue = receipt_queue(
            repo, args.publisher_run, args.receipt_id, args.state,
            token, root / "artifacts",
        )
        # Recovery may end on an older archive; anchor fresh model inputs to
        # the dispatched receipt rather than the end of the replay chunk.
        snapshot = root / "team-stats.json"
        current_identities = root / "current-matches.json"
        board = root / "board"
        prepared = run([
            sys.executable, "scripts/prepare_cbb_snapshot.py",
            "--repo", repo,
            "--publisher-run", args.publisher_run,
            "--state", str(args.state.resolve()),
            "--snapshot", str(snapshot),
            "--identities", str(current_identities),
        ], timeout=7200, check=False,
            env=dict(os.environ, CBB_RECEIPT_ID=args.receipt_id))
        for line in prepared.stdout.splitlines():
            if line.startswith("::warning::CBB fixture coverage: "):
                print(line, flush=True)
        if prepared.returncode:
            raise RuntimeError("CBB Team Stats handoff failed; no model evaluation performed")
        run([
            sys.executable, "app-model/models/cbb-opening/build_boards_from_inputs.py",
            str(snapshot), str(board),
            "--runtime", str(model_dir),
            "--app-model", "app-model/models/cbb-opening",
        ], timeout=3600)
        run([
            sys.executable, "scripts/stamp_cbb_boards.py", str(snapshot), str(board),
        ], timeout=300)
        for item in queue:
            process_receipt(item, root, board, snapshot)


if __name__ == "__main__":
    main()

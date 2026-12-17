"""Give each rebuilt board a release time and retain its published input identity.

The locked scanner hashes the complete board bytes and requires distinct releases
to have distinct timestamps. Runner-specific numeric differences can change the
bytes even when the published Team Stats input is unchanged.
"""
import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path


def digest(value):
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()).hexdigest()


def stamp_boards(snapshot, boards, *, now=None):
    now = now or datetime.now(UTC)
    source = snapshot["cbbModel"]
    source_at = datetime.fromisoformat(source["generatedAt"])
    if now.tzinfo is None or source_at.tzinfo is None or source_at > now:
        raise ValueError("Invalid CBB source or build timestamp")
    live_path, side_path = boards / "live.json", boards / "paper_sides.json"
    live = json.loads(live_path.read_text())
    sides = json.loads(side_path.read_text())
    if (live["generated_at"] != source["generatedAt"]
            or sides["generated_at"] != source["generatedAt"]
            or sides["source_hashes"]["base"] != digest(live)):
        raise ValueError("CBB boards do not belong to the supplied snapshot")
    live["generated_at"] = sides["generated_at"] = now.isoformat()
    sides["input_snapshot"] = {"generated_at": source["generatedAt"], "sha256": digest(source)}
    sides["source_hashes"]["base"] = digest(live)
    for path, data in ((live_path, live), (side_path, sides)):
        path.write_text(json.dumps(data, separators=(",", ":"), allow_nan=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("boards", type=Path)
    args = parser.parse_args()
    stamp_boards(json.loads(args.snapshot.read_text()), args.boards)

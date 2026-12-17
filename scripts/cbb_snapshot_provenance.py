"""Track published input identity independently of runner-built board bytes."""
import json
import math
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


def source_time(source):
    if not isinstance(source, dict) or not re.fullmatch(r"[0-9a-f]{64}", source.get("sha256", "")):
        raise ValueError("Invalid CBB input snapshot identity")
    stamp = datetime.fromisoformat(source["generated_at"])
    if stamp.tzinfo is None:
        raise ValueError("CBB input timestamp requires a timezone")
    return stamp.astimezone(UTC).timestamp()


def verify_source(source, previous, state_root, board_created):
    current = source_time(source)
    built = datetime.fromisoformat(board_created)
    if built.tzinfo is None or current > built.timestamp():
        raise ValueError("CBB input snapshot is newer than its board")
    prior = previous.get("model_source") if previous else None
    if prior:
        old = source_time(prior)
        if current < old or (current == old and source["sha256"] != prior["sha256"]):
            raise ValueError("CBB input snapshot regressed or changed at the same timestamp")
    elif previous:
        # Older encrypted state recorded the published input timestamp as the
        # board timestamp. Preserve its rollback protection during migration.
        path = Path(state_root) / "sides.sqlite"
        if not path.exists():
            raise ValueError("Missing legacy CBB scanner state")
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            row = db.execute("SELECT val FROM s_meta WHERE k='versions'").fetchone()
        if not row:
            raise ValueError("Missing legacy CBB release provenance")
        old = json.loads(row[0])[0]
        if not isinstance(old, (float, int)) or not math.isfinite(old) or current < old:
            raise ValueError("CBB input snapshot predates the legacy release")

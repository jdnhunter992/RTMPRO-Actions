import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from scripts.dispatch_opening_models import dispatch


class DispatchTests(unittest.TestCase):
    def test_filters_retries_and_deduplicates(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        def row(i, sport="nba", status="pending"):
            return {"alert_id": str(i), "sport": sport, "status": status,
                    "start_time": (now + timedelta(hours=1)).isoformat()}
        rows = {"a": row("a"), "b": row("b", "ncaab"), "c": row("c", status="baseline")}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"schema_version": 1, "markets": rows}))
            def fail(ids):
                raise TimeoutError()
            self.assertEqual(dispatch(path, "token", "owner/repo", fail, now), 0)
            calls = []
            self.assertEqual(dispatch(path, "token", "owner/repo", calls.append, now), 1)
            self.assertEqual(calls, [["a"]])
            self.assertEqual(dispatch(path, "token", "owner/repo", calls.append, now), 0)


if __name__ == "__main__":
    unittest.main()

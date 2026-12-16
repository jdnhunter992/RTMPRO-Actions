import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from scripts.dispatch_opening_models import dispatch


class CbbDispatchTests(unittest.TestCase):
    def test_enrollment_and_new_totals_only(self):
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        def row(key, market="total"):
            return dict(alert_id=key, sport="ncaab", market=market, status="delivered",
                        start_time=(now + timedelta(hours=5)).isoformat())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps(dict(schema_version=1, markets={"old": row("old")})))
            calls = []
            self.assertEqual(dispatch(path, "token", "owner/repo", calls.append, now, True, False), 0)
            state = json.loads(path.read_text())
            state["markets"].update(new=row("new"), spread=row("spread", "spread"))
            path.write_text(json.dumps(state))
            self.assertEqual(dispatch(path, "token", "owner/repo", calls.append, now, True, False), 1)
            self.assertEqual(calls, [["new"]])
            self.assertEqual(dispatch(path, "token", "owner/repo", calls.append, now, True, False), 0)

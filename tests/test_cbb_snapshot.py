import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import prepare_cbb_snapshot as snapshot


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(UTC)
        self.manifest = {"cbbModel": {
            "schemaVersion": 1, "modelVersion": snapshot.VERSION, "status": "ready",
            "generatedAt": self.now.isoformat(), "games": {"123": {}},
            "released": {"complete": True},
        }}

    def test_reject_incomplete_or_stale_inputs(self):
        self.assertTrue(snapshot.compatible(self.manifest, self.now))
        self.assertFalse(snapshot.compatible(self.manifest, self.now + timedelta(hours=25)))
        self.assertFalse(snapshot.compatible(self.manifest, self.now - timedelta(seconds=1)))
        self.manifest["cbbModel"]["released"]["complete"] = False
        self.assertFalse(snapshot.compatible(self.manifest, self.now))

    def test_all_new_openings_need_exact_matches(self):
        state = {"cbb_receipt": {"data": {"new_ids": ["a", "b"]}}}
        self.assertFalse(snapshot.covered(state, {"matches": {"a": 123}}))
        self.assertTrue(snapshot.covered(state, {"matches": {"a": 123, "b": 456}}))

    def test_missing_fixture_refreshes_then_resolves_original_receipt(self):
        state = {"cbb_receipt": {"data": {"new_ids": ["a"]}}}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "state.json"
            path.write_text(json.dumps(state))
            with patch.object(snapshot, "fetch", return_value=self.manifest), \
                 patch.object(snapshot, "resolve", side_effect=[
                     {"matches": {}}, {"matches": {"a": 123}},
                 ]), patch.object(snapshot, "refresh") as refresh:
                snapshot.prepare("owner/repo", "42", path, path, path)
                refresh.assert_called_once_with("owner/repo", "42")
            self.assertEqual(json.loads(path.read_text()), state)

    def test_unmatched_after_refresh_warns(self):
        state = {"cbb_receipt": {"data": {"new_ids": ["a"]}}}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "state.json"
            path.write_text(json.dumps(state))
            with patch.object(snapshot, "fetch", return_value=self.manifest), \
                 patch.object(snapshot, "resolve", return_value={"matches": {}}), \
                 patch.object(snapshot, "refresh"):
                with patch("builtins.print") as log:
                    snapshot.prepare("owner/repo", "42", path, path, path)
                    self.assertIn("::warning::CBB fixture coverage", log.call_args.args[0])

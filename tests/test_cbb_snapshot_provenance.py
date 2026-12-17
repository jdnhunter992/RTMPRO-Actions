import json
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from cbb_snapshot_provenance import verify_source


class SnapshotProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = {"generated_at": "2026-12-17T12:00:00+00:00", "sha256": "a" * 64}
        self.built = "2026-12-17T13:00:00+00:00"

    def test_rebuild_same_input_at_different_times(self):
        previous = {"model_source": self.source}
        verify_source(self.source, previous, self.root, self.built)
        verify_source(self.source, previous, self.root, "2026-12-17T14:00:00+00:00")

    def test_reject_changed_or_older_source(self):
        previous = {"model_source": self.source}
        for source in (
            {**self.source, "sha256": "b" * 64},
            {**self.source, "generated_at": "2026-12-17T11:59:00+00:00"},
        ):
            with self.assertRaises(ValueError):
                verify_source(source, previous, self.root, self.built)

    def test_legacy_state_migrates_without_resetting_history(self):
        with sqlite3.connect(self.root / "sides.sqlite") as db:
            db.execute("CREATE TABLE s_meta(k TEXT PRIMARY KEY, val TEXT)")
            db.execute("INSERT INTO s_meta VALUES(?,?)", (
                "versions", json.dumps([datetime.fromisoformat(self.source["generated_at"]).timestamp()])
            ))
        verify_source(self.source, {"sequence": 2246}, self.root, self.built)
        with self.assertRaises(ValueError):
            verify_source({**self.source, "generated_at": "2026-12-17T11:59:00+00:00"},
                          {"sequence": 2246}, self.root, self.built)

    def test_reject_future_or_invalid_input(self):
        for source in (
            {**self.source, "generated_at": "2026-12-17T14:00:00+00:00"},
            {**self.source, "generated_at": "2026-12-17T12:00:00"},
            {**self.source, "sha256": "invalid"},
        ):
            with self.assertRaises(ValueError):
                verify_source(source, None, self.root, self.built)

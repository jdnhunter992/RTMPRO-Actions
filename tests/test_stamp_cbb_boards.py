import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from stamp_cbb_boards import digest, stamp_boards


class StampBoardsTests(unittest.TestCase):
    def test_stamp_preserves_pairing_and_source(self):
        source = {"cbbModel": {"generatedAt": "2026-12-17T12:00:00+00:00", "games": {}}}
        live = {"generated_at": source["cbbModel"]["generatedAt"], "games": {}}
        sides = {"generated_at": live["generated_at"], "source_hashes": {"base": digest(live)}}
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "live.json").write_text(json.dumps(live))
            (root / "paper_sides.json").write_text(json.dumps(sides))
            stamp_boards(source, root, now=datetime(2026, 12, 17, 13, tzinfo=UTC))
            rebuilt = json.loads((root / "live.json").read_text())
            side = json.loads((root / "paper_sides.json").read_text())
            self.assertEqual(side["source_hashes"]["base"], digest(rebuilt))
            self.assertEqual(side["generated_at"], rebuilt["generated_at"])
            self.assertEqual(side["input_snapshot"]["sha256"], digest(source["cbbModel"]))
            self.assertNotEqual(side["generated_at"], side["input_snapshot"]["generated_at"])

    def test_reject_unpaired_boards(self):
        source = {"cbbModel": {"generatedAt": "2026-12-17T12:00:00+00:00"}}
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / "live.json").write_text(json.dumps({"generated_at": source["cbbModel"]["generatedAt"]}))
            (root / "paper_sides.json").write_text(json.dumps({
                "generated_at": source["cbbModel"]["generatedAt"], "source_hashes": {"base": "wrong"}
            }))
            with self.assertRaises(ValueError):
                stamp_boards(source, root, now=datetime(2026, 12, 17, 13, tzinfo=UTC))

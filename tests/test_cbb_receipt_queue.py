import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_cbb_receipt_queue as queue  # noqa: E402


class ReceiptQueueChunkTests(unittest.TestCase):
    def item(self, sequence):
        return {
            "publisher_run": str(sequence),
            "receipt_id": f"receipt-{sequence}",
            "state_path": f"/tmp/state-{sequence}.json",
        }

    def receipt_info(self, path, expected_id=None):
        if expected_id == "current":
            sequence = 100
            receipt_id = "current"
        else:
            sequence = int(Path(path).stem.split("-")[-1])
            receipt_id = expected_id or f"receipt-{sequence}"
        return {}, receipt_id, sequence

    @patch.object(queue, "find_missing_receipts")
    @patch.object(queue, "previous_sequence", return_value=10)
    @patch.object(queue, "receipt_info")
    def test_large_backlog_returns_bounded_historical_prefix(
        self, receipt, _prior, find
    ):
        receipt.side_effect = self.receipt_info
        archived = {seq: self.item(seq) for seq in range(11, 31)}
        find.return_value = archived, {}

        result = queue.receipt_queue(
            "owner/repo", "1000", "current", Path("/tmp/current.json"),
            "token", Path("/tmp/artifacts"),
        )

        self.assertEqual(
            list(range(11, 31)), [int(item["publisher_run"]) for item in result]
        )
        self.assertEqual(queue.MAX_BACKFILL, len(result))
        self.assertTrue(all(item["paper_recovery"] for item in result))
        self.assertTrue(all(item["receipt_id"] != "current" for item in result))
        find.assert_called_once_with(
            "owner/repo", "1000", 11, 31, Path("/tmp/artifacts")
        )

    @patch.object(queue, "find_missing_receipts")
    @patch.object(queue, "previous_sequence", return_value=90)
    @patch.object(queue, "receipt_info")
    def test_short_backlog_includes_current_receipt_last(self, receipt, _prior, find):
        receipt.side_effect = self.receipt_info
        archived = {seq: self.item(seq) for seq in range(91, 100)}
        find.return_value = archived, {}

        result = queue.receipt_queue(
            "owner/repo", "1000", "current", Path("/tmp/current.json"),
            "token", Path("/tmp/artifacts"),
        )

        self.assertEqual(
            list(range(91, 100)),
            [int(item["publisher_run"]) for item in result[:-1]],
        )
        self.assertEqual("current", result[-1]["receipt_id"])
        self.assertTrue(all(item["paper_recovery"] for item in result[:-1]))
        self.assertNotIn("paper_recovery", result[-1])

    @patch.object(queue, "gh_json")
    def test_verified_build_failure_before_detection_is_gap(self, gh):
        steps = [
            ("Restore propline-game-odds-data Git snapshot", "success"),
            ("Prepare isolated output with the current odds history", "success"),
            ("Build and validate a complete replacement", "failure"),
            ("Detect newly observed upcoming main markets", "skipped"),
            ("Validate the opening state before archival", "skipped"),
            ("Preserve the exact opening state for delayed analysis", "skipped"),
            ("Publish validated odds to dedicated Git branch", "skipped"),
            ("Send the just-published CBB opening snapshot to the model", "skipped"),
            ("Dispatch opening-market alerts after successful publication", "skipped"),
            ("Dispatch new NBA markets to model analysis", "skipped"),
        ]
        gh.side_effect = [
            {"total_count": 1, "jobs": [{
                "name": "publish", "conclusion": "failure", "id": 123,
                "run_id": 456, "run_attempt": 1,
                "steps": [{"name": name, "conclusion": result}
                          for name, result in steps],
            }]},
            {"total_count": 0, "artifacts": []},
        ]
        publisher = {
            "id": 456, "run_number": 2690, "run_attempt": 1,
            "status": "completed", "conclusion": "failure",
        }

        result = queue.verified_publisher_gap("owner/repo", publisher)

        self.assertEqual("build_failed_before_capture", result["reason"])


if __name__ == "__main__":
    unittest.main()

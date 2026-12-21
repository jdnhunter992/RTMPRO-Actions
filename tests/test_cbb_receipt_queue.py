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


if __name__ == "__main__":
    unittest.main()
